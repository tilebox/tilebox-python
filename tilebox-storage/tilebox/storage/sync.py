"""Blocking object storage client and dataset asset sub-client."""

import os
import threading
from collections.abc import Callable, Coroutine, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from os import PathLike
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

from protobuf.wkt.google.protobuf.empty_pb import Empty

from _tilebox.client import Connection, Transport
from _tilebox.uuid import must_uuid_to_uuid_message
from tilebox.errors import AuthenticationError, NotFoundError
from tilebox.query import Pagination
from tilebox.storage.assets import StoreSpec
from tilebox.storage.data import StorageLocation, StorageSubscriptionEvent
from tilebox.storage.objects import (
    AssetAccessPolicy,
    AssetResolver,
    ResolvedAsset,
    deprecate_asset_shortcut,
    download_store_object,
    iter_store_bytes,
    object_path,
    put_args,
    read_store_bytes,
    validate_slug,
)
from tilebox.storage.proto.workflows.v1 import storage_location_pb as pb
from tilebox.storage.proto.workflows.v1.storage_location_connect import StorageLocationServiceClientSync

if TYPE_CHECKING:
    from connectrpc.interceptor import InterceptorSync
    from obstore.store import ObjectStore, S3CredentialProvider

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


class AssetClient(AssetResolver):
    """Resolve and read dataset assets synchronously across STAC and `tbx://` locations.

    Normally accessed through `client.assets` rather than constructed directly.

    Args:
        open_location: Callback that opens a read-only `ObjectStore` for a `tbx://` location slug.
        policy: Scheme preference order used when an asset exposes multiple locations.
            Defaults to `AssetAccessPolicy()`.
        s3_credentials: S3 credential providers keyed by STAC authentication scheme name.
    """

    def __init__(
        self,
        *,
        open_location: "Callable[[str], ObjectStore]",
        policy: AssetAccessPolicy | None = None,
        s3_credentials: "Mapping[str, S3CredentialProvider] | None" = None,
    ) -> None:
        super().__init__(policy=policy, s3_credentials=s3_credentials)
        self._open_location = open_location

    def _store_for(self, spec: StoreSpec) -> "ObjectStore":
        if spec.credential_provider is not None:
            spec = replace(spec, credential_provider=_BlockingCredentials(spec.credential_provider))
        return super()._store_for(spec)

    def resolve(self, asset: "Asset") -> ResolvedAsset:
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
                store = self._open_location(spec.root) if spec.backend == "tbx" else self._store_for(spec)
            except (AuthenticationError, NotFoundError, TypeError, ValueError) as error:
                rejected.append(f"{label}: {error}")
                continue
            return ResolvedAsset(asset, location, store, path, storage, authentication)
        details = "; ".join(rejected) or "asset has no locations"
        raise ValueError(f"unable to resolve asset {asset.key!r}: {details}")

    def read_bytes(self, asset: "Asset", *, max_bytes: int | None = None) -> bytes:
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
        resolved = self.resolve(asset)
        return read_store_bytes(resolved.store, resolved.path, max_bytes=max_bytes)

    def iter_bytes(self, asset: "Asset") -> Iterator[bytes]:
        """Resolve `asset` and stream its bytes in chunks.

        Args:
            asset: Dataset asset to stream.

        Yields:
            Consecutive byte chunks from the underlying object store.

        Raises:
            ValueError: If `asset` cannot be resolved.
        """
        resolved = self.resolve(asset)
        return iter_store_bytes(resolved.store, resolved.path)

    def download(self, asset: "Asset", destination: str | PathLike[str], *, overwrite: bool = True) -> Path:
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
        resolved = self.resolve(asset)
        return download_store_object(resolved.store, resolved.path, destination, overwrite=overwrite)


class Client:
    """Synchronous client for saved Tilebox storage locations and dataset assets (`client.assets`).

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
        interceptors: "Sequence[InterceptorSync]" = (),
        policy: AssetAccessPolicy | None = None,
        s3_credentials: "Mapping[str, S3CredentialProvider] | None" = None,
    ) -> None:
        api_url = url or os.getenv("TILEBOX_API_URL") or "https://api.tilebox.com"
        api_token = (token if token is not None else os.getenv("TILEBOX_API_KEY")) or None
        self._connection = Connection(api_url, api_token, transport=transport, interceptors=interceptors)
        self._service = self._connection.client(StorageLocationServiceClientSync)
        self._location_stores: dict[tuple[str | UUID, bool | None], ObjectStore] = {}
        self._location_stores_lock = threading.Lock()
        self._location_open_locks: dict[tuple[str | UUID, bool | None], threading.Lock] = {}
        self._assets = AssetClient(
            open_location=lambda slug: self.open_obstore(slug, write=False),
            policy=policy,
            s3_credentials=s3_credentials,
        )

    @property
    def assets(self) -> AssetClient:
        """Sub-client for resolving and reading dataset assets."""
        return self._assets

    def locations(self) -> list[StorageLocation]:
        """List all saved storage locations visible to the current credentials.

        Returns:
            Configured `StorageLocation` entries without stored credentials.
        """
        response = self._service.list_storage_locations(Empty())
        return [StorageLocation.from_message(item) for item in response.locations]

    def location(self, slug: str | UUID) -> StorageLocation:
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
        return StorageLocation.from_message(self._service.get_storage_location(request))

    def list_events(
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
        response = self._service.list_storage_subscription_events(request)
        return [StorageSubscriptionEvent.from_message(event) for event in response.events]

    def open_obstore(self, slug: str | UUID, *, write: bool | None = None) -> "ObjectStore":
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
        with self._location_stores_lock:
            if (cached := self._location_stores.get(key)) is not None:
                return cached
            key_lock = self._location_open_locks.setdefault(key, threading.Lock())
        with key_lock:
            if (cached := self._location_stores.get(key)) is not None:
                return cached
            create_session = self._service.create_storage_access_session
            session = create_session(request)
            store = session_store(session, partial(create_session, renewal_request(session, request)))
            self._location_stores[key] = store
            return store

    @deprecate_asset_shortcut
    def read_bytes(self, location: str | UUID, path: str, *, max_bytes: int | None = None) -> bytes:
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
        return read_store_bytes(self.open_obstore(location, write=False), key, max_bytes=max_bytes)

    @deprecate_asset_shortcut
    def iter_bytes(self, location: str | UUID, path: str) -> Iterator[bytes]:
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
        return iter_store_bytes(self.open_obstore(location, write=False), key)

    @deprecate_asset_shortcut
    def download(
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
        """Write an in-memory byte payload to a saved storage location.

        Opens a cached writable store via `open_obstore(location, write=True)` and calls `obstore.put`.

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
        """Upload a local file to a saved storage location.

        Opens a cached writable store via `open_obstore(location, write=True)` and calls `obstore.put`.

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
        store = self.open_obstore(location, write=True)
        attributes, mode = put_args(store, content_type=content_type, overwrite=overwrite)
        obstore.put(store, key, Path(source), attributes=attributes, mode=mode)
