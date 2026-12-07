"""Tilebox storage location discovery and access sessions."""

from __future__ import annotations

import asyncio
import os
import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING, Self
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


@dataclass(frozen=True, slots=True)
class StorageLocation:
    """Metadata for a saved storage location.

    Attributes:
        id: Stable location UUID.
        slug: Name used to look up the location in the API.
        name: Display name.
        reference: Provider settings without stored credentials.
    """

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
        """Convert a Tilebox API location to its Python representation.

        Args:
            location: Storage location returned by the API.
        """
        if location.reference is None:
            raise ValueError("Storage location response has no reference")
        return cls(uuid_message_to_uuid(location.id), location.slug, location.name, location.reference)


@dataclass(frozen=True, slots=True)
class TriggeredJob:
    """A job submitted in response to a storage event.

    Attributes:
        job_id: UUID of the submitted job.
        automation_id: UUID of the automation that submitted it.
        glob_pattern: Object-key pattern that matched the event.
    """

    job_id: UUID
    automation_id: UUID
    glob_pattern: str


@dataclass(frozen=True, slots=True)
class StorageSubscriptionEvent:
    """An object event received by a storage subscription.

    Attributes:
        id: Event UUID, usable as a `list_events` cursor.
        object_key: Bucket-relative key of the affected object.
        type: Kind of storage event.
        event_time: Time reported by the provider, if available.
        received_at: Time Tilebox received the event.
        triggered_jobs: Jobs submitted in response to this event.
        storage_subscription_id: UUID of the subscription that received the event.
    """

    id: UUID
    object_key: str
    type: StorageEventType
    event_time: datetime | None
    received_at: datetime
    triggered_jobs: list[TriggeredJob]
    storage_subscription_id: UUID

    @classmethod
    def from_message(cls, event: pb.StorageSubscriptionEvent) -> Self:
        """Convert a Tilebox API event to its Python representation.

        Args:
            event: Storage subscription event returned by the API.
        """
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


def _session_request(slug: str | UUID, write: bool | None) -> CreateStorageAccessSessionRequest:
    match write:
        case None:
            permission = StorageAccessPermission.UNSPECIFIED
        case True:
            permission = StorageAccessPermission.READ_WRITE
        case False:
            permission = StorageAccessPermission.READ
        case _:
            raise TypeError("write must be True, False, or None")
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
        self._location_stores: dict[tuple[str | UUID, bool | None], ObjectStore] = {}
        self._location_stores_lock = threading.Lock()
        self._location_open_locks: dict[tuple[str | UUID, bool | None], threading.Lock] = {}

    def locations(self) -> list[StorageLocation]:
        """List the saved storage locations visible to the caller."""
        response = self._service.list_storage_locations(Empty())
        return [StorageLocation.from_message(item) for item in response.locations]

    def location(self, slug: str | UUID) -> StorageLocation:
        """Fetch metadata for a saved storage location.

        Args:
            slug: The location's slug as a string, or its ID as a UUID.
        """
        return StorageLocation.from_message(self._service.get_storage_location(_lookup(slug)))

    def list_events(
        self, slug: str, *, limit: int = 100, starting_after: StorageSubscriptionEvent | UUID | None = None
    ) -> list[StorageSubscriptionEvent]:
        """List a location's subscription events, newest first.

        Args:
            slug: The storage location's slug.
            limit: Maximum number of events to return, from 1 to 100. Defaults to 100.
            starting_after: Last event from the previous list, or its UUID. Omit to start at the newest event.
        """
        response = self._service.list_storage_subscription_events(_events_request(slug, limit, starting_after))
        return [StorageSubscriptionEvent.from_message(event) for event in response.events]

    def open_obstore(self, slug: str | UUID, *, write: bool | None = None) -> ObjectStore:
        """Open a saved storage location as an obstore store.

        Stores are cached on this client per ``(slug, write)`` and renew delegated credentials automatically.

        Args:
            slug: Saved storage location slug or UUID.
            write: ``None`` uses the backend default, ``True`` requires read-write access, and ``False`` requests
                read-only access. Only affects delegated credentials.
        """
        from tilebox.storage._location_stores import session_store  # noqa: PLC0415

        request = _session_request(slug, write)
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
            store = session_store(session, partial(create_session, _renewal_request(session, request)))
            self._location_stores[key] = store
            return store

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
        self._location_stores: dict[tuple[str | UUID, bool | None], ObjectStore] = {}
        self._location_open_locks: dict[tuple[str | UUID, bool | None], asyncio.Lock] = {}

    async def locations(self) -> list[StorageLocation]:
        """List the saved storage locations visible to the caller."""
        result = await self._service.list_storage_locations(Empty())
        return [StorageLocation.from_message(item) for item in result.locations]

    async def location(self, slug: str | UUID) -> StorageLocation:
        """Fetch metadata for a saved storage location.

        Args:
            slug: The location's slug as a string, or its ID as a UUID.
        """
        return StorageLocation.from_message(await self._service.get_storage_location(_lookup(slug)))

    async def list_events(
        self, slug: str, *, limit: int = 100, starting_after: StorageSubscriptionEvent | UUID | None = None
    ) -> list[StorageSubscriptionEvent]:
        """List a location's subscription events, newest first.

        Args:
            slug: The storage location's slug.
            limit: Maximum number of events to return, from 1 to 100. Defaults to 100.
            starting_after: Last event from the previous list, or its UUID. Omit to start at the newest event.
        """
        response = await self._service.list_storage_subscription_events(_events_request(slug, limit, starting_after))
        return [StorageSubscriptionEvent.from_message(event) for event in response.events]

    async def open_obstore(self, slug: str | UUID, *, write: bool | None = None) -> ObjectStore:
        """Open a saved storage location as an obstore store.

        Stores are cached on this client per ``(slug, write)`` and renew delegated credentials automatically.

        Args:
            slug: Saved storage location slug or UUID.
            write: ``None`` uses the backend default, ``True`` requires read-write access, and ``False`` requests
                read-only access. Only affects delegated credentials.
        """
        from tilebox.storage._location_stores import session_store  # noqa: PLC0415

        request = _session_request(slug, write)
        key = (slug, write)
        if (cached := self._location_stores.get(key)) is not None:
            return cached
        key_lock = self._location_open_locks.setdefault(key, asyncio.Lock())
        async with key_lock:
            if (cached := self._location_stores.get(key)) is not None:
                return cached
            create_session = self._service.create_storage_access_session
            session = await create_session(request)
            store = session_store(session, partial(create_session, _renewal_request(session, request)))
            self._location_stores[key] = store
            return store

    async def close(self) -> None:
        """Retained for compatibility. The process owns the HTTP pool."""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()
