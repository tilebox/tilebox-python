"""Blocking object storage client."""

from __future__ import annotations

from collections.abc import Callable, Coroutine, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from os import PathLike
from pathlib import Path
from typing import TYPE_CHECKING, Any, overload
from uuid import UUID

from tilebox.storage._locations import SyncLocations
from tilebox.storage._objects import (
    AssetAccessPolicy,
    AssetResolver,
    atomic_output,
    check_size,
    download_paths,
    object_path,
)
from tilebox.storage._registry import StoreSpec

if TYPE_CHECKING:
    from connectrpc.interceptor import InterceptorSync
    from obstore.store import ObjectStore, S3CredentialProvider

    from _tilebox.client import Transport
    from tilebox.datasets.assets.assets import Asset


@dataclass(frozen=True)
class _BlockingCredentials:
    provider: Callable[[], Any]

    @property
    def config(self) -> Mapping[str, Any]:
        return getattr(self.provider, "config", {})

    def __call__(self) -> Any:
        result = self.provider()
        if isinstance(result, Coroutine):
            from tilebox.storage._sync import _run  # noqa: PLC0415

            return _run(result)
        return result


class Client(SyncLocations, AssetResolver):
    """Read dataset assets and open saved storage locations.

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
        interceptors: Sequence[InterceptorSync] = (),
        policy: AssetAccessPolicy | None = None,
        s3_credentials: Mapping[str, S3CredentialProvider] | None = None,
    ) -> None:
        SyncLocations.__init__(self, url=url, token=token, transport=transport, interceptors=interceptors)
        AssetResolver.__init__(self, policy=policy, s3_credentials=s3_credentials)

    def _store_for(self, spec: StoreSpec) -> ObjectStore:
        if spec.credential_provider is not None:
            spec = replace(spec, credential_provider=_BlockingCredentials(spec.credential_provider))
        return super()._store_for(spec)

    def _object(self, asset: Asset | str | UUID, path: str | None) -> tuple[ObjectStore, str]:
        if isinstance(asset, (str, UUID)):
            path = object_path(path)
            return self.open_obstore(asset, write=False), path
        if path is not None:
            raise TypeError("an asset already identifies its object path")
        resolved = self.resolve(asset)
        return resolved.store, resolved.path

    @overload
    def read_bytes(self, asset: Asset, *, max_bytes: int | None = None) -> bytes: ...
    @overload
    def read_bytes(self, location: str | UUID, path: str, /, *, max_bytes: int | None = None) -> bytes: ...
    def read_bytes(self, asset: Asset | str | UUID, path: str | None = None, *, max_bytes: int | None = None) -> bytes:
        """Read the entire object into memory as bytes.

        Args:
            asset: A dataset asset, or a saved location's slug or UUID followed by `path`.
            path: Bucket-relative object key. Omit when passing a dataset asset.
            max_bytes: Raise `ValueError` if the object exceeds this size. `None` sets no limit.
        """
        import obstore  # noqa: PLC0415

        store, key = self._object(asset, path)
        result = obstore.get(store, key)
        if max_bytes is None:
            return bytes(result.bytes())
        check_size(result.meta.get("size"), max_bytes)
        data = bytearray()
        for chunk in result:
            check_size(len(data) + len(chunk), max_bytes)
            data.extend(bytes(chunk))
        return bytes(data)

    @overload
    def iter_bytes(self, asset: Asset) -> Iterator[bytes]: ...
    @overload
    def iter_bytes(self, location: str | UUID, path: str, /) -> Iterator[bytes]: ...
    def iter_bytes(self, asset: Asset | str | UUID, path: str | None = None) -> Iterator[bytes]:
        """Iterate over the object's bytes in chunks. Chunk sizes depend on the provider.

        Args:
            asset: A dataset asset, or a saved location's slug or UUID followed by `path`.
            path: Bucket-relative object key. Omit when passing a dataset asset.
        """
        return self._chunks(asset, path)

    def _chunks(self, asset: Asset | str | UUID, path: str | None) -> Iterator[bytes]:
        import obstore  # noqa: PLC0415

        store, key = self._object(asset, path)
        for chunk in obstore.get(store, key):
            yield bytes(chunk)

    @overload
    def download(self, asset: Asset, destination: str | PathLike[str], /, *, overwrite: bool = False) -> Path: ...
    @overload
    def download(self, asset: Asset, *, destination: str | PathLike[str], overwrite: bool = False) -> Path: ...
    @overload
    def download(
        self, location: str | UUID, path: str, /, destination: str | PathLike[str], *, overwrite: bool = False
    ) -> Path: ...
    def download(
        self,
        asset: Asset | str | UUID,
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
            for chunk in self._chunks(asset, key):
                output.write(chunk)
        return target
