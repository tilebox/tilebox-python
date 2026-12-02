"""Tilebox storage location discovery and access sessions."""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING, Literal, Self
from uuid import UUID

from protobuf.wkt.google.protobuf.empty_pb import Empty

from _tilebox.client import AsyncConnection, Connection, Transport
from _tilebox.time import timestamp_to_datetime
from _tilebox.uuid import must_uuid_to_uuid_message, uuid_message_to_uuid
from _tilebox.workflows.v1 import storage_location_pb as pb
from _tilebox.workflows.v1.storage_access_pb import (
    CreateStorageAccessSessionRequest,
    StorageAccessPermission,
    StorageAccessSession,
)
from tilebox.query import Pagination
from tilebox.storage.events import StorageEventType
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

    @property
    def default_prefix(self) -> str:
        """Starting folder for browsing, or an empty string for the root. Object keys stay bucket-relative."""
        return self.reference.default_prefix

    @classmethod
    def from_message(cls, location: pb.StorageLocation) -> Self:
        if location.reference is None:
            raise ValueError("Storage location response has no reference")
        return cls(uuid_message_to_uuid(location.id), location.slug, location.name, location.reference)


@dataclass(frozen=True, slots=True)
class TriggeredJob:
    job_id: UUID
    automation_id: UUID
    glob_pattern: str


@dataclass(frozen=True, slots=True)
class StorageSubscriptionEvent:
    id: UUID
    object_key: str
    type: StorageEventType
    event_time: datetime | None
    received_at: datetime
    triggered_jobs: list[TriggeredJob]
    storage_subscription_id: UUID

    @classmethod
    def from_message(cls, event: pb.StorageSubscriptionEvent) -> Self:
        return cls(
            id=uuid_message_to_uuid(event.id),
            object_key=event.object_key,
            type=StorageEventType(event.type),
            event_time=timestamp_to_datetime(event.event_time) if event.event_time is not None else None,
            received_at=timestamp_to_datetime(event.received_at),
            triggered_jobs=[
                TriggeredJob(
                    uuid_message_to_uuid(job.job_id), uuid_message_to_uuid(job.automation_id), job.glob_pattern
                )
                for job in event.triggered_jobs
            ],
            storage_subscription_id=uuid_message_to_uuid(event.storage_subscription_id),
        )


def _events_request(
    slug: str, limit: int, starting_after: StorageSubscriptionEvent | UUID | None
) -> pb.ListStorageSubscriptionEventsRequest:
    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    cursor = starting_after.id if isinstance(starting_after, StorageSubscriptionEvent) else starting_after
    return pb.ListStorageSubscriptionEventsRequest(
        storage_location_slug=slug, page=Pagination(limit, cursor).to_message()
    )


def _lookup(slug: str | UUID) -> pb.GetStorageLocationRequest:
    if isinstance(slug, UUID):
        return pb.GetStorageLocationRequest(id=must_uuid_to_uuid_message(slug))
    return pb.GetStorageLocationRequest(slug=_validated_slug(slug))


def _validated_slug(slug: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9-]{1,100}", slug):
        raise ValueError("Expected a storage location slug (1-100 letters, digits or hyphens)")
    return slug


def _session_request(slug: str | UUID, access: Access) -> CreateStorageAccessSessionRequest:
    if access not in ("read", "read_write"):
        raise ValueError("access must be 'read' or 'read_write'")
    permission = StorageAccessPermission.READ if access == "read" else StorageAccessPermission.READ_WRITE
    if isinstance(slug, UUID):
        return CreateStorageAccessSessionRequest(id=must_uuid_to_uuid_message(slug), access=permission)
    return CreateStorageAccessSessionRequest(slug=_validated_slug(slug), access=permission)


def _renewal_request(
    session: StorageAccessSession, request: CreateStorageAccessSessionRequest
) -> CreateStorageAccessSessionRequest:
    location_id = must_uuid_to_uuid_message(uuid_message_to_uuid(session.storage_location_id))
    if request.id is not None and request.id != location_id:
        raise ValueError("storage session returned a different location ID")
    return CreateStorageAccessSessionRequest(id=location_id, access=request.access)


def _auth(url: str | None, token: str | None) -> tuple[str, str | None]:
    return (
        url or os.getenv("TILEBOX_API_URL") or "https://api.tilebox.com",
        (token if token is not None else os.getenv("TILEBOX_API_KEY")) or None,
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
        connection = Connection(*_auth(url, token), transport=transport, interceptors=interceptors)
        self._service = connection.client(StorageLocationServiceClientSync)

    def locations(self) -> list[StorageLocation]:
        """List the saved storage locations visible to the caller."""
        response = self._service.list_storage_locations(Empty())
        return [StorageLocation.from_message(item) for item in response.locations]

    def location(self, slug: str | UUID) -> StorageLocation:
        """Find a location by slug, or by the UUID from a storage event."""
        return StorageLocation.from_message(self._service.get_storage_location(_lookup(slug)))

    def list_events(
        self, slug: str, *, limit: int = 100, starting_after: StorageSubscriptionEvent | UUID | None = None
    ) -> list[StorageSubscriptionEvent]:
        """List up to `limit` events (1-100), newest first. Pass the last event or its ID to continue."""
        response = self._service.list_storage_subscription_events(_events_request(slug, limit, starting_after))
        return [StorageSubscriptionEvent.from_message(event) for event in response.events]

    def open_obstore(self, slug: str | UUID, *, access: Access = "read") -> ObjectStore:
        """Open the registered bucket, container or directory with its configured access."""
        from tilebox.storage._location_stores import session_store  # noqa: PLC0415

        create_session = self._service.create_storage_access_session
        request = _session_request(slug, access)
        session = create_session(request)
        return session_store(session, partial(create_session, _renewal_request(session, request)))

    def close(self) -> None:
        """Retained for compatibility. The process owns the HTTP pool."""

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
        connection = AsyncConnection(*_auth(url, token), transport=transport, interceptors=interceptors)
        self._service = connection.client(StorageLocationServiceClient)

    async def locations(self) -> list[StorageLocation]:
        """List the saved storage locations visible to the caller."""
        result = await self._service.list_storage_locations(Empty())
        return [StorageLocation.from_message(item) for item in result.locations]

    async def location(self, slug: str | UUID) -> StorageLocation:
        """Find a location by slug, or by the UUID from a storage event."""
        return StorageLocation.from_message(await self._service.get_storage_location(_lookup(slug)))

    async def list_events(
        self, slug: str, *, limit: int = 100, starting_after: StorageSubscriptionEvent | UUID | None = None
    ) -> list[StorageSubscriptionEvent]:
        """List up to `limit` events (1-100), newest first. Pass the last event or its ID to continue."""
        response = await self._service.list_storage_subscription_events(_events_request(slug, limit, starting_after))
        return [StorageSubscriptionEvent.from_message(event) for event in response.events]

    async def open_obstore(self, slug: str | UUID, *, access: Access = "read") -> ObjectStore:
        """Open the registered bucket, container or directory with its configured access."""
        from tilebox.storage._location_stores import session_store  # noqa: PLC0415

        create_session = self._service.create_storage_access_session
        request = _session_request(slug, access)
        session = await create_session(request)
        return session_store(session, partial(create_session, _renewal_request(session, request)))

    async def close(self) -> None:
        """Retained for compatibility. The process owns the HTTP pool."""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()
