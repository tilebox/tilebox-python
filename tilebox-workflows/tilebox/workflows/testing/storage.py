"""In-memory and local-folder storage fakes shared between sync and async task clients."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from os import PathLike
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Self, TypeVar
from urllib.parse import quote
from uuid import UUID, uuid5

from tilebox.storage.client import AssetClient as AsyncAssetClient
from tilebox.storage.client import AsyncLocationStorage
from tilebox.storage.data import PresignedURL
from tilebox.storage.objects import (
    AssetAccessPolicy,
    parse_tbx_store_uri,
    parse_tbx_uri,
)
from tilebox.storage.sync import AssetClient as SyncAssetClient
from tilebox.storage.sync import LocationStorage
from tilebox.workflows.automations.storage_event import StorageEventTask
from tilebox.workflows.task import Task

if TYPE_CHECKING:
    from async_geotiff import GeoTIFF
    from obstore.store import ObjectStore, S3CredentialProvider

_TaskT = TypeVar("_TaskT", bound=Task)
_TEST_LOCATION_NAMESPACE = UUID("6f3e3b4a-9f1c-4d2e-8b5a-1c2d3e4f5a6b")


def _synthetic_location_id(slug: str) -> UUID:
    return uuid5(_TEST_LOCATION_NAMESPACE, slug)


def _resolve_storage_event_task(task: _TaskT, storage: object = None) -> _TaskT:
    if isinstance(task, StorageEventTask):
        slug: str | None = getattr(task, "_storage_location_slug", None)
        if slug is not None:
            location_id = (
                storage._backing.register_slug(slug)  # noqa: SLF001
                if isinstance(storage, InMemoryStorage)
                else _synthetic_location_id(slug)
            )
            return task._with_resolved_location(location_id)  # noqa: SLF001
    return task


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
        self._opened_locations: set[str | UUID] = set()
        self._id_to_slug: dict[UUID, str] = {}
        if stores is not None:
            for location, target in stores.items():
                if isinstance(location, str):
                    self._id_to_slug[_synthetic_location_id(location)] = location
                self._stores[location] = _normalize_store(target)

    def register_slug(self, slug: str) -> UUID:
        location_id = _synthetic_location_id(slug)
        with self._lock:
            self._id_to_slug[location_id] = slug
        return location_id

    def _canonical_key_locked(self, location: str | UUID) -> str | UUID:
        if isinstance(location, str):
            self._id_to_slug[_synthetic_location_id(location)] = location
            return location
        return self._id_to_slug.get(location, location)

    def slug_for(self, location: str | UUID) -> str:
        if isinstance(location, str):
            return location
        with self._lock:
            return self._id_to_slug.get(location, str(location))

    def open_obstore(self, slug: str | UUID, *, write: bool | None = None) -> ObjectStore:
        with self._lock:
            canonical = self._canonical_key_locked(slug)
            self._opened.append((canonical, write))
            self._opened_locations.add(canonical)
            store = self._stores.get(canonical)
            if store is None:
                if self._root is not None:
                    from obstore.store import LocalStore  # noqa: PLC0415

                    target_dir = self._root / _validate_location_dirname(canonical)
                    store = LocalStore(target_dir, mkdir=True, automatic_cleanup=True)
                else:
                    from obstore.store import MemoryStore  # noqa: PLC0415

                    store = MemoryStore()
                self._stores[canonical] = store
            return store

    def open_read_obstore(self, slug: str | UUID) -> ObjectStore:
        """Reuse an already-opened store for ``slug`` without appending a redundant read open."""
        with self._lock:
            canonical = self._canonical_key_locked(slug)
            if canonical in self._opened_locations and (store := self._stores.get(canonical)) is not None:
                return store
        return self.open_obstore(slug, write=False)

    def peek_store(self, slug: str | UUID) -> ObjectStore | None:
        """Return an existing store without recording an open call or creating a new store/directory."""
        with self._lock:
            canonical = self._canonical_key_locked(slug)
            store = self._stores.get(canonical)
            if store is not None:
                return store
            if self._root is not None:
                target_dir = self._root / _validate_location_dirname(canonical)
                if target_dir.is_dir():
                    from obstore.store import LocalStore  # noqa: PLC0415

                    return LocalStore(target_dir, mkdir=False, automatic_cleanup=True)
            return None

    def create_presigned_url(self, location: str | UUID, key: str) -> PresignedURL:
        slug = self.slug_for(location)
        return PresignedURL(
            url=f"https://in-memory.tilebox.invalid/{quote(slug, safe='')}/{quote(key, safe='/')}",
            expires_at=datetime.now(UTC) + timedelta(minutes=15),
        )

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
        return self._backing.open_read_obstore(slug)

    async def _open_location_obstore(
        self, location: str | UUID, *, write: bool | None = None, prefix: str = ""
    ) -> ObjectStore:
        from tilebox.storage.location_stores import clone_store_with_prefix  # noqa: PLC0415

        store = self._backing.open_obstore(location, write=write)
        return clone_store_with_prefix(store, prefix)

    async def _open_read_obstore(self, location: str | UUID) -> ObjectStore:
        return self._backing.open_read_obstore(location)

    async def _create_presigned_url(self, location: str | UUID, key: str) -> PresignedURL:
        return self._backing.create_presigned_url(location, key)

    def _cached_slug(self, location: UUID) -> str | None:
        return self._backing.slug_for(location)

    async def _slug_for(self, location: str | UUID) -> str:
        return self._backing.slug_for(location)

    def __getitem__(self, location: str | UUID) -> AsyncLocationStorage:
        return AsyncLocationStorage(self, location)

    @property
    def default(self) -> AsyncLocationStorage:
        """Lazy `AsyncLocationStorage` handle scoped to the `"default"` storage location."""
        return self["default"]

    @property
    def assets(self) -> AsyncAssetClient:
        """Sub-client for resolving and reading dataset assets asynchronously."""
        return self._assets

    @property
    def opened(self) -> tuple[tuple[str | UUID, bool | None], ...]:
        """Recorded ``(location, write)`` arguments passed to ``open_obstore``."""
        return self._backing.opened

    async def open_obstore(self, uri: str, *, write: bool | None = None) -> ObjectStore:
        """Return the in-memory or local store backing ``uri`` (`tbx://<slug>[/<prefix>]`)."""
        slug, prefix = parse_tbx_store_uri(uri)
        loc = self[slug].dir(prefix) if prefix else self[slug]
        return await loc.open_obstore(write=write)

    async def read_bytes(self, uri: str, *, max_bytes: int | None = None) -> bytes:
        slug, path = parse_tbx_uri(uri)
        return await self[slug].read_bytes(path, max_bytes=max_bytes)

    def iter_bytes(self, uri: str) -> AsyncIterator[bytes]:
        slug, path = parse_tbx_uri(uri)
        return self[slug].iter_bytes(path)

    async def download(
        self,
        uri: str,
        destination: str | PathLike[str],
        *,
        overwrite: bool = True,
    ) -> Path:
        slug, path = parse_tbx_uri(uri)
        return await self[slug].download(path, destination, overwrite=overwrite)

    async def open_geotiff(
        self,
        uri: str,
        *,
        prefetch: int = 32768,
        multiplier: float = 2.0,
    ) -> GeoTIFF:
        slug, path = parse_tbx_uri(uri)
        return await self[slug].open_geotiff(path, prefetch=prefetch, multiplier=multiplier)

    async def write_bytes(
        self,
        uri: str,
        data: bytes | bytearray | memoryview,
        *,
        content_type: str | None = None,
        overwrite: bool = True,
    ) -> str:
        slug, path = parse_tbx_uri(uri)
        return await self[slug].write_bytes(path, data, content_type=content_type, overwrite=overwrite)

    async def upload(
        self,
        uri: str,
        source: str | PathLike[str],
        *,
        content_type: str | None = None,
        overwrite: bool = True,
    ) -> str:
        slug, path = parse_tbx_uri(uri)
        return await self[slug].upload(path, source, content_type=content_type, overwrite=overwrite)

    async def create_presigned_url(self, uri: str) -> PresignedURL:
        slug, path = parse_tbx_uri(uri)
        return await self[slug].create_presigned_url(path)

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
            open_location=self._backing.open_read_obstore,
            policy=policy,
            s3_credentials=s3_credentials,
        )
        self._aio = AsyncInMemoryStorage(self._backing, policy=policy, s3_credentials=s3_credentials)

    def _open_location_obstore(
        self, location: str | UUID, *, write: bool | None = None, prefix: str = ""
    ) -> ObjectStore:
        from tilebox.storage.location_stores import clone_store_with_prefix  # noqa: PLC0415

        store = self._backing.open_obstore(location, write=write)
        return clone_store_with_prefix(store, prefix)

    def _open_read_obstore(self, location: str | UUID) -> ObjectStore:
        return self._backing.open_read_obstore(location)

    def _create_presigned_url(self, location: str | UUID, key: str) -> PresignedURL:
        return self._backing.create_presigned_url(location, key)

    def _slug_for(self, location: str | UUID) -> str:
        return self._backing.slug_for(location)

    def __getitem__(self, location: str | UUID) -> LocationStorage:
        return LocationStorage(self, location)

    @property
    def default(self) -> LocationStorage:
        """Lazy `LocationStorage` handle scoped to the `"default"` storage location."""
        return self["default"]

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

    def open_obstore(self, uri: str, *, write: bool | None = None) -> ObjectStore:
        """Return the in-memory or local store backing ``uri`` (`tbx://<slug>[/<prefix>]`)."""
        slug, prefix = parse_tbx_store_uri(uri)
        loc = self[slug].dir(prefix) if prefix else self[slug]
        return loc.open_obstore(write=write)

    def read_bytes(self, uri: str, *, max_bytes: int | None = None) -> bytes:
        slug, path = parse_tbx_uri(uri)
        return self[slug].read_bytes(path, max_bytes=max_bytes)

    def iter_bytes(self, uri: str) -> Iterator[bytes]:
        slug, path = parse_tbx_uri(uri)
        return self[slug].iter_bytes(path)

    def download(
        self,
        uri: str,
        destination: str | PathLike[str],
        *,
        overwrite: bool = True,
    ) -> Path:
        slug, path = parse_tbx_uri(uri)
        return self[slug].download(path, destination, overwrite=overwrite)

    def write_bytes(
        self,
        uri: str,
        data: bytes | bytearray | memoryview,
        *,
        content_type: str | None = None,
        overwrite: bool = True,
    ) -> str:
        slug, path = parse_tbx_uri(uri)
        return self[slug].write_bytes(path, data, content_type=content_type, overwrite=overwrite)

    def upload(
        self,
        uri: str,
        source: str | PathLike[str],
        *,
        content_type: str | None = None,
        overwrite: bool = True,
    ) -> str:
        slug, path = parse_tbx_uri(uri)
        return self[slug].upload(path, source, content_type=content_type, overwrite=overwrite)

    def create_presigned_url(self, uri: str) -> PresignedURL:
        slug, path = parse_tbx_uri(uri)
        return self[slug].create_presigned_url(path)

    def exists(self, uri: str) -> bool:
        """Return whether an object exists at ``uri`` (`tbx://<slug>/<path>`) without mutating ``opened``."""
        import obstore  # noqa: PLC0415

        from tilebox.workflows.cache import _is_missing_error  # noqa: PLC0415

        slug, path = parse_tbx_uri(uri)
        key = path.as_posix()
        store = self._backing.peek_store(slug)
        if store is None:
            return False
        try:
            obstore.head(store, key)
        except Exception as err:
            if _is_missing_error(store, key, err):
                return False
            raise
        return True

    def list_keys(self, uri: str) -> list[str]:
        """List object keys stored under ``uri`` (`tbx://<slug>[/<prefix>]`) without mutating ``opened``."""
        import obstore  # noqa: PLC0415

        slug, prefix = parse_tbx_store_uri(uri)
        store = self._backing.peek_store(slug)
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
