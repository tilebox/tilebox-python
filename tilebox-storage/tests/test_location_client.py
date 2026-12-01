from collections.abc import Iterator
from pathlib import Path
from threading import Thread
from uuid import UUID
from wsgiref.simple_server import make_server

import obstore
import pytest
from connectrpc.request import RequestContext
from obstore.store import S3Store
from protobuf.wkt import Empty

from _tilebox.uuid import must_uuid_to_uuid_message
from _tilebox.workflows.v1 import storage_access_pb as access
from _tilebox.workflows.v1 import storage_location_pb as locations
from tilebox.storage import Client
from tilebox.storage.aio import Client as AsyncClient
from tilebox.storage.v1.storage_location_connect import (
    StorageLocationServiceSync,
    StorageLocationServiceWSGIApplication,
)

# The API permits a UUID-shaped slug. Only a UUID object selects the ID field.
_ID = UUID("a43ffe65-39e9-47ec-b9d6-74eaa2d85b76")


@pytest.fixture
def location_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    def location(name: str) -> locations.StorageLocation:
        return locations.StorageLocation(
            id=must_uuid_to_uuid_message(_ID if name == "trigger" else UUID(int=17)),
            slug=str(_ID) if name == "slug" else "trigger-bucket",
            name=name,
            reference=locations.StorageLocationReference(
                type=locations.StorageType.LOCAL, local=locations.LocalReference(path=str(tmp_path / name))
            ),
        )

    class Service(StorageLocationServiceSync):
        def list_storage_locations(self, _request: Empty, ctx: RequestContext, /) -> locations.StorageLocations:
            assert ctx.request_headers["authorization"] == "Bearer runner-token"
            return locations.StorageLocations(locations=[location("slug"), location("trigger")])

        def get_storage_location(
            self, request: locations.GetStorageLocationRequest, _ctx: RequestContext, /
        ) -> locations.StorageLocation:
            if request.slug in {"ambient", "anonymous", "managed"}:
                methods = {
                    "ambient": access.AWSS3StorageAccess(client_managed=Empty()),
                    "anonymous": access.AWSS3StorageAccess(anonymous=Empty()),
                    "managed": access.AWSS3StorageAccess(static_s3=access.StaticS3CredentialsAccess()),
                }
                return locations.StorageLocation(
                    id=must_uuid_to_uuid_message(_ID),
                    slug=request.slug,
                    reference=locations.StorageLocationReference(
                        type=locations.StorageType.AWS_S3,
                        aws_s3_bucket=locations.AWSS3BucketReference(
                            bucket="images",
                            region="us-east-1",
                            access=methods[request.slug],
                            requester_pays=request.slug != "managed",
                        ),
                    ),
                )
            if request.slug == str(_ID) and request.id is None:
                return location("slug")
            assert not request.has_field("slug")
            assert request.id is not None
            assert request.id.uuid == _ID.bytes
            return location("trigger")

        def create_storage_access_session(
            self, request: access.CreateStorageAccessSessionRequest, _ctx: RequestContext, /
        ) -> access.StorageAccessSession:
            if request.slug == "managed":
                return access.StorageAccessSession(
                    s3=access.StorageS3Connection(
                        endpoint="https://storage.example.test",
                        bucket="images",
                        region="us-east-1",
                        access_key_id="fixture",
                        secret_access_key="fixture",  # noqa: S106 -- synthetic session, no AWS requests
                        requester_pays=True,
                    )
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
            return access.StorageAccessSession(local=access.StorageLocalConnection(path=str(tmp_path / name)))

    for name in ("slug", "trigger"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "test.txt").write_text(name)
    with make_server("127.0.0.1", 0, StorageLocationServiceWSGIApplication(Service())) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        monkeypatch.setenv("TILEBOX_API_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("TILEBOX_API_KEY", "runner-token")
        try:
            yield
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.usefixtures("location_service")
def test_sync_location_session(tmp_path: Path) -> None:
    with Client(transport="http1") as client:
        assert [item.name for item in client.locations()] == ["slug", "trigger"]
        assert client.location(str(_ID)).slug == str(_ID)
        assert client.location(str(_ID)).id == UUID(int=17)
        bucket = client.open_obstore("ambient")
        assert isinstance(bucket, S3Store)
        assert bucket.config["request_payer"] == "true"
        with pytest.raises(ValueError, match="anonymous"):
            client.open_obstore("anonymous")
        assert client.location(_ID).slug == "trigger-bucket"
        store = client.open_obstore(str(_ID), access="read_write")
        assert client.read_bytes(_ID, "test.txt") == b"trigger"
    obstore.put(store, "written.txt", b"result")
    assert (tmp_path / "slug" / "written.txt").read_bytes() == b"result"


@pytest.mark.asyncio
@pytest.mark.usefixtures("location_service")
async def test_async_location_session(tmp_path: Path) -> None:
    async with AsyncClient(transport="http1") as client:
        assert [item.name for item in await client.locations()] == ["slug", "trigger"]
        assert (await client.location(_ID)).slug == "trigger-bucket"
        assert (await client.location(_ID)).id == _ID
        bucket = await client.open_obstore("managed")
        assert isinstance(bucket, S3Store)
        assert bucket.config["request_payer"] == "true"
        store = await client.open_obstore(str(_ID), access="read_write")
        assert await client.download(_ID, "test.txt", tmp_path / "download") == tmp_path / "download"
    await obstore.put_async(store, "written.txt", b"result")
    assert (tmp_path / "slug" / "written.txt").read_bytes() == b"result"
    assert (tmp_path / "download").read_bytes() == b"trigger"
