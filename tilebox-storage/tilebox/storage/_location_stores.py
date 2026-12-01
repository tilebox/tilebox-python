"""Build native obstore stores from storage-location metadata and session grants."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Coroutine
from datetime import UTC, datetime
from ipaddress import ip_address
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import parse_qs, urlsplit

from obstore.store import AzureStore, GCSStore, LocalStore, S3Store

from _tilebox.time import timestamp_to_datetime
from _tilebox.workflows.v1.storage_access_pb import StorageAccessSession
from _tilebox.workflows.v1.storage_location_pb import StorageLocationReference, StorageType

if TYPE_CHECKING:
    from obstore.store import AzureSASToken, GCSCredential, ObjectStore, S3Credential, S3CredentialProvider

_Renew = Callable[[], StorageAccessSession | Awaitable[StorageAccessSession]]
_Credential = TypeVar("_Credential")
_REFERENCES = {
    StorageType.AWS_S3: "aws_s3_bucket",
    StorageType.GCS: "gcs_bucket",
    StorageType.AZURE_BLOB: "azure_blob",
    StorageType.CLOUDFLARE_R2: "r2_bucket",
    StorageType.TIGRIS: "tigris_bucket",
    StorageType.S3_COMPATIBLE: "s3_compatible_bucket",
    StorageType.LOCAL: "local",
}


def _s3_store(  # noqa: PLR0913
    bucket: str,
    region: str,
    endpoint: str,
    path_style: bool,
    *,
    unsigned: bool = False,
    requester_pays: bool = False,
    provider: S3CredentialProvider | None = None,
) -> S3Store:
    if unsigned and requester_pays:
        raise ValueError("AWS Requester Pays is incompatible with anonymous access")
    origin = urlsplit(endpoint)
    if (
        not re.fullmatch(r"[\w.-]+", bucket, re.ASCII)
        or not region
        or origin.scheme not in {"http", "https"}
        or not origin.hostname
        or origin.username is not None
        or origin.query
        or origin.fragment
        or origin.path not in {"", "/"}
    ):
        raise ValueError("invalid S3 storage location")
    # IP literals cannot have a bucket subdomain, and dotted bucket names do
    # not match wildcard TLS certificates.
    try:
        ip_address(origin.hostname)
    except ValueError:
        virtual_hosted = not path_style and not (origin.scheme == "https" and "." in bucket)
    else:
        virtual_hosted = False
    host = f"{bucket}.{origin.netloc}" if virtual_hosted else origin.netloc
    return S3Store(
        bucket,
        region=region,
        aws_endpoint_url_s3=f"{origin.scheme}://{host}",
        virtual_hosted_style_request=virtual_hosted,
        s3_express=False,
        skip_signature=unsigned,
        request_payer=requester_pays,
        client_options={"allow_http": origin.scheme == "http"},
        credential_provider=provider,
    )


def direct_store(reference: StorageLocationReference) -> ObjectStore | None:
    fields = [name for name in _REFERENCES.values() if getattr(reference, name) is not None]
    if fields != [_REFERENCES.get(reference.type)]:
        raise ValueError("storage location type does not match provider coordinates")
    if reference.local is not None:
        return None
    ref = getattr(reference, fields[0])
    access = ref.access
    methods = [field.name for field in access.desc().fields if access.has_field(field.name)] if access else []
    if len(methods) != 1:
        raise ValueError("storage location has no configured object access method")
    if methods[0] not in {"anonymous", "client_managed"}:
        return None
    return _direct_cloud(reference, methods[0] == "anonymous")


def _direct_cloud(reference: StorageLocationReference, unsigned: bool) -> ObjectStore:
    if (ref := reference.gcs_bucket) is not None:
        # skip_signature alone still makes obstore load ambient credential files.
        return GCSStore(
            ref.bucket,
            base_url="https://storage.googleapis.com",
            skip_signature=unsigned,
            config={"bearer_token": ""} if unsigned else {},
        )
    if (ref := reference.azure_blob) is not None:
        account = ref.storage_account_resource_id.rsplit("/", 1)[-1].lower()
        if not re.fullmatch(r"[a-z0-9]{3,24}", account):
            raise ValueError("invalid Azure storage account")
        return AzureStore(
            ref.container,
            account_name=account,
            endpoint=f"https://{account}.blob.core.windows.net",
            use_emulator=False,
            use_fabric_endpoint=False,
            skip_signature=unsigned,
        )
    if (ref := reference.aws_s3_bucket) is not None:
        suffix = "amazonaws.com.cn" if ref.region.startswith("cn-") else "amazonaws.com"
        return _s3_store(
            ref.bucket,
            ref.region,
            f"https://s3.{ref.region}.{suffix}",
            False,
            unsigned=unsigned,
            requester_pays=ref.requester_pays,
        )
    if (ref := reference.r2_bucket) is not None:
        return _s3_store(ref.bucket, "auto", ref.endpoint, True)
    if (ref := reference.tigris_bucket) is not None:
        return _s3_store(ref.bucket, "auto", "https://t3.storage.dev", False)
    ref = reference.s3_compatible_bucket
    assert ref is not None
    return _s3_store(ref.bucket, ref.region or "auto", ref.endpoint, ref.force_path_style, unsigned=unsigned)


def _target(session: StorageAccessSession) -> tuple[str | bool, ...]:
    if sum(c is not None for c in (session.s3, session.gcs, session.azure, session.local)) != 1:
        raise ValueError("expected exactly one storage connection")
    expiring = session.expires_at is not None
    if (s3 := session.s3) is not None:
        if not s3.access_key_id or not s3.secret_access_key or (bool(s3.session_token) != expiring):
            raise ValueError("invalid S3 session credentials or expiry")
        return "s3", s3.endpoint, s3.bucket, s3.region, s3.force_path_style, s3.requester_pays, expiring
    if (gcs := session.gcs) is not None and gcs.bucket and gcs.access_token and expiring:
        return "gcs", gcs.bucket
    if (azure := session.azure) is not None and all(
        (azure.account_name, azure.container, azure.endpoint, azure.sas_token, expiring)
    ):
        sas = parse_qs(azure.sas_token, keep_blank_values=True)
        if len(sas.get("sig", [])) != 1 or not sas["sig"][0]:
            raise ValueError("invalid Azure SAS signature")
        # A replacement SAS may rotate its signature and validity period, not
        # its signed resource, permissions, protocol or IP range.
        scope = tuple("&".join(sas.get(key, [])) for key in ("sr", "sp", "spr", "sip"))
        return "azure", azure.account_name, azure.container, azure.endpoint, *scope
    if session.local is not None and session.local.path and not expiring:
        return "local", session.local.path
    raise ValueError("invalid storage session credentials, coordinates or expiry")


def _expiry(session: StorageAccessSession) -> datetime | None:
    return timestamp_to_datetime(session.expires_at) if session.expires_at is not None else None


def _provider(
    session: StorageAccessSession,
    renew: _Renew,
    convert: Callable[[StorageAccessSession, datetime | None], _Credential],
) -> Callable[[], _Credential | Coroutine[Any, Any, _Credential]]:
    target = _target(session)
    expiry = _expiry(session)
    if expiry is None:
        static = convert(session, None)
        return lambda: static
    seed: _Credential | None = convert(session, expiry)

    def refreshed(result: StorageAccessSession) -> _Credential:
        if _target(result) != target:
            raise ValueError("renewed session changed storage target or credential type")
        expires = _expiry(result)
        if expires is not None and expires <= datetime.now(UTC):
            raise ValueError("renewed storage session has expired")
        return convert(result, expires)

    async def wait(result: Awaitable[StorageAccessSession]) -> _Credential:
        return refreshed(await result)

    def credentials() -> _Credential | Coroutine[Any, Any, _Credential]:
        # obstore owns the credential cache. Hand it the seed at most once and
        # check the clock here: the store may sit unused past the seed's expiry.
        nonlocal seed
        initial, seed = seed, None
        if initial is not None and expiry > datetime.now(UTC):
            return initial
        result = renew()
        return refreshed(result) if isinstance(result, StorageAccessSession) else wait(result)

    return credentials


def _s3_credentials(session: StorageAccessSession, expiry: datetime | None) -> S3Credential:
    conn = session.s3
    assert conn is not None
    return {
        "access_key_id": conn.access_key_id,
        "secret_access_key": conn.secret_access_key,
        "token": conn.session_token or None,
        "expires_at": expiry,
    }


def _gcs_credentials(session: StorageAccessSession, expiry: datetime | None) -> GCSCredential:
    assert session.gcs is not None
    return {"token": session.gcs.access_token, "expires_at": expiry}


def _azure_credentials(session: StorageAccessSession, expiry: datetime | None) -> AzureSASToken:
    assert session.azure is not None
    return {"sas_token": session.azure.sas_token, "expires_at": expiry}


def session_store(session: StorageAccessSession, renew: _Renew) -> ObjectStore:
    _target(session)
    if (local := session.local) is not None:
        return LocalStore(local.path)
    if (s3 := session.s3) is not None:
        return _s3_store(
            s3.bucket,
            s3.region,
            s3.endpoint,
            s3.force_path_style,
            requester_pays=s3.requester_pays,
            provider=_provider(session, renew, _s3_credentials),
        )
    if (gcs := session.gcs) is not None:
        return GCSStore(
            gcs.bucket,
            base_url="https://storage.googleapis.com",
            skip_signature=False,
            credential_provider=_provider(session, renew, _gcs_credentials),
        )
    azure = session.azure
    assert azure is not None
    return AzureStore(
        azure.container,
        account_name=azure.account_name,
        endpoint=azure.endpoint,
        use_emulator=False,
        use_fabric_endpoint=False,
        skip_signature=False,
        credential_provider=_provider(session, renew, _azure_credentials),
    )
