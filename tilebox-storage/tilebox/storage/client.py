"""Dataset asset resolution and asynchronous object reads."""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Mapping, Sequence
from os import PathLike
from pathlib import Path
from typing import TYPE_CHECKING, overload

from anyio import wrap_file

from tilebox.storage._locations import AsyncLocations
from tilebox.storage._objects import (
    AssetAccessPolicy,
    AssetResolver,
    ResolvedAsset,
    atomic_output,
    check_size,
    download_paths,
    object_path,
)

__all__ = ["AssetAccessPolicy", "Client", "ResolvedAsset", "download", "iter_bytes", "open_geotiff", "read_bytes"]

if TYPE_CHECKING:
    from async_geotiff import GeoTIFF
    from connectrpc.interceptor import Interceptor
    from obstore.store import ObjectStore, S3CredentialProvider

    from _tilebox.client import Transport
    from tilebox.datasets.assets.assets import Asset


class _AsyncReads(AssetResolver, ABC):
    @abstractmethod
    async def open_obstore(self, slug: str | uuid.UUID, *, write: bool | None = None) -> ObjectStore: ...

    async def _object(self, asset: Asset | str | uuid.UUID, path: str | None) -> tuple[ObjectStore, str]:
        if isinstance(asset, (str, uuid.UUID)):
            path = object_path(path)
            return await self.open_obstore(asset, write=False), path
        if path is not None:
            raise TypeError("an asset already identifies its object path")
        resolved = self.resolve(asset)
        return resolved.store, resolved.path

    @overload
    async def read_bytes(self, asset: Asset, *, max_bytes: int | None = None) -> bytes: ...
    @overload
    async def read_bytes(self, location: str | uuid.UUID, path: str, /, *, max_bytes: int | None = None) -> bytes: ...
    async def read_bytes(
        self, asset: Asset | str | uuid.UUID, path: str | None = None, *, max_bytes: int | None = None
    ) -> bytes:
        """Read the entire object into memory as bytes.

        Args:
            asset: A dataset asset, or a saved location's slug or UUID followed by `path`.
            path: Bucket-relative object key. Omit when passing a dataset asset.
            max_bytes: Raise `ValueError` if the object exceeds this size. `None` sets no limit.
        """
        import obstore  # noqa: PLC0415

        store, key = await self._object(asset, path)
        result = await obstore.get_async(store, key)
        if max_bytes is None:
            return bytes(await result.bytes_async())
        check_size(result.meta.get("size"), max_bytes)
        data = bytearray()
        async for chunk in result:
            check_size(len(data) + len(chunk), max_bytes)
            data.extend(bytes(chunk))
        return bytes(data)

    @overload
    def iter_bytes(self, asset: Asset) -> AsyncIterator[bytes]: ...
    @overload
    def iter_bytes(self, location: str | uuid.UUID, path: str, /) -> AsyncIterator[bytes]: ...
    def iter_bytes(self, asset: Asset | str | uuid.UUID, path: str | None = None) -> AsyncIterator[bytes]:
        """Iterate over the object's bytes asynchronously. Chunk sizes depend on the provider.

        Args:
            asset: A dataset asset, or a saved location's slug or UUID followed by `path`.
            path: Bucket-relative object key. Omit when passing a dataset asset.
        """
        return self._chunks(asset, path)

    async def _chunks(self, asset: Asset | str | uuid.UUID, path: str | None) -> AsyncIterator[bytes]:
        import obstore  # noqa: PLC0415

        store, key = await self._object(asset, path)
        result = await obstore.get_async(store, key)
        async for chunk in result:
            yield bytes(chunk)

    @overload
    async def download(self, asset: Asset, destination: str | PathLike[str], /, *, overwrite: bool = False) -> Path: ...
    @overload
    async def download(self, asset: Asset, *, destination: str | PathLike[str], overwrite: bool = False) -> Path: ...
    @overload
    async def download(
        self, location: str | uuid.UUID, path: str, /, destination: str | PathLike[str], *, overwrite: bool = False
    ) -> Path: ...
    async def download(
        self,
        asset: Asset | str | uuid.UUID,
        path: str | PathLike[str] | None = None,
        destination: str | PathLike[str] | None = None,
        *,
        overwrite: bool = False,
    ) -> Path:
        """Download an object and return the local file path once the download is complete.

        Args:
            asset: A dataset asset, or a saved location's slug or UUID followed by `path`.
            path: Bucket-relative object key. For a dataset asset, pass only the destination.
            destination: Local file path, including the filename. Missing parent directories are created.
            overwrite: Replace an existing file after a successful download. Defaults to `False`,
                which raises `FileExistsError` if the destination exists.
        """
        key, target = download_paths(asset, path, destination)
        with atomic_output(target, overwrite=overwrite) as output:
            writer = wrap_file(output)
            async for chunk in self._chunks(asset, key):
                await writer.write(chunk)
        return target

    @overload
    async def open_geotiff(self, asset: Asset, *, prefetch: int = 32768, multiplier: float = 2.0) -> GeoTIFF: ...
    @overload
    async def open_geotiff(
        self, location: str | uuid.UUID, path: str, /, *, prefetch: int = 32768, multiplier: float = 2.0
    ) -> GeoTIFF: ...
    async def open_geotiff(
        self,
        asset: Asset | str | uuid.UUID,
        path: str | None = None,
        *,
        prefetch: int = 32768,
        multiplier: float = 2.0,
    ) -> GeoTIFF:
        """Open a GeoTIFF without reading pixel data.

        Args:
            asset: A GeoTIFF dataset asset, or a saved location's slug or UUID followed by `path`.
            path: Bucket-relative object key. Omit when passing a dataset asset.
            prefetch: Number of bytes initially fetched to parse TIFF metadata.
            multiplier: Growth factor for subsequent metadata range requests.

        Returns:
            An async-geotiff ``GeoTIFF`` using the resolved object store.
        """
        if not isinstance(asset, (str, uuid.UUID)):
            media_type = (asset.media_type or "").lower()
            if media_type and not media_type.startswith(("image/tiff", "image/geotiff", "application/geotiff")):
                raise ValueError(f"asset media type {asset.media_type!r} is not compatible with GeoTIFF")
        from async_geotiff import GeoTIFF  # noqa: PLC0415

        store, key = await self._object(asset, path)
        return await GeoTIFF.open(
            key,
            store=store,
            prefetch=prefetch,
            multiplier=multiplier,
        )


class Client(AsyncLocations, _AsyncReads):
    """Read dataset assets and open saved storage locations asynchronously.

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
        AsyncLocations.__init__(self, url=url, token=token, transport=transport, interceptors=interceptors)
        AssetResolver.__init__(self, policy=policy, s3_credentials=s3_credentials)


class _StandaloneReads(_AsyncReads):
    """Share resolved asset stores, never an API key or event loop's HTTP transport."""

    async def open_obstore(self, slug: str | uuid.UUID, *, write: bool | None = None) -> ObjectStore:
        return await AsyncLocations().open_obstore(slug, write=write)


_reads = _StandaloneReads()
read_bytes = _reads.read_bytes
iter_bytes = _reads.iter_bytes
download = _reads.download
open_geotiff = _reads.open_geotiff
