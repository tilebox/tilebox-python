"""GeoTIFF coordinate, overlap, and GeoBox reading helpers."""

from __future__ import annotations

import math
import operator
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
from affine import TransformNotInvertibleError
from async_geotiff import GeoTIFF, Overview, Window
from async_geotiff.enums import ColorInterp
from pyproj import CRS, Proj, Transformer

if TYPE_CHECKING:
    from numpy.typing import NDArray
    from odc.geo.geobox import GeoBox
    from rasterio.enums import Resampling

__all__ = [
    "Bounds",
    "BoundsCRS",
    "GeoBoxOverlap",
    "GeoTIFFOverlap",
    "geobox_overlap",
    "overlap_with_geobox",
    "read_geobox",
    "window_from_bounds",
    "window_from_slices",
]

Bounds = tuple[float, float, float, float]
BoundsCRS = str | int | CRS | Proj

# Allow ~1% projection scale distortion (e.g. UTM -> national grids) when matching an
# overview whose nominal resolution equals the target grid, while still rejecting 2x coarser levels.
_OVERVIEW_MIN_SCALE = 0.99

_RESAMPLING_NAMES = frozenset(
    {
        "average",
        "bilinear",
        "cubic",
        "cubic_spline",
        "gauss",
        "lanczos",
        "max",
        "med",
        "min",
        "mode",
        "nearest",
        "q1",
        "q3",
        "rms",
        "sum",
    }
)


def _import_odc_geo() -> tuple[Any, Any, Any, Any, Any, Any]:
    try:
        from odc.geo.geobox import GeoBox  # noqa: PLC0415
        from odc.geo.math import resolve_fill_value  # noqa: PLC0415
        from odc.geo.overlap import compute_reproject_roi  # noqa: PLC0415
        from odc.geo.roi import roi_intersect, roi_is_empty, roi_pad  # noqa: PLC0415
    except ImportError as error:
        raise ImportError(
            "odc-geo is required for GeoBox overlap and reading helpers; "
            'install it with `pip install "tilebox-storage[geospatial]"`'
        ) from error
    return GeoBox, compute_reproject_roi, roi_intersect, roi_is_empty, roi_pad, resolve_fill_value


def _import_rasterio_warp() -> tuple[Any, Any]:
    try:
        import rasterio.warp  # noqa: PLC0415
        from rasterio.enums import Resampling as RioResampling  # noqa: PLC0415
    except ImportError as error:
        raise ImportError(
            "rasterio is required to reproject GeoTIFFs onto a GeoBox; "
            'install it with `pip install "tilebox-storage[geospatial]"`'
        ) from error
    return rasterio.warp, RioResampling


def _validate_resampling(resampling: str | Resampling) -> str | Resampling:
    if isinstance(resampling, str):
        normalized = resampling.lower()
        if normalized not in _RESAMPLING_NAMES:
            raise ValueError(f"Invalid resampling method: {resampling!r}")
        return normalized
    if isinstance(resampling, Enum) and resampling.name.lower() in _RESAMPLING_NAMES:
        return resampling
    raise ValueError(f"Invalid resampling method: {resampling!r}")


def _is_nan(value: float | np.generic) -> bool:
    return isinstance(value, (float, np.floating)) and math.isnan(float(value))


def _nodata_equal(a: float | np.generic, b: float | np.generic) -> bool:
    if _is_nan(a) and _is_nan(b):
        return True
    if _is_nan(a) or _is_nan(b):
        return False
    return bool(a == b)


def _cast_nodata(value: float | None, dtype: np.dtype[Any]) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if _is_nan(value):
        return float("nan") if np.issubdtype(dtype, np.floating) else None
    if np.issubdtype(dtype, np.integer):
        info = np.iinfo(dtype)
        is_exact_int = isinstance(value, (int, np.integer)) or (
            isinstance(value, (float, np.floating)) and math.isfinite(value) and float(value).is_integer()
        )
        int_val = int(value) if is_exact_int else None
        return int_val if int_val is not None and info.min <= int_val <= info.max else None
    if np.issubdtype(dtype, np.floating):
        finfo = np.finfo(dtype)
        if math.isfinite(value) and (float(value) < float(finfo.min) or float(value) > float(finfo.max)):
            return None
        return float(dtype.type(value))
    return value


def _resolve_fill_value(
    dst_nodata: float | None,
    src_nodata: float | None,
    dtype: np.dtype[Any],
) -> float:
    _, _, _, _, _, resolve_fill_value = _import_odc_geo()
    fill = resolve_fill_value(dst_nodata, src_nodata, dtype)
    return fill.item() if isinstance(fill, np.generic) else fill


def _slice_index(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise TypeError(f"Window slice {name} must be an integer, not bool")
    try:
        return operator.index(value)
    except TypeError as error:
        raise TypeError(f"Window slice {name} must be an integer") from error


def _is_full_slice(s: slice, size: int) -> bool:
    return (s.start is None or s.start == 0) and s.stop == size and s.step in (None, 1)


def _find_alpha_band(geotiff: GeoTIFF) -> int | None:
    return next(
        (idx for idx, interp in enumerate(getattr(geotiff, "colorinterp", ())) if interp == ColorInterp.ALPHA),
        None,
    )


def _reproject_array(  # noqa: C901, PLR0913
    source: NDArray[Any],
    *,
    mask: NDArray[np.bool_] | None,
    src_geobox: GeoBox,
    dst_geobox: GeoBox,
    resampling: str | Resampling,
    src_nodata: float | None,
    fill_value: float,
    alpha_band: int | None,
) -> NDArray[Any]:
    rasterio_warp, rio_resampling_cls = _import_rasterio_warp()
    rio_resampling = getattr(rio_resampling_cls, resampling) if isinstance(resampling, str) else resampling

    orig_dtype = source.dtype
    is_bool = orig_dtype == np.dtype(bool)
    is_int8 = orig_dtype == np.dtype(np.int8)
    work_src = source
    work_src_nodata = src_nodata
    work_fill = fill_value

    # GDAL warp does not support bool or int8 reliably; widen for warp then narrow back.
    if is_bool:
        work_src = np.where(source, np.uint8(255), np.uint8(0))
        work_src_nodata = None
        work_fill = 255 if bool(fill_value) else 0
    elif is_int8:
        work_src = source.astype(np.int16)

    work_dtype = work_src.dtype
    bands = work_src.shape[0]
    dst_shape = dst_geobox.shape.yx

    # Work around GDAL issue #7750 (blurry output under rotation when GDAL guesses sampling radius).
    warp_kwargs: dict[str, Any] = {
        "src_transform": src_geobox.transform,
        "src_crs": str(src_geobox.crs),
        "dst_transform": dst_geobox.transform,
        "dst_crs": str(dst_geobox.crs),
        "resampling": rio_resampling,
        "XSCALE": 1,
        "YSCALE": 1,
    }

    if work_src_nodata is not None:
        src_for_warp = (
            np.where(mask[np.newaxis, :, :], work_src, np.asarray(work_src_nodata, dtype=work_dtype))
            if mask is not None
            else work_src
        )
        work_dst = np.full((bands, *dst_shape), work_fill, dtype=work_dtype)
        rasterio_warp.reproject(
            src_for_warp,
            work_dst,
            src_nodata=work_src_nodata,
            dst_nodata=work_fill,
            **warp_kwargs,
        )
    elif mask is not None:
        # Use 255 for all working dtypes (bool/int8 are widened to uint8/int16 above) with explicit
        # SRC_ALPHA_MAX/DST_ALPHA_MAX so GDAL scales every dtype uniformly and avoids float64->uint64
        # saturation UB on x86_64 when warping 2**64 - 1 through GDALWarpKernel.
        alpha_in = np.where(mask, work_dtype.type(255), work_dtype.type(0))[np.newaxis, :, :]
        src_with_alpha = np.concatenate([work_src, alpha_in], axis=0)
        dst_with_alpha = np.zeros((bands + 1, *dst_shape), dtype=work_dtype)
        rasterio_warp.reproject(
            src_with_alpha,
            dst_with_alpha,
            src_alpha=bands + 1,
            dst_alpha=bands + 1,
            SRC_ALPHA_MAX=255,
            DST_ALPHA_MAX=255,
            **warp_kwargs,
        )
        work_dst = np.where(
            dst_with_alpha[bands : bands + 1] == 0,
            np.asarray(work_fill, dtype=work_dtype),
            dst_with_alpha[:bands],
        )
    elif alpha_band is not None and 0 <= alpha_band < bands:
        work_dst = np.zeros((bands, *dst_shape), dtype=work_dtype)
        rasterio_warp.reproject(
            work_src,
            work_dst,
            src_alpha=alpha_band + 1,
            dst_alpha=alpha_band + 1,
            **warp_kwargs,
        )
        if work_fill != 0:
            transparent = work_dst[alpha_band] == 0
            for band_idx in range(bands):
                if band_idx != alpha_band:
                    work_dst[band_idx] = np.where(
                        transparent, np.asarray(work_fill, dtype=work_dtype), work_dst[band_idx]
                    )
    else:
        # Pre-fill destination and disable GDAL dst_nodata collision avoidance so valid 0 pixels stay 0.
        work_dst = np.full((bands, *dst_shape), work_fill, dtype=work_dtype)
        rasterio_warp.reproject(
            work_src,
            work_dst,
            src_nodata=None,
            dst_nodata=None,
            init_dest_nodata=False,
            **warp_kwargs,
        )

    if is_bool:
        return (work_dst > 127).astype(bool)
    if is_int8:
        return np.clip(work_dst, -128, 127).astype(np.int8)
    return work_dst


def window_from_slices(rows: slice, cols: slice) -> Window:
    """Convert `(row_slice, col_slice)` pixel slices into an `async_geotiff.Window`.

    Args:
        rows: Row slice (`slice(row_start, row_stop)`) with step `None` or `1`.
        cols: Column slice (`slice(col_start, col_stop)`) with step `None` or `1`.

    Returns:
        `async_geotiff.Window` matching `(rows, cols)`.

    Raises:
        TypeError: If `rows` or `cols` is not a `slice` or contains non-integer indices.
        ValueError: If either slice has a step other than `1`, negative indices, an
            omitted `stop` bound, or covers zero pixels.
    """
    if not isinstance(rows, slice) or not isinstance(cols, slice):
        raise TypeError("rows and cols must be slice objects")
    for s in (rows, cols):
        if s.step is not None and _slice_index(s.step, "step") != 1:
            raise ValueError("Window slices must have step 1")
    row_start = 0 if rows.start is None else _slice_index(rows.start, "start")
    col_start = 0 if cols.start is None else _slice_index(cols.start, "start")
    if rows.stop is None or cols.stop is None:
        raise ValueError("Window slices must have explicit stop bounds")
    row_stop = _slice_index(rows.stop, "stop")
    col_stop = _slice_index(cols.stop, "stop")
    if row_start < 0 or col_start < 0 or row_stop < 0 or col_stop < 0:
        raise ValueError("Window slice bounds must be non-negative")
    height = row_stop - row_start
    width = col_stop - col_start
    if width <= 0 or height <= 0:
        raise ValueError("Window slices must cover a non-empty region")
    return Window(col_off=col_start, row_off=row_start, width=width, height=height)


@dataclass(frozen=True, slots=True)
class GeoBoxOverlap:
    """Overlapping pixel regions between a source `GeoBox` and a destination `GeoBox`.

    Attributes:
        src_rows: Row slice inside the source `GeoBox`.
        src_cols: Column slice inside the source `GeoBox`.
        dst_rows: Row slice inside the destination `GeoBox`.
        dst_cols: Column slice inside the destination `GeoBox`.
        src_geobox: Cropped source `GeoBox` (`src[src_rows, src_cols]`).
        dst_geobox: Cropped destination `GeoBox` (`dst[dst_rows, dst_cols]`).
        scale: Minimum source-to-destination scale factor (`> 1` means source is finer).
        aligned: Whether grids share CRS, resolution, and pixel alignment so no warp is needed.
    """

    src_rows: slice
    src_cols: slice
    dst_rows: slice
    dst_cols: slice
    src_geobox: GeoBox
    dst_geobox: GeoBox
    scale: float
    aligned: bool


def geobox_overlap(src: GeoBox, dst: GeoBox) -> GeoBoxOverlap | None:
    """Compute the overlapping pixel regions between `src` and `dst`.

    Requires `odc-geo` (install with `pip install "tilebox-storage[geospatial]"`).

    Args:
        src: Source `odc.geo.geobox.GeoBox`.
        dst: Destination `odc.geo.geobox.GeoBox`.

    Returns:
        `GeoBoxOverlap` describing the source and destination slices and sub-grids, or
        `None` when `src` and `dst` do not overlap.

    Raises:
        ValueError: If either `src` or `dst` has no CRS.
    """
    if src.crs is None or dst.crs is None:
        raise ValueError("Both source and destination GeoBoxes must have a CRS")
    _, compute_reproject_roi, roi_intersect, roi_is_empty, roi_pad, _ = _import_odc_geo()
    info = compute_reproject_roi(src, dst)
    aligned = bool(info.paste_ok and info.read_shrink == 1)

    # compute_reproject_roi can return scaled-up source bounds slightly beyond odd image dimensions.
    src_roi = roi_intersect(info.roi_src, (slice(0, src.shape.y), slice(0, src.shape.x)))
    dst_roi = roi_intersect(info.roi_dst, (slice(0, dst.shape.y), slice(0, dst.shape.x)))
    if roi_is_empty(src_roi) or roi_is_empty(dst_roi):
        return None
    if info.paste_ok and info.read_shrink > 1:
        # Add 1-pixel source padding (clamped to src.shape) for resampling kernels on downsampled grids.
        src_roi = roi_pad(src_roi, 1, src.shape.yx)

    src_rows, src_cols = src_roi
    dst_rows, dst_cols = dst_roi
    return GeoBoxOverlap(
        src_rows=src_rows,
        src_cols=src_cols,
        dst_rows=dst_rows,
        dst_cols=dst_cols,
        src_geobox=src[src_rows, src_cols],
        dst_geobox=dst[dst_rows, dst_cols],
        scale=float(info.scale),
        aligned=aligned,
    )


@dataclass(frozen=True, slots=True)
class GeoTIFFOverlap:
    """Overlapping region between a `GeoTIFF` (or one of its overviews) and a target `GeoBox`.

    Attributes:
        source: `async_geotiff.GeoTIFF` or `async_geotiff.Overview` selected for reading.
        window: Pixel `async_geotiff.Window` inside `source` covering the overlap.
        src_geobox: `GeoBox` of `window` in `source`.
        dst_rows: Row slice inside the target `GeoBox`.
        dst_cols: Column slice inside the target `GeoBox`.
        dst_geobox: Cropped target `GeoBox` (`target[dst_rows, dst_cols]`).
        aligned: Whether `source` and `dst_geobox` share CRS, resolution, and pixel alignment
            so no warp is needed.
    """

    source: GeoTIFF | Overview
    window: Window
    src_geobox: GeoBox
    dst_rows: slice
    dst_cols: slice
    dst_geobox: GeoBox
    aligned: bool
    _alpha_band: int | None = field(default=None, repr=False, compare=False)

    async def read(
        self,
        *,
        resampling: str | Resampling = "nearest",
        src_nodata: float | Literal["auto"] | None = "auto",
        dst_nodata: float | None = None,
    ) -> NDArray[Any]:
        """Fetch `self.window` from `self.source` and align it onto `self.dst_geobox`.

        Skips reprojection when `self.aligned` is `True` and shapes match; otherwise
        reprojects with `rasterio.warp.reproject`. Respects internal TIFF masks (`raster.mask`)
        and RGBA alpha bands.

        Args:
            resampling: Resampling method name (such as `"nearest"`, `"bilinear"`, `"cubic"`,
                `"average"`, or `"mode"`) or `rasterio.enums.Resampling` value.
            src_nodata: Source nodata value override. `"auto"` (default) uses `self.source.nodata`;
                pass `None` to treat all source pixels as valid.
            dst_nodata: Output nodata/fill value. When `None`, defaults to `NaN` for floating-point
                dtypes, the effective `src_nodata` when set for integer dtypes, or `0`.

        Returns:
            NumPy array with shape `(bands, dst_geobox.shape.y, dst_geobox.shape.x)`.
        """
        validated_resampling = _validate_resampling(resampling)
        effective_src_nodata = self.source.nodata if src_nodata == "auto" else src_nodata

        raster = await self.source.read(window=self.window)
        data = raster.data
        mask = raster.mask
        typed_src_nodata = _cast_nodata(effective_src_nodata, data.dtype)
        fill_value = _resolve_fill_value(dst_nodata, typed_src_nodata, data.dtype)

        if self.aligned and data.shape[1:] == self.dst_geobox.shape.yx:
            replace_mask: NDArray[np.bool_] | None = None
            if mask is not None:
                replace_mask = np.broadcast_to(~mask[np.newaxis, :, :], data.shape)
            if typed_src_nodata is not None and not _nodata_equal(fill_value, typed_src_nodata):
                nd_mask = np.isnan(data) if _is_nan(typed_src_nodata) else (data == typed_src_nodata)
                replace_mask = nd_mask if replace_mask is None else (replace_mask | nd_mask)
            if replace_mask is not None:
                return np.where(replace_mask, np.asarray(fill_value, dtype=data.dtype), data)
            return data

        return _reproject_array(
            data,
            mask=mask,
            src_geobox=self.src_geobox,
            dst_geobox=self.dst_geobox,
            resampling=validated_resampling,
            src_nodata=typed_src_nodata,
            fill_value=fill_value,
            alpha_band=self._alpha_band,
        )


def overlap_with_geobox(
    geotiff: GeoTIFF,
    target: GeoBox,
    *,
    use_overviews: bool = True,
) -> GeoTIFFOverlap | None:
    """Compute the overlap between `geotiff` (or a matching overview) and `target`.

    Requires `odc-geo` (install with `pip install "tilebox-storage[geospatial]"`). Uses
    only header metadata and performs no tile downloads.

    Args:
        geotiff: Open `async_geotiff.GeoTIFF`.
        target: Target `odc.geo.geobox.GeoBox`.
        use_overviews: When `True`, select the coarsest overview in `geotiff.overviews`
            whose resolution is still at least as fine as `target`.

    Returns:
        `GeoTIFFOverlap` ready for `await overlap.read(...)` or raw tile reads, or `None`
        when `geotiff` and `target` do not overlap.
    """
    GeoBox, *_ = _import_odc_geo()  # noqa: N806
    source: GeoTIFF | Overview = geotiff
    src_gbox = GeoBox(geotiff.shape, geotiff.transform, geotiff.crs)
    overlap = geobox_overlap(src_gbox, target)
    if overlap is None:
        return None

    if use_overviews and overlap.scale > 1.0 and geotiff.overviews:
        for overview in geotiff.overviews:
            ovr_gbox = GeoBox(overview.shape, overview.transform, overview.crs)
            ovr_overlap = geobox_overlap(ovr_gbox, target)
            if ovr_overlap is None or ovr_overlap.scale < _OVERVIEW_MIN_SCALE:
                continue
            if ovr_overlap.scale < overlap.scale:
                source = overview
                overlap = ovr_overlap

    return GeoTIFFOverlap(
        source=source,
        window=window_from_slices(overlap.src_rows, overlap.src_cols),
        src_geobox=overlap.src_geobox,
        dst_rows=overlap.dst_rows,
        dst_cols=overlap.dst_cols,
        dst_geobox=overlap.dst_geobox,
        aligned=overlap.aligned,
        _alpha_band=_find_alpha_band(geotiff),
    )


async def read_geobox(  # noqa: PLR0913
    geotiff: GeoTIFF,
    target: GeoBox,
    *,
    resampling: str | Resampling = "nearest",
    src_nodata: float | Literal["auto"] | None = "auto",
    dst_nodata: float | None = None,
    use_overviews: bool = True,
) -> NDArray[Any]:
    """Stream `geotiff` into a NumPy array matching `target`'s exact pixel grid.

    Fetches only the tiles intersecting `target`, optionally from a matching COG overview,
    reprojects onto `target` when needed, and fills pixels outside `geotiff`'s footprint
    with the resolved nodata value.

    Args:
        geotiff: Open `async_geotiff.GeoTIFF`.
        target: Target `odc.geo.geobox.GeoBox`.
        resampling: Resampling method name (such as `"nearest"`, `"bilinear"`, `"cubic"`,
            `"average"`, or `"mode"`) or `rasterio.enums.Resampling` value.
        src_nodata: Source nodata value override. `"auto"` (default) uses `geotiff.nodata`;
            pass `None` to treat all source pixels as valid.
        dst_nodata: Output nodata/fill value. When `None`, defaults to `NaN` for floating-point
            dtypes, the effective `src_nodata` when set for integer dtypes, or `0`.
        use_overviews: When `True`, select a matching COG overview when `target` is coarser
            than `geotiff`.

    Returns:
        NumPy array with exact shape `(geotiff.count, target.shape.y, target.shape.x)`.

    Raises:
        ValueError: If `resampling` is invalid, or if `geotiff` does not overlap `target`
            and `geotiff.dtype` is `None`.
    """
    validated_resampling = _validate_resampling(resampling)
    alpha_band = _find_alpha_band(geotiff)
    overlap = overlap_with_geobox(geotiff, target, use_overviews=use_overviews)
    if overlap is None:
        dtype = geotiff.dtype
        if dtype is None:
            raise ValueError("Cannot allocate output array for disjoint GeoTIFF with unknown dtype")
        effective_src_nodata = geotiff.nodata if src_nodata == "auto" else src_nodata
        fill_value = _resolve_fill_value(dst_nodata, _cast_nodata(effective_src_nodata, dtype), dtype)
        out = np.full((geotiff.count, *target.shape.yx), fill_value, dtype=dtype)
        if alpha_band is not None and 0 <= alpha_band < geotiff.count:
            out[alpha_band] = 0
        return out

    data = await overlap.read(resampling=validated_resampling, src_nodata=src_nodata, dst_nodata=dst_nodata)
    if _is_full_slice(overlap.dst_rows, target.shape.y) and _is_full_slice(overlap.dst_cols, target.shape.x):
        return data

    effective_src_nodata = overlap.source.nodata if src_nodata == "auto" else src_nodata
    fill_value = _resolve_fill_value(dst_nodata, _cast_nodata(effective_src_nodata, data.dtype), data.dtype)
    out = np.full((data.shape[0], *target.shape.yx), fill_value, dtype=data.dtype)
    if alpha_band is not None and 0 <= alpha_band < data.shape[0]:
        out[alpha_band] = 0
    out[:, overlap.dst_rows, overlap.dst_cols] = data
    return out


def window_from_bounds(  # noqa: C901
    geotiff: GeoTIFF,
    bounds: Bounds,
    *,
    crs: BoundsCRS,
    require_fully_contained: bool = False,
) -> Window:
    """Convert geographic bounds into an outward-rounded GeoTIFF pixel window.

    Transforms `bounds` from `crs` into `geotiff.crs`, projects all four corners through
    the inverse affine transform, rounds outward to keep every intersecting pixel, and clips
    to the image dimensions unless `require_fully_contained=True`.

    Args:
        geotiff: Open `async_geotiff.GeoTIFF` whose CRS, affine transform, width, and height
            define the pixel grid.
        bounds: Bounding box in `(left, bottom, right, top)` order (`(min_x, min_y, max_x, max_y)`).
        crs: Coordinate reference system of `bounds` as an EPSG integer, CRS string, `CRS`, or `Proj`.
        require_fully_contained: When `True`, raise `ValueError` if the transformed bounds extend
            beyond the image edges instead of clipping them.

    Returns:
        `async_geotiff.Window` covering every pixel intersected by `bounds`.

    Raises:
        ValueError: If `bounds` are non-finite or inverted, cross the EPSG:4326 antimeridian,
            cannot be reprojected, do not intersect the image, or extend outside the image when
            `require_fully_contained=True`.
    """
    try:
        valid_bounds = len(bounds) == 4 and all(math.isfinite(value) for value in bounds)
    except TypeError:
        valid_bounds = False
    if not valid_bounds:
        raise ValueError("bounds must contain four finite values in (left, bottom, right, top) order")
    left, bottom, right, top = bounds
    try:
        source_crs = CRS.from_user_input(crs)
    except Exception as error:
        raise ValueError(f"invalid bounds CRS: {crs!r}") from error
    if left > right:
        if source_crs.to_epsg() == 4326:
            raise ValueError("antimeridian-crossing bounds are not supported; split the bounds at the antimeridian")
        raise ValueError("bounds left must be less than or equal to right")
    if bottom > top:
        raise ValueError("bounds bottom must be less than or equal to top")
    try:
        transformed = Transformer.from_crs(source_crs, geotiff.crs, always_xy=True).transform_bounds(
            *bounds,
            densify_pts=21,
        )
    except Exception as error:
        raise ValueError("bounds could not be transformed into the GeoTIFF CRS") from error
    if not all(math.isfinite(value) for value in transformed):
        raise ValueError("bounds could not be transformed into finite GeoTIFF coordinates")
    left, bottom, right, top = transformed
    try:
        inverse = ~geotiff.transform
    except TransformNotInvertibleError as error:
        raise ValueError("GeoTIFF transform is not invertible") from error
    pixels = [(x, y) for x in (left, right) for y in (bottom, top)]
    inverse.itransform(pixels)
    col_start = math.floor(min(point[0] for point in pixels))
    col_stop = math.ceil(max(point[0] for point in pixels))
    row_start = math.floor(min(point[1] for point in pixels))
    row_stop = math.ceil(max(point[1] for point in pixels))
    outside = col_start < 0 or row_start < 0 or col_stop > geotiff.width or row_stop > geotiff.height
    if require_fully_contained and outside:
        raise ValueError("Requested bounds are not fully contained in the GeoTIFF")
    col_start, row_start = max(0, col_start), max(0, row_start)
    col_stop, row_stop = min(geotiff.width, col_stop), min(geotiff.height, row_stop)
    if col_start >= col_stop or row_start >= row_stop:
        raise ValueError("Requested bounds do not intersect the GeoTIFF")
    return Window(
        col_off=col_start,
        row_off=row_start,
        width=col_stop - col_start,
        height=row_stop - row_start,
    )
