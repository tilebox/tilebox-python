# ruff: noqa: S106 -- all credential values here are synthetic test fixtures.
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import obstore
import pytest
from obstore.exceptions import GenericError, UnauthenticatedError
from obstore.store import AzureStore, GCSStore, LocalStore, S3Store
from protobuf.wkt.google.protobuf.empty_pb import Empty

from _tilebox.time import datetime_to_timestamp
from _tilebox.workflows.v1 import storage_access_pb as access
from _tilebox.workflows.v1 import storage_location_pb as locations
from tilebox.storage._location_stores import direct_store, session_store


def _s3(key: str, lifetime: int | None = 600) -> access.StorageAccessSession:
    return access.StorageAccessSession(
        expires_at=datetime_to_timestamp(datetime.now(UTC) + timedelta(seconds=lifetime))
        if lifetime is not None
        else None,
        s3=access.StorageS3Connection(
            bucket="images",
            region="auto",
            endpoint="https://storage.example.test",
            access_key_id=key,
            secret_access_key="example",
            session_token="temp" if lifetime is not None else "",
        ),
    )


@pytest.mark.parametrize(
    ("reference", "url"),
    [
        (
            locations.StorageLocationReference(
                type=locations.StorageType.AWS_S3,
                aws_s3_bucket=locations.AWSS3BucketReference(
                    bucket="images", region="cn-north-1", access=access.AWSS3StorageAccess(client_managed=Empty())
                ),
            ),
            "https://images.s3.cn-north-1.amazonaws.com.cn/key",
        ),
        (
            locations.StorageLocationReference(
                type=locations.StorageType.TIGRIS,
                tigris_bucket=locations.TigrisBucketReference(
                    bucket="images", access=access.TigrisStorageAccess(client_managed=Empty())
                ),
            ),
            "https://images.t3.storage.dev/key",
        ),
        (
            locations.StorageLocationReference(
                type=locations.StorageType.CLOUDFLARE_R2,
                r2_bucket=locations.R2BucketReference(
                    bucket="images",
                    endpoint="https://account.eu.r2.cloudflarestorage.com",
                    access=access.R2StorageAccess(client_managed=Empty()),
                ),
            ),
            "https://account.eu.r2.cloudflarestorage.com/images/key",
        ),
        (
            locations.StorageLocationReference(
                type=locations.StorageType.S3_COMPATIBLE,
                s3_compatible_bucket=locations.S3CompatibleBucketReference(
                    bucket="images",
                    endpoint="http://localhost:9000/",
                    force_path_style=True,
                    access=access.S3CompatibleStorageAccess(client_managed=Empty()),
                ),
            ),
            "http://localhost:9000/images/key",
        ),
    ],
)
def test_client_managed_coordinates(
    reference: locations.StorageLocationReference, url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ambient")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "ambient-secret")
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "https://wrong.example")
    store = direct_store(reference)
    assert isinstance(store, S3Store)
    signed = obstore.sign(store, "GET", "key", timedelta(minutes=1))
    assert signed.partition("?")[0] == url
    assert parse_qs(urlsplit(signed).query)["X-Amz-Credential"][0].startswith("ambient/")


@pytest.mark.parametrize("host", ["127.0.0.1", "[::1]"])
def test_s3_ip_endpoint_signs_bucket_in_path(host: str) -> None:
    grant = _s3("seed")
    assert grant.s3 is not None
    grant.s3.endpoint = f"http://{host}:9000"
    store = session_store(grant, Mock())
    assert isinstance(store, S3Store)
    assert obstore.sign(store, "GET", "key", timedelta(seconds=1)).partition("?")[0] == f"http://{host}:9000/images/key"


def test_unsigned_gcs_and_azure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(tmp_path / "missing.json"))
    gcs = direct_store(
        locations.StorageLocationReference(
            type=locations.StorageType.GCS,
            gcs_bucket=locations.GCSBucketReference(bucket="images", access=access.GCSStorageAccess(anonymous=Empty())),
        )
    )
    assert isinstance(gcs, GCSStore)
    assert gcs.config["skip_signature"] == "true"
    with pytest.raises(GenericError, match=r"missing\.json"):
        direct_store(
            locations.StorageLocationReference(
                type=locations.StorageType.GCS,
                gcs_bucket=locations.GCSBucketReference(
                    bucket="images", access=access.GCSStorageAccess(client_managed=Empty())
                ),
            )
        )
    azure = direct_store(
        locations.StorageLocationReference(
            type=locations.StorageType.AZURE_BLOB,
            azure_blob=locations.AzureBlobReference(
                container="images",
                storage_account_resource_id="/storageAccounts/Account",
                access=access.AzureBlobStorageAccess(anonymous=Empty()),
            ),
        )
    )
    assert isinstance(azure, AzureStore)
    assert azure.config["endpoint"] == "https://account.blob.core.windows.net"
    assert azure.config["skip_signature"] == "true"


def test_local_uses_session_directory(tmp_path: Path) -> None:
    ref = locations.StorageLocationReference(
        type=locations.StorageType.LOCAL, local=locations.LocalReference(path="/metadata-only")
    )
    assert direct_store(ref) is None
    renew = Mock()
    store = session_store(access.StorageAccessSession(local=access.StorageLocalConnection(path=str(tmp_path))), renew)
    assert isinstance(store, LocalStore)
    obstore.put(store, "key", b"payload")
    assert (tmp_path / "key").read_bytes() == b"payload"
    renew.assert_not_called()


def test_unconfigured_is_not_ambient_and_gcs_hmac_is_managed() -> None:
    bucket = locations.GCSBucketReference(bucket="images")
    ref = locations.StorageLocationReference(type=locations.StorageType.GCS, gcs_bucket=bucket)
    with pytest.raises(ValueError, match="no configured object access"):
        direct_store(ref)
    bucket.access = access.GCSStorageAccess(static_s3=access.StaticS3CredentialsAccess())
    assert direct_store(ref) is None
    grant = _s3("hmac", None)
    assert grant.s3 is not None
    grant.s3.endpoint = "https://storage.googleapis.com"
    grant.s3.force_path_style = True
    renew = Mock()
    store = session_store(grant, renew)
    assert isinstance(store, S3Store)
    signed = obstore.sign(store, "GET", "key", timedelta(seconds=1))
    assert signed.startswith("https://storage.googleapis.com/images/key?")
    assert "X-Amz-Credential=hmac%2F" in signed
    renew.assert_not_called()


def test_expired_seed_renews_before_native_signing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "https://wrong.example")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ambient")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "ambient-secret")
    monkeypatch.setenv("AWS_SKIP_SIGNATURE", "true")
    renew = Mock(return_value=_s3("renewed"))
    store = session_store(_s3("expired", -1), renew)
    assert isinstance(store, S3Store)
    renew.assert_not_called()
    signed = obstore.sign(store, "GET", "key", timedelta(seconds=1))
    assert signed.startswith("https://images.storage.example.test/key?")
    assert "X-Amz-Credential=renewed%2F" in signed
    renew.assert_called_once_with()


def test_unsigned_and_managed_http_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[tuple[str, str | None, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self) -> None:
            requests.append((self.path, self.headers.get("Authorization"), self.headers.get("x-amz-request-payer")))
            self.send_response(404)
            self.end_headers()

    monkeypatch.setenv("AWS_SKIP_SIGNATURE", "true")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ambient")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "ambient-secret")
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        endpoint = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            ref = locations.StorageLocationReference(
                type=locations.StorageType.S3_COMPATIBLE,
                s3_compatible_bucket=locations.S3CompatibleBucketReference(
                    bucket="images",
                    endpoint=endpoint,
                    force_path_style=True,
                    access=access.S3CompatibleStorageAccess(anonymous=Empty()),
                ),
            )
            unsigned = direct_store(ref)
            assert isinstance(unsigned, S3Store)
            with pytest.raises(FileNotFoundError):
                obstore.head(unsigned, "key")
            grant = _s3("seed")
            assert grant.s3 is not None
            grant.s3.endpoint = endpoint
            grant.s3.force_path_style = True
            with pytest.raises(FileNotFoundError):
                obstore.head(session_store(grant, Mock()), "key")
            grant.s3.requester_pays = True
            with pytest.raises(FileNotFoundError):
                obstore.head(session_store(grant, Mock()), "key")
        finally:
            server.shutdown()
            thread.join()
    assert requests[0] == ("/images/key", None, None)
    path, auth, payer = requests[1]
    assert payer is None
    assert path == "/images/key"
    assert auth is not None
    assert "Credential=seed/" in auth
    _, auth, payer = requests[2]
    assert payer == "requester"
    assert auth is not None
    assert "x-amz-request-payer" in auth


@pytest.mark.asyncio
async def test_native_async_sign_awaits_renewal() -> None:
    async def renew() -> access.StorageAccessSession:
        return _s3("async")

    store = session_store(_s3("expired", -1), renew)
    assert isinstance(store, S3Store)
    assert "X-Amz-Credential=async%2F" in await obstore.sign_async(store, "GET", "key", timedelta(seconds=1))


@pytest.mark.parametrize(
    "change",
    [
        "endpoint",
        "bucket",
        "region",
        "force_path_style",
        "requester_pays",
        "static",
        "expired",
        "no-token",
        "rpc-error",
        "provider",
    ],
)
def test_rejected_refresh_cannot_use_seed_or_ambient_credentials(change: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ambient")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "ambient-secret")
    grant = _s3("refreshed", -1 if change == "expired" else 600)
    assert grant.s3 is not None
    if change in {"endpoint", "bucket", "region"}:
        setattr(grant.s3, change, "other")
    elif change in {"force_path_style", "requester_pays"}:
        setattr(grant.s3, change, True)
    elif change == "no-token":
        grant.s3.session_token = ""
    elif change == "static":
        grant = _s3("static", None)
    elif change == "provider":
        grant = access.StorageAccessSession(local=access.StorageLocalConnection(path="/"))
    renew = Mock(return_value=grant, side_effect=RuntimeError("renewal failed") if change == "rpc-error" else None)
    store = session_store(_s3("expired", -1), renew)
    assert isinstance(store, S3Store)
    with pytest.raises(UnauthenticatedError):
        obstore.sign(store, "GET", "key", timedelta(seconds=1))
    renew.assert_called_once_with()


def test_gcs_and_azure_grants_are_bound_to_seed_target(monkeypatch: pytest.MonkeyPatch) -> None:
    expires = datetime.now(UTC) + timedelta(minutes=5)
    monkeypatch.setenv("GOOGLE_BASE_URL", "https://wrong.example")
    monkeypatch.setenv("AZURE_STORAGE_ENDPOINT", "https://wrong.example")
    gcs = access.StorageAccessSession(
        expires_at=datetime_to_timestamp(expires),
        gcs=access.StorageGCSConnection(bucket="images", access_token="bearer"),
    )
    renewed = access.StorageAccessSession(
        expires_at=gcs.expires_at, gcs=access.StorageGCSConnection(bucket="other", access_token="new")
    )
    store = session_store(gcs, lambda: renewed)
    assert isinstance(store, GCSStore)
    assert store.config["base_url"] == "https://storage.googleapis.com"
    assert store.credential_provider is not None
    assert store.credential_provider() == {"expires_at": expires, "token": "bearer"}
    with pytest.raises(ValueError, match="changed storage target"):
        store.credential_provider()
    azure = access.StorageAccessSession(
        expires_at=gcs.expires_at,
        azure=access.StorageAzureConnection(
            endpoint="https://account.blob.core.windows.net",
            account_name="account",
            container="images",
            sas_token="sig=s%2Fb&sp=r",
        ),
    )
    az = session_store(azure, lambda: azure)
    assert isinstance(az, AzureStore)
    assert az.config["endpoint"] == "https://account.blob.core.windows.net"
    assert az.credential_provider is not None
    assert az.credential_provider() == {"sas_token": "sig=s%2Fb&sp=r", "expires_at": expires}
    assert azure.azure is not None
    azure.azure.sas_token = "sig=fresh&sp=rw"  # noqa: S105
    with pytest.raises(ValueError, match="changed storage target"):
        az.credential_provider()
    azure.azure.sas_token = "sig=fresh&sp=r"  # noqa: S105
    assert az.credential_provider() == {"sas_token": "sig=fresh&sp=r", "expires_at": expires}
    azure.azure.container = "other"
    with pytest.raises(ValueError, match="changed storage target"):
        az.credential_provider()
