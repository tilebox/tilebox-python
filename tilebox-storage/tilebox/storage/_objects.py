"""Shared asset resolution, object paths, and store-level I/O helpers."""

from __future__ import annotations

import os
import threading
from collections.abc import AsyncIterator, Generator, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from os import PathLike
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Literal
from uuid import uuid4

from tilebox.storage._registry import Registry, StoreSpec, uri_scheme

if TYPE_CHECKING:
    from async_geotiff import GeoTIFF
    from obstore.store import ObjectStore, S3CredentialProvider

    from tilebox.datasets.assets.assets import Asset, AssetLocation
    from tilebox.datasets.stac.v1.authentication_pb import AuthenticationScheme
    from tilebox.datasets.stac.v1.storage_pb import StorageScheme


@dataclass(frozen=True, slots=True)
class AssetAccessPolicy:
    """Choose which asset location to try first.

    Args:
        preferred_schemes: URL schemes in order of preference. Unlisted schemes are tried last.
    """

    preferred_schemes: tuple[str, ...] = (
        "tbx",
        "file",
        "s3",
        "gs",
        "gcs",
        "az",
        "azure",
        "abfs",
        "abfss",
        "https",
        "http",
    )


@dataclass(frozen=True, slots=True)
class ResolvedAsset:
    """A dataset asset and the location selected for reading it.

    Attributes:
        asset: Original dataset asset.
        location: Selected primary or alternate location.
        store: Object store for the selected location.
        path: Object key to use with `store`.
        storage_scheme: Selected storage metadata, if available.
        authentication_scheme: Selected authentication metadata, if available.
    """

    asset: Asset
    location: AssetLocation
    store: ObjectStore
    path: str
    storage_scheme: StorageScheme | None
    authentication_scheme: AuthenticationScheme | None

    @property
    def href(self) -> str:
        """The original selected location, never a refreshed signed URL."""
        return self.location.href


class AssetResolver:
    """Shared candidate ordering, registry lookup, and external store caching for asset clients."""

    def __init__(
        self,
        *,
        policy: AssetAccessPolicy | None = None,
        s3_credentials: Mapping[str, S3CredentialProvider] | None = None,
    ) -> None:
        self.policy = policy or AssetAccessPolicy()
        self._registry = Registry.default(s3_credentials=s3_credentials)
        self._stores: dict[StoreSpec, ObjectStore] = {}
        self._stores_lock = threading.Lock()

    def _ordered_candidates(self, asset: Asset) -> list[tuple[str, AssetLocation]]:
        candidates = [("primary", asset.primary), *asset.alternates.items()]
        rank = {scheme: index for index, scheme in enumerate(self.policy.preferred_schemes)}
        candidates.sort(key=lambda item: rank.get(uri_scheme(item[1].href), len(rank)))
        return candidates

    def _store_for(self, spec: StoreSpec) -> ObjectStore:
        with self._stores_lock:
            store = self._stores.get(spec)
            if store is None:
                store = self._registry.create_store(spec)
                self._stores[spec] = store
        return store


def object_path(path: str) -> str:
    if not isinstance(path, str):
        raise TypeError("a storage location requires an object path")
    if (
        not path
        or path.startswith("/")
        or "://" in path
        or "\x00" in path
        or any(part in {".", ".."} for part in path.split("/"))
    ):
        raise ValueError("expected a bucket-relative object path")
    return path


def put_args(
    store: ObjectStore,
    *,
    content_type: str | None,
    overwrite: bool,
) -> tuple[dict[str, str] | None, Literal["create", "overwrite"]]:
    from obstore.store import LocalStore  # noqa: PLC0415

    # LocalStore does not support put attributes and raises NotImplementedError.
    attributes = {"Content-Type": content_type} if content_type and not isinstance(store, LocalStore) else None
    mode: Literal["create", "overwrite"] = "overwrite" if overwrite else "create"
    return attributes, mode


@contextmanager
def atomic_output(destination: Path, *, overwrite: bool) -> Generator[BinaryIO, None, None]:
    if destination.exists() and not overwrite:
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as output:
            yield output
        if overwrite:
            temporary.replace(destination)
        else:
            os.link(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def check_size(size: int | None, max_bytes: int | None) -> None:
    if max_bytes is not None and size is not None and size > max_bytes:
        raise ValueError(f"asset size {size} exceeds max_bytes={max_bytes}")


def validate_geotiff_media_type(asset: Asset) -> None:
    media_type = (asset.media_type or "").lower()
    if media_type and not media_type.startswith(("image/tiff", "image/geotiff", "application/geotiff")):
        raise ValueError(f"asset media type {asset.media_type!r} is not compatible with GeoTIFF")


def read_store_bytes(store: ObjectStore, key: str, *, max_bytes: int | None = None) -> bytes:
    import obstore  # noqa: PLC0415

    result = obstore.get(store, key)
    if max_bytes is None:
        return bytes(result.bytes())
    check_size(result.meta.get("size"), max_bytes)
    data = bytearray()
    for chunk in result:
        check_size(len(data) + len(chunk), max_bytes)
        data.extend(bytes(chunk))
    return bytes(data)


def iter_store_bytes(store: ObjectStore, key: str) -> Iterator[bytes]:
    import obstore  # noqa: PLC0415

    for chunk in obstore.get(store, key):
        yield bytes(chunk)


def download_store_object(
    store: ObjectStore,
    key: str,
    destination: str | PathLike[str],
    *,
    overwrite: bool = True,
) -> Path:
    target = Path(destination)
    with atomic_output(target, overwrite=overwrite) as output:
        for chunk in iter_store_bytes(store, key):
            output.write(chunk)
    return target


async def read_store_bytes_async(store: ObjectStore, key: str, *, max_bytes: int | None = None) -> bytes:
    import obstore  # noqa: PLC0415

    result = await obstore.get_async(store, key)
    if max_bytes is None:
        return bytes(await result.bytes_async())
    check_size(result.meta.get("size"), max_bytes)
    data = bytearray()
    async for chunk in result:
        check_size(len(data) + len(chunk), max_bytes)
        data.extend(bytes(chunk))
    return bytes(data)


async def iter_store_bytes_async(store: ObjectStore, key: str) -> AsyncIterator[bytes]:
    import obstore  # noqa: PLC0415

    result = await obstore.get_async(store, key)
    async for chunk in result:
        yield bytes(chunk)


async def download_store_object_async(
    store: ObjectStore,
    key: str,
    destination: str | PathLike[str],
    *,
    overwrite: bool = True,
) -> Path:
    from anyio import wrap_file  # noqa: PLC0415

    target = Path(destination)
    with atomic_output(target, overwrite=overwrite) as output:
        writer = wrap_file(output)
        async for chunk in iter_store_bytes_async(store, key):
            await writer.write(chunk)
    return target


async def open_store_geotiff(
    store: ObjectStore,
    key: str,
    *,
    prefetch: int = 32768,
    multiplier: float = 2.0,
) -> GeoTIFF:
    from async_geotiff import GeoTIFF  # noqa: PLC0415

    return await GeoTIFF.open(key, store=store, prefetch=prefetch, multiplier=multiplier)
