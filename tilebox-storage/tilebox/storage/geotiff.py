"""GeoTIFF coordinate helpers."""

import math

from affine import TransformNotInvertibleError
from async_geotiff import GeoTIFF, Window
from pyproj import CRS, Proj, Transformer

Bounds = tuple[float, float, float, float]
BoundsCRS = str | int | CRS | Proj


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
