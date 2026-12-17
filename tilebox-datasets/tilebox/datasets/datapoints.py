"""Utilities for working with xarray datapoints returned by dataset queries."""

from collections.abc import Iterator

import xarray as xr


def iter_datapoints(data: xr.Dataset, *, dimension: str = "time") -> Iterator[xr.Dataset]:
    """Yield one scalar `xarray.Dataset` per datapoint in a query result.

    Yields nothing when `data` is an empty dataset with no variables.

    Args:
        data: Query result returned by `DatasetClient.query` or `CollectionClient.query`.
        dimension: Dimension along which datapoints are indexed.

    Yields:
        A scalar `xarray.Dataset` for each index along `dimension`.

    Raises:
        ValueError: If `data` has variables but does not contain `dimension`.
    """
    if not data.variables:
        # Empty query results produce an empty iterator.
        return
    if dimension not in data.sizes:
        raise ValueError(f"datapoint dimension {dimension!r} is not present in the dataset")
    for index in range(data.sizes[dimension]):
        yield data.isel({dimension: index})
