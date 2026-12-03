from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Thread
from uuid import UUID
from wsgiref.simple_server import make_server

import obstore
import pytest
from connectrpc.request import RequestContext
from obstore.store import S3Store
from protobuf.wkt import Empty

from _tilebox.time import datetime_to_timestamp
from _tilebox.uuid import must_uuid_to_uuid_message
from _tilebox.workflows.v1 import storage_access_pb as access
from _tilebox.workflows.v1 import storage_location_pb as locations
from tilebox.query import Pagination
from tilebox.storage import Client, StorageEventType
from tilebox.storage.aio import Client as AsyncClient
from tilebox.storage.v1.storage_location_connect import (
    StorageLocationServiceSync,
    StorageLocationServiceWSGIApplication,
)

# The API permits a UUID-shaped slug. Only a UUID object selects the ID field.
_ID = UUID("a43ffe65-39e9-47ec-b9d6-74eaa2d85b76")
_MANAGED_ID = UUID("65b64156-7e3f-43b4-9833-b527e17415f0")


@pytest.fixture
def location_service(  # noqa: C901 -- test RPC handlers
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[list[object]]:
    requests: list[object] = []

    def location(name: str) -> locations.StorageLocation:
        return locations.StorageLocation(
            id=must_uuid_to_uuid_message(_ID if name == "trigger" else UUID(int=17)),
            slug=str(_ID) if name == "slug" else "trigger-bucket",
            name=name,
            reference=locations.StorageLocationReference(
                type=locations.StorageType.LOCAL,
                local=locations.LocalReference(path=str(tmp_path / name)),
                default_prefix="scenes/raw/" if name == "trigger" else "",
            ),
        )

    class Service(StorageLocationServiceSync):
        def list_storage_subscription_events(
            self, request: locations.ListStorageSubscriptionEventsRequest, _ctx: RequestContext, /
        ) -> locations.StorageSubscriptionEvents:
            assert request.storage_location_slug == "scene-archive"
            page = Pagination.from_message(request.page)
            if page.starting_after is not None:
                assert page == Pagination(1, _ID)
                return locations.StorageSubscriptionEvents()
            assert page == Pagination(100)
            return locations.StorageSubscriptionEvents(
                events=[
                    locations.StorageSubscriptionEvent(
                        id=must_uuid_to_uuid_message(_ID),
                        object_key="scene/raw",
                        type=locations.StorageEventType.CREATED,
                        storage_subscription_id=must_uuid_to_uuid_message(UUID(int=1)),
                    )
                ],
            )

        def list_storage_locations(self, request: Empty, ctx: RequestContext, /) -> locations.StorageLocations:
            requests.append(request)
            assert ctx.request_headers["authorization"] == "Bearer runner-token"
            return locations.StorageLocations(locations=[location("slug"), location("trigger")])

        def get_storage_location(
            self, request: locations.GetStorageLocationRequest, _ctx: RequestContext, /
        ) -> locations.StorageLocation:
            requests.append(request)
            if request.slug == str(_ID) and request.id is None:
                return location("slug")
            assert not request.has_field("slug")
            assert request.id is not None
            assert request.id.uuid == _ID.bytes
            return location("trigger")

        def create_storage_access_session(
            self, request: access.CreateStorageAccessSessionRequest, _ctx: RequestContext, /
        ) -> access.StorageAccessSession:
            requests.append(request)
            if request.slug in {"ambient", "anonymous"}:
                mode = (
                    access.StorageCredentialMode.CLIENT_MANAGED
                    if request.slug == "ambient"
                    else access.StorageCredentialMode.ANONYMOUS
                )
                return access.StorageAccessSession(
                    storage_location_id=must_uuid_to_uuid_message(_ID),
                    s3=access.StorageS3Connection(
                        credential_mode=mode,
                        endpoint="https://storage.example.test",
                        bucket="images",
                        region="us-east-1",
                        requester_pays=True,
                    ),
                )
            if request.slug == "managed" or (request.id is not None and request.id.uuid == _MANAGED_ID.bytes):
                initial = request.slug == "managed"
                return access.StorageAccessSession(
                    storage_location_id=must_uuid_to_uuid_message(_MANAGED_ID),
                    expires_at=datetime_to_timestamp(datetime.now(UTC) + timedelta(minutes=-1 if initial else 60)),
                    s3=access.StorageS3Connection(
                        credential_mode=access.StorageCredentialMode.TILEBOX_MANAGED,
                        endpoint="https://storage.example.test",
                        bucket="images",
                        region="us-east-1",
                        access_key_id="seed" if initial else "renewed",
                        session_token="temporary",  # noqa: S106
                        secret_access_key="fixture",  # noqa: S106 -- synthetic session, no AWS requests
                        requester_pays=True,
                    ),
                )
            if request.slug == str(_ID) and request.id is None:
                assert request.access == access.StorageAccessPermission.READ_WRITE
                name = "slug"
            else:
                assert not request.has_field("slug")
                assert request.id is not None
                assert request.id.uuid == _ID.bytes
                assert request.access == access.StorageAccessPermission.READ
                name = "trigger"
            return access.StorageAccessSession(
                storage_location_id=must_uuid_to_uuid_message(_ID if name == "trigger" else UUID(int=17)),
                local=access.StorageLocalConnection(path=str(tmp_path / name)),
            )

    for name in ("slug", "trigger"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "test.txt").write_text(name)
    with make_server("127.0.0.1", 0, StorageLocationServiceWSGIApplication(Service())) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        monkeypatch.setenv("TILEBOX_API_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("TILEBOX_API_KEY", "runner-token")
        try:
            yield requests
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.usefixtures("location_service")
@pytest.mark.asyncio
async def test_list_events_by_slug() -> None:
    client = Client(transport="http1")
    aio = AsyncClient(transport="http1")
    events = client.list_events("scene-archive")
    assert events[0].type is StorageEventType.CREATED
    assert [(e.id, e.object_key, e.event_time) for e in events] == [(_ID, "scene/raw", None)]
    assert await aio.list_events("scene-archive") == events
    for cursor in (events[-1], events[-1].id):
        assert client.list_events("scene-archive", limit=1, starting_after=cursor) == []
        assert await aio.list_events("scene-archive", limit=1, starting_after=cursor) == []
    for limit in (0, 101):
        with pytest.raises(ValueError, match="limit"):
            client.list_events("scene-archive", limit=limit)


@pytest.mark.usefixtures("location_service")
def test_sync_location_session(tmp_path: Path) -> None:
    client = Client(transport="http1")
    assert [(item.name, item.default_prefix) for item in client.locations()] == [
        ("slug", ""),
        ("trigger", "scenes/raw/"),
    ]
    assert client.location(str(_ID)).slug == str(_ID)
    assert client.location(str(_ID)).id == UUID(int=17)
    bucket = client.open_obstore("ambient")
    assert isinstance(bucket, S3Store)
    assert bucket.config["request_payer"] == "true"
    with pytest.raises(ValueError, match="anonymous"):
        client.open_obstore("anonymous")
    trigger = client.location(_ID)
    assert (trigger.slug, trigger.default_prefix) == ("trigger-bucket", "scenes/raw/")
    store = client.open_obstore(str(_ID), write=True)
    assert client.read_bytes(_ID, "test.txt") == b"trigger"
    obstore.put(store, "written.txt", b"result")
    assert (tmp_path / "slug" / "written.txt").read_bytes() == b"result"


@pytest.mark.asyncio
@pytest.mark.usefixtures("location_service")
async def test_async_location_session(tmp_path: Path) -> None:
    client = AsyncClient(transport="http1")
    assert [(item.name, item.default_prefix) for item in await client.locations()] == [
        ("slug", ""),
        ("trigger", "scenes/raw/"),
    ]
    trigger = await client.location(_ID)
    assert (trigger.slug, trigger.default_prefix) == ("trigger-bucket", "scenes/raw/")
    assert (await client.location(_ID)).id == _ID
    store = await client.open_obstore(str(_ID), write=True)
    assert await client.download(_ID, "test.txt", tmp_path / "download") == tmp_path / "download"
    await obstore.put_async(store, "written.txt", b"result")
    assert (tmp_path / "slug" / "written.txt").read_bytes() == b"result"
    assert (tmp_path / "download").read_bytes() == b"trigger"


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize(
    ("write", "permission"),
    [
        (None, access.StorageAccessPermission.UNSPECIFIED),
        (False, access.StorageAccessPermission.READ),
        (True, access.StorageAccessPermission.READ_WRITE),
    ],
)
async def test_open_by_slug_renews_by_id_and_caches_credentials(
    location_service: list[object],
    *,
    asynchronous: bool,
    write: bool | None,
    permission: access.StorageAccessPermission,
) -> None:
    initial = access.CreateStorageAccessSessionRequest(slug="managed", access=permission)
    renewal = access.CreateStorageAccessSessionRequest(id=must_uuid_to_uuid_message(_MANAGED_ID), access=permission)
    lifetime = timedelta(seconds=1)
    if asynchronous:
        aio = AsyncClient(transport="http1")
        store = await aio.open_obstore("managed", write=write)
        assert isinstance(store, S3Store)
        assert "X-Amz-Credential=seed%2F" in await obstore.sign_async(store, "GET", "key", lifetime)
        assert location_service == [initial]
        for _ in range(2):
            assert "X-Amz-Credential=renewed%2F" in await obstore.sign_async(store, "GET", "key", lifetime)
    else:
        client = Client(transport="http1")
        store = client.open_obstore("managed", write=write)
        assert isinstance(store, S3Store)
        assert "X-Amz-Credential=seed%2F" in obstore.sign(store, "GET", "key", lifetime)
        assert location_service == [initial]
        for _ in range(2):
            assert "X-Amz-Credential=renewed%2F" in obstore.sign(store, "GET", "key", lifetime)
    assert location_service == [initial, renewal]
