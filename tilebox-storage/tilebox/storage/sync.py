"""Blocking object storage client and dataset asset sub-client."""

import os
import threading
from collections import OrderedDict
from collections.abc import Callable, Coroutine, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from os import PathLike
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

from protobuf.wkt.google.protobuf.empty_pb import Empty

from _tilebox.client import Connection, Transport
from _tilebox.uuid import must_uuid_to_uuid_message, uuid_message_to_uuid
from tilebox.errors import AuthenticationError, NotFoundError
from tilebox.query import Pagination
from tilebox.storage.assets import StoreSpec
from tilebox.storage.data import (
    LifecycleRuleLike,
    PresignedURL,
    StorageLocation,
    StorageRegionLike,
    StorageSubscriptionEvent,
    _build_create_location_request,
    _build_delete_location_request,
    _build_presigned_url_request,
    _build_update_location_request,
)
from tilebox.storage.objects import (
    AssetAccessPolicy,
    AssetResolver,
    ResolvedAsset,
    deprecate_asset_shortcut,
    download_store_object,
    is_tbx_uri,
    iter_store_bytes,
    join_object_key,
    join_prefix,
    parse_tbx_store_uri,
    parse_tbx_uri,
    put_args,
    read_store_bytes,
    resolve_scoped_tbx_uri,
    tbx_uri,
    validate_location_key,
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


_MAX_PREFIXED_STORES = 32


class _SyncLocationBackend(Protocol):
    def _open_location_obstore(
        self, location: str | UUID, *, write: bool | None = None, prefix: str = ""
    ) -> "ObjectStore": ...

    def _open_read_obstore(self, location: str | UUID) -> "ObjectStore": ...

    def _create_presigned_url(self, location: str | UUID, key: str) -> PresignedURL: ...

    def _slug_for(self, location: str | UUID) -> str: ...


class LocationStorage:
    """Synchronous handle scoped to a saved storage location and optional relative prefix.

    Obtain instances via `client["location-slug"]`, `client[location_uuid]`, or `LocationStorage.dir()`.
    Read/write methods accept clean relative POSIX object paths or `tbx://` URIs belonging to this
    location and prefix; `upload()` and `write_bytes()` return the written object's canonical
    `"tbx://<slug>/<path>"` URI.
    """

    def __init__(self, client: _SyncLocationBackend, location: str | UUID, prefix: str = "") -> None:
        self._client = client
        self._location = validate_location_key(location)
        self._prefix = prefix

    def _resolve_key(self, path: str | PurePosixPath) -> str:
        if is_tbx_uri(path):
            assert isinstance(path, str)
            return resolve_scoped_tbx_uri(path, self._client._slug_for(self._location), self._prefix)  # noqa: SLF001
        return join_object_key(self._prefix, path)

    @property
    def location(self) -> str | UUID:
        """Storage location slug or UUID bound to this handle."""
        return self._location

    @property
    def prefix(self) -> str:
        """Relative POSIX directory prefix within the storage location, or `""` for the root."""
        return self._prefix

    def dir(self, path: str | PurePosixPath) -> "LocationStorage":
        """Return a lazy view scoped to a nested relative subdirectory without network I/O.

        Args:
            path: Clean relative POSIX directory path.

        Returns:
            `LocationStorage` scoped to `<current_prefix>/<path>`.

        Raises:
            ValueError: If `path` is empty, absolute, contains `..`, or is a URI.
        """
        return LocationStorage(self._client, self._location, join_prefix(self._prefix, path))

    def uri(self, path: str | PurePosixPath) -> str:
        """Format a relative path (or matching `tbx://` URI) within this handle as a canonical `tbx://` URI.

        Args:
            path: Relative POSIX object path or a `tbx://` URI within this handle's location and prefix.

        Returns:
            Canonical percent-encoded `"tbx://<slug>/<key>"` URI string.
        """
        slug = self._client._slug_for(self._location)  # noqa: SLF001
        if is_tbx_uri(path):
            assert isinstance(path, str)
            key = resolve_scoped_tbx_uri(path, slug, self._prefix)
        else:
            key = join_object_key(self._prefix, path)
        return tbx_uri(slug, key)

    def open_obstore(self, *, write: bool | None = None) -> "ObjectStore":
        """Open a cached `obstore` `ObjectStore` for this location (scoped to `prefix` when set).

        Args:
            write: Access mode for delegated credentials. `None` (default) uses the location's
                server-side default mode, `True` requires read-write access, and `False` requests
                read-only access.

        Returns:
            Authenticated `obstore` `ObjectStore`.
        """
        return self._client._open_location_obstore(self._location, write=write, prefix=self._prefix)  # noqa: SLF001

    def read_bytes(self, path: str | PurePosixPath, *, max_bytes: int | None = None) -> bytes:
        """Read an object at `path` into memory.

        Args:
            path: Relative POSIX object key or matching `tbx://` URI within this location and prefix.
            max_bytes: Maximum allowed byte count.

        Returns:
            Raw bytes of the object.
        """
        key = self._resolve_key(path)
        store = self._client._open_read_obstore(self._location)  # noqa: SLF001
        return read_store_bytes(store, key, max_bytes=max_bytes)

    def iter_bytes(self, path: str | PurePosixPath) -> Iterator[bytes]:
        """Stream an object's bytes in chunks from `path`.

        Args:
            path: Relative POSIX object key or matching `tbx://` URI within this location and prefix.

        Yields:
            Consecutive byte chunks from the object.
        """
        key = self._resolve_key(path)
        store = self._client._open_read_obstore(self._location)  # noqa: SLF001
        return iter_store_bytes(store, key)

    def download(
        self,
        path: str | PurePosixPath,
        destination: str | PathLike[str],
        *,
        overwrite: bool = True,
    ) -> Path:
        """Download an object at `path` atomically to a local file.

        Args:
            path: Relative POSIX object key or matching `tbx://` URI within this location and prefix.
            destination: Local file path to write to.
            overwrite: When `True`, replaces an existing file atomically.

        Returns:
            `Path` to the downloaded file.
        """
        key = self._resolve_key(path)
        store = self._client._open_read_obstore(self._location)  # noqa: SLF001
        return download_store_object(store, key, destination, overwrite=overwrite)

    def write_bytes(
        self,
        path: str | PurePosixPath,
        data: bytes | bytearray | memoryview,
        *,
        content_type: str | None = None,
        overwrite: bool = True,
    ) -> str:
        """Write an in-memory byte payload to `path` and return its canonical `tbx://` URI.

        Args:
            path: Relative POSIX object key or matching `tbx://` URI within this location and prefix.
            data: Bytes-like payload to upload.
            content_type: `Content-Type` metadata header for cloud object stores. Ignored on local stores.
            overwrite: When `True`, overwrites an existing object.

        Returns:
            Canonical `"tbx://<slug>/<key>"` URI of the written object.
        """
        import obstore  # noqa: PLC0415

        key = self._resolve_key(path)
        store = self._client._open_location_obstore(self._location, write=True)  # noqa: SLF001
        attributes, mode = put_args(store, content_type=content_type, overwrite=overwrite)
        obstore.put(store, key, data, attributes=attributes, mode=mode)
        return tbx_uri(self._client._slug_for(self._location), key)  # noqa: SLF001

    def upload(
        self,
        path: str | PurePosixPath,
        source: str | PathLike[str],
        *,
        content_type: str | None = None,
        overwrite: bool = True,
    ) -> str:
        """Upload a local file to `path` and return its canonical `tbx://` URI.

        Args:
            path: Relative POSIX object key or matching `tbx://` URI within this location and prefix.
            source: Local file path to upload.
            content_type: `Content-Type` metadata header for cloud object stores. Ignored on local stores.
            overwrite: When `True`, overwrites an existing object.

        Returns:
            Canonical `"tbx://<slug>/<key>"` URI of the uploaded object.
        """
        import obstore  # noqa: PLC0415

        key = self._resolve_key(path)
        store = self._client._open_location_obstore(self._location, write=True)  # noqa: SLF001
        attributes, mode = put_args(store, content_type=content_type, overwrite=overwrite)
        obstore.put(store, key, Path(source), attributes=attributes, mode=mode)
        return tbx_uri(self._client._slug_for(self._location), key)  # noqa: SLF001

    def create_presigned_url(self, path: str | PurePosixPath) -> PresignedURL:
        """Create a short-lived read-only HTTPS GET URL for the object at `path`.

        Args:
            path: Relative POSIX object key or matching `tbx://` URI within this location and prefix.

        Returns:
            `PresignedURL` containing the HTTPS GET URL and its expiration time (or `None` for
            unsigned anonymous locations).
        """
        key = self._resolve_key(path)
        return self._client._create_presigned_url(self._location, key)  # noqa: SLF001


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
        self._prefixed_stores: OrderedDict[tuple[str | UUID, bool | None, str], ObjectStore] = OrderedDict()
        self._location_stores_lock = threading.Lock()
        self._location_open_locks: dict[tuple[str | UUID, bool | None], threading.Lock] = {}
        self._location_slugs: dict[UUID, str] = {}
        self._location_ids: dict[str, UUID] = {}
        self._assets = AssetClient(
            open_location=self._open_asset_location,
            policy=policy,
            s3_credentials=s3_credentials,
        )

    def _record_location_identity(self, location_id: UUID, slug: str) -> None:
        with self._location_stores_lock:
            self._location_slugs[location_id] = slug
            self._location_ids[slug] = location_id

    def _evict_location_cache(self, slug: str, location_id: UUID | None = None) -> None:
        with self._location_stores_lock:
            cached_id = self._location_ids.pop(slug, None)
            keys_to_drop: set[str | UUID] = {slug}
            for loc_id in (cached_id, location_id):
                if loc_id is not None:
                    self._location_slugs.pop(loc_id, None)
                    keys_to_drop.add(loc_id)
            for cache_key in [k for k in self._location_stores if k[0] in keys_to_drop]:
                self._location_stores.pop(cache_key, None)
            for pref_key in [k for k in self._prefixed_stores if k[0] in keys_to_drop]:
                self._prefixed_stores.pop(pref_key, None)

    def _alias_keys(self, location: str | UUID) -> tuple[str | UUID, ...]:
        if isinstance(location, UUID):
            slug = self._location_slugs.get(location)
            return (location, slug) if slug is not None else (location,)
        loc_id = self._location_ids.get(location)
        return (location, loc_id) if loc_id is not None else (location,)

    def _find_cached_store(self, location: str | UUID, write: bool | None) -> "ObjectStore | None":
        for loc in self._alias_keys(location):
            if (cached := self._location_stores.get((loc, write))) is not None:
                return cached
        return None

    def _find_cached_read_store(self, location: str | UUID) -> "ObjectStore | None":
        for loc in self._alias_keys(location):
            for mode in (False, True, None):
                if (cached := self._location_stores.get((loc, mode))) is not None:
                    return cached
        return None

    def _open_asset_location(self, slug: str) -> "ObjectStore":
        if (cached := self._find_cached_read_store(slug)) is not None:
            return cached
        return self.open_obstore(f"tbx://{slug}", write=False)

    def __getitem__(self, location: str | UUID) -> LocationStorage:
        """Return a lazy `LocationStorage` handle scoped to a saved storage location.

        Args:
            location: Saved storage location slug or UUID.

        Returns:
            `LocationStorage` bound to `location` at its bucket root.
        """
        return LocationStorage(self, location)

    @property
    def default(self) -> LocationStorage:
        """Lazy `LocationStorage` handle scoped to the organization's automatic `"default"` location."""
        return self["default"]

    @property
    def assets(self) -> AssetClient:
        """Sub-client for resolving and reading dataset assets."""
        return self._assets

    def list_locations(self) -> list[StorageLocation]:
        """List all saved storage locations visible to the current credentials.

        Returns:
            Configured `StorageLocation` entries without stored credentials.
        """
        response = self._service.list_storage_locations(Empty())
        items = [StorageLocation.from_message(item) for item in response.locations]
        for item in items:
            self._record_location_identity(item.id, item.slug)
        return items

    def get_location_info(self, location: str | UUID) -> StorageLocation:
        """Fetch metadata and configuration for a single saved storage location.

        Args:
            location: Storage location slug (1-100 letters, digits, or hyphens) or UUID.

        Returns:
            `StorageLocation` metadata without stored credentials.

        Raises:
            ValueError: If `location` is a string that does not match the slug format.
            NotFoundError: If no accessible storage location matches `location`.
        """
        request = (
            pb.GetStorageLocationRequest(id=must_uuid_to_uuid_message(location))
            if isinstance(location, UUID)
            else pb.GetStorageLocationRequest(slug=validate_slug(location))
        )
        loc = StorageLocation.from_message(self._service.get_storage_location(request))
        self._record_location_identity(loc.id, loc.slug)
        return loc

    def create_location(
        self,
        slug: str,
        *,
        name: str | None = None,
        region: StorageRegionLike | None = None,
        default_prefix: str | None = None,
        lifecycle_rules: Sequence[LifecycleRuleLike] | None = None,
    ) -> StorageLocation:
        """Provision a new Tilebox-hosted storage location.

        Args:
            slug: URL-safe slug (1-100 letters, digits, or hyphens) used to address the location in
                API calls and `tbx://` URIs. Cannot be `"default"`.
            name: Optional human-readable display name. Defaults to `slug`.
            region: Geographic region for the bucket (`StorageRegion` or region string such as
                `"eu-central"`, `"us-east"`, `"us-west"`, `"ap-southeast"`, `"ap-northeast"`).
                Omit to use the server default (`"eu-central"`).
            default_prefix: Optional starting folder for browsing.
            lifecycle_rules: Optional automatic object expiration rules (`LifecycleRule` objects or
                `{"prefix": "...", "expiration_days": N}` dicts).

        Returns:
            Provisioned `StorageLocation` metadata.

        Raises:
            ValueError: If `slug`, `name`, `region`, or any lifecycle rule is invalid.
        """
        request = _build_create_location_request(
            slug,
            name=name,
            region=region,
            default_prefix=default_prefix,
            lifecycle_rules=lifecycle_rules,
        )
        loc = StorageLocation.from_message(self._service.create_storage_location(request))
        self._record_location_identity(loc.id, loc.slug)
        return loc

    def update_location(
        self,
        location: str | StorageLocation,
        *,
        name: str | None = None,
        default_prefix: str | None = None,
        lifecycle_rules: Sequence[LifecycleRuleLike] | None = None,
    ) -> StorageLocation:
        """Update a storage location's display name or hosted bucket settings.

        Updating `name` alone works on any storage location. Supplying `default_prefix` or
        `lifecycle_rules` updates a Tilebox-hosted storage location (pass `default_prefix=""` to
        clear the browsing folder, or `lifecycle_rules=[]` to clear all expiration rules).

        Args:
            location: Storage location slug or `StorageLocation` object to update.
            name: New display name. Leaves the current name unchanged when `None`.
            default_prefix: New browsing folder prefix, `""` to clear, or `None` to keep unchanged.
            lifecycle_rules: New expiration rules, `[]` to clear all rules, or `None` to keep unchanged.

        Returns:
            Updated `StorageLocation` metadata.

        Raises:
            ValueError: If no update fields are supplied or any argument is invalid.
        """
        request = _build_update_location_request(
            location,
            name=name,
            default_prefix=default_prefix,
            lifecycle_rules=lifecycle_rules,
        )
        loc = StorageLocation.from_message(self._service.update_storage_location(request))
        self._record_location_identity(loc.id, loc.slug)
        return loc

    def delete_location(self, location: str | StorageLocation) -> None:
        """Delete a saved storage location.

        Deleting a Tilebox-hosted location permanently deletes the bucket and all of its contents.
        Deleting a connected customer-owned location disconnects it from Tilebox without deleting
        cloud resources. The `"default"` location cannot be deleted.

        Args:
            location: Storage location slug or `StorageLocation` object to delete.

        Raises:
            ValueError: If `location` is `"default"` or has an invalid slug.
        """
        request = _build_delete_location_request(location)
        self._service.delete_storage_location(request)
        self._evict_location_cache(request.slug, location.id if isinstance(location, StorageLocation) else None)

    def _create_presigned_url(self, location: str | UUID, key: str) -> PresignedURL:
        request = _build_presigned_url_request(location, key)
        response = self._service.create_storage_object_url(request)
        return PresignedURL.from_message(response)

    def _slug_for(self, location: str | UUID) -> str:
        if isinstance(location, str):
            return validate_slug(location)
        if (cached := self._location_slugs.get(location)) is not None:
            return cached
        return self.get_location_info(location).slug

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
        validated_slug = validate_slug(slug)
        cursor = starting_after.id if isinstance(starting_after, StorageSubscriptionEvent) else starting_after
        request = pb.ListStorageSubscriptionEventsRequest(
            storage_location_slug=validated_slug, page=Pagination(limit, cursor).to_message()
        )
        response = self._service.list_storage_subscription_events(request)
        return [StorageSubscriptionEvent.from_message(event) for event in response.events]

    def _open_location_obstore(
        self, location: str | UUID, *, write: bool | None = None, prefix: str = ""
    ) -> "ObjectStore":
        # Imported inline so constructing Client does not eagerly import obstore.
        from tilebox.storage.location_stores import (  # noqa: PLC0415
            clone_store_with_prefix,
            renewal_request,
            session_request,
            session_store,
        )

        request = session_request(location, write)
        store = self._find_cached_store(location, write)
        if store is None:
            key = (location, write)
            with self._location_stores_lock:
                store = self._find_cached_store(location, write)
                key_lock = self._location_open_locks.setdefault(key, threading.Lock())
            if store is None:
                with key_lock:
                    store = self._find_cached_store(location, write)
                    if store is None:
                        create_session = self._service.create_storage_access_session
                        session = create_session(request)
                        store = session_store(session, partial(create_session, renewal_request(session, request)))
                        session_id = uuid_message_to_uuid(session.storage_location_id)
                        with self._location_stores_lock:
                            self._location_stores[key] = store
                            self._location_stores.setdefault((session_id, write), store)
                            if isinstance(location, str):
                                self._location_slugs[session_id] = location
                                self._location_ids[location] = session_id
                            elif (slug := self._location_slugs.get(session_id)) is not None:
                                self._location_stores.setdefault((slug, write), store)
        if not prefix:
            return store
        canonical_loc = self._location_ids.get(location, location) if isinstance(location, str) else location
        prefixed_key = (canonical_loc, write, prefix)
        with self._location_stores_lock:
            if (cached_prefixed := self._prefixed_stores.get(prefixed_key)) is not None:
                self._prefixed_stores.move_to_end(prefixed_key)
                return cached_prefixed
        cloned = clone_store_with_prefix(store, prefix)
        with self._location_stores_lock:
            if (cached_prefixed := self._prefixed_stores.get(prefixed_key)) is not None:
                self._prefixed_stores.move_to_end(prefixed_key)
                return cached_prefixed
            self._prefixed_stores[prefixed_key] = cloned
            if len(self._prefixed_stores) > _MAX_PREFIXED_STORES:
                self._prefixed_stores.popitem(last=False)
            return cloned

    def _open_read_obstore(self, location: str | UUID) -> "ObjectStore":
        if (cached := self._find_cached_read_store(location)) is not None:
            return cached
        return self._open_location_obstore(location, write=False)

    def open_obstore(self, uri: str, *, write: bool | None = None) -> "ObjectStore":
        """Open a saved storage location or prefix from a `tbx://` URI as an `obstore` `ObjectStore`.

        Args:
            uri: `tbx://<slug>` or `tbx://<slug>/<prefix>` URI.
            write: Access mode for delegated credentials. `None` (default) uses the location's
                server-side default mode, `True` requires read-write access, and `False` requests
                read-only access.

        Returns:
            Authenticated `obstore` `ObjectStore`, scoped to `<prefix>` when included in `uri`.
        """
        slug, prefix = parse_tbx_store_uri(uri)
        loc = self[slug].dir(prefix) if prefix else self[slug]
        return loc.open_obstore(write=write)

    @deprecate_asset_shortcut
    def read_bytes(self, uri: str, *, max_bytes: int | None = None) -> bytes:
        """Read an object addressed by a `tbx://<slug>/<path>` URI into memory.

        Args:
            uri: Tilebox storage URI (`"tbx://<slug>/<path>"`).
            max_bytes: Maximum allowed byte count. Checked against object metadata when available
                and enforced while streaming chunks.

        Returns:
            Raw bytes of the object.

        Raises:
            ValueError: If `uri` is not a valid `tbx://` URI or the object exceeds `max_bytes`.
        """
        slug, path = parse_tbx_uri(uri)
        return self[slug].read_bytes(path, max_bytes=max_bytes)

    @deprecate_asset_shortcut
    def iter_bytes(self, uri: str) -> Iterator[bytes]:
        """Stream an object's bytes in chunks from a `tbx://<slug>/<path>` URI.

        Args:
            uri: Tilebox storage URI (`"tbx://<slug>/<path>"`).

        Yields:
            Consecutive byte chunks from the object.

        Raises:
            ValueError: If `uri` is not a valid `tbx://` URI.
        """
        slug, path = parse_tbx_uri(uri)
        return self[slug].iter_bytes(path)

    @deprecate_asset_shortcut
    def download(
        self,
        uri: str,
        destination: str | PathLike[str],
        *,
        overwrite: bool = True,
    ) -> Path:
        """Download an object from a `tbx://<slug>/<path>` URI atomically to a local file.

        Args:
            uri: Tilebox storage URI (`"tbx://<slug>/<path>"`).
            destination: Local file path to write to.
            overwrite: When `True`, replaces an existing file atomically. When `False`, fails if
                `destination` already exists.

        Returns:
            `Path` to the downloaded file.

        Raises:
            FileExistsError: If `overwrite` is `False` and `destination` already exists.
            ValueError: If `uri` is not a valid `tbx://` URI.
        """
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
        """Write an in-memory byte payload to a `tbx://<slug>/<path>` URI.

        Args:
            uri: Tilebox storage URI (`"tbx://<slug>/<path>"`).
            data: Bytes-like payload to upload.
            content_type: `Content-Type` metadata header for cloud object stores. Ignored on local stores.
            overwrite: When `True`, overwrites an existing object. When `False`, fails with
                `AlreadyExistsError` if the object already exists.

        Returns:
            Canonical `"tbx://<slug>/<path>"` URI of the written object.

        Raises:
            ValueError: If `uri` is not a valid `tbx://` URI.
        """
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
        """Upload a local file to a `tbx://<slug>/<path>` URI.

        Args:
            uri: Tilebox storage URI (`"tbx://<slug>/<path>"`).
            source: Local file path to upload.
            content_type: `Content-Type` metadata header for cloud object stores. Ignored on local stores.
            overwrite: When `True`, overwrites an existing object. When `False`, fails with
                `AlreadyExistsError` if the object already exists.

        Returns:
            Canonical `"tbx://<slug>/<path>"` URI of the uploaded object.

        Raises:
            ValueError: If `uri` is not a valid `tbx://` URI.
        """
        slug, path = parse_tbx_uri(uri)
        return self[slug].upload(path, source, content_type=content_type, overwrite=overwrite)

    def create_presigned_url(self, uri: str) -> PresignedURL:
        """Create a short-lived read-only HTTPS GET URL for a `tbx://<slug>/<path>` object.

        Args:
            uri: Tilebox storage URI (`"tbx://<slug>/<path>"`).

        Returns:
            `PresignedURL` containing the HTTPS GET URL and its expiration time (or `None` for
            unsigned anonymous locations).

        Raises:
            ValueError: If `uri` is not a valid `tbx://` URI.
        """
        slug, path = parse_tbx_uri(uri)
        return self[slug].create_presigned_url(path)
