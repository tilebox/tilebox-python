"""Asynchronous object storage client and dataset asset sub-client."""

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from functools import partial
from os import PathLike
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

from protobuf.wkt.google.protobuf.empty_pb import Empty

from _tilebox.client import AsyncConnection, Transport
from _tilebox.uuid import must_uuid_to_uuid_message
from tilebox.errors import AuthenticationError, NotFoundError
from tilebox.query import Pagination
from tilebox.storage.data import StorageLocation, StorageSubscriptionEvent
from tilebox.storage.objects import (
    AssetAccessPolicy,
    AssetResolver,
    ResolvedAsset,
    deprecate_asset_shortcut,
    download_store_object_async,
    iter_store_bytes_async,
    object_path,
    open_store_geotiff,
    put_args,
    read_store_bytes_async,
    validate_slug,
)
from tilebox.storage.proto.workflows.v1 import storage_location_pb as pb
from tilebox.storage.proto.workflows.v1.storage_location_connect import StorageLocationServiceClient

__all__ = [
    "AssetAccessPolicy",
    "AssetClient",
    "Client",
    "ResolvedAsset",
]

if TYPE_CHECKING:
    from async_geotiff import GeoTIFF
    from connectrpc.interceptor import Interceptor
    from obstore.store import ObjectStore, S3CredentialProvider

    from tilebox.datasets.assets.assets import Asset


class AssetClient(AssetResolver):
    """Resolve and read dataset assets asynchronously across STAC and `tbx://` locations.

    Normally accessed through `client.assets` rather than constructed directly.

    Args:
        open_location: Async callback that opens a read-only `ObjectStore` for a `tbx://` location slug.
        policy: Scheme preference order used when an asset exposes multiple locations.
            Defaults to `AssetAccessPolicy()`.
        s3_credentials: S3 credential providers keyed by STAC authentication scheme name.
    """

    def __init__(
        self,
        *,
        open_location: "Callable[[str], Awaitable[ObjectStore]]",
        policy: AssetAccessPolicy | None = None,
        s3_credentials: "Mapping[str, S3CredentialProvider] | None" = None,
    ) -> None:
        super().__init__(policy=policy, s3_credentials=s3_credentials)
        self._open_location = open_location

    async def resolve(self, asset: "Asset") -> ResolvedAsset:
        """Select the highest-priority readable location for `asset` and return its store and key.

        Evaluates `asset.primary` and `asset.alternates` in the scheme order defined by
        `AssetAccessPolicy.preferred_schemes` (`tbx`, `file`, `s3`, `gs`, `gcs`, `az`, `azure`,
        `abfs`, `abfss`, `https`, `http`, then unlisted schemes) and returns the first candidate
        that resolves cleanly. External STAC locations resolve offline; `tbx://` locations open
        a cached read-only session for the referenced Tilebox storage location.

        Args:
            asset: Dataset asset with a primary location and optional alternates.

        Returns:
            `ResolvedAsset` pairing the chosen location with an open `ObjectStore` and object path.

        Raises:
            ValueError: If no candidate location can be opened with the configured backends and credentials.
        """
        rejected = []
        for label, location in self._ordered_candidates(asset):
            try:
                spec, path, storage, authentication = self._registry.resolve(location)
                store = await self._open_location(spec.root) if spec.backend == "tbx" else self._store_for(spec)
            except (AuthenticationError, NotFoundError, TypeError, ValueError) as error:
                rejected.append(f"{label}: {error}")
                continue
            return ResolvedAsset(asset, location, store, path, storage, authentication)
        details = "; ".join(rejected) or "asset has no locations"
        raise ValueError(f"unable to resolve asset {asset.key!r}: {details}")

    async def read_bytes(self, asset: "Asset", *, max_bytes: int | None = None) -> bytes:
        """Resolve `asset` and read its full contents into memory.

        Args:
            asset: Dataset asset to read.
            max_bytes: Maximum allowed byte count. Checked against object metadata when available
                and enforced while streaming chunks.

        Returns:
            Raw bytes of the asset.

        Raises:
            ValueError: If `asset` cannot be resolved or its size exceeds `max_bytes`.
        """
        resolved = await self.resolve(asset)
        return await read_store_bytes_async(resolved.store, resolved.path, max_bytes=max_bytes)

    def iter_bytes(self, asset: "Asset") -> AsyncIterator[bytes]:
        """Resolve `asset` and stream its bytes in chunks.

        Args:
            asset: Dataset asset to stream.

        Yields:
            Consecutive byte chunks from the underlying object store.

        Raises:
            ValueError: If `asset` cannot be resolved.
        """
        return self._chunks(asset)

    async def _chunks(self, asset: "Asset") -> AsyncIterator[bytes]:
        resolved = await self.resolve(asset)
        async for chunk in iter_store_bytes_async(resolved.store, resolved.path):
            yield chunk

    async def download(self, asset: "Asset", destination: str | PathLike[str], *, overwrite: bool = True) -> Path:
        """Resolve `asset` and download it atomically to a local file.

        Writes to a temporary file alongside `destination` and replaces `destination` on completion,
        creating missing parent directories automatically.

        Args:
            asset: Dataset asset to download.
            destination: Local file path to write to.
            overwrite: When `True`, replaces an existing file atomically. When `False`, fails if
                `destination` already exists.

        Returns:
            `Path` to the downloaded file.

        Raises:
            FileExistsError: If `overwrite` is `False` and `destination` already exists.
            ValueError: If `asset` cannot be resolved.
        """
        resolved = await self.resolve(asset)
        return await download_store_object_async(resolved.store, resolved.path, destination, overwrite=overwrite)

    async def open_geotiff(self, asset: "Asset", *, prefetch: int = 32768, multiplier: float = 2.0) -> "GeoTIFF":
        """Resolve a GeoTIFF dataset asset and open its TIFF metadata without reading pixels.

        Args:
            asset: GeoTIFF dataset asset to open.
            prefetch: Initial header bytes to fetch when parsing TIFF IFD metadata.
            multiplier: Growth factor for follow-up metadata range requests when headers exceed `prefetch`.

        Returns:
            Open `async_geotiff.GeoTIFF` handle backed by the asset's resolved `ObjectStore`.

        Raises:
            ValueError: If `asset` cannot be resolved.
        """
        resolved = await self.resolve(asset)
        return await open_store_geotiff(resolved.store, resolved.path, prefetch=prefetch, multiplier=multiplier)


class Client:
    """Asynchronous client for saved Tilebox storage locations and dataset assets (`client.assets`).

    Args:
        url: Tilebox API base URL. Defaults to `TILEBOX_API_URL` or `"https://api.tilebox.com"`.
        token: Tilebox API key. Defaults to `TILEBOX_API_KEY` from the environment.
        transport: Connect transport protocol: `"http2"` (default), `"http1"`, or legacy alias `"grpc"`.
        interceptors: Connect interceptors applied to every storage API RPC.
        policy: Scheme preference order used by `client.assets` when selecting an asset location.
        s3_credentials: S3 credential providers keyed by STAC authentication scheme name.
    """

    def __init__(  # noqa: PLR0913
        self,
        *,
        url: str | None = None,
        token: str | None = None,
        transport: Transport = "http2",
        interceptors: "Sequence[Interceptor]" = (),
        policy: AssetAccessPolicy | None = None,
        s3_credentials: "Mapping[str, S3CredentialProvider] | None" = None,
    ) -> None:
        api_url = url or os.getenv("TILEBOX_API_URL") or "https://api.tilebox.com"
        api_token = (token if token is not None else os.getenv("TILEBOX_API_KEY")) or None
        self._connection = AsyncConnection(api_url, api_token, transport=transport, interceptors=interceptors)
        self._service = self._connection.client(StorageLocationServiceClient)
        self._location_stores: dict[tuple[str | UUID, bool | None], ObjectStore] = {}
        self._location_open_locks: dict[tuple[str | UUID, bool | None], asyncio.Lock] = {}
        self._assets = AssetClient(
            open_location=lambda slug: self.open_obstore(slug, write=False),
            policy=policy,
            s3_credentials=s3_credentials,
        )

    @property
    def assets(self) -> AssetClient:
        """Sub-client for resolving and reading dataset assets."""
        return self._assets

    async def locations(self) -> list[StorageLocation]:
        """List all saved storage locations visible to the current credentials.

        Returns:
            Configured `StorageLocation` entries without stored credentials.
        """
        result = await self._service.list_storage_locations(Empty())
        return [StorageLocation.from_message(item) for item in result.locations]

    async def location(self, slug: str | UUID) -> StorageLocation:
        """Fetch metadata for a single saved storage location.

        Args:
            slug: Storage location slug (1-100 letters, digits, or hyphens) or UUID.

        Returns:
            `StorageLocation` metadata without stored credentials.

        Raises:
            ValueError: If `slug` is a string that does not match the slug format.
            NotFoundError: If no accessible storage location matches `slug`.
        """
        request = (
            pb.GetStorageLocationRequest(id=must_uuid_to_uuid_message(slug))
            if isinstance(slug, UUID)
            else pb.GetStorageLocationRequest(slug=validate_slug(slug))
        )
        return StorageLocation.from_message(await self._service.get_storage_location(request))

    async def list_events(
        self, slug: str, *, limit: int = 100, starting_after: StorageSubscriptionEvent | UUID | None = None
    ) -> list[StorageSubscriptionEvent]:
        """List object subscription events recorded for a storage location, newest first.

        Args:
            slug: Storage location slug.
            limit: Maximum number of events to return, from 1 to 100.
            starting_after: Cursor event or event UUID from the previous page. Omit to start
                at the most recent event.

        Returns:
            Up to `limit` `StorageSubscriptionEvent` entries ordered from newest to oldest.

        Raises:
            ValueError: If `limit` is outside `1..100`.
        """
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        cursor = starting_after.id if isinstance(starting_after, StorageSubscriptionEvent) else starting_after
        request = pb.ListStorageSubscriptionEventsRequest(
            storage_location_slug=slug, page=Pagination(limit, cursor).to_message()
        )
        response = await self._service.list_storage_subscription_events(request)
        return [StorageSubscriptionEvent.from_message(event) for event in response.events]

    async def open_obstore(self, slug: str | UUID, *, write: bool | None = None) -> "ObjectStore":
        """Open a saved storage location as a cached `obstore` `ObjectStore`.

        Caches one store per `(slug, write)` pair on this client and automatically renews
        delegated credentials before expiry.

        Args:
            slug: Saved storage location slug or UUID.
            write: Access mode for delegated credentials. `None` (default) uses the location's
                server-side default mode, `True` requires read-write access, and `False` requests
                read-only access.

        Returns:
            Authenticated `obstore` `ObjectStore` rooted at the storage location's bucket.
        """
        # Imported inline so constructing Client does not eagerly import obstore.
        from tilebox.storage.location_stores import renewal_request, session_request, session_store  # noqa: PLC0415

        request = session_request(slug, write)
        key = (slug, write)
        if (cached := self._location_stores.get(key)) is not None:
            return cached
        key_lock = self._location_open_locks.setdefault(key, asyncio.Lock())
        async with key_lock:
            if (cached := self._location_stores.get(key)) is not None:
                return cached
            create_session = self._service.create_storage_access_session
            session = await create_session(request)
            store = session_store(session, partial(create_session, renewal_request(session, request)))
            self._location_stores[key] = store
            return store

    @deprecate_asset_shortcut
    async def read_bytes(self, location: str | UUID, path: str, *, max_bytes: int | None = None) -> bytes:
        """Read an object from a saved storage location into memory.

        Opens a cached read-only store via `open_obstore(location, write=False)` and reads `path`.

        Args:
            location: Saved storage location slug or UUID.
            path: Bucket-relative object key without a leading slash or `..` segments.
            max_bytes: Maximum allowed byte count. Checked against object metadata when available
                and enforced while streaming chunks.

        Returns:
            Raw bytes of the object.

        Raises:
            ValueError: If `path` is not a valid bucket-relative key or the object exceeds `max_bytes`.
        """
        key = object_path(path)
        store = await self.open_obstore(location, write=False)
        return await read_store_bytes_async(store, key, max_bytes=max_bytes)

    @deprecate_asset_shortcut
    def iter_bytes(self, location: str | UUID, path: str) -> AsyncIterator[bytes]:
        """Stream an object's bytes in chunks from a saved storage location.

        Opens a cached read-only store via `open_obstore(location, write=False)` and streams `path`.

        Args:
            location: Saved storage location slug or UUID.
            path: Bucket-relative object key without a leading slash or `..` segments.

        Yields:
            Consecutive byte chunks from the object.

        Raises:
            ValueError: If `path` is not a valid bucket-relative key.
        """
        key = object_path(path)
        return self._chunks(location, key)

    async def _chunks(self, location: str | UUID, key: str) -> AsyncIterator[bytes]:
        store = await self.open_obstore(location, write=False)
        async for chunk in iter_store_bytes_async(store, key):
            yield chunk

    @deprecate_asset_shortcut
    async def download(
        self,
        location: str | UUID,
        path: str,
        destination: str | PathLike[str],
        *,
        overwrite: bool = True,
    ) -> Path:
        """Download an object from a saved storage location atomically to a local file.

        Opens a cached read-only store via `open_obstore(location, write=False)`, writes to a
        temporary sibling file, and moves it into place on completion, creating missing parent directories.

        Args:
            location: Saved storage location slug or UUID.
            path: Bucket-relative object key without a leading slash or `..` segments.
            destination: Local file path to write to.
            overwrite: When `True`, replaces an existing file atomically. When `False`, fails if
                `destination` already exists.

        Returns:
            `Path` to the downloaded file.

        Raises:
            FileExistsError: If `overwrite` is `False` and `destination` already exists.
            ValueError: If `path` is not a valid bucket-relative key.
        """
        key = object_path(path)
        store = await self.open_obstore(location, write=False)
        return await download_store_object_async(store, key, destination, overwrite=overwrite)

    @deprecate_asset_shortcut
    async def open_geotiff(
        self,
        location: str | UUID,
        path: str,
        *,
        prefetch: int = 32768,
        multiplier: float = 2.0,
    ) -> "GeoTIFF":
        """Open a GeoTIFF from a saved storage location and read its TIFF metadata without fetching pixels.

        Opens a cached read-only store via `open_obstore(location, write=False)` and passes it to
        `async_geotiff.GeoTIFF.open`.

        Args:
            location: Saved storage location slug or UUID.
            path: Bucket-relative object key without a leading slash or `..` segments.
            prefetch: Initial header bytes to fetch when parsing TIFF IFD metadata.
            multiplier: Growth factor for follow-up metadata range requests when headers exceed `prefetch`.

        Returns:
            Open `async_geotiff.GeoTIFF` handle backed by the storage location's `ObjectStore`.

        Raises:
            ValueError: If `path` is not a valid bucket-relative key.
        """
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
        """Write an in-memory byte payload to a saved storage location.

        Opens a cached writable store via `open_obstore(location, write=True)` and calls `obstore.put_async`.

        Args:
            location: Saved storage location slug or UUID.
            path: Bucket-relative object key without a leading slash or `..` segments.
            data: Bytes-like payload to upload.
            content_type: `Content-Type` metadata header for cloud object stores. Ignored on local stores.
            overwrite: When `True`, overwrites an existing object. When `False`, fails with
                `AlreadyExistsError` if `path` already exists.

        Raises:
            ValueError: If `path` is not a valid bucket-relative key.
        """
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
        """Upload a local file to a saved storage location.

        Opens a cached writable store via `open_obstore(location, write=True)` and calls `obstore.put_async`.

        Args:
            location: Saved storage location slug or UUID.
            path: Bucket-relative object key without a leading slash or `..` segments.
            source: Local file path to upload.
            content_type: `Content-Type` metadata header for cloud object stores. Ignored on local stores.
            overwrite: When `True`, overwrites an existing object. When `False`, fails with
                `AlreadyExistsError` if `path` already exists.

        Raises:
            ValueError: If `path` is not a valid bucket-relative key.
        """
        import obstore  # noqa: PLC0415

        key = object_path(path)
        store = await self.open_obstore(location, write=True)
        attributes, mode = put_args(store, content_type=content_type, overwrite=overwrite)
        await obstore.put_async(store, key, Path(source), attributes=attributes, mode=mode)
