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
    """Resolve and read dataset assets asynchronously."""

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
        """Select a supported asset location and return its object store and path.

        External STAC locations are resolved offline. ``tbx://`` locations open a
        cached read-only session for the referenced Tilebox storage location.

        Args:
            asset: Dataset asset with a primary location and optional alternates.

        Returns:
            The selected location, its object store, and the path within that store.

        Raises:
            ValueError: If no location can be opened with the configured backends and credentials.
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
        """Read a dataset asset into memory as bytes.

        Args:
            asset: Dataset asset to read.
            max_bytes: Raise ``ValueError`` if the asset exceeds this size.
        """
        resolved = await self.resolve(asset)
        return await read_store_bytes_async(resolved.store, resolved.path, max_bytes=max_bytes)

    def iter_bytes(self, asset: "Asset") -> AsyncIterator[bytes]:
        """Yield a dataset asset's bytes in chunks.

        Args:
            asset: Dataset asset to stream.
        """
        return self._chunks(asset)

    async def _chunks(self, asset: "Asset") -> AsyncIterator[bytes]:
        resolved = await self.resolve(asset)
        async for chunk in iter_store_bytes_async(resolved.store, resolved.path):
            yield chunk

    async def download(self, asset: "Asset", destination: str | PathLike[str], *, overwrite: bool = True) -> Path:
        """Download a dataset asset to a local file.

        Args:
            asset: Dataset asset to download.
            destination: Local file path. Missing parent directories are created.
            overwrite: Replace an existing file atomically. Set ``False`` to raise ``FileExistsError``.
        """
        resolved = await self.resolve(asset)
        return await download_store_object_async(resolved.store, resolved.path, destination, overwrite=overwrite)

    async def open_geotiff(self, asset: "Asset", *, prefetch: int = 32768, multiplier: float = 2.0) -> "GeoTIFF":
        """Open a GeoTIFF dataset asset without reading pixel data.

        Args:
            asset: GeoTIFF dataset asset to open.
            prefetch: Initial bytes to fetch when parsing TIFF metadata.
            multiplier: Growth factor for follow-up metadata range requests.
        """
        resolved = await self.resolve(asset)
        return await open_store_geotiff(resolved.store, resolved.path, prefetch=prefetch, multiplier=multiplier)


class Client:
    """Access saved Tilebox storage locations asynchronously and read dataset assets via ``client.assets``.

    Args:
        url: Tilebox API URL. Defaults to `TILEBOX_API_URL` or `https://api.tilebox.com`.
        token: Tilebox API key. Defaults to `TILEBOX_API_KEY`.
        transport: Protocol for Tilebox API calls: `http2` (default), `http1`, or `grpc`.
        interceptors: Connect interceptors for Tilebox API calls.
        policy: Preference order for choosing between an asset's locations.
        s3_credentials: S3 credential providers keyed by asset authentication scheme name.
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
        """List the saved storage locations visible to the caller."""
        result = await self._service.list_storage_locations(Empty())
        return [StorageLocation.from_message(item) for item in result.locations]

    async def location(self, slug: str | UUID) -> StorageLocation:
        """Fetch metadata for a saved storage location.

        Args:
            slug: The location's slug as a string, or its ID as a UUID.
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
        """List a location's subscription events, newest first.

        Args:
            slug: The storage location's slug.
            limit: Maximum number of events to return, from 1 to 100. Defaults to 100.
            starting_after: Last event from the previous list, or its UUID. Omit to start at the newest event.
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
        """Open a saved storage location as an obstore store.

        Stores are cached on this client per ``(slug, write)`` and renew delegated credentials automatically.

        Args:
            slug: Saved storage location slug or UUID.
            write: ``None`` uses the backend default, ``True`` requires read-write access, and ``False`` requests
                read-only access. Only affects delegated credentials.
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
        """Read an object from a saved storage location into memory as bytes.

        Shorthand for opening a read-only store with ``open_obstore()`` and reading it directly.

        Args:
            location: Saved storage location slug or UUID.
            path: Bucket-relative object key.
            max_bytes: Raise ``ValueError`` if the object exceeds this size.
        """
        key = object_path(path)
        store = await self.open_obstore(location, write=False)
        return await read_store_bytes_async(store, key, max_bytes=max_bytes)

    @deprecate_asset_shortcut
    def iter_bytes(self, location: str | UUID, path: str) -> AsyncIterator[bytes]:
        """Yield an object's bytes in chunks from a saved storage location.

        Shorthand for opening a read-only store with ``open_obstore()`` and streaming it directly.

        Args:
            location: Saved storage location slug or UUID.
            path: Bucket-relative object key.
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
        """Download an object from a saved storage location to a local file.

        Shorthand for opening a read-only store with ``open_obstore()`` and writing the bytes to disk.

        Args:
            location: Saved storage location slug or UUID.
            path: Bucket-relative object key.
            destination: Local file path. Missing parent directories are created.
            overwrite: Replace an existing file atomically. Set ``False`` to raise ``FileExistsError``.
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
        """Open a GeoTIFF from a saved storage location without reading pixel data.

        Shorthand for opening a read-only store with ``open_obstore()`` and passing it to
        ``async_geotiff.GeoTIFF.open()``.

        Args:
            location: Saved storage location slug or UUID.
            path: Bucket-relative object key.
            prefetch: Initial bytes to fetch when parsing TIFF metadata.
            multiplier: Growth factor for follow-up metadata range requests.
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
        """Write bytes to a saved storage location.

        Shorthand for opening a writable store with ``open_obstore()`` and calling ``obstore.put_async()``.

        Args:
            location: Saved storage location slug or UUID.
            path: Bucket-relative object key.
            data: Bytes-like payload to write.
            content_type: ``Content-Type`` header for cloud stores. Ignored on local stores.
            overwrite: Replace an existing object. Set ``False`` to raise ``AlreadyExistsError``.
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

        Shorthand for opening a writable store with ``open_obstore()`` and calling ``obstore.put_async()``.

        Args:
            location: Saved storage location slug or UUID.
            path: Bucket-relative object key.
            source: Local file path to upload.
            content_type: ``Content-Type`` header for cloud stores. Ignored on local stores.
            overwrite: Replace an existing object. Set ``False`` to raise ``AlreadyExistsError``.
        """
        import obstore  # noqa: PLC0415

        key = object_path(path)
        store = await self.open_obstore(location, write=True)
        attributes, mode = put_args(store, content_type=content_type, overwrite=overwrite)
        await obstore.put_async(store, key, Path(source), attributes=attributes, mode=mode)
