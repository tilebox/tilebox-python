"""Build native obstore stores from storage access sessions."""

import asyncio
import inspect
import re
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from concurrent.futures import Future
from datetime import UTC, datetime
from ipaddress import ip_address
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from obstore.store import AzureStore, GCSStore, LocalStore, S3Store

from _tilebox.time import timestamp_to_datetime
from _tilebox.uuid import must_uuid_to_uuid_message, uuid_message_to_uuid
from tilebox.storage.objects import validate_slug
from tilebox.storage.proto.workflows.v1.storage_access_pb import (
    CreateStorageAccessSessionRequest,
    StorageAccessPermission,
    StorageAccessSession,
    StorageCredentialMode,
)

if TYPE_CHECKING:
    from obstore.store import AzureSASToken, GCSCredential, ObjectStore, S3Credential, S3CredentialProvider

_Renew = Callable[[], StorageAccessSession | Awaitable[StorageAccessSession]]
_Credential = TypeVar("_Credential")
_MISSING = object()


class StoreCredentialProvider:
    """Per-store credential callback backed by a shared :class:`SharedCredentialState`."""

    def __init__(self, state: "SharedCredentialState") -> None:
        self._state = state
        self.last_returned: Any = _MISSING

    def fork(self) -> "StoreCredentialProvider":
        """Create a sibling provider sharing the same underlying credential state and renewal cycle."""
        return self._state.for_store()

    def __call__(self) -> Any:
        return self._state.fetch(self)


class SharedCredentialState:
    """Share one credential provider across a root ``ObjectStore`` and any prefix-scoped clones.

    Each store gets its own :class:`StoreCredentialProvider` tracking the last grant it received:
    - If an unexpired grant is already cached and new to this store, it is reused with zero RPCs.
    - If a store asks again after receiving the current grant (``obstore``'s refresh window triggered),
      the underlying provider is invoked once to renew and the resolved grant is cached for all stores.

    Supports both synchronous and async (awaitable) credential providers without caching unawaited coroutines.
    """

    def __init__(self, provider: Callable[[], Any]) -> None:
        self._provider = provider
        self._lock = Lock()
        self._pending: Future[Any] | None = None
        self._unclaimed: Awaitable[Any] | None = None
        self._current: Any = None
        self._expires_at: datetime | None = None

    def for_store(self) -> StoreCredentialProvider:
        return StoreCredentialProvider(self)

    def fetch(self, caller: StoreCredentialProvider) -> Any:
        with self._lock:
            if self._pending is not None:
                return self._resolve_async(self._pending, caller)
            current = self._current
            if (
                current is not None
                and current is not caller.last_returned
                and (self._expires_at is None or datetime.now(UTC) < self._expires_at)
            ):
                caller.last_returned = current
                return current
            fresh = self._provider()
            if inspect.isawaitable(fresh):
                self._pending = Future()
                self._unclaimed = fresh
                return self._resolve_async(self._pending, caller)
            self._record(fresh, caller)
            return fresh

    async def _resolve_async(self, pending: Future[Any], caller: StoreCredentialProvider) -> Any:
        with self._lock:
            awaitable = self._unclaimed if pending is self._pending else None
            if awaitable is not None:
                self._unclaimed = None
        if awaitable is None:
            credential = await asyncio.shield(asyncio.wrap_future(pending))
            with self._lock:
                caller.last_returned = credential
            return credential
        try:
            credential = await awaitable
        except BaseException as err:
            with self._lock:
                pending.set_exception(err)
                self._pending = None
            raise
        with self._lock:
            self._record(credential, caller)
            pending.set_result(credential)
            self._pending = None
        return credential

    def _record(self, credential: Any, caller: StoreCredentialProvider) -> None:
        self._current = credential
        self._expires_at = credential.get("expires_at") if isinstance(credential, Mapping) else None
        caller.last_returned = credential


def _join_store_prefixes(base: str | None, child: str | None) -> str | None:
    base_clean = (base or "").strip("/")
    child_clean = (child or "").strip("/")
    if base_clean and child_clean:
        return f"{base_clean}/{child_clean}"
    return base_clean or child_clean or None


def clone_store_with_prefix(
    store: "ObjectStore",
    sub_prefix: str | None,
    *,
    credential_provider: Callable[[], Any] | None = None,
) -> "ObjectStore":
    """Return a view of ``store`` scoped to ``sub_prefix`` sharing its credential state."""
    if not sub_prefix and credential_provider is None:
        return store

    raw_provider = getattr(store, "credential_provider", None)
    if credential_provider is not None:
        provider: Any = credential_provider
    elif isinstance(raw_provider, StoreCredentialProvider):
        provider = raw_provider.fork()
    else:
        provider = raw_provider

    if isinstance(store, S3Store):
        cfg = dict(store.config)
        if "endpoint_url_s3" in cfg:
            cfg["aws_endpoint_url_s3"] = cfg.pop("endpoint_url_s3")
        return S3Store(
            config=cfg,
            prefix=_join_store_prefixes(store.prefix, sub_prefix),
            client_options=store.client_options,
            retry_config=store.retry_config,
            credential_provider=provider,
        )
    if isinstance(store, GCSStore):
        return GCSStore(
            config=dict(store.config),
            prefix=_join_store_prefixes(store.prefix, sub_prefix),
            client_options=store.client_options,
            retry_config=store.retry_config,
            credential_provider=provider,
        )
    if isinstance(store, AzureStore):
        return AzureStore(
            config=dict(store.config),
            prefix=_join_store_prefixes(store.prefix, sub_prefix),
            client_options=store.client_options,
            retry_config=store.retry_config,
            credential_provider=provider,
        )
    if isinstance(store, LocalStore):
        root = store.prefix if store.prefix is not None else Path("/")
        target = root / sub_prefix if sub_prefix else root
        return LocalStore(target, mkdir=True, automatic_cleanup=True)
    raise TypeError(f"Prefix-scoped open_obstore is not supported for {type(store).__name__}")


def _s3_store(  # noqa: PLR0913
    bucket: str,
    region: str,
    endpoint: str,
    path_style: bool,
    *,
    unsigned: bool = False,
    requester_pays: bool = False,
    provider: "S3CredentialProvider | None" = None,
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


def _managed_target(session: StorageAccessSession) -> tuple[str | bool, ...]:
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
    raise ValueError("invalid storage session credentials, coordinates or expiry")


def _expiry(session: StorageAccessSession) -> datetime | None:
    return timestamp_to_datetime(session.expires_at) if session.expires_at is not None else None


def _provider(
    session: StorageAccessSession,
    renew: _Renew,
    convert: Callable[[StorageAccessSession, datetime | None], _Credential],
) -> Callable[[], _Credential | Coroutine[Any, Any, _Credential]]:
    target = _managed_target(session)
    location_id = session.storage_location_id
    expiry = _expiry(session)
    if expiry is None:
        static = convert(session, None)
        return lambda: static
    seed: _Credential | None = convert(session, expiry)

    def refreshed(result: StorageAccessSession) -> _Credential:
        if (
            result.storage_location_id != location_id
            or _mode(result) != StorageCredentialMode.TILEBOX_MANAGED
            or _managed_target(result) != target
        ):
            raise ValueError("renewed session changed storage target or credential type")
        return convert(result, _expiry(result))

    async def wait(result: Awaitable[StorageAccessSession]) -> _Credential:
        return refreshed(await result)

    def credentials() -> _Credential | Coroutine[Any, Any, _Credential]:
        # obstore caches the first grant and calls us again when it needs a refresh.
        nonlocal seed
        initial, seed = seed, None
        if initial is not None:
            return initial
        result = renew()
        return refreshed(result) if isinstance(result, StorageAccessSession) else wait(result)

    return SharedCredentialState(credentials).for_store()


def _s3_credentials(session: StorageAccessSession, expiry: datetime | None) -> "S3Credential":
    conn = session.s3
    assert conn is not None
    return {
        "access_key_id": conn.access_key_id,
        "secret_access_key": conn.secret_access_key,
        "token": conn.session_token or None,
        "expires_at": expiry,
    }


def _gcs_credentials(session: StorageAccessSession, expiry: datetime | None) -> "GCSCredential":
    assert session.gcs is not None
    return {"token": session.gcs.access_token, "expires_at": expiry}


def _azure_credentials(session: StorageAccessSession, expiry: datetime | None) -> "AzureSASToken":
    assert session.azure is not None
    return {"sas_token": session.azure.sas_token, "expires_at": expiry}


def _mode(session: StorageAccessSession) -> StorageCredentialMode | None:
    connections = [c for c in (session.s3, session.gcs, session.azure, session.local) if c is not None]
    if len(connections) != 1:
        raise ValueError("expected exactly one storage connection")
    cloud = session.s3 or session.gcs or session.azure
    if cloud is None:
        return None
    if cloud.credential_mode not in (
        StorageCredentialMode.ANONYMOUS,
        StorageCredentialMode.CLIENT_MANAGED,
        StorageCredentialMode.TILEBOX_MANAGED,
    ):
        raise ValueError("unknown storage credential mode")
    return cloud.credential_mode


def session_store(session: StorageAccessSession, renew: _Renew) -> "ObjectStore":
    mode = _mode(session)
    unsigned = mode == StorageCredentialMode.ANONYMOUS
    managed = mode == StorageCredentialMode.TILEBOX_MANAGED
    if (local := session.local) is not None:
        if not local.path or session.expires_at is not None:
            raise ValueError("invalid local storage session")
        return LocalStore(local.path)
    if (s3 := session.s3) is not None:
        return _s3_store(
            s3.bucket,
            s3.region,
            s3.endpoint,
            s3.force_path_style,
            requester_pays=s3.requester_pays,
            unsigned=unsigned,
            provider=_provider(session, renew, _s3_credentials) if managed else None,
        )
    if (gcs := session.gcs) is not None:
        return GCSStore(
            gcs.bucket,
            base_url="https://storage.googleapis.com",
            skip_signature=unsigned,
            config={"bearer_token": ""} if unsigned else {},  # Don't load ambient credentials for unsigned reads.
            credential_provider=_provider(session, renew, _gcs_credentials) if managed else None,
        )
    azure = session.azure
    assert azure is not None
    return AzureStore(
        azure.container,
        account_name=azure.account_name,
        endpoint=azure.endpoint,
        use_emulator=False,
        use_fabric_endpoint=False,
        skip_signature=unsigned,
        credential_provider=_provider(session, renew, _azure_credentials) if managed else None,
    )


def session_request(slug: str | UUID, write: bool | None) -> CreateStorageAccessSessionRequest:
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
    return CreateStorageAccessSessionRequest(slug=validate_slug(slug), access=permission)


def renewal_request(
    session: StorageAccessSession, request: CreateStorageAccessSessionRequest
) -> CreateStorageAccessSessionRequest:
    location_id = must_uuid_to_uuid_message(uuid_message_to_uuid(session.storage_location_id))
    if request.id is not None and request.id != location_id:
        raise ValueError("storage session returned a different location ID")
    return CreateStorageAccessSessionRequest(id=location_id, access=request.access)
