import builtins
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import numpy as np
import pytest
import rasterio
from affine import Affine
from async_geotiff import GeoTIFF, Overview, Window
from obstore.store import LocalStore
from odc.geo import CRS, Geometry, Resolution
from odc.geo.geobox import GeoBox
from pyproj import Transformer
from rasterio.enums import ColorInterp as RioColorInterp
from rasterio.enums import Resampling
from shapely import box

from tilebox.storage.geotiff import (
    geobox_overlap,
    overlap_with_geobox,
    read_geobox,
    window_from_bounds,
    window_from_slices,
)


def _geotiff(transform: Affine = Affine(1, 0, 0, 0, -1, 10)) -> GeoTIFF:
    return cast(
        GeoTIFF,
        SimpleNamespace(
            crs="EPSG:4326",
            transform=transform,
            width=10,
            height=10,
        ),
    )


async def _write_and_open_cog(
    path: Path,
    data: np.ndarray,
    geobox: GeoBox,
    *,
    nodata: float | None = None,
    overviews: tuple[int, ...] = (),
) -> GeoTIFF:
    bands, height, width = data.shape
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=height,
        width=width,
        count=bands,
        dtype=data.dtype,
        crs=str(geobox.crs),
        transform=geobox.transform,
        nodata=nodata,
        tiled=True,
        blockxsize=16,
        blockysize=16,
    ) as dst:
        dst.write(data)
        if overviews:
            dst.build_overviews(list(overviews), Resampling.nearest)
            dst.update_tags(ns="rio_overview", resampling="nearest")
    return await GeoTIFF.open(path.name, store=LocalStore(path.parent))


def test_window_from_projected_bounds_rounds_outward() -> None:
    window = window_from_bounds(_geotiff(), (1.2, 2.2, 4.1, 7.8), crs="EPSG:4326")
    assert window == Window(col_off=1, row_off=2, width=4, height=6)


def test_window_clips_partial_overlap() -> None:
    assert window_from_bounds(_geotiff(), (-3, 8, 3, 12), crs="EPSG:4326") == Window(0, 0, 3, 2)


def test_window_from_sheared_transform() -> None:
    # x = 2 * col + row, y = 10 - row: rows span [3, 7], columns [-1.5, 3.5].
    geotiff = _geotiff(Affine(2, 1, 0, 0, -1, 10))
    assert window_from_bounds(geotiff, (4, 3, 10, 7), crs="EPSG:4326") == Window(0, 3, 4, 4)


def test_window_rejects_noninvertible_transform() -> None:
    geotiff = _geotiff(Affine(1, 2, 0, 2, 4, 10))
    with pytest.raises(ValueError, match="GeoTIFF transform is not invertible"):
        window_from_bounds(geotiff, (1, 2, 3, 5), crs="EPSG:4326")


def test_window_requires_full_containment() -> None:
    with pytest.raises(ValueError, match="not fully contained"):
        window_from_bounds(_geotiff(), (-1, 2, 3, 5), crs="EPSG:4326", require_fully_contained=True)


def test_window_rejects_empty_malformed_and_antimeridian_bounds() -> None:
    with pytest.raises(ValueError, match="do not intersect"):
        window_from_bounds(_geotiff(), (20, 20, 21, 21), crs="EPSG:4326")
    with pytest.raises(ValueError, match="bottom"):
        window_from_bounds(_geotiff(), (1, 4, 2, 3), crs="EPSG:3857")
    with pytest.raises(ValueError, match=r"split.*antimeridian"):
        window_from_bounds(_geotiff(), (170, -10, -170, 10), crs="EPSG:4326")


def test_window_from_slices_converts_and_validates() -> None:
    assert window_from_slices(slice(2, 8), slice(1, 5)) == Window(col_off=1, row_off=2, width=4, height=6)
    assert window_from_slices(slice(None, 4, 1), slice(None, 3)) == Window(col_off=0, row_off=0, width=3, height=4)
    assert window_from_slices(slice(np.int64(1), np.int64(5)), slice(np.int64(2), np.int64(6))) == Window(
        col_off=2, row_off=1, width=4, height=4
    )

    with pytest.raises(ValueError, match="step 1"):
        window_from_slices(slice(0, 4, 2), slice(0, 4))
    with pytest.raises(ValueError, match="explicit stop"):
        window_from_slices(slice(0, None), slice(0, 4))
    with pytest.raises(ValueError, match="non-negative"):
        window_from_slices(slice(-1, 4), slice(0, 4))
    with pytest.raises(ValueError, match="non-empty"):
        window_from_slices(slice(4, 4), slice(0, 4))
    with pytest.raises(TypeError, match="slice objects"):
        window_from_slices(cast(Any, (0, 4)), slice(0, 4))
    with pytest.raises(TypeError, match="integer"):
        window_from_slices(slice(0.5, 4.5), slice(0, 4))
    with pytest.raises(TypeError, match="not bool"):
        window_from_slices(slice(False, True), slice(0, 4))
    with pytest.raises(TypeError, match="not bool"):
        window_from_slices(slice(0, 4, True), slice(0, 4))


def test_geobox_overlap_aligned_cross_crs_rotated_and_disjoint() -> None:
    src = GeoBox((20, 30), Affine(10.0, 0.0, 100.0, 0.0, -10.0, 500.0), CRS("EPSG:32629"))
    dst = GeoBox((20, 20), Affine(10.0, 0.0, 250.0, 0.0, -10.0, 450.0), CRS("EPSG:32629"))

    overlap = geobox_overlap(src, dst)
    assert overlap is not None
    assert overlap.aligned is True
    assert overlap.src_rows == slice(5, 20)
    assert overlap.src_cols == slice(15, 30)
    assert overlap.dst_rows == slice(0, 15)
    assert overlap.dst_cols == slice(0, 15)
    assert overlap.src_geobox == src[overlap.src_rows, overlap.src_cols]
    assert overlap.dst_geobox == dst[overlap.dst_rows, overlap.dst_cols]

    # Coarser same-CRS aligned target is NOT directly aligned (requires downsampling).
    coarser = GeoBox((10, 15), Affine(20.0, 0.0, 100.0, 0.0, -20.0, 500.0), CRS("EPSG:32629"))
    coarse_ov = geobox_overlap(src, coarser)
    assert coarse_ov is not None
    assert coarse_ov.aligned is False
    assert coarse_ov.scale == pytest.approx(2.0)

    # Disjoint GeoBox returns None.
    far = GeoBox((10, 10), Affine(10.0, 0.0, 5000.0, 0.0, -10.0, 5000.0), CRS("EPSG:32629"))
    assert geobox_overlap(src, far) is None

    # Missing CRS raises ValueError instead of AssertionError.
    no_crs = GeoBox((10, 10), Affine(10.0, 0.0, 100.0, 0.0, -10.0, 500.0), None)
    with pytest.raises(ValueError, match="must have a CRS"):
        geobox_overlap(no_crs, dst)
    with pytest.raises(ValueError, match="must have a CRS"):
        geobox_overlap(src, no_crs)

    # Rotated source GeoBox computes a valid bounded overlap.
    rotated = src.rotate(15.0)
    rot_ov = geobox_overlap(rotated, dst)
    assert rot_ov is not None
    assert rot_ov.aligned is False

    # Cross-CRS tilted overlap (UTM 29N -> Irish Transverse Mercator EPSG:2157).
    area = Geometry(box(-10.15, 53.05, -8.85, 53.55), "EPSG:4326")
    ireland = GeoBox.from_geopolygon(
        area,
        crs=CRS("EPSG:2157"),
        resolution=Resolution(x=10.0, y=-10.0),
        anchor="edge",
    )
    s2 = GeoBox((10980, 10980), Affine(10.0, 0.0, 399960.0, 0.0, -10.0, 6000000.0), CRS("EPSG:32629"))
    cross = geobox_overlap(s2, ireland)
    assert cross is not None
    assert cross.aligned is False
    assert cross.dst_geobox == ireland[cross.dst_rows, cross.dst_cols]
    assert cross.src_geobox == s2[cross.src_rows, cross.src_cols]


@pytest.mark.asyncio
async def test_overlap_with_geobox_selects_matching_overview(tmp_path: Path) -> None:
    data = np.arange(64 * 64, dtype=np.uint16).reshape(1, 64, 64)
    src_gbox = GeoBox((64, 64), Affine(10.0, 0.0, 500000.0, 0.0, -10.0, 6000000.0), CRS("EPSG:32629"))
    geotiff = await _write_and_open_cog(tmp_path / "overviews.tif", data, src_gbox, overviews=(2, 4))

    # Same resolution uses the base GeoTIFF.
    target_10m = GeoBox((32, 32), Affine(10.0, 0.0, 500100.0, 0.0, -10.0, 5999900.0), CRS("EPSG:32629"))
    ov_10 = overlap_with_geobox(geotiff, target_10m)
    assert ov_10 is not None
    assert ov_10.source is geotiff
    assert ov_10.aligned is True

    # 1.5x coarser target stays on base GeoTIFF (never upsamples 2x overview).
    target_15m = GeoBox((20, 20), Affine(15.0, 0.0, 500000.0, 0.0, -15.0, 6000000.0), CRS("EPSG:32629"))
    ov_15 = overlap_with_geobox(geotiff, target_15m)
    assert ov_15 is not None
    assert ov_15.source is geotiff
    assert ov_15.aligned is False

    # 2x and 3x coarser targets select the 2x overview (32x32, 20m pixels).
    target_20m = GeoBox((16, 16), Affine(20.0, 0.0, 500000.0, 0.0, -20.0, 6000000.0), CRS("EPSG:32629"))
    ov_20 = overlap_with_geobox(geotiff, target_20m)
    assert ov_20 is not None
    assert isinstance(ov_20.source, Overview)
    assert ov_20.source.shape == (32, 32)
    assert ov_20.aligned is True
    assert ov_20.window == Window(col_off=0, row_off=0, width=16, height=16)

    target_30m = GeoBox((16, 16), Affine(30.0, 0.0, 500000.0, 0.0, -30.0, 6000000.0), CRS("EPSG:32629"))
    ov_30 = overlap_with_geobox(geotiff, target_30m)
    assert ov_30 is not None
    assert isinstance(ov_30.source, Overview)
    assert ov_30.source.shape == (32, 32)
    assert ov_30.aligned is False

    # 4x coarser target selects the 4x overview (16x16, 40m pixels).
    target_40m = GeoBox((16, 16), Affine(40.0, 0.0, 500000.0, 0.0, -40.0, 6000000.0), CRS("EPSG:32629"))
    ov_40 = overlap_with_geobox(geotiff, target_40m)
    assert ov_40 is not None
    assert isinstance(ov_40.source, Overview)
    assert ov_40.source.shape == (16, 16)
    assert ov_40.aligned is True
    read_40 = await ov_40.read()
    assert read_40.shape == (1, 16, 16)
    assert np.array_equal(read_40[0], data[0, ::4, ::4])

    # Cross-CRS 20m target with slight (~0.03%) projection distortion still matches the 20m overview.
    utm_to_itm = Transformer.from_crs("EPSG:32629", "EPSG:2157", always_xy=True)
    cx, cy = utm_to_itm.transform(500320.0, 5999680.0)
    target_20m_itm = GeoBox((16, 16), Affine(20.0, 0.0, cx - 160.0, 0.0, -20.0, cy + 160.0), CRS("EPSG:2157"))
    ov_20_itm = overlap_with_geobox(geotiff, target_20m_itm)
    assert ov_20_itm is not None
    assert isinstance(ov_20_itm.source, Overview)
    assert ov_20_itm.source.shape == (32, 32)

    # Opting out of overviews keeps the base GeoTIFF, marks aligned=False, and still reads cleanly.
    ov_base = overlap_with_geobox(geotiff, target_40m, use_overviews=False)
    assert ov_base is not None
    assert ov_base.source is geotiff
    assert ov_base.aligned is False
    read_base = await ov_base.read()
    assert read_base.shape == (1, 16, 16)


@pytest.mark.asyncio
async def test_odd_dimensions_and_odd_overviews_do_not_overflow_window(tmp_path: Path) -> None:
    # 63x63 COG without overviews read at 2x coarser aligned target.
    odd_data = np.ones((1, 63, 63), dtype=np.uint16) * 42
    odd_gbox = GeoBox((63, 63), Affine(10.0, 0.0, 500000.0, 0.0, -10.0, 6000000.0), CRS("EPSG:32629"))
    odd_tif = await _write_and_open_cog(tmp_path / "odd63.tif", odd_data, odd_gbox)
    target_20m = GeoBox((32, 32), Affine(20.0, 0.0, 500000.0, 0.0, -20.0, 6000000.0), CRS("EPSG:32629"))
    out_odd = await read_geobox(odd_tif, target_20m, dst_nodata=0)
    assert out_odd.shape == (1, 32, 32)
    assert np.all(out_odd[0, :31, :31] == 42)

    # 100x100 COG with (2, 4) overviews has a 25x25 4x overview (same pattern as Sentinel-2 10980 -> 2745).
    s2_like_data = np.ones((1, 100, 100), dtype=np.uint16) * 77
    s2_like_gbox = GeoBox((100, 100), Affine(10.0, 0.0, 500000.0, 0.0, -10.0, 6000000.0), CRS("EPSG:32629"))
    s2_like_tif = await _write_and_open_cog(tmp_path / "s2like.tif", s2_like_data, s2_like_gbox, overviews=(2, 4))
    target_80m = GeoBox((13, 13), Affine(80.0, 0.0, 500000.0, 0.0, -80.0, 6000000.0), CRS("EPSG:32629"))
    ov_80 = overlap_with_geobox(s2_like_tif, target_80m)
    assert ov_80 is not None
    assert isinstance(ov_80.source, Overview)
    assert ov_80.source.shape == (25, 25)
    assert ov_80.window.col_off + ov_80.window.width <= 25
    assert ov_80.window.row_off + ov_80.window.height <= 25
    out_80 = await read_geobox(s2_like_tif, target_80m, dst_nodata=0)
    assert out_80.shape == (1, 13, 13)
    assert np.all(out_80[0, :12, :12] == 77)


@pytest.mark.asyncio
async def test_read_geobox_aligned_fast_path_and_nodata_remapping(tmp_path: Path) -> None:
    # Multi-band integer COG with nodata=65535 and asymmetric pixel values.
    rows, cols = np.indices((32, 32), dtype=np.uint16)
    band0 = rows * 100 + cols + 1
    band1 = rows * 10 + cols + 500
    band0[4, 6] = 65535
    band1[4, 6] = 65535
    data = np.stack([band0, band1], axis=0)

    src_gbox = GeoBox((32, 32), Affine(10.0, 0.0, 500000.0, 0.0, -10.0, 6000000.0), CRS("EPSG:32629"))
    geotiff = await _write_and_open_cog(tmp_path / "aligned_int.tif", data, src_gbox, nodata=65535)

    # Partial aligned target extending 4 pixels past the right/bottom edges of the COG.
    target = GeoBox((20, 20), Affine(10.0, 0.0, 500160.0, 0.0, -10.0, 5999840.0), CRS("EPSG:32629"))
    overlap = overlap_with_geobox(geotiff, target)
    assert overlap is not None
    assert overlap.aligned is True

    # Invalid resampling (both bad strings and arbitrary integers) is rejected even on the aligned fast path.
    with pytest.raises(ValueError, match="Invalid resampling"):
        await overlap.read(resampling="bogus")
    with pytest.raises(ValueError, match="Invalid resampling"):
        await overlap.read(resampling=cast(Any, 999))

    out = await read_geobox(geotiff, target, dst_nodata=0)
    assert out.shape == (2, 20, 20)
    assert out.dtype == np.uint16
    assert np.array_equal(out[:, :16, :16], data[:, 16:32, 16:32])
    assert np.all(out[:, 16:, :] == 0)
    assert np.all(out[:, :, 16:] == 0)

    # Sub-window covering the nodata pixel at (4, 6) remaps 65535 -> 0 on the aligned fast path.
    sub_target = GeoBox((10, 10), Affine(10.0, 0.0, 500000.0, 0.0, -10.0, 6000000.0), CRS("EPSG:32629"))
    remapped = await read_geobox(geotiff, sub_target, dst_nodata=0)
    assert remapped[0, 4, 6] == 0
    assert remapped[1, 4, 6] == 0
    assert remapped[0, 0, 0] == 1

    # Passing src_nodata=None ignores the COG's nodata tag and preserves 65535 as valid.
    unmasked = await read_geobox(geotiff, sub_target, src_nodata=None, dst_nodata=0)
    assert unmasked[0, 4, 6] == 65535

    # Float COG with non-NaN nodata (-9999.0): default dst_nodata=None remaps -9999.0 -> NaN.
    fdata = np.full((1, 16, 16), 12.5, dtype=np.float32)
    fdata[0, 2, 3] = -9999.0
    ftarget = GeoBox((16, 16), Affine(10.0, 0.0, 500000.0, 0.0, -10.0, 6000000.0), CRS("EPSG:32629"))
    fgeotiff = await _write_and_open_cog(tmp_path / "aligned_float.tif", fdata, ftarget, nodata=-9999.0)
    fout = await read_geobox(fgeotiff, ftarget)
    assert np.isnan(fout[0, 2, 3])
    assert fout[0, 0, 0] == pytest.approx(12.5)

    # Float COG with NaN nodata remaps NaN -> finite dst_nodata on the aligned fast path.
    nan_data = np.full((1, 16, 16), 5.0, dtype=np.float32)
    nan_data[0, 1, 2] = np.nan
    nan_tif = await _write_and_open_cog(tmp_path / "aligned_nan.tif", nan_data, ftarget, nodata=np.nan)
    nan_out = await read_geobox(nan_tif, ftarget, dst_nodata=0.0)
    assert nan_out[0, 1, 2] == pytest.approx(0.0)
    assert nan_out[0, 0, 0] == pytest.approx(5.0)


@pytest.mark.asyncio
async def test_read_geobox_preserves_zero_pixels_and_supports_src_nodata_override(tmp_path: Path) -> None:
    # Binary 0/1 mask COG with nodata=None: warping must not rewrite valid 0 pixels to 1.
    binary = np.zeros((1, 16, 16), dtype=np.uint8)
    binary[0, :, 8:] = 1
    src_gbox = GeoBox((16, 16), Affine(10.0, 0.0, 500000.0, 0.0, -10.0, 6000000.0), CRS("EPSG:32629"))
    geotiff = await _write_and_open_cog(tmp_path / "binary_no_nodata.tif", binary, src_gbox, nodata=None)

    # Slightly shifted target forces rasterio.warp.reproject (aligned=False) and extends past left edge.
    shifted = GeoBox((16, 18), Affine(10.0, 0.0, 499982.0, 0.0, -10.0, 6000000.0), CRS("EPSG:32629"))
    out = await read_geobox(geotiff, shifted, resampling="nearest", dst_nodata=255)
    assert np.all(out[0, :, :2] == 255)  # outside footprint keeps dst_nodata
    assert np.all(out[0, :, 2:10] == 0)  # valid 0 pixels are NOT corrupted to 1
    assert np.all(out[0, :, 10:] == 1)  # valid 1 pixels preserved

    # Explicit src_nodata=0 overrides the missing nodata tag and maps 0 -> dst_nodata (255).
    overridden = await read_geobox(geotiff, shifted, resampling="nearest", src_nodata=0, dst_nodata=255)
    assert np.all(overridden[0, :, :10] == 255)
    assert np.all(overridden[0, :, 10:] == 1)


@pytest.mark.asyncio
async def test_read_geobox_respects_internal_mask_and_rgba_alpha(tmp_path: Path) -> None:
    # Internal TIFF transparency mask (nodata=None): garbage value 250 in masked half must not leak.
    src_gbox = GeoBox((32, 32), Affine(10.0, 0.0, 500000.0, 0.0, -10.0, 6000000.0), CRS("EPSG:32629"))
    masked_data = np.full((1, 32, 32), 100, dtype=np.uint8)
    masked_data[0, :, 16:] = 250
    valid_mask = np.zeros((32, 32), dtype=np.uint8)
    valid_mask[:, :16] = 255

    mask_path = tmp_path / "internal_mask.tif"
    with (
        rasterio.Env(GDAL_TIFF_INTERNAL_MASK=True),
        rasterio.open(
            mask_path,
            "w",
            driver="GTiff",
            height=32,
            width=32,
            count=1,
            dtype=np.uint8,
            crs=str(src_gbox.crs),
            transform=src_gbox.transform,
            tiled=True,
            blockxsize=16,
            blockysize=16,
        ) as dst,
    ):
        dst.write(masked_data)
        dst.write_mask(valid_mask)
    mask_tif = await GeoTIFF.open(mask_path.name, store=LocalStore(tmp_path))

    # Aligned fast path replaces masked pixels with dst_nodata.
    aligned_out = await read_geobox(mask_tif, src_gbox, dst_nodata=0)
    assert np.all(aligned_out[0, :, :16] == 100)
    assert np.all(aligned_out[0, :, 16:] == 0)

    # Warped bilinear path (0.2px shift) must neither return 250 nor bleed 250 into 100.
    shifted = GeoBox((32, 32), Affine(10.0, 0.0, 500002.0, 0.0, -10.0, 6000000.0), CRS("EPSG:32629"))
    warped_out = await read_geobox(mask_tif, shifted, resampling="bilinear", dst_nodata=0)
    assert np.all(warped_out[0, :, :16] == 100)
    assert np.all(warped_out[0, :, 16:] == 0)

    # RGBA COG: garbage RGB (240) under alpha=0 must not bleed into valid RGB (120) on bilinear warp.
    rgba = np.zeros((4, 32, 32), dtype=np.uint8)
    rgba[:3, :, :16] = 120
    rgba[3, :, :16] = 255
    rgba[:3, :, 16:] = 240
    rgba[3, :, 16:] = 0
    rgba_path = tmp_path / "rgba.tif"
    with rasterio.open(
        rgba_path,
        "w",
        driver="GTiff",
        height=32,
        width=32,
        count=4,
        dtype=np.uint8,
        crs=str(src_gbox.crs),
        transform=src_gbox.transform,
        tiled=True,
        blockxsize=16,
        blockysize=16,
    ) as dst:
        dst.write(rgba)
        dst.colorinterp = (RioColorInterp.red, RioColorInterp.green, RioColorInterp.blue, RioColorInterp.alpha)
    rgba_tif = await GeoTIFF.open(rgba_path.name, store=LocalStore(tmp_path))

    rgba_out = await read_geobox(rgba_tif, shifted, resampling="bilinear")
    assert np.all(rgba_out[:3, :, :16] == 120)
    assert np.all(rgba_out[3, :, :16] == 255)
    assert np.all(rgba_out[3, :, 16:] == 0)


@pytest.mark.asyncio
async def test_read_geobox_int8_cubic_saturation_and_extreme_nodata(tmp_path: Path) -> None:
    # Sharp -100 -> +127 step in int8 under cubic resampling must saturate at +127, not wrap negative.
    src_gbox = GeoBox((16, 16), Affine(10.0, 0.0, 500000.0, 0.0, -10.0, 6000000.0), CRS("EPSG:32629"))
    step = np.full((1, 16, 16), -100, dtype=np.int8)
    step[0, :, 8:] = 127
    int8_tif = await _write_and_open_cog(tmp_path / "int8_step.tif", step, src_gbox)
    shifted = GeoBox((16, 16), Affine(10.0, 0.0, 500003.0, 0.0, -10.0, 6000000.0), CRS("EPSG:32629"))
    out_i8 = await read_geobox(int8_tif, shifted, resampling="cubic")
    assert out_i8.dtype == np.int8
    # Interior of the +127 plateau must stay positive (no int8 overflow wraparound).
    assert np.all(out_i8[0, 2:14, 9:14] >= 120)

    # Out-of-range float32 src_nodata must not raise RuntimeWarning under -Werror.
    fdata = np.full((1, 16, 16), 3.0, dtype=np.float32)
    f_tif = await _write_and_open_cog(tmp_path / "float32_extreme.tif", fdata, src_gbox)
    out_f = await read_geobox(f_tif, src_gbox, src_nodata=1e40, dst_nodata=0.0)
    assert np.all(out_f == pytest.approx(3.0))

    # uint64 masked COG must not raise OverflowError when building the warp alpha band.
    u64_data = np.full((1, 16, 16), 12345, dtype=np.uint64)
    u64_mask = np.zeros((16, 16), dtype=np.uint8)
    u64_mask[:, :8] = 255
    u64_path = tmp_path / "u64_masked.tif"
    with (
        rasterio.Env(GDAL_TIFF_INTERNAL_MASK=True),
        rasterio.open(
            u64_path,
            "w",
            driver="GTiff",
            height=16,
            width=16,
            count=1,
            dtype=np.uint64,
            crs=str(src_gbox.crs),
            transform=src_gbox.transform,
            tiled=True,
            blockxsize=16,
            blockysize=16,
        ) as dst,
    ):
        dst.write(u64_data)
        dst.write_mask(u64_mask)
    u64_tif = await GeoTIFF.open(u64_path.name, store=LocalStore(tmp_path))
    out_u64 = await read_geobox(u64_tif, shifted, resampling="nearest", dst_nodata=0)
    assert out_u64.dtype == np.uint64
    assert np.all(out_u64[0, :, :7] == 12345)
    assert np.all(out_u64[0, :, 8:] == 0)


@pytest.mark.asyncio
async def test_read_geobox_cross_crs_reprojection_and_sparse_parity(tmp_path: Path) -> None:
    # Build a smooth linear-ramp COG in UTM 29N (EPSG:32629) over Galway Bay so reprojected
    # pixel values can be checked independently of the implementation.
    height, width = 64, 64
    x0, y0, res = 460000.0, 5910000.0, 100.0
    src_gbox = GeoBox((height, width), Affine(res, 0.0, x0, 0.0, -res, y0), CRS("EPSG:32629"))
    rows, cols = np.indices((height, width), dtype=np.float32)
    # Linear function of UTM coordinates: f(x, y) = (x - x0)/100 + 2 * (y0 - y)/100 + 10.
    ramp = (cols + 0.5) + 2.0 * (rows + 0.5) + 10.0
    data = ramp[np.newaxis, :, :]

    geotiff = await _write_and_open_cog(tmp_path / "utm29n_ramp.tif", data, src_gbox, nodata=np.nan)

    # Target GeoBox in Irish Transverse Mercator (EPSG:2157) that only partially overlaps the COG.
    utm_to_itm = Transformer.from_crs("EPSG:32629", "EPSG:2157", always_xy=True)
    cx, cy = utm_to_itm.transform(x0 + 32 * res, y0 - 32 * res)
    target = GeoBox((50, 50), Affine(150.0, 0.0, cx - 10 * 150.0, 0.0, -150.0, cy + 10 * 150.0), CRS("EPSG:2157"))

    overlap = overlap_with_geobox(geotiff, target)
    assert overlap is not None
    assert overlap.aligned is False

    # Sparse read via overlap.read() pasted into a full array must match read_geobox() identically.
    sparse_data = await overlap.read(resampling="bilinear", dst_nodata=-1.0)
    sparse_full = np.full((1, *target.shape.yx), -1.0, dtype=np.float32)
    sparse_full[:, overlap.dst_rows, overlap.dst_cols] = sparse_data

    direct_full = await read_geobox(geotiff, target, resampling=Resampling.bilinear, dst_nodata=-1.0)
    assert direct_full.shape == (1, 50, 50)
    assert np.array_equal(direct_full, sparse_full)

    # Independently verify an interior reprojected pixel against the analytic UTM ramp formula.
    itm_to_utm = Transformer.from_crs("EPSG:2157", "EPSG:32629", always_xy=True)
    dst_row, dst_col = 10, 10
    tx, ty = target.pix2wld(dst_col + 0.5, dst_row + 0.5)
    ux, uy = itm_to_utm.transform(tx, ty)
    expected = (ux - x0) / res + 2.0 * (y0 - uy) / res + 10.0
    assert direct_full[0, dst_row, dst_col] == pytest.approx(expected, abs=1e-2)

    # Corner outside the COG footprint must contain dst_nodata (-1.0).
    assert direct_full[0, 49, 49] == pytest.approx(-1.0)


@pytest.mark.asyncio
async def test_read_geobox_disjoint_returns_filled_target_shape(tmp_path: Path) -> None:
    data = np.ones((2, 16, 16), dtype=np.uint16) * 7
    src_gbox = GeoBox((16, 16), Affine(10.0, 0.0, 500000.0, 0.0, -10.0, 6000000.0), CRS("EPSG:32629"))
    geotiff = await _write_and_open_cog(tmp_path / "disjoint.tif", data, src_gbox, nodata=99)
    far = GeoBox((12, 15), Affine(10.0, 0.0, 700000.0, 0.0, -10.0, 6000000.0), CRS("EPSG:32629"))

    assert overlap_with_geobox(geotiff, far) is None

    default_fill = await read_geobox(geotiff, far)
    assert default_fill.shape == (2, 12, 15)
    assert default_fill.dtype == np.uint16
    assert np.all(default_fill == 99)

    explicit_fill = await read_geobox(geotiff, far, dst_nodata=0)
    assert np.all(explicit_fill == 0)

    with pytest.raises(ValueError, match="Invalid resampling"):
        await read_geobox(geotiff, far, resampling="invalid")

    # Disjoint GeoTIFF with unknown dtype raises ValueError.
    unknown_dtype = cast(
        GeoTIFF,
        SimpleNamespace(
            crs="EPSG:32629",
            transform=Affine(10.0, 0.0, 500000.0, 0.0, -10.0, 6000000.0),
            shape=(16, 16),
            count=1,
            dtype=None,
            nodata=None,
            overviews=[],
        ),
    )
    with pytest.raises(ValueError, match="unknown dtype"):
        await read_geobox(unknown_dtype, far)


@pytest.mark.asyncio
async def test_missing_optional_dependencies_raise_clear_import_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_import = builtins.__import__

    # Reprojecting without rasterio raises a clear geospatial extra message.
    data = np.ones((1, 16, 16), dtype=np.uint16)
    src_gbox = GeoBox((16, 16), Affine(10.0, 0.0, 500000.0, 0.0, -10.0, 6000000.0), CRS("EPSG:32629"))
    geotiff = await _write_and_open_cog(tmp_path / "warp_dep.tif", data, src_gbox)
    target = GeoBox((16, 16), Affine(15.0, 0.0, 500000.0, 0.0, -15.0, 6000000.0), CRS("EPSG:32629"))
    overlap = overlap_with_geobox(geotiff, target)
    assert overlap is not None
    assert overlap.aligned is False

    def block_rasterio(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.startswith("rasterio"):
            raise ImportError("No module named 'rasterio'")
        return real_import(name, *args, **kwargs)

    with monkeypatch.context() as ctx:
        ctx.setattr(builtins, "__import__", block_rasterio)
        with pytest.raises(ImportError, match=r"tilebox-storage\[geospatial\]"):
            await overlap.read()

    # Computing overlap without odc-geo raises a clear geospatial extra message.
    def block_odc(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.startswith("odc.geo"):
            raise ImportError("No module named 'odc'")
        return real_import(name, *args, **kwargs)

    with monkeypatch.context() as ctx:
        ctx.setattr(builtins, "__import__", block_odc)
        with pytest.raises(ImportError, match=r"tilebox-storage\[geospatial\]"):
            geobox_overlap(src_gbox, src_gbox)
