"""Asynchronous object storage client and dataset asset sub-client."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from os import PathLike
from pathlib import Path
from typing import TYPE_CHECKING

from tilebox.errors import AuthenticationError, NotFoundError
from tilebox.storage._locations import AsyncLocations
from tilebox.storage._objects import (
    AssetAccessPolicy,
    AssetResolver,
    ResolvedAsset,
    download_store_object_async,
    iter_store_bytes_async,
    object_path,
    open_store_geotiff,
    put_args,
    read_store_bytes_async,
    validate_geotiff_media_type,
)

__all__ = [
    "AssetAccessPolicy",
    "AssetClient",
    "Client",
    "ResolvedAsset",
    "download",
    "iter_bytes",
    "open_geotiff",
    "read_bytes",
]

if TYPE_CHECKING:
    from async_geotiff import GeoTIFF
    from connectrpc.interceptor import Interceptor
    from obstore.store import ObjectStore, S3CredentialProvider

    from _tilebox.client import Transport
    from tilebox.datasets.assets.assets import Asset


class AssetClient(AssetResolver):
    """Resolve and read dataset assets asynchronously."""

    def __init__(
        self,
        *,
        open_location: Callable[[str], Awaitable[ObjectStore]],
        policy: AssetAccessPolicy | None = None,
        s3_credentials: Mapping[str, S3CredentialProvider] | None = None,
    ) -> None:
        super().__init__(policy=policy, s3_credentials=s3_credentials)
        self._open_location = open_location

    async def resolve(self, asset: Asset) -> ResolvedAsset:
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

    async def read_bytes(self, asset: Asset, *, max_bytes: int | None = None) -> bytes:
        """Read a dataset asset into memory as bytes.

        Args:
            asset: Dataset asset to read.
            max_bytes: Raise ``ValueError`` if the asset exceeds this size.
        """
        resolved = await self.resolve(asset)
        return await read_store_bytes_async(resolved.store, resolved.path, max_bytes=max_bytes)

    def iter_bytes(self, asset: Asset) -> AsyncIterator[bytes]:
        """Yield a dataset asset's bytes in chunks.

        Args:
            asset: Dataset asset to stream.
        """
        return self._chunks(asset)

    async def _chunks(self, asset: Asset) -> AsyncIterator[bytes]:
        resolved = await self.resolve(asset)
        async for chunk in iter_store_bytes_async(resolved.store, resolved.path):
            yield chunk

    async def download(self, asset: Asset, destination: str | PathLike[str], *, overwrite: bool = True) -> Path:
        """Download a dataset asset to a local file.

        Args:
            asset: Dataset asset to download.
            destination: Local file path. Missing parent directories are created.
            overwrite: Replace an existing file atomically. Set ``False`` to raise ``FileExistsError``.
        """
        resolved = await self.resolve(asset)
        return await download_store_object_async(resolved.store, resolved.path, destination, overwrite=overwrite)

    async def open_geotiff(self, asset: Asset, *, prefetch: int = 32768, multiplier: float = 2.0) -> GeoTIFF:
        """Open a GeoTIFF dataset asset without reading pixel data.

        Args:
            asset: GeoTIFF dataset asset to open.
            prefetch: Initial bytes to fetch when parsing TIFF metadata.
            multiplier: Growth factor for follow-up metadata range requests.
        """
        validate_geotiff_media_type(asset)
        resolved = await self.resolve(asset)
        return await open_store_geotiff(resolved.store, resolved.path, prefetch=prefetch, multiplier=multiplier)


class Client(AsyncLocations):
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
        interceptors: Sequence[Interceptor] = (),
        policy: AssetAccessPolicy | None = None,
        s3_credentials: Mapping[str, S3CredentialProvider] | None = None,
    ) -> None:
        super().__init__(url=url, token=token, transport=transport, interceptors=interceptors)
        self._assets = AssetClient(
            open_location=lambda slug: self.open_obstore(slug, write=False),
            policy=policy,
            s3_credentials=s3_credentials,
        )

    @property
    def assets(self) -> AssetClient:
        """Sub-client for resolving and reading dataset assets."""
        return self._assets

    async def read_bytes(self, location: str | uuid.UUID, path: str, *, max_bytes: int | None = None) -> bytes:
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

    def iter_bytes(self, location: str | uuid.UUID, path: str) -> AsyncIterator[bytes]:
        """Yield an object's bytes in chunks from a saved storage location.

        Shorthand for opening a read-only store with ``open_obstore()`` and streaming it directly.

        Args:
            location: Saved storage location slug or UUID.
            path: Bucket-relative object key.
        """
        key = object_path(path)
        return self._chunks(location, key)

    async def _chunks(self, location: str | uuid.UUID, key: str) -> AsyncIterator[bytes]:
        store = await self.open_obstore(location, write=False)
        async for chunk in iter_store_bytes_async(store, key):
            yield chunk

    async def download(
        self,
        location: str | uuid.UUID,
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

    async def open_geotiff(
        self,
        location: str | uuid.UUID,
        path: str,
        *,
        prefetch: int = 32768,
        multiplier: float = 2.0,
    ) -> GeoTIFF:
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
        location: str | uuid.UUID,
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
        location: str | uuid.UUID,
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


async def _open_standalone_location(slug: str) -> ObjectStore:
    """Resolve ``tbx://`` assets using ambient credentials without sharing a global API key."""
    return await AsyncLocations().open_obstore(slug, write=False)


_standalone_assets = AssetClient(open_location=_open_standalone_location)
read_bytes = _standalone_assets.read_bytes
iter_bytes = _standalone_assets.iter_bytes
download = _standalone_assets.download
open_geotiff = _standalone_assets.open_geotiff
