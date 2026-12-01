"""Tilebox storage location discovery and access sessions."""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Literal, Self
from uuid import UUID

from protobuf.wkt.google.protobuf.empty_pb import Empty

from _tilebox.client import AsyncConnection, Connection, Transport
from _tilebox.uuid import must_uuid_to_uuid_message, uuid_message_to_uuid
from _tilebox.workflows.v1 import storage_location_pb as pb
from _tilebox.workflows.v1.storage_access_pb import (
    CreateStorageAccessSessionRequest,
    StorageAccessPermission,
    StorageAccessSession,
)
from tilebox.storage.v1.storage_location_connect import (
    StorageLocationServiceClient,
    StorageLocationServiceClientSync,
)

if TYPE_CHECKING:
    from connectrpc.interceptor import Interceptor, InterceptorSync
    from obstore.store import ObjectStore

Access = Literal["read", "read_write"]


@dataclass(frozen=True, slots=True)
class StorageLocation:
    """Saved resource coordinates and public access settings, without stored credentials."""

    id: UUID
    slug: str
    name: str
    reference: pb.StorageLocationReference

    @classmethod
    def from_message(cls, location: pb.StorageLocation) -> Self:
        if location.reference is None:
            raise ValueError("Storage location response has no reference")
        return cls(uuid_message_to_uuid(location.id), location.slug, location.name, location.reference)


def _lookup(slug: str | UUID) -> pb.GetStorageLocationRequest:
    if isinstance(slug, UUID):
        return pb.GetStorageLocationRequest(id=must_uuid_to_uuid_message(slug))
    if not re.fullmatch(r"[a-zA-Z0-9-]{1,100}", slug):
        raise ValueError("Expected a storage location slug (1-100 letters, digits or hyphens)")
    return pb.GetStorageLocationRequest(slug=slug)


def _session_request(lookup: pb.GetStorageLocationRequest, access: Access) -> CreateStorageAccessSessionRequest:
    if access not in ("read", "read_write"):
        raise ValueError("access must be 'read' or 'read_write'")
    permission = StorageAccessPermission.READ if access == "read" else StorageAccessPermission.READ_WRITE
    if lookup.id is not None:
        return CreateStorageAccessSessionRequest(id=lookup.id, access=permission)
    return CreateStorageAccessSessionRequest(slug=lookup.slug, access=permission)


def _auth(url: str | None, token: str | None) -> tuple[str, str | None]:
    return (
        url or os.getenv("TILEBOX_API_URL") or "https://api.tilebox.com",
        token if token is not None else os.getenv("TILEBOX_API_KEY"),
    )


class SyncLocations:
    def __init__(
        self,
        *,
        url: str | None = None,
        token: str | None = None,
        transport: Transport = "http2",
        interceptors: Sequence[InterceptorSync] = (),
    ) -> None:
        self._connect = partial(Connection, *_auth(url, token), transport=transport, interceptors=tuple(interceptors))
        self._connection = self._connect()
        self._service = self._connection.client(StorageLocationServiceClientSync)

    def locations(self) -> list[StorageLocation]:
        """List the saved storage locations visible to the caller."""
        response = self._service.list_storage_locations(Empty())
        return [StorageLocation.from_message(item) for item in response.locations]

    def location(self, slug: str | UUID) -> StorageLocation:
        """Find a location by slug, or by the UUID from a storage event."""
        return StorageLocation.from_message(self._service.get_storage_location(_lookup(slug)))

    def open_obstore(self, slug: str | UUID, *, access: Access = "read") -> ObjectStore:
        """Open the registered bucket, container or directory with its configured access."""
        from tilebox.storage._location_stores import direct_store, session_store  # noqa: PLC0415

        lookup = _lookup(slug)
        request = _session_request(lookup, access)
        location = StorageLocation.from_message(self._service.get_storage_location(lookup))
        store = direct_store(location.reference)
        if store is not None:
            return store
        connect = self._connect

        def renew() -> StorageAccessSession:
            with connect() as connection:
                return connection.client(StorageLocationServiceClientSync).create_storage_access_session(request)

        return session_store(self._service.create_storage_access_session(request), renew)

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class AsyncLocations:
    def __init__(
        self,
        *,
        url: str | None = None,
        token: str | None = None,
        transport: Transport = "http2",
        interceptors: Sequence[Interceptor] = (),
    ) -> None:
        self._connect = partial(
            AsyncConnection, *_auth(url, token), transport=transport, interceptors=tuple(interceptors)
        )
        self._connection = self._connect()
        self._service = self._connection.client(StorageLocationServiceClient)

    async def locations(self) -> list[StorageLocation]:
        """List the saved storage locations visible to the caller."""
        result = await self._service.list_storage_locations(Empty())
        return [StorageLocation.from_message(item) for item in result.locations]

    async def location(self, slug: str | UUID) -> StorageLocation:
        """Find a location by slug, or by the UUID from a storage event."""
        return StorageLocation.from_message(await self._service.get_storage_location(_lookup(slug)))

    async def open_obstore(self, slug: str | UUID, *, access: Access = "read") -> ObjectStore:
        """Open the registered bucket, container or directory with its configured access."""
        from tilebox.storage._location_stores import direct_store, session_store  # noqa: PLC0415

        lookup = _lookup(slug)
        request = _session_request(lookup, access)
        location = StorageLocation.from_message(await self._service.get_storage_location(lookup))
        store = direct_store(location.reference)
        if store is not None:
            return store
        connect = self._connect

        async def renew() -> StorageAccessSession:
            async with connect() as connection:
                return await connection.client(StorageLocationServiceClient).create_storage_access_session(request)

        return session_store(await self._service.create_storage_access_session(request), renew)

    async def close(self) -> None:
        await self._connection.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()
