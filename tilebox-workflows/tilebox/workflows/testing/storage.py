"""In-memory and local-folder storage fakes shared between sync and async task clients."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator, Mapping
from os import PathLike
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Self
from uuid import UUID

from tilebox.storage.client import AssetClient as AsyncAssetClient
from tilebox.storage.objects import (
    AssetAccessPolicy,
    download_store_object,
    download_store_object_async,
    iter_store_bytes,
    iter_store_bytes_async,
    object_path,
    open_store_geotiff,
    put_args,
    read_store_bytes,
    read_store_bytes_async,
)
from tilebox.storage.sync import AssetClient as SyncAssetClient

if TYPE_CHECKING:
    from async_geotiff import GeoTIFF
    from obstore.store import ObjectStore, S3CredentialProvider


def _validate_location_dirname(location: str | UUID) -> str:
    if isinstance(location, UUID):
        return str(location)
    if not location or "/" in location or "\\" in location or location in {".", ".."} or "\x00" in location:
        raise ValueError(f"Invalid storage location slug {location!r} for local folder storage.")
    return location


def _normalize_store(value: Path | ObjectStore) -> ObjectStore:
    if isinstance(value, Path):
        from obstore.store import LocalStore  # noqa: PLC0415

        return LocalStore(value, mkdir=True, automatic_cleanup=True)
    return value


class _StoreBacking:
    """Thread-safe map of storage location slugs/UUIDs to obstore stores."""

    def __init__(
        self,
        stores: Mapping[str | UUID, Path | ObjectStore] | None = None,
        *,
        root: Path | None = None,
    ) -> None:
        self._root = root
        self._lock = Lock()
        self._stores: dict[str | UUID, ObjectStore] = {}
        self._opened: list[tuple[str | UUID, bool | None]] = []
        if stores is not None:
            for location, target in stores.items():
                self._stores[location] = _normalize_store(target)

    def open_obstore(self, slug: str | UUID, *, write: bool | None = None) -> ObjectStore:
        with self._lock:
            self._opened.append((slug, write))
            store = self._stores.get(slug)
            if store is None:
                if self._root is not None:
                    from obstore.store import LocalStore  # noqa: PLC0415

                    target_dir = self._root / _validate_location_dirname(slug)
                    store = LocalStore(target_dir, mkdir=True, automatic_cleanup=True)
                else:
                    from obstore.store import MemoryStore  # noqa: PLC0415

                    store = MemoryStore()
                self._stores[slug] = store
            return store

    def peek_store(self, slug: str | UUID) -> ObjectStore | None:
        """Return an existing store without recording an open call or creating a new store/directory."""
        with self._lock:
            store = self._stores.get(slug)
            if store is not None:
                return store
            if self._root is not None:
                target_dir = self._root / _validate_location_dirname(slug)
                if target_dir.is_dir():
                    from obstore.store import LocalStore  # noqa: PLC0415

                    return LocalStore(target_dir, mkdir=False, automatic_cleanup=True)
            return None

    @property
    def opened(self) -> tuple[tuple[str | UUID, bool | None], ...]:
        with self._lock:
            return tuple(self._opened)


class AsyncInMemoryStorage:
    """Asynchronous view over an :class:`InMemoryStorage` backing."""

    def __init__(
        self,
        backing: _StoreBacking,
        *,
        policy: AssetAccessPolicy | None = None,
        s3_credentials: Mapping[str, S3CredentialProvider] | None = None,
    ) -> None:
        self._backing = backing
        self._assets = AsyncAssetClient(
            open_location=self._open_asset_location,
            policy=policy,
            s3_credentials=s3_credentials,
        )

    async def _open_asset_location(self, slug: str) -> ObjectStore:
        return self._backing.open_obstore(slug, write=False)

    @property
    def assets(self) -> AsyncAssetClient:
        """Sub-client for resolving and reading dataset assets asynchronously."""
        return self._assets

    @property
    def opened(self) -> tuple[tuple[str | UUID, bool | None], ...]:
        """Recorded ``(location, write)`` arguments passed to ``open_obstore``."""
        return self._backing.opened

    async def open_obstore(self, slug: str | UUID, *, write: bool | None = None) -> ObjectStore:
        """Return the in-memory or local store backing ``slug``."""
        return self._backing.open_obstore(slug, write=write)

    async def read_bytes(self, location: str | UUID, path: str, *, max_bytes: int | None = None) -> bytes:
        key = object_path(path)
        store = await self.open_obstore(location, write=False)
        return await read_store_bytes_async(store, key, max_bytes=max_bytes)

    def iter_bytes(self, location: str | UUID, path: str) -> AsyncIterator[bytes]:
        key = object_path(path)
        return self._chunks(location, key)

    async def _chunks(self, location: str | UUID, key: str) -> AsyncIterator[bytes]:
        store = await self.open_obstore(location, write=False)
        async for chunk in iter_store_bytes_async(store, key):
            yield chunk

    async def download(
        self,
        location: str | UUID,
        path: str,
        destination: str | PathLike[str],
        *,
        overwrite: bool = True,
    ) -> Path:
        key = object_path(path)
        store = await self.open_obstore(location, write=False)
        return await download_store_object_async(store, key, destination, overwrite=overwrite)

    async def open_geotiff(
        self,
        location: str | UUID,
        path: str,
        *,
        prefetch: int = 32768,
        multiplier: float = 2.0,
    ) -> GeoTIFF:
        key = object_path(path)
        store = await self.open_obstore(location, write=False)
        return await open_store_geotiff(store, key, prefetch=prefetch, multiplier=multiplier)

    async def write_bytes(
        self,
        location: str | UUID,
        path: str,
        data: bytes | bytearray | memoryview,
        *,
        content_type: str | None = None,
        overwrite: bool = True,
    ) -> None:
        import obstore  # noqa: PLC0415

        key = object_path(path)
        store = await self.open_obstore(location, write=True)
        attributes, mode = put_args(store, content_type=content_type, overwrite=overwrite)
        await obstore.put_async(store, key, data, attributes=attributes, mode=mode)

    async def upload(
        self,
        location: str | UUID,
        path: str,
        source: str | PathLike[str],
        *,
        content_type: str | None = None,
        overwrite: bool = True,
    ) -> None:
        import obstore  # noqa: PLC0415

        key = object_path(path)
        store = await self.open_obstore(location, write=True)
        attributes, mode = put_args(store, content_type=content_type, overwrite=overwrite)
        await obstore.put_async(store, key, Path(source), attributes=attributes, mode=mode)

    async def close(self) -> None:
        pass

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()


class InMemoryStorage:
    """In-memory or local-directory stand-in for `tilebox.storage.Client` shared by sync and async clients.

    Creates a fresh `MemoryStore` on first access for each storage location slug or UUID, or a
    `LocalStore(root / slug)` when `root` is set. Inspect accessed locations through `opened`
    and access the paired async client via `aio`.

    Args:
        stores: Pre-configured `Path` directories or `obstore` stores keyed by location slug or UUID.
        root: Local base directory used to back unmapped storage locations as `LocalStore(root / slug)`.
            When `None`, unmapped locations use in-memory stores.
        policy: Scheme preference order used by `assets` when resolving dataset assets.
        s3_credentials: S3 credential providers keyed by STAC authentication scheme name.
    """

    def __init__(
        self,
        stores: Mapping[str | UUID, Path | ObjectStore] | None = None,
        *,
        root: Path | None = None,
        policy: AssetAccessPolicy | None = None,
        s3_credentials: Mapping[str, S3CredentialProvider] | None = None,
    ) -> None:
        self._backing = _StoreBacking(stores, root=root)
        self._assets = SyncAssetClient(
            open_location=lambda slug: self._backing.open_obstore(slug, write=False),
            policy=policy,
            s3_credentials=s3_credentials,
        )
        self._aio = AsyncInMemoryStorage(self._backing, policy=policy, s3_credentials=s3_credentials)

    @property
    def aio(self) -> AsyncInMemoryStorage:
        """Asynchronous storage client sharing the same underlying stores."""
        return self._aio

    @property
    def assets(self) -> SyncAssetClient:
        """Sub-client for resolving and reading dataset assets."""
        return self._assets

    @property
    def opened(self) -> tuple[tuple[str | UUID, bool | None], ...]:
        """Recorded ``(location, write)`` arguments passed to ``open_obstore``."""
        return self._backing.opened

    def open_obstore(self, slug: str | UUID, *, write: bool | None = None) -> ObjectStore:
        """Return the in-memory or local store backing ``slug``."""
        return self._backing.open_obstore(slug, write=write)

    def read_bytes(self, location: str | UUID, path: str, *, max_bytes: int | None = None) -> bytes:
        key = object_path(path)
        return read_store_bytes(self.open_obstore(location, write=False), key, max_bytes=max_bytes)

    def iter_bytes(self, location: str | UUID, path: str) -> Iterator[bytes]:
        key = object_path(path)
        return iter_store_bytes(self.open_obstore(location, write=False), key)

    def download(
        self,
        location: str | UUID,
        path: str,
        destination: str | PathLike[str],
        *,
        overwrite: bool = True,
    ) -> Path:
        key = object_path(path)
        return download_store_object(self.open_obstore(location, write=False), key, destination, overwrite=overwrite)

    def write_bytes(
        self,
        location: str | UUID,
        path: str,
        data: bytes | bytearray | memoryview,
        *,
        content_type: str | None = None,
        overwrite: bool = True,
    ) -> None:
        import obstore  # noqa: PLC0415

        key = object_path(path)
        store = self.open_obstore(location, write=True)
        attributes, mode = put_args(store, content_type=content_type, overwrite=overwrite)
        obstore.put(store, key, data, attributes=attributes, mode=mode)

    def upload(
        self,
        location: str | UUID,
        path: str,
        source: str | PathLike[str],
        *,
        content_type: str | None = None,
        overwrite: bool = True,
    ) -> None:
        import obstore  # noqa: PLC0415

        key = object_path(path)
        store = self.open_obstore(location, write=True)
        attributes, mode = put_args(store, content_type=content_type, overwrite=overwrite)
        obstore.put(store, key, Path(source), attributes=attributes, mode=mode)

    def exists(self, location: str | UUID, path: str) -> bool:
        """Return whether an object exists in ``location`` at ``path`` without mutating ``opened``."""
        import obstore  # noqa: PLC0415

        from tilebox.workflows.cache import _is_missing_error  # noqa: PLC0415

        key = object_path(path)
        store = self._backing.peek_store(location)
        if store is None:
            return False
        try:
            obstore.head(store, key)
        except Exception as err:
            if _is_missing_error(store, key, err):
                return False
            raise
        return True

    def list_keys(self, location: str | UUID, prefix: str = "") -> list[str]:
        """List object keys stored in ``location`` under ``prefix`` without mutating ``opened``."""
        import obstore  # noqa: PLC0415

        store = self._backing.peek_store(location)
        if store is None:
            return []
        keys: list[str] = []
        for batch in obstore.list(store, prefix or None):
            keys.extend(meta["path"] for meta in batch)
        return keys

    def close(self) -> None:
        pass

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
