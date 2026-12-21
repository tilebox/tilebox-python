# ruff: noqa: S106 -- all credential values here are synthetic test fixtures.
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import obstore
import pytest
from obstore.exceptions import GenericError, UnauthenticatedError
from obstore.store import AzureStore, GCSStore, LocalStore, S3Store

from _tilebox.time import datetime_to_timestamp
from _tilebox.uuid import must_uuid_to_uuid_message
from tilebox.storage.location_stores import session_store
from tilebox.storage.proto.workflows.v1 import storage_access_pb as access

_ID = must_uuid_to_uuid_message(UUID("a43ffe65-39e9-47ec-b9d6-74eaa2d85b76"))
Mode = access.StorageCredentialMode


def _s3(key: str, lifetime: int | None = 600) -> access.StorageAccessSession:
    return access.StorageAccessSession(
        storage_location_id=_ID,
        expires_at=datetime_to_timestamp(datetime.now(UTC) + timedelta(seconds=lifetime))
        if lifetime is not None
        else None,
        s3=access.StorageS3Connection(
            credential_mode=Mode.TILEBOX_MANAGED,
            bucket="images",
            region="auto",
            endpoint="https://storage.example.test",
            access_key_id=key,
            secret_access_key="example",
            session_token="temp" if lifetime is not None else "",
        ),
    )


@pytest.mark.parametrize(
    ("endpoint", "region", "path_style", "url"),
    [
        (
            "https://s3.cn-north-1.amazonaws.com.cn",
            "cn-north-1",
            False,
            "https://images.s3.cn-north-1.amazonaws.com.cn/key",
        ),
        (
            "https://t3.storage.dev",
            "auto",
            False,
            "https://images.t3.storage.dev/key",
        ),
        (
            "https://account.eu.r2.cloudflarestorage.com",
            "auto",
            True,
            "https://account.eu.r2.cloudflarestorage.com/images/key",
        ),
        (
            "http://localhost:9000/",
            "auto",
            True,
            "http://localhost:9000/images/key",
        ),
    ],
)
def test_client_managed_coordinates(
    endpoint: str,
    region: str,
    path_style: bool,
    url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ambient")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "ambient-secret")
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "https://wrong.example")
    renew = Mock()
    store = session_store(
        access.StorageAccessSession(
            storage_location_id=_ID,
            s3=access.StorageS3Connection(
                endpoint=endpoint,
                bucket="images",
                region=region,
                force_path_style=path_style,
                credential_mode=Mode.CLIENT_MANAGED,
            ),
        ),
        renew,
    )
    assert isinstance(store, S3Store)
    signed = obstore.sign(store, "GET", "key", timedelta(minutes=1))
    assert signed.partition("?")[0] == url
    assert parse_qs(urlsplit(signed).query)["X-Amz-Credential"][0].startswith("ambient/")
    renew.assert_not_called()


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
    session = access.StorageAccessSession(
        storage_location_id=_ID, gcs=access.StorageGCSConnection(bucket="images", credential_mode=Mode.ANONYMOUS)
    )
    gcs = session_store(session, Mock())
    assert isinstance(gcs, GCSStore)
    assert gcs.config["skip_signature"] == "true"
    assert session.gcs is not None
    session.gcs.credential_mode = Mode.CLIENT_MANAGED
    with pytest.raises(GenericError, match=r"missing\.json"):
        session_store(session, Mock())
    azure = session_store(
        access.StorageAccessSession(
            storage_location_id=_ID,
            azure=access.StorageAzureConnection(
                container="images",
                account_name="account",
                endpoint="https://account.blob.core.windows.net",
                credential_mode=Mode.ANONYMOUS,
            ),
        ),
        Mock(),
    )
    assert isinstance(azure, AzureStore)
    assert azure.config["endpoint"] == "https://account.blob.core.windows.net"
    assert azure.config["skip_signature"] == "true"


def test_local_uses_session_directory(tmp_path: Path) -> None:
    renew = Mock()
    store = session_store(
        access.StorageAccessSession(storage_location_id=_ID, local=access.StorageLocalConnection(path=str(tmp_path))),
        renew,
    )
    assert isinstance(store, LocalStore)
    obstore.put(store, "key", b"payload")
    assert (tmp_path / "key").read_bytes() == b"payload"
    renew.assert_not_called()


def test_gcs_hmac_is_managed() -> None:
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


def test_native_sign_renews_after_expired_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "https://wrong.example")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ambient")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "ambient-secret")
    monkeypatch.setenv("AWS_SKIP_SIGNATURE", "true")
    renew = Mock(return_value=_s3("renewed"))
    store = session_store(_s3("expired", -1), renew)
    assert isinstance(store, S3Store)
    assert "X-Amz-Credential=expired%2F" in obstore.sign(store, "GET", "key", timedelta(seconds=1))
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
            unsigned = session_store(
                access.StorageAccessSession(
                    storage_location_id=_ID,
                    s3=access.StorageS3Connection(
                        bucket="images",
                        endpoint=endpoint,
                        region="auto",
                        force_path_style=True,
                        credential_mode=Mode.ANONYMOUS,
                    ),
                ),
                Mock(),
            )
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
    assert "X-Amz-Credential=expired%2F" in await obstore.sign_async(store, "GET", "key", timedelta(seconds=1))
    assert "X-Amz-Credential=async%2F" in await obstore.sign_async(store, "GET", "key", timedelta(seconds=1))


@pytest.mark.parametrize(
    "change",
    [
        "endpoint",
        "bucket",
        "region",
        "force_path_style",
        "requester_pays",
        "credential_mode",
        "storage_location_id",
        "rpc-error",
        "provider",
    ],
)
def test_rejected_refresh_cannot_use_seed_or_ambient_credentials(change: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ambient")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "ambient-secret")
    grant = _s3("refreshed")
    assert grant.s3 is not None
    if change in {"endpoint", "bucket", "region"}:
        setattr(grant.s3, change, "other")
    elif change in {"force_path_style", "requester_pays"}:
        setattr(grant.s3, change, True)
    elif change == "credential_mode":
        grant.s3.credential_mode = Mode.CLIENT_MANAGED
    elif change == "storage_location_id":
        grant.storage_location_id = must_uuid_to_uuid_message(UUID(int=17))
    elif change == "provider":
        grant = access.StorageAccessSession(storage_location_id=_ID, local=access.StorageLocalConnection(path="/"))
    renew = Mock(return_value=grant, side_effect=RuntimeError("renewal failed") if change == "rpc-error" else None)
    store = session_store(_s3("expired", -1), renew)
    assert isinstance(store, S3Store)
    assert "X-Amz-Credential=expired%2F" in obstore.sign(store, "GET", "key", timedelta(seconds=1))
    with pytest.raises(UnauthenticatedError):
        obstore.sign(store, "GET", "key", timedelta(seconds=1))
    renew.assert_called_once_with()


def test_expiring_tokenless_hosted_s3_session_renews_cleanly() -> None:
    """Tilebox-hosted buckets return expiring S3 keys without a session_token."""
    seed = access.StorageAccessSession(
        storage_location_id=_ID,
        expires_at=datetime_to_timestamp(datetime.now(UTC) + timedelta(seconds=-1)),
        s3=access.StorageS3Connection(
            credential_mode=Mode.TILEBOX_MANAGED,
            endpoint="https://t3.storage.dev",
            bucket="tbx-prod-abc123",
            region="auto",
            access_key_id="hosted-ak-1",
            secret_access_key="hosted-sk-1",
            session_token="",
        ),
    )
    refreshed = access.StorageAccessSession(
        storage_location_id=_ID,
        expires_at=datetime_to_timestamp(datetime.now(UTC) + timedelta(hours=1)),
        s3=access.StorageS3Connection(
            credential_mode=Mode.TILEBOX_MANAGED,
            endpoint="https://t3.storage.dev",
            bucket="tbx-prod-abc123",
            region="auto",
            access_key_id="hosted-ak-2",
            secret_access_key="hosted-sk-2",
            session_token="",
        ),
    )
    renew = Mock(return_value=refreshed)
    store = session_store(seed, renew)
    assert isinstance(store, S3Store)
    first_url = obstore.sign(store, "GET", "key", timedelta(seconds=60))
    assert "X-Amz-Credential=hosted-ak-1%2F" in first_url
    assert "X-Amz-Security-Token" not in first_url
    second_url = obstore.sign(store, "GET", "key", timedelta(seconds=60))
    assert "X-Amz-Credential=hosted-ak-2%2F" in second_url
    assert "X-Amz-Security-Token" not in second_url
    renew.assert_called_once_with()


def test_gcs_and_azure_grants_are_bound_to_seed_target(monkeypatch: pytest.MonkeyPatch) -> None:
    expires = datetime.now(UTC) + timedelta(minutes=5)
    monkeypatch.setenv("GOOGLE_BASE_URL", "https://wrong.example")
    monkeypatch.setenv("AZURE_STORAGE_ENDPOINT", "https://wrong.example")
    gcs = access.StorageAccessSession(
        storage_location_id=_ID,
        expires_at=datetime_to_timestamp(expires),
        gcs=access.StorageGCSConnection(bucket="images", access_token="bearer", credential_mode=Mode.TILEBOX_MANAGED),
    )
    renewed = access.StorageAccessSession(
        storage_location_id=_ID,
        expires_at=gcs.expires_at,
        gcs=access.StorageGCSConnection(bucket="other", access_token="new", credential_mode=Mode.TILEBOX_MANAGED),
    )
    store = session_store(gcs, lambda: renewed)
    assert isinstance(store, GCSStore)
    assert store.config["base_url"] == "https://storage.googleapis.com"
    assert store.credential_provider is not None
    assert store.credential_provider() == {"expires_at": expires, "token": "bearer"}
    with pytest.raises(ValueError, match="changed storage target"):
        store.credential_provider()
    # Non-expiring managed GCS token is accepted as static credentials.
    static_gcs = session_store(
        access.StorageAccessSession(
            storage_location_id=_ID,
            gcs=access.StorageGCSConnection(
                bucket="images", access_token="static-bearer", credential_mode=Mode.TILEBOX_MANAGED
            ),
        ),
        lambda: renewed,
    )
    assert isinstance(static_gcs, GCSStore)
    assert static_gcs.credential_provider is not None
    assert static_gcs.credential_provider() == {"expires_at": None, "token": "static-bearer"}

    azure = access.StorageAccessSession(
        storage_location_id=_ID,
        expires_at=gcs.expires_at,
        azure=access.StorageAzureConnection(
            credential_mode=Mode.TILEBOX_MANAGED,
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
    assert az.credential_provider() == {"sas_token": "sig=fresh&sp=rw", "expires_at": expires}
    azure.azure.container = "other"
    with pytest.raises(ValueError, match="changed storage target"):
        az.credential_provider()
