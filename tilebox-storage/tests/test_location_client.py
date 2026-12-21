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
from tilebox.query import Pagination
from tilebox.storage import Client, StorageEventType
from tilebox.storage.aio import Client as AsyncClient
from tilebox.storage.proto.workflows.v1 import storage_access_pb as access
from tilebox.storage.proto.workflows.v1 import storage_location_pb as locations
from tilebox.storage.proto.workflows.v1.storage_location_connect import (
    StorageLocationServiceSync,
    StorageLocationServiceWSGIApplication,
)

# The API permits a UUID-shaped slug. Only a UUID object selects the ID field.
_ID = UUID("a43ffe65-39e9-47ec-b9d6-74eaa2d85b76")
_MANAGED_ID = UUID("65b64156-7e3f-43b4-9833-b527e17415f0")
_HOSTED_ID = UUID("91a8540e-c3f5-4c87-9e6a-f88f2740a6d1")
_DEFAULT_ID = UUID("01900000-0000-7000-8000-000000000001")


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
                    storage_location_id=must_uuid_to_uuid_message(UUID(int=99)),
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
            if request.slug == "trigger-bucket" and request.id is None:
                assert request.access in {
                    access.StorageAccessPermission.READ,
                    access.StorageAccessPermission.READ_WRITE,
                }
                name = "trigger"
            elif request.slug == "default" and request.id is None:
                name = "default"
            elif request.slug == str(_ID) and request.id is None:
                assert request.access in {
                    access.StorageAccessPermission.READ,
                    access.StorageAccessPermission.READ_WRITE,
                }
                name = "slug"
            else:
                assert not request.has_field("slug")
                assert request.id is not None
                assert request.id.uuid == _ID.bytes
                assert request.access in {
                    access.StorageAccessPermission.READ,
                    access.StorageAccessPermission.READ_WRITE,
                }
                name = "trigger"
            loc_id = _ID if name == "trigger" else (_DEFAULT_ID if name == "default" else UUID(int=17))
            return access.StorageAccessSession(
                storage_location_id=must_uuid_to_uuid_message(loc_id),
                local=access.StorageLocalConnection(path=str(tmp_path / name)),
            )

        def create_storage_location(
            self, request: locations.CreateStorageLocationRequest, _ctx: RequestContext, /
        ) -> locations.StorageLocation:
            requests.append(request)
            assert request.reference is not None
            assert request.reference.type == locations.StorageType.TILEBOX_HOSTED
            hosted = request.reference.tilebox_hosted_bucket
            assert hosted is not None
            region = (
                hosted.region
                if hosted.region != locations.TileboxHostedStorageRegion.UNSPECIFIED
                else locations.TileboxHostedStorageRegion.EU_CENTRAL
            )
            return locations.StorageLocation(
                id=must_uuid_to_uuid_message(_HOSTED_ID),
                slug=request.slug,
                name=request.name,
                reference=locations.StorageLocationReference(
                    type=locations.StorageType.TILEBOX_HOSTED,
                    default_prefix=request.reference.default_prefix,
                    tilebox_hosted_bucket=locations.TileboxHostedBucketReference(
                        bucket=f"tbx-test-{request.slug}",
                        region=region,
                        lifecycle_rules=hosted.lifecycle_rules,
                    ),
                ),
            )

        def update_storage_location(
            self, request: locations.UpdateStorageLocationRequest, _ctx: RequestContext, /
        ) -> locations.StorageLocation:
            requests.append(request)
            ref = request.reference
            hosted = ref.tilebox_hosted_bucket if ref is not None else None
            return locations.StorageLocation(
                id=must_uuid_to_uuid_message(_HOSTED_ID),
                slug=request.slug,
                name=request.name if request.has_field("name") else "Existing Name",
                reference=locations.StorageLocationReference(
                    type=locations.StorageType.TILEBOX_HOSTED,
                    default_prefix=ref.default_prefix if ref is not None and ref.has_field("default_prefix") else "",
                    tilebox_hosted_bucket=locations.TileboxHostedBucketReference(
                        bucket=f"tbx-test-{request.slug}",
                        region=locations.TileboxHostedStorageRegion.EU_CENTRAL,
                        lifecycle_rules=hosted.lifecycle_rules if hosted is not None else None,
                    ),
                ),
            )

        def delete_storage_location(
            self, request: locations.DeleteStorageLocationRequest, _ctx: RequestContext, /
        ) -> Empty:
            requests.append(request)
            return Empty()

        def create_storage_object_url(
            self, request: locations.CreateStorageObjectURLRequest, _ctx: RequestContext, /
        ) -> locations.CreateStorageObjectURLResponse:
            requests.append(request)
            assert request.download is False
            if request.has_field("slug") and request.slug == "anonymous":
                return locations.CreateStorageObjectURLResponse(
                    url=f"https://public.example.test/{request.object_key}",
                )
            if request.has_field("slug"):
                target = request.slug
            else:
                assert request.id is not None
                target = str(UUID(bytes=request.id.uuid))
            return locations.CreateStorageObjectURLResponse(
                url=f"https://signed.example.test/{target}/{request.object_key}?sig=ok",
                expires_at=datetime_to_timestamp(datetime(2026, 12, 21, 12, 0, tzinfo=UTC)),
            )

    for name in ("slug", "trigger", "default"):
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
    for bad_slug in ("", "tbx://scene-archive", "bad/slug"):
        with pytest.raises(ValueError, match="slug"):
            client.list_events(bad_slug)
        with pytest.raises(ValueError, match="slug"):
            await aio.list_events(bad_slug)


@pytest.mark.usefixtures("location_service")
def test_sync_location_session(tmp_path: Path) -> None:
    client = Client(transport="http1")
    assert [(item.name, item.default_prefix) for item in client.list_locations()] == [
        ("slug", ""),
        ("trigger", "scenes/raw/"),
    ]
    assert client.get_location_info(str(_ID)).slug == str(_ID)
    assert client.get_location_info(str(_ID)).id == UUID(int=17)
    bucket = client.open_obstore("tbx://ambient")
    assert isinstance(bucket, S3Store)
    assert bucket.config["request_payer"] == "true"
    with pytest.raises(ValueError, match="anonymous"):
        client["anonymous"].open_obstore()
    trigger = client.get_location_info(_ID)
    assert (trigger.slug, trigger.default_prefix) == ("trigger-bucket", "scenes/raw/")
    store = client[str(_ID)].open_obstore(write=True)
    assert client[_ID].read_bytes("test.txt") == b"trigger"
    assert client.read_bytes("tbx://trigger-bucket/test.txt") == b"trigger"
    obstore.put(store, "written.txt", b"result")
    assert (tmp_path / "slug" / "written.txt").read_bytes() == b"result"


@pytest.mark.asyncio
@pytest.mark.usefixtures("location_service")
async def test_async_location_session(tmp_path: Path) -> None:
    client = AsyncClient(transport="http1")
    assert [(item.name, item.default_prefix) for item in await client.list_locations()] == [
        ("slug", ""),
        ("trigger", "scenes/raw/"),
    ]
    trigger = await client.get_location_info(_ID)
    assert (trigger.slug, trigger.default_prefix) == ("trigger-bucket", "scenes/raw/")
    assert (await client.get_location_info(_ID)).id == _ID
    store = await client[str(_ID)].open_obstore(write=True)
    assert await client[_ID].download("test.txt", tmp_path / "download") == tmp_path / "download"
    assert await client.read_bytes("tbx://trigger-bucket/test.txt") == b"trigger"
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
        store = await aio["managed"].open_obstore(write=write)
        assert isinstance(store, S3Store)
        assert "X-Amz-Credential=seed%2F" in await obstore.sign_async(store, "GET", "key", lifetime)
        assert location_service == [initial]
        for _ in range(2):
            assert "X-Amz-Credential=renewed%2F" in await obstore.sign_async(store, "GET", "key", lifetime)
    else:
        client = Client(transport="http1")
        store = client["managed"].open_obstore(write=write)
        assert isinstance(store, S3Store)
        assert "X-Amz-Credential=seed%2F" in obstore.sign(store, "GET", "key", lifetime)
        assert location_service == [initial]
        for _ in range(2):
            assert "X-Amz-Credential=renewed%2F" in obstore.sign(store, "GET", "key", lifetime)
    assert location_service == [initial, renewal]


def test_sync_write_bytes_and_upload(
    location_service: list[object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from obstore.exceptions import AlreadyExistsError  # noqa: PLC0415
    from obstore.store import MemoryStore  # noqa: PLC0415

    source_file = tmp_path / "source.webp"
    source_file.write_bytes(b"webp-payload")
    client = Client(transport="http1")
    loc = client[str(_ID)]

    # LocalStore ignores Content-Type instead of raising NotImplementedError.
    uri = loc.write_bytes("out/frame.webp", memoryview(b"v1"), content_type="image/webp")
    assert uri == f"tbx://{_ID}/out/frame.webp"
    assert (tmp_path / "slug" / "out" / "frame.webp").read_bytes() == b"v1"

    uri2 = client.write_bytes(f"tbx://{_ID}/out/frame.webp", bytearray(b"v2"))
    assert uri2 == f"tbx://{_ID}/out/frame.webp"
    assert (tmp_path / "slug" / "out" / "frame.webp").read_bytes() == b"v2"

    with pytest.raises(AlreadyExistsError):
        loc.write_bytes("out/frame.webp", b"v3", overwrite=False)

    upload_uri = loc.upload("out/uploaded.webp", source_file, content_type="image/webp")
    assert upload_uri == f"tbx://{_ID}/out/uploaded.webp"
    assert (tmp_path / "slug" / "out" / "uploaded.webp").read_bytes() == b"webp-payload"

    with pytest.raises(AlreadyExistsError):
        client.upload(f"tbx://{_ID}/out/uploaded.webp", str(source_file), overwrite=False)

    # Writing through a UUID handle resolves and caches its slug to build the returned tbx:// URI,
    # and reading back by that URI works on the same handle without extra session RPCs.
    uuid_uri = client[_ID].write_bytes("uuid-out.txt", b"by-uuid")
    assert uuid_uri == "tbx://trigger-bucket/uuid-out.txt"
    assert (tmp_path / "trigger" / "uuid-out.txt").read_bytes() == b"by-uuid"
    calls_before_read = len(location_service)
    assert client[_ID].read_bytes(uuid_uri) == b"by-uuid"
    assert len(location_service) == calls_before_read

    # Matching tbx:// URI works on write_bytes/read_bytes; mismatched location or non-tbx URI fails.
    assert loc.read_bytes(uri) == b"v2"
    assert loc.write_bytes(uri, b"v2b") == uri
    assert loc.read_bytes("out/frame.webp") == b"v2b"

    with pytest.raises(ValueError, match="bucket-relative"):
        loc.write_bytes("/abs/key", b"x")
    with pytest.raises(ValueError, match="bucket-relative"):
        loc.upload("../escape", source_file)
    with pytest.raises(ValueError, match="does not match"):
        loc.write_bytes("tbx://other-location/out/frame.webp", b"x")
    with pytest.raises(ValueError, match="not a URI"):
        loc.write_bytes("s3://bucket/out/frame.webp", b"x")

    assert all(
        not (
            isinstance(req, access.CreateStorageAccessSessionRequest)
            and req.access == access.StorageAccessPermission.READ
        )
        for req in location_service
    )

    memory = MemoryStore()

    def fake_open_sync(location: str | UUID, *, write: bool | None = None) -> MemoryStore:
        assert location == "results"
        assert write is True
        return memory

    monkeypatch.setattr(client, "_open_location_obstore", fake_open_sync)
    assert client["results"].write_bytes("a/b.png", b"png", content_type="image/png") == "tbx://results/a/b.png"
    result = obstore.get(memory, "a/b.png")
    assert bytes(result.bytes()) == b"png"
    assert result.attributes["Content-Type"] == "image/png"

    assert client.upload("tbx://results/a/c.webp", source_file, content_type="image/webp") == "tbx://results/a/c.webp"
    uploaded = obstore.get(memory, "a/c.webp")
    assert bytes(uploaded.bytes()) == b"webp-payload"
    assert uploaded.attributes["Content-Type"] == "image/webp"


@pytest.mark.asyncio
async def test_async_write_bytes_and_upload(
    location_service: list[object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from obstore.exceptions import AlreadyExistsError  # noqa: PLC0415
    from obstore.store import MemoryStore  # noqa: PLC0415

    source_file = tmp_path / "source.webp"
    source_file.write_bytes(b"webp-payload")
    client = AsyncClient(transport="http1")
    loc = client[str(_ID)]

    uri = await loc.write_bytes("out/frame.webp", memoryview(b"v1"), content_type="image/webp")
    assert uri == f"tbx://{_ID}/out/frame.webp"
    assert (tmp_path / "slug" / "out" / "frame.webp").read_bytes() == b"v1"

    uri2 = await client.write_bytes(f"tbx://{_ID}/out/frame.webp", bytearray(b"v2"))
    assert uri2 == f"tbx://{_ID}/out/frame.webp"
    assert (tmp_path / "slug" / "out" / "frame.webp").read_bytes() == b"v2"

    with pytest.raises(AlreadyExistsError):
        await loc.write_bytes("out/frame.webp", b"v3", overwrite=False)

    upload_uri = await loc.upload("out/uploaded.webp", source_file, content_type="image/webp")
    assert upload_uri == f"tbx://{_ID}/out/uploaded.webp"
    assert (tmp_path / "slug" / "out" / "uploaded.webp").read_bytes() == b"webp-payload"

    with pytest.raises(AlreadyExistsError):
        await client.upload(f"tbx://{_ID}/out/uploaded.webp", str(source_file), overwrite=False)

    # AsyncLocationStorage.uri() rejects unresolved UUIDs until the slug has been fetched.
    with pytest.raises(ValueError, match="unresolved location UUID"):
        client[_ID].uri("uuid-out.txt")
    uuid_uri = await client[_ID].write_bytes("uuid-out.txt", b"by-uuid")
    assert uuid_uri == "tbx://trigger-bucket/uuid-out.txt"
    assert client[_ID].uri("uuid-out.txt") == "tbx://trigger-bucket/uuid-out.txt"
    assert await client[_ID].read_bytes(uuid_uri) == b"by-uuid"

    assert await loc.read_bytes(uri) == b"v2"
    assert await loc.write_bytes(uri, b"v2b") == uri
    assert await loc.read_bytes("out/frame.webp") == b"v2b"

    with pytest.raises(ValueError, match="bucket-relative"):
        await loc.write_bytes("/abs/key", b"x")
    with pytest.raises(ValueError, match="bucket-relative"):
        await loc.upload("../escape", source_file)
    with pytest.raises(ValueError, match="does not match"):
        await loc.write_bytes("tbx://other-location/out/frame.webp", b"x")
    with pytest.raises(ValueError, match="not a URI"):
        await loc.write_bytes("s3://bucket/out/frame.webp", b"x")

    assert all(
        not (
            isinstance(req, access.CreateStorageAccessSessionRequest)
            and req.access == access.StorageAccessPermission.READ
        )
        for req in location_service
    )

    memory = MemoryStore()

    async def fake_open(location: str | UUID, *, write: bool | None = None) -> MemoryStore:
        assert location == "results"
        assert write is True
        return memory

    monkeypatch.setattr(client, "_open_location_obstore", fake_open)
    assert await client["results"].write_bytes("a/b.png", b"png", content_type="image/png") == "tbx://results/a/b.png"
    result = await obstore.get_async(memory, "a/b.png")
    assert bytes(await result.bytes_async()) == b"png"
    assert result.attributes["Content-Type"] == "image/png"

    assert (
        await client.upload("tbx://results/a/c.webp", source_file, content_type="image/webp")
        == "tbx://results/a/c.webp"
    )
    uploaded = await obstore.get_async(memory, "a/c.webp")
    assert bytes(await uploaded.bytes_async()) == b"webp-payload"
    assert uploaded.attributes["Content-Type"] == "image/webp"


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_open_obstore_caches_by_location_and_write(
    location_service: list[object],
    *,
    asynchronous: bool,
) -> None:
    import asyncio  # noqa: PLC0415
    from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415

    if asynchronous:
        client = AsyncClient(transport="http1")
        s1, s2 = await asyncio.gather(
            client["managed"].open_obstore(write=True),
            client.open_obstore("tbx://managed", write=True),
        )
        assert s1 is s2
        assert len(location_service) == 1

        # Different write permissions and UUID-vs-slug keys stay separate.
        read_only = await client["managed"].open_obstore(write=False)
        by_uuid = await client[_ID].open_obstore(write=False)
        by_slug = await client[str(_ID)].open_obstore(write=True)
        assert read_only is not s1
        assert by_uuid is not by_slug
        assert len(location_service) == 4
    else:
        client = Client(transport="http1")
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(client["managed"].open_obstore, write=True)
            f2 = pool.submit(client.open_obstore, "tbx://managed", write=True)
            s1, s2 = f1.result(), f2.result()
        assert s1 is s2
        assert len(location_service) == 1

        read_only = client["managed"].open_obstore(write=False)
        by_uuid = client[_ID].open_obstore(write=False)
        by_slug = client[str(_ID)].open_obstore(write=True)
        assert read_only is not s1
        assert by_uuid is not by_slug
        assert len(location_service) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_tbx_asset_shares_session_cache_with_open_obstore(
    location_service: list[object],
    tmp_path: Path,
    *,
    asynchronous: bool,
) -> None:
    from tilebox.datasets.assets import Asset  # noqa: PLC0415

    asset = Asset(key="doc", primary="tbx://trigger-bucket/test.txt")
    download_dst = tmp_path / "downloaded.txt"

    if asynchronous:
        client = AsyncClient(transport="http1")
        resolved = await client.assets.resolve(asset)
        assert resolved.store is await client["trigger-bucket"].open_obstore(write=False)
        assert resolved.store is await client.open_obstore("tbx://trigger-bucket", write=False)
        assert await client.assets.read_bytes(asset) == b"trigger"
        assert await client.assets.download(asset, download_dst) == download_dst
    else:
        client = Client(transport="http1")
        resolved = client.assets.resolve(asset)
        assert resolved.store is client["trigger-bucket"].open_obstore(write=False)
        assert resolved.store is client.open_obstore("tbx://trigger-bucket", write=False)
        assert client.assets.read_bytes(asset) == b"trigger"
        assert client.assets.download(asset, download_dst) == download_dst

    assert download_dst.read_bytes() == b"trigger"
    assert location_service == [
        access.CreateStorageAccessSessionRequest(slug="trigger-bucket", access=access.StorageAccessPermission.READ)
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("location_service")
async def test_dir_prefix_scoping_and_prefixed_open_obstore(tmp_path: Path) -> None:
    from obstore.store import LocalStore, MemoryStore  # noqa: PLC0415

    sync_client = Client(transport="http1")
    job_dir = sync_client[str(_ID)].dir("jobs/20261218").dir("abc123")
    assert job_dir.location == str(_ID)
    assert job_dir.prefix == "jobs/20261218/abc123"
    assert job_dir.uri("ndvi.tif") == f"tbx://{_ID}/jobs/20261218/abc123/ndvi.tif"

    written = job_dir.write_bytes("tiles/01.bin", b"tile-1")
    assert written == f"tbx://{_ID}/jobs/20261218/abc123/tiles/01.bin"
    assert job_dir.read_bytes("tiles/01.bin") == b"tile-1"
    assert job_dir.read_bytes(written) == b"tile-1"
    assert job_dir.uri(written) == written
    assert sync_client.read_bytes(written) == b"tile-1"

    # Prefixed handles reject URIs outside their prefix (including sibling prefixes and the prefix itself).
    with pytest.raises(ValueError, match="outside prefix"):
        job_dir.read_bytes(f"tbx://{_ID}/jobs/20261218/other/tiles/01.bin")
    with pytest.raises(ValueError, match="outside prefix"):
        job_dir.read_bytes(f"tbx://{_ID}/jobs/20261218/abc123")
    with pytest.raises(ValueError, match="does not match"):
        job_dir.read_bytes("tbx://other-bucket/jobs/20261218/abc123/tiles/01.bin")

    # Prefixed open_obstore on LocalStore reads/writes relative to the prefix.
    scoped_store = job_dir.open_obstore(write=True)
    assert isinstance(scoped_store, LocalStore)
    assert bytes(obstore.get(scoped_store, "tiles/01.bin").bytes()) == b"tile-1"
    obstore.put(scoped_store, "zarr/zmetadata", b"{}")
    assert (tmp_path / "slug" / "jobs" / "20261218" / "abc123" / "zarr" / "zmetadata").read_bytes() == b"{}"

    # Client.open_obstore("tbx://<slug>/<prefix>") opens the same prefix-scoped store.
    uri_scoped = sync_client.open_obstore(f"tbx://{_ID}/jobs/20261218/abc123", write=True)
    assert bytes(obstore.get(uri_scoped, "zarr/zmetadata").bytes()) == b"{}"

    # Prefixed open_obstore on S3Store preserves bucket, credentials, and joins prefix.
    s3_prefixed = sync_client["managed"].dir("runs/r1").open_obstore(write=True)
    assert isinstance(s3_prefixed, S3Store)
    assert s3_prefixed.prefix == "runs/r1"

    # Async parity.
    aio_client = AsyncClient(transport="http1")
    aio_dir = aio_client[str(_ID)].dir("jobs/20261218/abc123")
    assert await aio_dir.read_bytes("tiles/01.bin") == b"tile-1"
    assert await aio_dir.read_bytes(written) == b"tile-1"
    assert aio_dir.uri(written) == written
    with pytest.raises(ValueError, match="outside prefix"):
        await aio_dir.read_bytes(f"tbx://{_ID}/jobs/20261218/other/tiles/01.bin")
    aio_scoped = await aio_client.open_obstore(f"tbx://{_ID}/jobs/20261218/abc123", write=False)
    assert bytes(await (await obstore.get_async(aio_scoped, "zarr/zmetadata")).bytes_async()) == b"{}"

    # MemoryStore does not support prefix-scoped open_obstore.
    sync_client._location_stores[("mem", True)] = MemoryStore()
    with pytest.raises(TypeError, match="Prefix-scoped open_obstore is not supported"):
        sync_client["mem"].dir("sub").open_obstore(write=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_uuid_relative_read_skips_slug_lookup_and_write_reuses_session_for_reads(
    location_service: list[object],
    *,
    asynchronous: bool,
) -> None:
    if asynchronous:
        client = AsyncClient(transport="http1")
        # Relative read on UUID does not call GetStorageLocation.
        assert await client[_ID].read_bytes("test.txt") == b"trigger"
        assert location_service == [
            access.CreateStorageAccessSessionRequest(
                id=must_uuid_to_uuid_message(_ID), access=access.StorageAccessPermission.READ
            )
        ]
        # Passing a tbx:// URI resolves the UUID's slug once and caches it.
        assert await client[_ID].read_bytes("tbx://trigger-bucket/test.txt") == b"trigger"
        assert await client[_ID].read_bytes("tbx://trigger-bucket/test.txt") == b"trigger"
        assert len([r for r in location_service if isinstance(r, locations.GetStorageLocationRequest)]) == 1
        with pytest.raises(ValueError, match="does not match"):
            await client[_ID].read_bytes("tbx://other-bucket/test.txt")

        # Write-first followed by read reuses the cached READ_WRITE session instead of opening a READ one.
        location_service.clear()
        written_uri = await client[str(_ID)].write_bytes("reuse.txt", b"ok")
        assert await client[str(_ID)].read_bytes("reuse.txt") == b"ok"
        assert await client.read_bytes(written_uri) == b"ok"
        assert location_service == [
            access.CreateStorageAccessSessionRequest(slug=str(_ID), access=access.StorageAccessPermission.READ_WRITE)
        ]
    else:
        client = Client(transport="http1")
        assert client[_ID].read_bytes("test.txt") == b"trigger"
        assert location_service == [
            access.CreateStorageAccessSessionRequest(
                id=must_uuid_to_uuid_message(_ID), access=access.StorageAccessPermission.READ
            )
        ]
        assert client[_ID].read_bytes("tbx://trigger-bucket/test.txt") == b"trigger"
        assert client[_ID].read_bytes("tbx://trigger-bucket/test.txt") == b"trigger"
        assert len([r for r in location_service if isinstance(r, locations.GetStorageLocationRequest)]) == 1
        with pytest.raises(ValueError, match="does not match"):
            client[_ID].read_bytes("tbx://other-bucket/test.txt")

        location_service.clear()
        written_uri = client[str(_ID)].write_bytes("reuse.txt", b"ok")
        assert client[str(_ID)].read_bytes("reuse.txt") == b"ok"
        assert client.read_bytes(written_uri) == b"ok"
        assert location_service == [
            access.CreateStorageAccessSessionRequest(slug=str(_ID), access=access.StorageAccessPermission.READ_WRITE)
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_shared_credentials_slug_uuid_aliasing_asset_reuse_and_prefixed_lru(
    location_service: list[object],
    *,
    asynchronous: bool,
) -> None:
    from tilebox.datasets.assets import Asset  # noqa: PLC0415

    lifetime = timedelta(seconds=1)

    if asynchronous:
        client = AsyncClient(transport="http1")

        # 1. Root + multiple prefixed S3 stores share one SharedCredentialState and renew only once.
        root = await client["managed"].open_obstore(write=True)
        sub_a = await client["managed"].dir("jobs/a").open_obstore(write=True)
        sub_b = await client["managed"].dir("jobs/b").open_obstore(write=True)
        assert await client["managed"].dir("jobs/a").open_obstore(write=True) is sub_a
        assert "X-Amz-Credential=seed%2F" in await obstore.sign_async(root, "GET", "k", lifetime)
        # Seed was already expired (-1 min); renewal runs ONCE and is shared across root, sub_a, and sub_b.
        assert "X-Amz-Credential=renewed%2F" in await obstore.sign_async(sub_a, "GET", "k", lifetime)
        assert "X-Amz-Credential=renewed%2F" in await obstore.sign_async(sub_b, "GET", "k", lifetime)
        assert "X-Amz-Credential=renewed%2F" in await obstore.sign_async(root, "GET", "k", lifetime)
        assert len(location_service) == 2

        # 2. Opening by slug caches the session under both slug and session.storage_location_id (and records slug).
        location_service.clear()
        uri = await client["trigger-bucket"].write_bytes("shared.bin", b"hello")
        assert await client[_ID].read_bytes("shared.bin") == b"hello"
        assert client[_ID].uri("shared.bin") == uri
        assert await client.assets.read_bytes(Asset(key="s", primary=uri)) == b"hello"
        assert location_service == [
            access.CreateStorageAccessSessionRequest(
                slug="trigger-bucket", access=access.StorageAccessPermission.READ_WRITE
            )
        ]

        # 3. Prefixed store LRU cache is bounded.
        for i in range(40):
            await client["managed"].dir(f"p/{i}").open_obstore(write=True)
        assert len(client._prefixed_stores) == 32
    else:
        client = Client(transport="http1")

        root = client["managed"].open_obstore(write=True)
        sub_a = client["managed"].dir("jobs/a").open_obstore(write=True)
        sub_b = client["managed"].dir("jobs/b").open_obstore(write=True)
        assert client["managed"].dir("jobs/a").open_obstore(write=True) is sub_a
        assert "X-Amz-Credential=seed%2F" in obstore.sign(root, "GET", "k", lifetime)
        assert "X-Amz-Credential=renewed%2F" in obstore.sign(sub_a, "GET", "k", lifetime)
        assert "X-Amz-Credential=renewed%2F" in obstore.sign(sub_b, "GET", "k", lifetime)
        assert "X-Amz-Credential=renewed%2F" in obstore.sign(root, "GET", "k", lifetime)
        assert len(location_service) == 2

        location_service.clear()
        uri = client["trigger-bucket"].write_bytes("shared.bin", b"hello")
        assert client[_ID].read_bytes("shared.bin") == b"hello"
        assert client[_ID].uri("shared.bin") == uri
        assert client.assets.read_bytes(Asset(key="s", primary=uri)) == b"hello"
        assert location_service == [
            access.CreateStorageAccessSessionRequest(
                slug="trigger-bucket", access=access.StorageAccessPermission.READ_WRITE
            )
        ]

        for i in range(40):
            client["managed"].dir(f"p/{i}").open_obstore(write=True)
        assert len(client._prefixed_stores) == 32


def test_tbx_uri_helpers_and_validation() -> None:
    from pathlib import PurePosixPath  # noqa: PLC0415

    from tilebox.storage import parse_tbx_uri, tbx_uri  # noqa: PLC0415

    uri = tbx_uri("My-Bucket", "flights/scene #1?.tif")
    assert uri == "tbx://My-Bucket/flights/scene%20%231%3F.tif"
    slug, path = parse_tbx_uri(uri)
    assert slug == "My-Bucket"
    assert path == PurePosixPath("flights/scene #1?.tif")
    assert tbx_uri(slug, path.parent / "metadata.json") == "tbx://My-Bucket/flights/metadata.json"

    for bad_uri, match in (
        ("s3://bucket/key", "tbx://"),
        ("my-bucket/key", "tbx://"),
        ("tbx://my-bucket", "object path"),
        ("tbx://my-bucket/", "object path"),
        ("tbx://bad_slug/file.tif", "slug"),
        ("tbx://my-bucket/../escape", "bucket-relative"),
        ("tbx://my-bucket/file.tif?q=1", "query"),
        ("tbx://my-bucket/file.tif#frag", "fragment"),
        ("tbx://my-bucket/dir/", "bucket-relative"),
    ):
        with pytest.raises(ValueError, match=match):
            parse_tbx_uri(bad_uri)

    client = Client(transport="http1")
    with pytest.raises(ValueError, match="tbx://"):
        client.read_bytes("my-bucket/file.txt")
    with pytest.raises(ValueError, match="tbx://"):
        client.open_obstore("my-bucket")
    with pytest.raises(ValueError, match="slug"):
        _ = client["bad_slug"]
    with pytest.raises(ValueError, match="bucket-relative"):
        client["my-bucket"].dir("../escape")
    with pytest.raises(ValueError, match="bucket-relative"):
        client["my-bucket"].dir("tbx://my-bucket/sub")


@pytest.mark.parametrize(
    ("proto_ref", "expected"),
    [
        (
            locations.StorageLocationReference(
                type=locations.StorageType.AWS_S3,
                aws_s3_bucket=locations.AWSS3BucketReference(bucket="b", region="eu-west-1", requester_pays=True),
                default_prefix="raw/",
            ),
            ("raw/", "AWSS3BucketReference", {"bucket": "b", "region": "eu-west-1", "requester_pays": True}),
        ),
        (
            locations.StorageLocationReference(
                type=locations.StorageType.GCS,
                gcs_bucket=locations.GCSBucketReference(bucket="g", project_id="proj", location="EU"),
            ),
            ("", "GCSBucketReference", {"bucket": "g", "project_id": "proj", "location": "EU"}),
        ),
        (
            locations.StorageLocationReference(
                type=locations.StorageType.AZURE_BLOB,
                azure_blob=locations.AzureBlobReference(
                    storage_account_resource_id="/subs/1/acc", container="c", region="westeurope"
                ),
            ),
            (
                "",
                "AzureBlobReference",
                {"storage_account_resource_id": "/subs/1/acc", "container": "c", "region": "westeurope"},
            ),
        ),
        (
            locations.StorageLocationReference(
                type=locations.StorageType.LOCAL,
                local=locations.LocalReference(path="/data"),
            ),
            ("", "LocalReference", {"path": "/data"}),
        ),
        (
            locations.StorageLocationReference(
                type=locations.StorageType.S3_COMPATIBLE,
                s3_compatible_bucket=locations.S3CompatibleBucketReference(
                    bucket="s", endpoint="https://minio.test", region="auto", force_path_style=True
                ),
            ),
            (
                "",
                "S3CompatibleBucketReference",
                {"bucket": "s", "endpoint": "https://minio.test", "region": "auto", "force_path_style": True},
            ),
        ),
        (
            locations.StorageLocationReference(
                type=locations.StorageType.CLOUDFLARE_R2,
                r2_bucket=locations.R2BucketReference(bucket="r", endpoint="https://r2.test"),
            ),
            ("", "R2BucketReference", {"bucket": "r", "endpoint": "https://r2.test"}),
        ),
        (
            locations.StorageLocationReference(
                type=locations.StorageType.TIGRIS,
                tigris_bucket=locations.TigrisBucketReference(bucket="t"),
            ),
            ("", "TigrisBucketReference", {"bucket": "t"}),
        ),
        (
            locations.StorageLocationReference(
                type=locations.StorageType.TILEBOX_HOSTED,
                default_prefix="outputs/",
                tilebox_hosted_bucket=locations.TileboxHostedBucketReference(
                    bucket="tbx-prod-xyz",
                    region=locations.TileboxHostedStorageRegion.US_WEST,
                    lifecycle_rules=locations.TileboxHostedLifecycleRules(
                        rules=[
                            locations.TileboxHostedLifecycleRule(prefix="cache/", expiration_days=7),
                            locations.TileboxHostedLifecycleRule(prefix="", expiration_days=90),
                        ]
                    ),
                ),
            ),
            (
                "outputs/",
                "TileboxHostedBucketReference",
                {
                    "bucket": "tbx-prod-xyz",
                    "region": "us-west",
                    "lifecycle_rules": (
                        {"prefix": "cache/", "expiration_days": 7},
                        {"prefix": "", "expiration_days": 90},
                    ),
                },
            ),
        ),
        (
            locations.StorageLocationReference(type=locations.StorageType.UNSPECIFIED),
            ("", None, None),
        ),
    ],
)
def test_storage_location_converts_reference_dataclasses(
    proto_ref: locations.StorageLocationReference,
    expected: tuple[str, str | None, dict[str, object] | None],
) -> None:
    from dataclasses import asdict  # noqa: PLC0415

    from tilebox.storage import StorageLocation  # noqa: PLC0415

    parsed = StorageLocation.from_message(
        locations.StorageLocation(
            id=must_uuid_to_uuid_message(_ID),
            slug="my-loc",
            name="My Location",
            reference=proto_ref,
        )
    )
    prefix, ref_name, fields = expected
    assert parsed.default_prefix == prefix
    if ref_name is None:
        assert parsed.reference is None
    else:
        assert parsed.reference is not None
        assert type(parsed.reference).__name__ == ref_name
        assert asdict(parsed.reference) == fields


def test_storage_location_parses_hosted_stats_and_unspecified_region() -> None:
    from tilebox.storage import StorageLocation, StorageLocationStats, TileboxHostedBucketReference  # noqa: PLC0415

    synced = datetime(2026, 12, 21, 9, 30, tzinfo=UTC)
    parsed = StorageLocation.from_message(
        locations.StorageLocation(
            id=must_uuid_to_uuid_message(_HOSTED_ID),
            slug="default",
            name="Default",
            reference=locations.StorageLocationReference(
                type=locations.StorageType.TILEBOX_HOSTED,
                tilebox_hosted_bucket=locations.TileboxHostedBucketReference(
                    bucket="tbx-prod-default",
                    region=locations.TileboxHostedStorageRegion.UNSPECIFIED,
                ),
            ),
            stats=locations.StorageLocationStats(
                size_bytes=123_456,
                object_count=42,
                synced_at=datetime_to_timestamp(synced),
            ),
        )
    )
    assert parsed.reference == TileboxHostedBucketReference(bucket="tbx-prod-default", region=None, lifecycle_rules=())
    assert parsed.stats == StorageLocationStats(size_bytes=123_456, object_count=42, synced_at=synced)


@pytest.mark.asyncio
async def test_default_property_and_presigned_urls(location_service: list[object]) -> None:
    from tilebox.storage import PresignedURL  # noqa: PLC0415

    client = Client(transport="http1")
    aio = AsyncClient(transport="http1")

    # Accessing .default is lazy and makes no RPCs.
    default_sync = client.default
    default_async = aio.default
    assert default_sync.location == "default"
    assert default_async.location == "default"
    assert location_service == []

    assert default_sync.read_bytes("test.txt") == b"default"
    assert await default_async.read_bytes("test.txt") == b"default"

    expected_expiry = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    assert client.create_presigned_url("tbx://default/out/ndvi.tif") == PresignedURL(
        url="https://signed.example.test/default/out/ndvi.tif?sig=ok",
        expires_at=expected_expiry,
    )
    assert client.default.dir("out").create_presigned_url("ndvi.tif") == PresignedURL(
        url="https://signed.example.test/default/out/ndvi.tif?sig=ok",
        expires_at=expected_expiry,
    )
    assert client[_ID].create_presigned_url("scene.tif") == PresignedURL(
        url=f"https://signed.example.test/{_ID}/scene.tif?sig=ok",
        expires_at=expected_expiry,
    )
    assert client.create_presigned_url("tbx://anonymous/public.tif") == PresignedURL(
        url="https://public.example.test/public.tif",
        expires_at=None,
    )
    assert await aio.create_presigned_url("tbx://default/out/ndvi.tif") == PresignedURL(
        url="https://signed.example.test/default/out/ndvi.tif?sig=ok",
        expires_at=expected_expiry,
    )
    assert await aio[_ID].dir("sub").create_presigned_url("scene.tif") == PresignedURL(
        url=f"https://signed.example.test/{_ID}/sub/scene.tif?sig=ok",
        expires_at=expected_expiry,
    )


@pytest.mark.asyncio
async def test_hosted_location_create_sync_and_async(location_service: list[object]) -> None:
    from tilebox.storage import LifecycleRule, StorageRegion, TileboxHostedBucketReference  # noqa: PLC0415

    client = Client(transport="http1")
    aio = AsyncClient(transport="http1")

    # Minimal create: slug defaults name and uses server default region.
    minimal = client.create_location("scratch")
    assert minimal.slug == "scratch"
    assert minimal.name == "scratch"
    assert minimal.reference == TileboxHostedBucketReference(
        bucket="tbx-test-scratch",
        region=StorageRegion.EU_CENTRAL,
        lifecycle_rules=(),
    )
    assert minimal.reference.region == "eu-central"
    req_minimal = location_service[-1]
    assert isinstance(req_minimal, locations.CreateStorageLocationRequest)
    assert req_minimal.slug == "scratch"
    assert req_minimal.name == "scratch"
    assert req_minimal.reference is not None
    assert not req_minimal.reference.has_field("default_prefix")
    assert req_minimal.reference.tilebox_hosted_bucket is not None
    assert req_minimal.reference.tilebox_hosted_bucket.region == locations.TileboxHostedStorageRegion.UNSPECIFIED
    assert req_minimal.reference.tilebox_hosted_bucket.lifecycle_rules is None

    # Full create with string region and mixed LifecycleRule + dict (including omitted prefix).
    full = await aio.create_location(
        "results",
        name="Processing Results",
        region="us-east",
        default_prefix="runs/",
        lifecycle_rules=[
            {"prefix": "tmp/", "expiration_days": 7},
            LifecycleRule("cache/", 14),
            {"expiration_days": 365},
        ],
    )
    assert full.name == "Processing Results"
    assert full.default_prefix == "runs/"
    assert full.reference == TileboxHostedBucketReference(
        bucket="tbx-test-results",
        region=StorageRegion.US_EAST,
        lifecycle_rules=(
            LifecycleRule("tmp/", 7),
            LifecycleRule("cache/", 14),
            LifecycleRule("", 365),
        ),
    )


@pytest.mark.asyncio
async def test_hosted_location_update_and_delete(location_service: list[object]) -> None:
    from tilebox.storage import StorageLocation, TileboxHostedBucketReference  # noqa: PLC0415

    client = Client(transport="http1")
    aio = AsyncClient(transport="http1")
    created = client.create_location("results", name="Processing Results")

    # Rename-only update omits reference so it works on any location type.
    renamed = client.update_location(created, name="Renamed Results")
    assert renamed.name == "Renamed Results"
    req_rename = location_service[-1]
    assert isinstance(req_rename, locations.UpdateStorageLocationRequest)
    assert req_rename.slug == "results"
    assert req_rename.name == "Renamed Results"
    assert req_rename.reference is None

    # Explicit clear of default_prefix ("") and lifecycle_rules ([]).
    cleared = await aio.update_location("results", default_prefix="", lifecycle_rules=[])
    assert cleared.default_prefix == ""
    assert isinstance(cleared.reference, TileboxHostedBucketReference)
    assert cleared.reference.lifecycle_rules == ()
    req_clear = location_service[-1]
    assert isinstance(req_clear, locations.UpdateStorageLocationRequest)
    assert not req_clear.has_field("name")
    assert req_clear.reference is not None
    assert req_clear.reference.has_field("default_prefix")
    assert req_clear.reference.default_prefix == ""
    assert req_clear.reference.tilebox_hosted_bucket is not None
    assert req_clear.reference.tilebox_hosted_bucket.lifecycle_rules == locations.TileboxHostedLifecycleRules(rules=[])

    # Delete evicts cached stores for the deleted location (both slug-keyed and UUID-keyed).
    client["trigger-bucket"].open_obstore(write=False)
    session_calls_before = sum(isinstance(r, access.CreateStorageAccessSessionRequest) for r in location_service)
    client.delete_location("trigger-bucket")
    assert isinstance(location_service[-1], locations.DeleteStorageLocationRequest)
    assert location_service[-1].slug == "trigger-bucket"
    client["trigger-bucket"].open_obstore(write=False)
    session_calls_after = sum(isinstance(r, access.CreateStorageAccessSessionRequest) for r in location_service)
    assert session_calls_after == session_calls_before + 1

    client[_ID].open_obstore(write=False)
    uuid_calls_before = sum(isinstance(r, access.CreateStorageAccessSessionRequest) for r in location_service)
    client.delete_location(StorageLocation(id=_ID, slug="trigger-by-uuid", name="Trigger", reference=None))
    client[_ID].open_obstore(write=False)
    uuid_calls_after = sum(isinstance(r, access.CreateStorageAccessSessionRequest) for r in location_service)
    assert uuid_calls_after == uuid_calls_before + 1

    await aio.delete_location(created)
    assert isinstance(location_service[-1], locations.DeleteStorageLocationRequest)
    assert location_service[-1].slug == "results"


def test_hosted_location_crud_validation() -> None:
    client = Client(transport="http1")

    with pytest.raises(ValueError, match="reserved"):
        client.create_location("default")
    with pytest.raises(ValueError, match="slug"):
        client.create_location("bad slug")
    with pytest.raises(ValueError, match="non-empty"):
        client.create_location("results", name="")
    with pytest.raises(ValueError, match="non-empty"):
        client.create_location("results", name="   ")
    with pytest.raises(TypeError, match="str"):
        client.create_location("results", name=123)  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError, match="Unknown storage region"):
        client.create_location("results", region="mars-1")  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError, match="Unknown lifecycle rule"):
        client.create_location(
            "results",
            lifecycle_rules=[{"prefix": "tmp/", "days": 7}],  # ty: ignore[invalid-argument-type, missing-typed-dict-key, unknown-typed-dict-constructor-key]
        )
    with pytest.raises(ValueError, match="expiration_days"):
        client.create_location(
            "results",
            lifecycle_rules=[{"prefix": "tmp/"}],  # ty: ignore[invalid-argument-type, missing-typed-dict-key]
        )
    with pytest.raises(ValueError, match="at least 1"):
        client.create_location("results", lifecycle_rules=[{"prefix": "tmp/", "expiration_days": 0}])
    with pytest.raises(TypeError, match="int"):
        client.create_location("results", lifecycle_rules=[{"prefix": "tmp/", "expiration_days": True}])

    with pytest.raises(ValueError, match="At least one"):
        client.update_location("results")
    with pytest.raises(ValueError, match="non-empty"):
        client.update_location("results", name="")
    with pytest.raises(ValueError, match="cannot be deleted"):
        client.delete_location("default")
