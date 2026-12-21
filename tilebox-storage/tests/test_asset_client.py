import json
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PureWindowsPath
from threading import Thread
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, assert_type
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit
from uuid import UUID

import numpy as np
import obstore
import pytest
import xarray as xr
from obstore.store import AzureStore, GCSStore, HTTPStore, LocalStore, S3Store

from tilebox import storage
from tilebox.datasets.assets import AssetCollection
from tilebox.datasets.assets.assets import Asset, AssetLocation
from tilebox.datasets.stac.v1.asset_pb import Assets
from tilebox.datasets.stac.v1.authentication_pb import (
    Authentication,
    AuthenticationScheme,
    KnownAuthenticationType,
)
from tilebox.datasets.stac.v1.storage_pb import KnownStorageType, Storage, StorageScheme
from tilebox.storage.aio import AssetAccessPolicy, Client

if TYPE_CHECKING:
    from obstore.store import S3Credential


def _asset(location: AssetLocation | str, **kwargs: Any) -> Asset:
    return Asset(key="data", primary=location, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sample", "store_type", "href", "options"),
    [
        pytest.param(
            "sentinel1",
            S3Store,
            "s3://sentinel-s1-l1c/GRD/2020/1/1/IW/DV/"
            "S1B_IW_GRDH_1SDV_20200101T000510_20200101T000539_019616_02512B_B140/measurement/iw-vv.tiff",
            {"region": "eu-central-1", "request_payer": "false"},
            id="aws-earth-sentinel1",
        ),
        pytest.param(
            "sentinel2",
            S3Store,
            "s3://e84-earth-search-sentinel-data/sentinel-2-c1-l2a/11/X/NM/2026/7/"
            "S2B_T11XNM_20260701T000137_L2A/B04.tif",
            {"region": "us-west-2", "request_payer": "false"},
            id="aws-earth-sentinel2",
        ),
        pytest.param(
            "wyvern",
            HTTPStore,
            "https://wyvern-data.com/wyvern_dragonette-001_20240506T061223_fb944bb4_l2a/"
            "wyvern_dragonette-001_20240506T061223_fb944bb4_l2a.tiff",
            {},
            id="wyvern-dragonette",
        ),
        pytest.param(
            "planet",
            GCSStore,
            "gs://open-cogs/planet-stac/tanager1-release2-core-imagery/"
            "ortho_visual/20240925_185504_87_4001_ortho_visual.tif",
            {},
            id="planet-tanager",
        ),
        pytest.param(
            "satellogic",
            S3Store,
            "s3://satellogic-earthview/data/tif/zone=36N/region=362863_5817776/date=2022-07-01/"
            "20220701_085711_SN18_36N_362863_5817776_TOA.tif",
            {},
            id="satellogic-earth-view",
        ),
        pytest.param(
            "planetary_computer",
            AzureStore,
            "https://modiseuwest.blob.core.windows.net/modis-061-cogs/MOD13Q1/35/10/2026193/"
            "MOD13Q1.A2026193.h35v10.061.2026210034525_250m_16_days_NDVI.tif",
            {"account_name": "modiseuwest", "container_name": "modis-061-cogs", "skip_signature": "false"},
            id="planetary-computer-modis",
        ),
    ],
)
async def test_resolve_real_catalog_assets(
    sample: str, store_type: type[S3Store | GCSStore | HTTPStore | AzureStore], href: str, options: dict[str, str]
) -> None:
    """Resolve captured metadata through public APIs without reading source bytes.

    Captured on 2026-10-14 with ``tilebox dataset query <dataset>`.
    """
    fixture = json.loads((Path(__file__).parent / "testdata" / "asset_access.json").read_text())[sample]
    messages = {"assets": Assets, "storage": Storage, "authentication": Authentication}
    datapoint = xr.Dataset(
        {
            name: xr.DataArray(np.array(message.from_json(json.dumps(fixture[name])), dtype=object))
            for name, message in messages.items()
            if name in fixture
        }
    )
    asset = next(iter(AssetCollection.from_datapoint(datapoint).values()))
    resolved = await Client().assets.resolve(asset)

    assert isinstance(resolved.store, store_type)
    assert resolved.href == href
    expected = urlsplit(href)
    expected_path = expected.path.lstrip("/")
    if isinstance(resolved.store, AzureStore):
        assert resolved.authentication_scheme is not None
        assert resolved.authentication_scheme.known_type == KnownAuthenticationType.SIGNED_URL
        assert callable(resolved.store.credential_provider)
        expected_path = expected_path.removeprefix(f"{options['container_name']}/")
    else:
        assert resolved.authentication_scheme is None
    assert resolved.path == expected_path
    if isinstance(resolved.store, HTTPStore):
        assert resolved.store.url == f"{expected.scheme}://{expected.netloc}/"
    else:
        if not isinstance(resolved.store, AzureStore):
            assert resolved.store.config["bucket"] == expected.netloc
            assert resolved.store.config["skip_signature"] == "true"
            assert resolved.store.credential_provider is None
        for key, value in options.items():
            assert resolved.store.config[key] == value


def test_client_facades_import_without_rpc_configuration_or_geotiff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TILEBOX_API_URL", "unix:///unused")
    code = (
        "import sys\n"
        "import tilebox.storage as storage\n"
        "from tilebox.storage.aio import AssetClient, Client\n"
        "assert storage.Client is not Client\n"
        "assert storage.AssetClient is not AssetClient\n"
        "clients = [cls(url='https://example.test') for cls in (storage.Client, Client)]\n"
        "assert not {'numpy', 'pandas', 'xarray', 'async_geotiff', 'obstore'} & sys.modules.keys()\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603


@pytest.mark.asyncio
async def test_resolve_prefers_s3_and_reuses_store() -> None:
    scheme = StorageScheme(known_type=KnownStorageType.AWS_S3, region="us-west-2", requester_pays=False)
    schemes = MappingProxyType({"earth-search": scheme})
    primary = AssetLocation("https://example.com/data.tif", schemes)
    alternate = AssetLocation("s3://bucket/path/data.tif", schemes)
    asset = _asset(primary, alternates=MappingProxyType({"s3": alternate}))
    client = Client()

    with patch("obstore.store.S3Store") as store_class:
        store = object()
        store_class.return_value = store
        first = await client.assets.resolve(asset)
        second = await client.assets.resolve(asset)

    assert first.location is alternate
    assert first.store is second.store is store
    assert first.path == "path/data.tif"
    store_class.assert_called_once_with(
        "bucket",
        region="us-west-2",
        request_payer=False,
        skip_signature=True,
    )


def test_concurrent_resolution_constructs_one_store() -> None:
    asset = _asset(AssetLocation("s3://bucket/data.tif"))
    client = storage.Client()
    with patch("obstore.store.S3Store") as store_class:
        store_class.return_value = object()
        with ThreadPoolExecutor(max_workers=8) as executor:
            stores = list(executor.map(lambda _: client.assets.resolve(asset).store, range(32)))
    assert len({id(store) for store in stores}) == 1
    store_class.assert_called_once()


@pytest.mark.asyncio
async def test_resolution_rejection_details_and_client_policy() -> None:
    auth = AuthenticationScheme(known_type=KnownAuthenticationType.OAUTH2)
    first = StorageScheme(known_type=KnownStorageType.AWS_S3)
    second = StorageScheme(known_type=KnownStorageType.AWS_S3)
    asset = _asset(
        AssetLocation(
            "s3://bucket/data.tif",
            MappingProxyType({"first": first, "second": second}),
        )
    )
    client = Client()

    with pytest.raises(ValueError, match=r"primary.*multiple supported storage/authentication"):
        await client.assets.resolve(asset)
    authenticated = _asset(
        AssetLocation("s3://bucket/data.tif", authentication_schemes=MappingProxyType({"oauth": auth}))
    )
    with pytest.raises(ValueError, match=r"authentication type 'oauth2'.*unsupported"):
        await client.assets.resolve(authenticated)

    primary = AssetLocation("https://example.com/data.tif")
    alternate = AssetLocation("s3://bucket/data.tif")
    location = (
        await Client(policy=AssetAccessPolicy(preferred_schemes=("https", "s3"))).assets.resolve(
            _asset(primary, alternates=MappingProxyType({"s3": alternate}))
        )
    ).location
    assert location is primary


@pytest.mark.asyncio
async def test_filters_unsupported_combinations_before_checking_ambiguity() -> None:
    compatible = StorageScheme(known_type=KnownStorageType.AWS_S3, region="us-west-2")
    incompatible = StorageScheme(known_type=KnownStorageType.GOOGLE_CLOUD_STORAGE)
    s3_auth = AuthenticationScheme(known_type=KnownAuthenticationType.S3)
    unsupported_auth = AuthenticationScheme(known_type=KnownAuthenticationType.OAUTH2)
    asset = _asset(
        AssetLocation(
            "s3://bucket/a%20b.tif",
            {"wrong": incompatible, "correct": compatible},
            {"oauth": unsupported_auth, "aws": s3_auth},
        )
    )
    provider = AsyncMock(spec_set=[], side_effect=AssertionError("resolve must not fetch credentials"))
    client = Client(s3_credentials={"aws": provider})
    resolved = await client.assets.resolve(asset)
    assert resolved.storage_scheme is compatible
    assert resolved.authentication_scheme is s3_auth
    assert resolved.path == "a b.tif"

    # A rejected preferred location still permits a supported alternate.
    fallback = AssetLocation("https://example.com/a.tif")
    assert (await Client().assets.resolve(replace(asset, alternates={"http": fallback}))).location is fallback


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "href",
    ["file:///tmp/a", "gs://bucket/a", "az://account/container/a", "https://example.com/a", "tbx://my-bucket/a"],
)
async def test_s3_authentication_is_not_accepted_by_other_backends(href: str) -> None:
    auth = AuthenticationScheme(known_type=KnownAuthenticationType.S3)
    with pytest.raises(ValueError, match="unsupported"):
        await Client().assets.resolve(_asset(AssetLocation(href, authentication_schemes={"aws": auth})))


@pytest.fixture
def object_server() -> Iterator[tuple[str, list[dict[str, Any]]]]:
    requests: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append({"path": self.path, "headers": self.headers})
            body = b"0123456789"
            byte_range = self.headers.get("Range")
            self.send_response(206 if byte_range else 200)
            if byte_range:
                start, end = map(int, byte_range.removeprefix("bytes=").split("-"))
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(body)}")
                body = body[start : end + 1]
            self.send_header("Content-Length", str(len(body)))
            self.send_header("ETag", '"test"')
            self.send_header("Last-Modified", "Mon, 12 Oct 2026 12:00:00 GMT")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.asyncio
async def test_http_paths_queries_and_ranges(object_server: tuple[str, list[dict[str, Any]]]) -> None:
    origin, requests = object_server
    client = Client()
    asset = _asset(AssetLocation(f"{origin}/folder/a%20b%25.tif?versionId=abc%2Fdef&download=1"))
    assert await client.assets.read_bytes(asset) == b"0123456789"
    resolved = await client.assets.resolve(asset)
    assert resolved.path == "folder/a b%.tif"
    assert bytes(await obstore.get_range_async(resolved.store, resolved.path, start=2, end=6)) == b"2345"
    assert [request["path"] for request in requests] == [
        "/folder/a%20b%25.tif?versionId=abc%2Fdef&download=1",
        "/folder/a%20b%25.tif?versionId=abc%2Fdef&download=1",
    ]
    other_version = _asset(AssetLocation(f"{origin}/folder/a%20b%25.tif?versionId=other"))
    assert (await client.assets.resolve(other_version)).store is not resolved.store


@pytest.mark.asyncio
async def test_s3_asset_inherits_credential_provider_region() -> None:
    class Credentials:
        @property
        def config(self) -> dict[str, str]:
            return {"region": "eu-central-1"}

        def __call__(self) -> "S3Credential":
            raise AssertionError("resolving an asset must not fetch credentials")

    providers = {"aws": Credentials()}
    auth = AuthenticationScheme(known_type=KnownAuthenticationType.S3)
    asset = _asset(AssetLocation("s3://images/scene", authentication_schemes={"aws": auth}))
    sync_store = storage.Client(s3_credentials=providers).assets.resolve(asset).store
    async_store = (await Client(s3_credentials=providers).assets.resolve(asset)).store
    for store in (sync_store, async_store):
        assert isinstance(store, S3Store)
        assert store.config["region"] == "eu-central-1"


@pytest.mark.asyncio
async def test_cloud_authentication_is_explicit(
    object_server: tuple[str, list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    origin, requests = object_server
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ambient-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "ambient-secret")
    monkeypatch.setenv("AZURE_STORAGE_SAS_TOKEN", "sig=ambient&se=2099-01-01")

    def local_s3(bucket: str, **kwargs: Any) -> S3Store:
        kwargs["aws_endpoint_url_s3"] = origin
        return S3Store(bucket, client_options={"allow_http": True}, **kwargs)

    def local_azure(container: str, **kwargs: Any) -> AzureStore:
        kwargs["endpoint"] = origin
        return AzureStore(container, client_options={"allow_http": True}, **kwargs)

    def local_gcs(bucket: str, **kwargs: Any) -> GCSStore:
        return GCSStore(bucket, base_url=origin, client_options={"allow_http": True}, **kwargs)

    monkeypatch.setattr(obstore.store, "S3Store", local_s3)
    monkeypatch.setattr(obstore.store, "AzureStore", local_azure)
    monkeypatch.setattr(obstore.store, "GCSStore", local_gcs)
    client = Client()
    for href in ("s3://bucket/a%20b", "gs://bucket/a%20b", "az://account/container/a%20b"):
        assert await client.assets.read_bytes(_asset(AssetLocation(href))) == b"0123456789"
    assert all("Authorization" not in request["headers"] and "?" not in request["path"] for request in requests)

    auth = AuthenticationScheme(known_type=KnownAuthenticationType.S3)
    storage_scheme = StorageScheme(known_type=KnownStorageType.AWS_S3, region="us-west-2", requester_pays=True)
    asset = _asset(AssetLocation("s3://bucket/a%20b", {"aws": storage_scheme}, {"aws": auth}))
    with pytest.raises(ValueError, match="explicitly configured credential provider"):
        await client.assets.resolve(asset)

    async def credentials() -> "S3Credential":
        return {
            "access_key_id": "explicit-key",
            "secret_access_key": "explicit-secret",
            "token": "session",
            "expires_at": None,
        }

    async def other_credentials() -> "S3Credential":
        return {"access_key_id": "other-key", "secret_access_key": "other-secret", "token": None, "expires_at": None}

    providers = {"aws": credentials, "alias": credentials, "other": other_credentials}
    client = Client(s3_credentials=providers)
    providers["aws"] = other_credentials  # Existing clients retain their credential bindings.
    resolved = await client.assets.resolve(asset)
    assert isinstance(asset.primary, AssetLocation)
    anonymous = replace(asset, primary=replace(asset.primary, authentication_schemes={}))
    other = replace(asset, primary=replace(asset.primary, authentication_schemes={"other": auth}))
    alias = replace(asset, primary=replace(asset.primary, authentication_schemes={"alias": auth}))
    assert (await client.assets.resolve(anonymous)).store is not resolved.store
    assert (await client.assets.resolve(other)).store is not resolved.store
    assert (await client.assets.resolve(alias)).store is resolved.store
    assert await client.assets.read_bytes(asset) == b"0123456789"
    headers = requests[-1]["headers"]
    assert headers["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=explicit-key/")
    assert headers["x-amz-security-token"] == "session"
    assert headers["x-amz-request-payer"] == "requester"
    assert await Client(s3_credentials=providers).assets.read_bytes(asset) == b"0123456789"
    assert requests[-1]["headers"]["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=other-key/")


@pytest.mark.asyncio
async def test_read_stream_and_atomic_download(tmp_path: Path) -> None:
    source = tmp_path / "source.bin"
    source.write_bytes(b"asset contents")
    asset = _asset(AssetLocation(source.as_uri()))
    client = Client()

    assert await client.assets.read_bytes(asset, max_bytes=len(b"asset contents")) == b"asset contents"
    with pytest.raises(ValueError, match="max_bytes=5"):
        await client.assets.read_bytes(asset, max_bytes=5)
    assert b"".join([chunk async for chunk in client.assets.iter_bytes(asset)]) == b"asset contents"

    destination = tmp_path / "nested" / "destination.bin"
    assert await client.assets.download(asset, destination) == destination
    assert destination.read_bytes() == b"asset contents"
    with pytest.raises(FileExistsError):
        await client.assets.download(asset, destination, overwrite=False)
    source.write_bytes(b"replacement")
    await client.assets.download(asset, destination)
    assert destination.read_bytes() == b"replacement"
    assert list(destination.parent.glob("*.tmp")) == []


@pytest.mark.asyncio
async def test_open_geotiff_forwards_resolved_store_path_and_options(tmp_path: Path) -> None:
    path = tmp_path / "data.tif"
    path.touch()
    asset = _asset(AssetLocation(path.as_uri()), media_type="image/tiff; application=geotiff")
    opened = object()
    with patch("async_geotiff.GeoTIFF.open", new=AsyncMock(return_value=opened)) as open_mock:
        result = await Client().assets.open_geotiff(asset, prefetch=1024, multiplier=3)

    assert result is opened
    args, kwargs = open_mock.call_args
    assert args == (str(path).lstrip("/"),)
    assert isinstance(kwargs["store"], LocalStore)
    assert kwargs["prefetch"] == 1024
    assert kwargs["multiplier"] == 3


@pytest.mark.asyncio
async def test_open_geotiff_allows_generic_media_type(tmp_path: Path) -> None:
    path = tmp_path / "data.tif"
    path.touch()
    asset = _asset(AssetLocation(path.as_uri()), media_type="application/octet-stream")
    opened = object()
    with patch("async_geotiff.GeoTIFF.open", new=AsyncMock(return_value=opened)) as open_mock:
        assert await Client().assets.open_geotiff(asset) is opened
    open_mock.assert_awaited_once()


def test_native_sync_asset_helpers(tmp_path: Path) -> None:
    source = tmp_path / "data.bin"
    source.write_bytes(b"payload")
    asset = _asset(AssetLocation(source.as_uri()))
    destination = tmp_path / "nested" / "copy.bin"
    client = storage.Client()
    assert assert_type(client.assets.read_bytes(asset=asset, max_bytes=len(b"payload")), bytes) == b"payload"
    assert b"".join(assert_type(client.assets.iter_bytes(asset=asset), Iterator[bytes])) == b"payload"
    assert assert_type(client.assets.download(asset=asset, destination=destination), Path) == destination
    assert client.assets.resolve(asset).href == source.as_uri()
    with pytest.raises(ValueError, match="max_bytes=2"):
        client.assets.read_bytes(asset, max_bytes=2)
    with pytest.raises(FileExistsError):
        client.assets.download(asset, destination, overwrite=False)
    source.unlink()
    with pytest.raises(FileNotFoundError):
        client.assets.download(asset, destination)
    assert destination.read_bytes() == b"payload"
    assert list(destination.parent.iterdir()) == [destination]


@pytest.mark.asyncio
async def test_tbx_asset_resolution_fallback_and_validation(tmp_path: Path) -> None:
    from tilebox.errors import AuthenticationError, NotFoundError  # noqa: PLC0415

    (tmp_path / "flights").mkdir()
    (tmp_path / "flights" / "scene #1?.tif").write_bytes(b"tbx-cog")
    fallback_file = tmp_path / "fallback.tif"
    fallback_file.write_bytes(b"fallback-cog")
    store = LocalStore(tmp_path)

    asset = _asset(
        "tbx://My-Drone-Bucket/flights/scene%20%231%3F.tif",
        alternates={"file": fallback_file.as_uri()},
        media_type="image/tiff; application=geotiff",
    )

    # Sync client prefers tbx://, preserves uppercase slug, unquotes path, and uses read-only open_obstore.
    sync_client = storage.Client()
    with patch.object(sync_client, "open_obstore", return_value=store) as lookup:
        resolved = sync_client.assets.resolve(asset)
        assert resolved.store is store
        assert resolved.path == "flights/scene #1?.tif"
        assert resolved.href == "tbx://My-Drone-Bucket/flights/scene%20%231%3F.tif"
        assert sync_client.assets.read_bytes(asset) == b"tbx-cog"
        lookup.assert_called_with("tbx://My-Drone-Bucket", write=False)

    # Async client prefers tbx:// and forwards open_geotiff cleanly.
    async_client = Client()
    with patch.object(async_client, "open_obstore", new=AsyncMock(return_value=store)) as async_lookup:
        resolved = await async_client.assets.resolve(asset)
        assert resolved.store is store
        assert resolved.path == "flights/scene #1?.tif"
        assert await async_client.assets.read_bytes(asset) == b"tbx-cog"
        with patch("async_geotiff.GeoTIFF.open", new_callable=AsyncMock) as opened:
            await async_client.assets.open_geotiff(asset)
            opened.assert_awaited_once_with("flights/scene #1?.tif", store=store, prefetch=32768, multiplier=2.0)
        async_lookup.assert_awaited_with("tbx://My-Drone-Bucket", write=False)

    # When tbx:// fails with auth/not-found, both sync and async clients fall back to a supported alternate.
    for error in (AuthenticationError("missing key"), NotFoundError("not found")):
        with patch.object(sync_client, "open_obstore", side_effect=error):
            assert sync_client.assets.resolve(asset).href == fallback_file.as_uri()
            assert sync_client.assets.read_bytes(asset) == b"fallback-cog"
        with patch.object(async_client, "open_obstore", new=AsyncMock(side_effect=error)):
            fallback_resolved = await async_client.assets.resolve(asset)
            assert fallback_resolved.href == fallback_file.as_uri()
            assert await async_client.assets.read_bytes(asset) == b"fallback-cog"

        # Without alternates, failure surfaces clearly.
        tbx_only = _asset("tbx://My-Drone-Bucket/flights/scene%20%231%3F.tif")
        with (
            patch.object(async_client, "open_obstore", new=AsyncMock(side_effect=error)),
            pytest.raises(ValueError, match="unable to resolve asset"),
        ):
            await async_client.assets.resolve(tbx_only)

    # Malformed tbx:// URIs and any STAC storage scheme (even UNSPECIFIED) are rejected before calling open_obstore.
    with patch.object(async_client, "open_obstore", new=AsyncMock(side_effect=AssertionError("must not call"))):
        for bad_href in (
            "tbx:my-bucket/file.tif",
            "tbx://my-bucket",
            "tbx://my-bucket/",
            "tbx://my-bucket//file.tif",
            "tbx://user@my-bucket/file.tif",
            "tbx://my-bucket:8080/file.tif",
            "tbx://my-bucket/file.tif?",
            "tbx://my-bucket/file.tif#",
            "tbx://my-bucket/file.tif?q=1",
            "tbx://my-bucket/file.tif#frag",
            "tbx://my-bucket/file\n.tif",
            "tbx://bad_slug/file.tif",
            "tbx://my-bucket/../file.tif",
            "tbx://my-bucket/%2e%2e/file.tif",
            "tbx://my-bucket/%2Ffile.tif",
        ):
            with pytest.raises(ValueError, match="unable to resolve asset"):
                await async_client.assets.resolve(_asset(AssetLocation(bad_href)))

        for scheme in (StorageScheme(), StorageScheme(known_type=KnownStorageType.AWS_S3)):
            with pytest.raises(ValueError, match="unsupported URI/storage combination"):
                await async_client.assets.resolve(
                    _asset(AssetLocation("tbx://my-bucket/file.tif", storage_schemes={"s": scheme}))
                )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_href",
    [
        "s3://bucket/file.tif?",
        "s3://bucket/file.tif#",
        "s3://bucket/file\n.tif",
        "s3://user@bucket/file.tif",
        "s3://bucket:9000/file.tif",
        "gs://bucket/file.tif?",
        "gs://user@bucket/file.tif",
        "az://account/container/file.tif?",
        "abfs://user:pass@account.dfs.core.windows.net/file.tif",
        "file://remote/tmp/file.tif",
        "file:///tmp/file.tif?",
        "file:/tmp/file.tif",
    ],
)
async def test_rejects_malformed_storage_uris(bad_href: str) -> None:
    with pytest.raises(ValueError, match="unable to resolve asset"):
        await Client().assets.resolve(_asset(AssetLocation(bad_href)))


@pytest.mark.parametrize("location", ["my-bucket", UUID(int=42)])
def test_sync_location_helpers(location: str | UUID, tmp_path: Path) -> None:
    (tmp_path / "file").write_bytes(b"hello")
    target = tmp_path / "copy"
    client = storage.Client()
    loc = client[location]
    with patch.object(client, "_open_location_obstore", return_value=LocalStore(tmp_path)) as lookup:
        assert assert_type(loc.read_bytes("file"), bytes) == b"hello"
        assert b"".join(assert_type(loc.iter_bytes("file"), Iterator[bytes])) == b"hello"
        assert assert_type(loc.download("file", destination=target), Path) == target
        assert target.read_bytes() == b"hello"
        lookup.assert_called_with(location, write=False)
        lookup.reset_mock()
        if isinstance(location, str):
            uri = f"tbx://{location}/file"
            assert assert_type(client.read_bytes(uri), bytes) == b"hello"
            assert assert_type(loc.read_bytes(uri), bytes) == b"hello"
            assert b"".join(assert_type(client.iter_bytes(uri), Iterator[bytes])) == b"hello"
            assert assert_type(client.download(uri, destination=target), Path) == target
            lookup.assert_called_with(location, write=False)
            lookup.reset_mock()
        with pytest.raises(ValueError, match="bucket-relative"):
            loc.read_bytes("/file")
        with pytest.raises(ValueError, match="not a URI"):
            loc.read_bytes("s3://my-bucket/file")
        if isinstance(location, str):
            with pytest.raises(ValueError, match="does not match"):
                loc.read_bytes("tbx://other-bucket/file")
        lookup.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("location", ["my-bucket", UUID(int=42)])
async def test_async_location_helpers(location: str | UUID, tmp_path: Path) -> None:
    source = tmp_path / "file"
    source.write_bytes(b"hello")
    target = tmp_path / "copy"
    store = LocalStore(tmp_path)
    client = Client()
    loc = client[location]
    with patch.object(client, "_open_location_obstore", new=AsyncMock(return_value=store)) as lookup:
        assert assert_type(await loc.read_bytes("file"), bytes) == b"hello"
        chunks = assert_type(loc.iter_bytes("file"), AsyncIterator[bytes])
        assert b"".join([chunk async for chunk in chunks]) == b"hello"
        assert assert_type(await loc.download("file", target, overwrite=True), Path) == target
        with patch("async_geotiff.GeoTIFF.open", new_callable=AsyncMock) as opened:
            await loc.open_geotiff("file")
            opened.assert_awaited_once_with("file", store=store, prefetch=32768, multiplier=2.0)
        if isinstance(location, str):
            uri = f"tbx://{location}/file"
            assert assert_type(await client.read_bytes(uri), bytes) == b"hello"
            uri_chunks = assert_type(client.iter_bytes(uri), AsyncIterator[bytes])
            assert b"".join([chunk async for chunk in uri_chunks]) == b"hello"
            assert assert_type(await client.download(uri, target, overwrite=True), Path) == target
            with patch("async_geotiff.GeoTIFF.open", new_callable=AsyncMock) as opened:
                await client.open_geotiff(uri)
                opened.assert_awaited_once_with("file", store=store, prefetch=32768, multiplier=2.0)
        lookup.assert_awaited_with(location, write=False)


def test_sync_deprecated_asset_shortcuts_warn_and_preserve_signature(tmp_path: Path) -> None:
    import inspect  # noqa: PLC0415

    source = tmp_path / "data.bin"
    source.write_bytes(b"payload")
    asset = _asset(AssetLocation(source.as_uri()))
    destination = tmp_path / "copy.bin"
    client: Any = storage.Client()

    assert list(inspect.signature(storage.Client.read_bytes).parameters) == ["self", "uri", "max_bytes"]
    assert list(inspect.signature(storage.Client.download).parameters) == [
        "self",
        "uri",
        "destination",
        "overwrite",
    ]

    with pytest.warns(DeprecationWarning, match=r"client\.assets\.read_bytes"):
        assert client.read_bytes(asset) == b"payload"
    with pytest.warns(DeprecationWarning, match=r"client\.assets\.read_bytes"):
        assert client.read_bytes(asset=asset, max_bytes=16) == b"payload"
    with pytest.warns(DeprecationWarning, match=r"client\.assets\.iter_bytes"):
        assert b"".join(client.iter_bytes(asset)) == b"payload"
    with pytest.warns(DeprecationWarning, match=r"client\.assets\.download"):
        assert client.download(asset, destination) == destination
    assert destination.read_bytes() == b"payload"
    with pytest.warns(DeprecationWarning, match=r"client\.assets\.download"):
        assert client.download(asset=asset, destination=destination, overwrite=True) == destination

    # Non-Asset bad inputs do not trigger the asset deprecation warning.
    with pytest.raises((TypeError, ValueError)):
        client.read_bytes(123)


@pytest.mark.asyncio
async def test_async_deprecated_asset_shortcuts_warn_and_preserve_signature(tmp_path: Path) -> None:
    import inspect  # noqa: PLC0415

    source = tmp_path / "data.tif"
    source.write_bytes(b"tiff-bytes")
    asset = _asset(AssetLocation(source.as_uri()), media_type="image/tiff; application=geotiff")
    destination = tmp_path / "copy.tif"
    client: Any = Client()

    assert list(inspect.signature(Client.read_bytes).parameters) == ["self", "uri", "max_bytes"]
    assert list(inspect.signature(Client.open_geotiff).parameters) == [
        "self",
        "uri",
        "prefetch",
        "multiplier",
    ]

    with pytest.warns(DeprecationWarning, match=r"client\.assets\.read_bytes"):
        assert await client.read_bytes(asset) == b"tiff-bytes"
    with pytest.warns(DeprecationWarning, match=r"client\.assets\.read_bytes"):
        assert await client.read_bytes(asset=asset, max_bytes=16) == b"tiff-bytes"
    with pytest.warns(DeprecationWarning, match=r"client\.assets\.iter_bytes"):
        assert b"".join([chunk async for chunk in client.iter_bytes(asset)]) == b"tiff-bytes"
    with pytest.warns(DeprecationWarning, match=r"client\.assets\.download"):
        assert await client.download(asset, destination) == destination
    assert destination.read_bytes() == b"tiff-bytes"

    opened = object()
    with (
        patch("async_geotiff.GeoTIFF.open", new=AsyncMock(return_value=opened)) as open_mock,
        pytest.warns(DeprecationWarning, match=r"client\.assets\.open_geotiff"),
    ):
        assert await client.open_geotiff(asset, prefetch=1024) is opened
    assert open_mock.call_args.kwargs["prefetch"] == 1024


@pytest.mark.parametrize(
    ("href", "expected_root", "expected_path"),
    [
        ("file:///C:/Users/runner/AppData/Local/Temp/first", "C:\\", "Users/runner/AppData/Local/Temp/first"),
        ("file://localhost/C:/Users/foo%20bar/scene.tif", "C:\\", "Users/foo bar/scene.tif"),
        (r"C:\Users\runner\scene.tif", "C:\\", "Users/runner/scene.tif"),
    ],
)
def test_windows_file_uris_resolve_to_drive_anchor_and_posix_path(
    href: str, expected_root: str, expected_path: str
) -> None:
    from tilebox.storage.assets import stores as asset_stores  # noqa: PLC0415
    from tilebox.storage.assets.registry import Registry  # noqa: PLC0415

    class _FakeWindowsPath(PureWindowsPath):
        def absolute(self) -> "_FakeWindowsPath":
            # Mimic Windows Path.absolute(): drive-less rooted paths like /C:/... resolve onto the CWD drive.
            if not self.drive and self.root == "\\":
                return _FakeWindowsPath("D:" + str(self))
            return self

    with (
        patch.object(asset_stores.os, "name", "nt"),
        patch.object(asset_stores, "Path", _FakeWindowsPath),
    ):
        spec, object_path, _, _ = Registry.default().resolve(AssetLocation(href))

    assert spec.backend == "file"
    assert spec.root == expected_root
    assert object_path == expected_path
