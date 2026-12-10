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
            if request.slug == "trigger-bucket" and request.id is None:
                assert request.access == access.StorageAccessPermission.READ
                name = "trigger"
            elif request.slug == str(_ID) and request.id is None:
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


def test_sync_write_bytes_and_upload(
    location_service: list[object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from obstore.exceptions import AlreadyExistsError  # noqa: PLC0415
    from obstore.store import MemoryStore  # noqa: PLC0415

    source_file = tmp_path / "source.webp"
    source_file.write_bytes(b"webp-payload")
    client = Client(transport="http1")

    # LocalStore ignores Content-Type instead of raising NotImplementedError.
    client.write_bytes(str(_ID), "out/frame.webp", memoryview(b"v1"), content_type="image/webp")
    assert (tmp_path / "slug" / "out" / "frame.webp").read_bytes() == b"v1"

    client.write_bytes(str(_ID), "out/frame.webp", bytearray(b"v2"))
    assert (tmp_path / "slug" / "out" / "frame.webp").read_bytes() == b"v2"

    with pytest.raises(AlreadyExistsError):
        client.write_bytes(str(_ID), "out/frame.webp", b"v3", overwrite=False)

    client.upload(str(_ID), "out/uploaded.webp", source_file, content_type="image/webp")
    assert (tmp_path / "slug" / "out" / "uploaded.webp").read_bytes() == b"webp-payload"

    with pytest.raises(AlreadyExistsError):
        client.upload(str(_ID), "out/uploaded.webp", str(source_file), overwrite=False)

    with pytest.raises(ValueError, match="bucket-relative"):
        client.write_bytes(str(_ID), "/abs/key", b"x")
    with pytest.raises(ValueError, match="bucket-relative"):
        client.upload(str(_ID), "../escape", source_file)

    assert any(
        isinstance(req, access.CreateStorageAccessSessionRequest)
        and req.access == access.StorageAccessPermission.READ_WRITE
        for req in location_service
    )

    memory = MemoryStore()

    def fake_open_sync(slug: str | UUID, *, write: bool | None = None) -> MemoryStore:
        assert slug == "results"
        assert write is True
        return memory

    monkeypatch.setattr(client, "open_obstore", fake_open_sync)
    client.write_bytes("results", "a/b.png", b"png", content_type="image/png")
    result = obstore.get(memory, "a/b.png")
    assert bytes(result.bytes()) == b"png"
    assert result.attributes["Content-Type"] == "image/png"

    client.upload("results", "a/c.webp", source_file, content_type="image/webp")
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

    await client.write_bytes(str(_ID), "out/frame.webp", memoryview(b"v1"), content_type="image/webp")
    assert (tmp_path / "slug" / "out" / "frame.webp").read_bytes() == b"v1"

    await client.write_bytes(str(_ID), "out/frame.webp", bytearray(b"v2"))
    assert (tmp_path / "slug" / "out" / "frame.webp").read_bytes() == b"v2"

    with pytest.raises(AlreadyExistsError):
        await client.write_bytes(str(_ID), "out/frame.webp", b"v3", overwrite=False)

    await client.upload(str(_ID), "out/uploaded.webp", source_file, content_type="image/webp")
    assert (tmp_path / "slug" / "out" / "uploaded.webp").read_bytes() == b"webp-payload"

    with pytest.raises(AlreadyExistsError):
        await client.upload(str(_ID), "out/uploaded.webp", str(source_file), overwrite=False)

    with pytest.raises(ValueError, match="bucket-relative"):
        await client.write_bytes(str(_ID), "/abs/key", b"x")
    with pytest.raises(ValueError, match="bucket-relative"):
        await client.upload(str(_ID), "../escape", source_file)

    assert any(
        isinstance(req, access.CreateStorageAccessSessionRequest)
        and req.access == access.StorageAccessPermission.READ_WRITE
        for req in location_service
    )

    memory = MemoryStore()

    async def fake_open(slug: str | UUID, *, write: bool | None = None) -> MemoryStore:
        assert slug == "results"
        assert write is True
        return memory

    monkeypatch.setattr(client, "open_obstore", fake_open)
    await client.write_bytes("results", "a/b.png", b"png", content_type="image/png")
    result = await obstore.get_async(memory, "a/b.png")
    assert bytes(await result.bytes_async()) == b"png"
    assert result.attributes["Content-Type"] == "image/png"

    await client.upload("results", "a/c.webp", source_file, content_type="image/webp")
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
            client.open_obstore("managed", write=True),
            client.open_obstore("managed", write=True),
        )
        assert s1 is s2
        assert len(location_service) == 1

        # Different write permissions and UUID-vs-slug keys stay separate.
        read_only = await client.open_obstore("managed", write=False)
        by_uuid = await client.open_obstore(_ID, write=False)
        by_slug = await client.open_obstore(str(_ID), write=True)
        assert read_only is not s1
        assert by_uuid is not by_slug
        assert len(location_service) == 4
    else:
        client = Client(transport="http1")
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(client.open_obstore, "managed", write=True)
            f2 = pool.submit(client.open_obstore, "managed", write=True)
            s1, s2 = f1.result(), f2.result()
        assert s1 is s2
        assert len(location_service) == 1

        read_only = client.open_obstore("managed", write=False)
        by_uuid = client.open_obstore(_ID, write=False)
        by_slug = client.open_obstore(str(_ID), write=True)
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
    from tilebox.datasets.assets import Asset, AssetLocation  # noqa: PLC0415

    asset = Asset(key="doc", primary=AssetLocation.from_storage("trigger-bucket", "test.txt"))
    download_dst = tmp_path / "downloaded.txt"

    if asynchronous:
        client = AsyncClient(transport="http1")
        resolved = await client.assets.resolve(asset)
        assert resolved.store is await client.open_obstore("trigger-bucket", write=False)
        assert await client.assets.read_bytes(asset) == b"trigger"
        assert await client.assets.download(asset, download_dst) == download_dst
    else:
        client = Client(transport="http1")
        resolved = client.assets.resolve(asset)
        assert resolved.store is client.open_obstore("trigger-bucket", write=False)
        assert client.assets.read_bytes(asset) == b"trigger"
        assert client.assets.download(asset, download_dst) == download_dst

    assert download_dst.read_bytes() == b"trigger"
    assert location_service == [
        access.CreateStorageAccessSessionRequest(slug="trigger-bucket", access=access.StorageAccessPermission.READ)
    ]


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
