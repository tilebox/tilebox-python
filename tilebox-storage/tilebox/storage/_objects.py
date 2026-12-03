"""Shared asset resolution, object paths and local download handling."""

from __future__ import annotations

import os
import threading
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from os import PathLike
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from tilebox.storage._registry import Registry, StoreSpec

if TYPE_CHECKING:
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

    preferred_schemes: tuple[str, ...] = ("file", "s3", "gs", "gcs", "az", "azure", "abfs", "abfss", "https", "http")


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
    """Resolve dataset assets offline using reusable object stores."""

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

    def resolve(self, asset: Asset) -> ResolvedAsset:
        """Select a supported asset location without making a network request.

        Args:
            asset: Dataset asset with a primary location and optional alternates.

        Returns:
            The selected location, its object store, and the path within that store.

        Raises:
            ValueError: If no location can be opened with the configured backends and credentials.
        """
        candidates = [("primary", asset.primary), *asset.alternates.items()]
        rank = {scheme: index for index, scheme in enumerate(self.policy.preferred_schemes)}
        candidates.sort(key=lambda item: rank.get(urlsplit(item[1].href).scheme.lower() or "file", len(rank)))

        rejected = []
        for label, location in candidates:
            try:
                spec, path, storage, authentication = self._registry.resolve(location)
                store = self._store_for(spec)
            except (TypeError, ValueError) as error:
                rejected.append(f"{label}: {error}")
                continue
            return ResolvedAsset(asset, location, store, path, storage, authentication)
        details = "; ".join(rejected) or "asset has no locations"
        raise ValueError(f"unable to resolve asset {asset.key!r}: {details}")

    def _store_for(self, spec: StoreSpec) -> ObjectStore:
        with self._stores_lock:
            store = self._stores.get(spec)
            if store is None:
                store = self._registry.create_store(spec)
                self._stores[spec] = store
        return store


def object_path(path: str | None) -> str:
    if not isinstance(path, str):
        raise TypeError("a storage location requires an object path")
    if not path or path.startswith("/") or "://" in path or any(part in {".", ".."} for part in path.split("/")):
        raise ValueError("expected a bucket-relative object path")
    return path


def download_paths(
    asset: Asset | str | UUID, path: str | PathLike[str] | None, destination: str | PathLike[str] | None
) -> tuple[str | None, Path]:
    if isinstance(asset, (str, UUID)):
        if not isinstance(path, str):
            raise TypeError("a storage location requires an object path")
        key = object_path(path)
    else:
        if path is not None and destination is not None:
            raise TypeError("multiple destinations for asset download")
        destination = destination if destination is not None else path
        key = None
    if destination is None:
        raise TypeError("download requires a destination")
    return key, Path(destination)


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
