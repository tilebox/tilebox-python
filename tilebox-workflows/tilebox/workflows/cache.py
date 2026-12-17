import asyncio
import importlib
import inspect
import re
import sys
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import KW_ONLY, dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from threading import Lock
from types import MappingProxyType
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    Protocol,
    TypeAlias,
    TypeVar,
    cast,
    overload,
)
from uuid import UUID

import msgspec

from tilebox.workflows.legacy_cache import (
    AmazonS3Cache,
    AzureBlobCache,
    GoogleStorageCache,
    InMemoryCache,
    JobCache,
    LocalFileSystemCache,
    NoCache,
    NoCacheError,
    ObstoreCache,
    _NoLegacyCache,
)

if TYPE_CHECKING:
    from obstore import ListResult, ObjectMeta
    from obstore.store import ObjectStore

    from tilebox.storage import Client as StorageClient
else:
    ObjectStore = Any

__all__ = [
    "AmazonS3Cache",
    "AsyncCacheGroup",
    "AsyncCacheView",
    "AzureBlobCache",
    "Cache",
    "CacheCodec",
    "CacheGroup",
    "CacheLike",
    "CacheTarget",
    "CacheView",
    "GoogleStorageCache",
    "InMemoryCache",
    "JobCache",
    "LocalFileSystemCache",
    "NoCache",
    "NoCacheError",
    "ObstoreCache",
]

_T = TypeVar("_T")
_V = TypeVar("_V")

_DEFAULT_CACHE_NAME = "default"
_CACHE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SLUG_RE = re.compile(r"^[a-zA-Z0-9-]{1,100}$")
_NIL_UUID = UUID(int=0)

_RAW_BYTES_PREFIX = b"\x01B"
_MSGSPEC_JSON_PREFIX = b"\x01J"
_CLOUDPICKLE_PREFIX = b"\x01P"

_MAX_CACHED_RAW_STORES = 128
_MAX_MEMORY_JOBS = 32

_MISSING: Any = object()


class CacheCodec(Protocol):
    """Protocol for custom job-cache entry serializers.

    Implement `dumps(value) -> bytes` and `loads(data) -> Any`. Optionally implement
    `loads_typed(data, target_type)` to decode and validate entries when callers pass
    `type=...` to `get()`.
    """

    def dumps(self, value: Any) -> bytes: ...

    def loads(self, data: bytes) -> Any: ...


CacheTarget: TypeAlias = str | UUID | Path | ObjectStore
CacheCodecLike: TypeAlias = Literal["msgspec", "cloudpickle"] | CacheCodec


class _MsgspecCodec:
    """Default versioned codec for raw bytes and workflow-serializable JSON values."""

    def dumps(self, value: Any) -> bytes:
        if isinstance(value, bytes):
            return _RAW_BYTES_PREFIX + value
        from tilebox.workflows._serialization import encode_json_value  # noqa: PLC0415

        return _MSGSPEC_JSON_PREFIX + encode_json_value(value)

    def loads(self, data: bytes) -> Any:
        return self.loads_typed(data, Any)

    def loads_typed(self, data: bytes, target_type: Any) -> Any:
        if data.startswith(_RAW_BYTES_PREFIX):
            return msgspec.convert(data[2:], type=target_type)
        if data.startswith(_MSGSPEC_JSON_PREFIX):
            from tilebox.workflows._serialization import decode_json  # noqa: PLC0415

            return decode_json(data[2:], target_type)
        raise ValueError(
            "Invalid cache entry format for codec 'msgspec'. "
            "If this entry was written with another codec (such as 'cloudpickle'), configure the same codec on this runner."
        )


class _CloudpickleCodec:
    """Opt-in codec using cloudpickle for arbitrary Python objects in trusted workflows."""

    def _module(self) -> Any:
        try:
            return importlib.import_module("cloudpickle")
        except ImportError as err:
            raise ImportError(
                "The 'cloudpickle' cache codec requires the 'cloudpickle' package. "
                "Install it with 'uv add cloudpickle' or 'pip install cloudpickle'."
            ) from err

    def dumps(self, value: Any) -> bytes:
        if type(value) is bytes:
            return _RAW_BYTES_PREFIX + value
        return _CLOUDPICKLE_PREFIX + cast(bytes, self._module().dumps(value))

    def loads(self, data: bytes) -> Any:
        if data.startswith(_RAW_BYTES_PREFIX):
            return data[2:]
        if not data.startswith(_CLOUDPICKLE_PREFIX):
            raise ValueError(
                "Invalid cache entry format for codec 'cloudpickle'. "
                "Ensure all runners sharing this cache are configured with the same codec."
            )
        return self._module().loads(data[2:])


_MSGSPEC_CODEC = _MsgspecCodec()
_CLOUDPICKLE_CODEC = _CloudpickleCodec()


def _decode_value(codec: CacheCodec, data: bytes, target_type: Any) -> Any:
    if target_type is _MISSING or target_type is Any:
        return codec.loads(data)
    loads_typed = getattr(codec, "loads_typed", None)
    if loads_typed is not None:
        return loads_typed(data, target_type)
    return codec.loads(data)


def _validate_cache_name(name: str) -> str:
    if not isinstance(name, str) or not _CACHE_NAME_RE.fullmatch(name):
        raise ValueError(
            f"Invalid cache name {name!r}: expected 1-64 ASCII letters, digits, dots, underscores, or hyphens, "
            "starting with a letter or digit."
        )
    return name


def _validate_relative_path(path: str, *, allow_empty: bool, label: str) -> str:
    if not isinstance(path, str):
        raise TypeError(f"{label} must be a str, got {type(path).__name__}")
    if path == "":
        if allow_empty:
            return ""
        raise ValueError(f"{label} must not be empty")
    if path.startswith("/") or path.endswith("/") or "\\" in path or "\x00" in path:
        raise ValueError(
            f"Invalid {label} {path!r}: must be a clean relative POSIX path without leading or trailing '/'"
        )
    if any(segment in ("", ".", "..") for segment in path.split("/")):
        raise ValueError(f"Invalid {label} {path!r}: must not contain empty, '.', or '..' path segments")
    return path


def _validate_target(target: CacheTarget) -> None:
    if isinstance(target, str):
        if not _SLUG_RE.fullmatch(target):
            raise ValueError(
                f"Invalid storage location slug {target!r}: expected 1-100 ASCII letters, digits, or hyphens."
            )
        return
    if isinstance(target, UUID):
        if target == _NIL_UUID:
            raise ValueError("Storage location UUID must not be Nil")
        return
    if isinstance(target, Path):
        return
    if "obstore" in sys.modules:
        from obstore.store import AzureStore, GCSStore, LocalStore, MemoryStore, S3Store  # noqa: PLC0415

        if isinstance(target, (S3Store, GCSStore, AzureStore, LocalStore, MemoryStore)):
            return
    raise TypeError(
        f"Invalid cache target {type(target).__name__!r}: expected a storage location slug, UUID, Path, "
        "or writable obstore ObjectStore."
    )


def _resolve_codec(codec: CacheCodecLike) -> CacheCodec:
    match codec:
        case "msgspec":
            return _MSGSPEC_CODEC
        case "cloudpickle":
            return _CLOUDPICKLE_CODEC
        case str():
            raise ValueError(
                f"Unknown cache codec {codec!r}: expected 'msgspec', 'cloudpickle', or a CacheCodec object."
            )
    if callable(getattr(codec, "dumps", None)) and callable(getattr(codec, "loads", None)):
        return codec
    raise TypeError(
        f"Invalid cache codec {type(codec).__name__!r}: expected 'msgspec', 'cloudpickle', "
        "or an object with callable dumps() and loads() methods."
    )


@dataclass(frozen=True, slots=True)
class Cache:
    """Configuration for a job-scoped workflow runner cache.

    Performs local validation only and no network I/O at construction time. When `target` is a
    saved Tilebox storage location (slug or UUID), the runner lazily opens it once with write
    access using the runner's credentials.

    Args:
        target: Saved Tilebox storage location slug or UUID, local `Path` directory (opened lazily
            as a `LocalStore` with `mkdir=True`), or writable `obstore` store such as `MemoryStore()`.
        prefix: Relative POSIX prefix inside the bucket or store. Defaults to `"cache"`; pass `""`
            to store jobs at the root.
        codec: Entry serializer: `"msgspec"` (default, raw `bytes` plus JSON/dataclasses),
            `"cloudpickle"` (opt-in for trusted writers, requires the `cloudpickle` package), or a
            custom `CacheCodec` implementing `dumps(value) -> bytes` and `loads(data) -> Any`.

    Raises:
        TypeError: If `target` or `codec` has an unsupported type.
        ValueError: If `target` is an invalid slug or Nil UUID, `prefix` is not a clean relative
            POSIX path, or `codec` is an unknown string name.
    """

    target: CacheTarget
    _: KW_ONLY
    prefix: str = "cache"
    codec: CacheCodecLike = "msgspec"

    def __post_init__(self) -> None:
        _validate_target(self.target)
        _validate_relative_path(self.prefix, allow_empty=True, label="prefix")
        _resolve_codec(self.codec)


CacheLike: TypeAlias = Cache | CacheTarget


def _as_cache(value: CacheLike) -> Cache:
    return value if isinstance(value, Cache) else Cache(value)


def _normalize_caches(
    *,
    cache: CacheLike | JobCache | None = None,
    caches: Mapping[str, CacheLike] | None = None,
    warn_legacy: bool = True,
) -> tuple[dict[str, Cache], JobCache | None]:
    """Normalize runner cache arguments into named ``Cache`` configs or a deprecated legacy ``JobCache``."""
    if cache is not None and caches is not None:
        raise ValueError("Specify either 'cache' or 'caches', not both.")

    if cache is not None:
        if isinstance(cache, JobCache):
            if warn_legacy and not isinstance(cache, _NoLegacyCache):
                warnings.warn(
                    f"Passing legacy {type(cache).__name__} to Runner(cache=...) is deprecated; "
                    "pass a storage location slug or tilebox.workflows.Cache(...) instead.",
                    DeprecationWarning,
                    stacklevel=3,
                )
            return {}, cache
        return {_DEFAULT_CACHE_NAME: _as_cache(cache)}, None

    if caches is not None:
        if not isinstance(caches, Mapping):
            raise TypeError(
                f"'caches' must be a mapping of cache names to Cache configurations, got {type(caches).__name__}"
            )
        normalized: dict[str, Cache] = {}
        names_by_lower: dict[str, str] = {}
        for name, config in caches.items():
            _validate_cache_name(name)
            previous = names_by_lower.setdefault(name.lower(), name)
            if previous != name:
                raise ValueError(f"Cache names {previous!r} and {name!r} differ only by case.")
            if isinstance(config, JobCache):
                raise TypeError(
                    f"Cache {name!r} uses deprecated {type(config).__name__}, which is not supported in 'caches'. "
                    "Use a storage location slug, obstore ObjectStore, or tilebox.workflows.Cache(...)."
                )
            normalized[name] = _as_cache(config)
        return normalized, None

    return {}, None


def _default_cache(views: Mapping[str, _V]) -> _V:
    if _DEFAULT_CACHE_NAME in views:
        return views[_DEFAULT_CACHE_NAME]
    if not views:
        raise NoCacheError(
            "No cache configured on this runner. Specify a cache using Runner(cache=...) or Runner(caches=...)."
        )
    available = ", ".join(repr(name) for name in sorted(views))
    raise NoCacheError(
        f"No 'default' cache configured on this runner (available caches: {available}). "
        "Access a named cache via context.caches[name] or configure a 'default' cache."
    )


def _job_date_segment(job_id: UUID) -> str:
    """Extract UTC YYYYMMDD from a ULID / UUIDv7 job ID's top 48-bit millisecond timestamp."""
    timestamp_seconds = (job_id.int >> 80) // 1000
    try:
        dt = datetime.fromtimestamp(timestamp_seconds, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return "00000000"
    return f"{dt.year:04d}{dt.month:02d}{dt.day:02d}"


def _job_root_prefix(prefix: str, job_id: UUID, cache_name: str) -> str:
    date = _job_date_segment(job_id)
    return "/".join(part for part in (prefix, date, str(job_id), cache_name) if part)


def _join_prefixes(base: str | None, child: str) -> str:
    base_clean = (base or "").strip("/")
    child_clean = child.strip("/")
    if base_clean and child_clean:
        return f"{base_clean}/{child_clean}"
    return base_clean or child_clean


class _StoreCredentialProvider:
    """Per-store credential callback backed by a shared :class:`_SharedCredentialState`."""

    def __init__(self, state: "_SharedCredentialState") -> None:
        self._state = state
        self.last_returned: Any = _MISSING

    def __call__(self) -> Any:
        return self._state.fetch(self)


class _SharedCredentialState:
    """Share one credential provider across a cache's ``entries`` store and per-job ``raw`` stores.

    A single Tilebox storage location powers both the runner's key-value ``entries`` store and each job's
    prefix-scoped ``raw`` store returned by ``open_store()``. Without sharing, every derived store would call
    the underlying provider independently and mint an extra ``CreateStorageAccessSession`` RPC.

    Each derived store gets its own :class:`_StoreCredentialProvider` tracking the last grant it received:
    - If a newer, unexpired grant is already cached, sibling stores reuse it with zero RPCs.
    - If a store asks again after receiving the current grant (``obstore``'s refresh window triggered), the
      underlying provider is invoked once to renew and the resolved grant is cached for all stores.

    Supports both synchronous and async (awaitable) credential providers without caching unawaited coroutines.
    """

    def __init__(self, provider: Callable[[], Any]) -> None:
        self._provider = provider
        self._lock = Lock()
        self._pending: Future[Any] | None = None
        self._unclaimed: Awaitable[Any] | None = None
        self._current: Any = None
        self._expires_at: datetime | None = None

    def for_store(self) -> Callable[[], Any]:
        return _StoreCredentialProvider(self)

    def fetch(self, caller: _StoreCredentialProvider) -> Any:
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

    async def _resolve_async(self, pending: Future[Any], caller: _StoreCredentialProvider) -> Any:
        # The first caller that actually starts awaiting owns the refresh.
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

    def _record(self, credential: Any, caller: _StoreCredentialProvider) -> None:
        self._current = credential
        self._expires_at = credential.get("expires_at") if isinstance(credential, Mapping) else None
        caller.last_returned = credential


def _clone_store_with_prefix(
    store: ObjectStore,
    sub_prefix: str | None,
    shared_creds: _SharedCredentialState | None,
) -> ObjectStore:
    from obstore.store import AzureStore, GCSStore, LocalStore, S3Store  # noqa: PLC0415

    provider = shared_creds.for_store() if shared_creds is not None else getattr(store, "credential_provider", None)

    if isinstance(store, S3Store):
        cfg = dict(store.config)
        if "endpoint_url_s3" in cfg:
            cfg["aws_endpoint_url_s3"] = cfg.pop("endpoint_url_s3")
        prefix = _join_prefixes(store.prefix, sub_prefix) if sub_prefix else store.prefix
        return S3Store(
            config=cfg,
            prefix=prefix,
            client_options=store.client_options,
            retry_config=store.retry_config,
            credential_provider=provider,
        )
    if isinstance(store, GCSStore):
        prefix = _join_prefixes(store.prefix, sub_prefix) if sub_prefix else store.prefix
        return GCSStore(
            config=dict(store.config),
            prefix=prefix,
            client_options=store.client_options,
            retry_config=store.retry_config,
            credential_provider=provider,
        )
    if isinstance(store, AzureStore):
        prefix = _join_prefixes(store.prefix, sub_prefix) if sub_prefix else store.prefix
        return AzureStore(
            config=dict(store.config),
            prefix=prefix,
            client_options=store.client_options,
            retry_config=store.retry_config,
            credential_provider=provider,
        )
    if isinstance(store, LocalStore):
        root = store.prefix if store.prefix is not None else Path("/")
        target_dir = root / sub_prefix if sub_prefix else root
        return LocalStore(target_dir, mkdir=True, automatic_cleanup=True)
    raise TypeError(f"Unsupported store type for prefixed raw access: {type(store).__name__}")


def _is_missing_error(store: ObjectStore, path: str, error: Exception, *, group: bool = False) -> bool:
    if isinstance(error, (FileNotFoundError, NotADirectoryError)):
        return True
    from obstore.exceptions import GenericError  # noqa: PLC0415
    from obstore.store import LocalStore  # noqa: PLC0415

    if isinstance(error, GenericError) and isinstance(store, LocalStore):
        target = (store.prefix or Path("/")) / path
        return not (target.is_dir() if group else target.is_file())
    return False


class _OpenedCacheBackend:
    """Runner-scoped opened store state for one named cache."""

    def __init__(self, entries_store: ObjectStore, shared_creds: _SharedCredentialState | None = None) -> None:
        self._entries = entries_store
        self.shared_creds = shared_creds
        self.raw_store_for_job = lru_cache(maxsize=_MAX_CACHED_RAW_STORES)(self._create_raw_store)

    def entries_for_job(self, _job_id: UUID) -> ObjectStore:
        return self._entries

    def _create_raw_store(self, _job_id: UUID, raw_prefix: str) -> ObjectStore:
        return _clone_store_with_prefix(self._entries, raw_prefix, self.shared_creds)


class _MemoryCacheBackend:
    def __init__(self) -> None:
        self._lock = Lock()
        self._stores = lru_cache(maxsize=_MAX_MEMORY_JOBS)(self._new_pair)

    @staticmethod
    def _new_pair(_job_id: UUID) -> tuple[ObjectStore, ObjectStore]:
        from obstore.store import MemoryStore  # noqa: PLC0415

        return MemoryStore(), MemoryStore()

    def entries_for_job(self, job_id: UUID) -> ObjectStore:
        with self._lock:
            return self._stores(job_id)[0]

    def raw_store_for_job(self, job_id: UUID, _raw_prefix: str) -> ObjectStore:
        with self._lock:
            return self._stores(job_id)[1]


class _CacheRegistry:
    """Runner-scoped cache definitions and lazy store opener."""

    def __init__(self, definitions: Mapping[str, Cache], storage: "StorageClient | None") -> None:
        self._definitions = dict(definitions)
        self._codecs = {name: _resolve_codec(cfg.codec) for name, cfg in self._definitions.items()}
        self._storage = storage
        self._open_locks = {name: Lock() for name in self._definitions}
        self._opened: dict[str, _OpenedCacheBackend | _MemoryCacheBackend] = {}

    def codec(self, name: str) -> CacheCodec:
        return self._codecs[name]

    def backend(self, name: str) -> _OpenedCacheBackend | _MemoryCacheBackend:
        opened = self._opened.get(name)
        if opened is not None:
            return opened
        with self._open_locks[name]:
            opened = self._opened.get(name)
            if opened is not None:
                return opened
            opened = self._open_backend(self._definitions[name])
            self._opened[name] = opened
            return opened

    async def backend_async(self, name: str) -> _OpenedCacheBackend | _MemoryCacheBackend:
        opened = self._opened.get(name)
        if opened is not None:
            return opened
        return await asyncio.to_thread(self.backend, name)

    def _open_backend(self, cfg: Cache) -> _OpenedCacheBackend | _MemoryCacheBackend:
        from obstore.store import AzureStore, GCSStore, LocalStore, MemoryStore, S3Store  # noqa: PLC0415

        target = cfg.target
        if isinstance(target, Path):
            return _OpenedCacheBackend(LocalStore(target, automatic_cleanup=True, mkdir=True))
        if isinstance(target, (str, UUID)):
            if self._storage is None:
                raise RuntimeError("Cannot open storage location cache without a runner storage client.")
            store = self._storage.open_obstore(target, write=True)
        else:
            store = target

        if isinstance(store, MemoryStore):
            return _MemoryCacheBackend()

        if isinstance(store, LocalStore):
            return _OpenedCacheBackend(LocalStore(store.prefix, automatic_cleanup=True, mkdir=True))

        if isinstance(store, (S3Store, GCSStore, AzureStore)) and store.credential_provider is not None:
            shared = _SharedCredentialState(store.credential_provider)
            entries_store = _clone_store_with_prefix(store, None, shared)
            return _OpenedCacheBackend(entries_store, shared)

        return _OpenedCacheBackend(store)

    def for_job(self, job_id: UUID) -> "tuple[Mapping[str, CacheView], Mapping[str, AsyncCacheView]]":
        sync_views: dict[str, CacheView] = {}
        async_views: dict[str, AsyncCacheView] = {}
        for name, cfg in self._definitions.items():
            job_root = _job_root_prefix(cfg.prefix, job_id, name)
            sync_views[name] = CacheView(self, name, job_id, job_root)
            async_views[name] = AsyncCacheView(self, name, job_id, job_root)
        return MappingProxyType(sync_views), MappingProxyType(async_views)


def _listed_names(result: "ListResult[Sequence[ObjectMeta]]", prefix: str, *, groups: bool) -> Iterator[str]:
    paths = (p.rstrip("/") for p in result["common_prefixes"]) if groups else (obj["path"] for obj in result["objects"])
    base = f"{prefix}/"
    for path in paths:
        if path.startswith(base):
            yield path.removeprefix(base)


class CacheGroup:
    """Synchronous key-value view over a job cache or nested subgroup.

    Supports mapping operations (`key in cache`, `cache[key]`, `cache[key] = value`,
    `del cache[key]`) as well as typed `get()` and nested `group()` namespaces. Instances are
    obtained from `context.cache`, `context.caches[name]`, or `CacheGroup.group()` rather than
    constructed directly.

    Args:
        registry: Internal cache registry managing backends and codecs.
        cache_name: Configured cache name within the runner.
        job_id: Job UUID isolating entries to a single job.
        entries_prefix: Relative storage prefix under which this group's entries are stored.
    """

    def __init__(self, registry: _CacheRegistry, cache_name: str, job_id: UUID, entries_prefix: str) -> None:
        self._registry = registry
        self._cache_name = cache_name
        self._job_id = job_id
        self._entries_prefix = entries_prefix

    def _entry_path(self, key: str) -> str:
        validated = _validate_relative_path(key, allow_empty=False, label="cache key")
        return f"{self._entries_prefix}/{validated}"

    def _store(self) -> ObjectStore:
        return self._registry.backend(self._cache_name).entries_for_job(self._job_id)

    def _codec(self) -> CacheCodec:
        return self._registry.codec(self._cache_name)

    def __contains__(self, key: str) -> bool:
        import obstore  # noqa: PLC0415

        path = self._entry_path(key)
        store = self._store()
        try:
            obstore.head(store, path)
        except Exception as err:
            if _is_missing_error(store, path, err):
                return False
            raise
        return True

    def __setitem__(self, key: str, value: Any) -> None:
        import obstore  # noqa: PLC0415

        path = self._entry_path(key)
        encoded = self._codec().dumps(value)
        obstore.put(self._store(), path, encoded)

    def __getitem__(self, key: str) -> Any:
        return self.get(key)

    def __delitem__(self, key: str) -> None:
        """Delete a cache entry.

        Raises ``KeyError`` if the store reports the key as missing (S3-compatible stores treat missing-key deletes
        as idempotent no-ops).
        """
        import obstore  # noqa: PLC0415

        path = self._entry_path(key)
        store = self._store()
        try:
            obstore.delete(store, path)
        except Exception as err:
            if _is_missing_error(store, path, err):
                raise KeyError(key) from None
            raise

    @overload
    def get(self, key: str) -> Any: ...

    @overload
    def get(self, key: str, default: Any) -> Any: ...

    @overload
    def get(self, key: str, *, type: type[_T]) -> _T: ...

    @overload
    def get(self, key: str, default: None, *, type: type[_T]) -> _T | None: ...

    @overload
    def get(self, key: str, default: _T, *, type: type[_T]) -> _T: ...

    @overload
    def get(self, key: str, default: Any = ..., *, type: Any) -> Any: ...

    def get(self, key: str, default: Any = _MISSING, *, type: Any = _MISSING) -> Any:  # noqa: A002
        """Read and decode a cache entry by key.

        When `type` is provided and the configured codec implements `loads_typed` (such as the
        default `"msgspec"` codec), decodes JSON payloads directly into `type`, including
        dataclasses and generic containers.

        Args:
            key: Clean relative POSIX key path within this group.
            default: Fallback value returned when `key` does not exist. Omit to raise `KeyError`
                on missing keys.
            type: Target Python type for typed decoding when supported by the codec.

        Returns:
            Decoded entry value when `key` exists, or `default` when `key` is missing and
            `default` was provided.

        Raises:
            KeyError: If `key` does not exist and no `default` was supplied.
            ValueError: If `key` is not a valid relative POSIX path or the stored bytes do not
                match the configured codec format.
        """
        import obstore  # noqa: PLC0415

        path = self._entry_path(key)
        store = self._store()
        try:
            raw = bytes(obstore.get(store, path).bytes())
        except Exception as err:
            if _is_missing_error(store, path, err):
                if default is _MISSING:
                    raise KeyError(key) from None
                return default
            raise
        return _decode_value(self._codec(), raw, type)

    def group(self, name: str) -> "CacheGroup":
        """Return a lazy view over a nested subgroup without making a network request.

        Args:
            name: Clean relative POSIX subgroup name or path.

        Returns:
            `CacheGroup` scoped to `<current_prefix>/<name>`.

        Raises:
            ValueError: If `name` is empty or not a valid relative POSIX path.
        """
        validated = _validate_relative_path(name, allow_empty=False, label="group name")
        return CacheGroup(self._registry, self._cache_name, self._job_id, f"{self._entries_prefix}/{validated}")

    def _names(self, *, groups: bool) -> Iterator[str]:
        import obstore  # noqa: PLC0415

        store = self._store()
        try:
            result = obstore.list_with_delimiter(store, self._entries_prefix)
        except Exception as err:
            if _is_missing_error(store, self._entries_prefix, err, group=True):
                return
            raise
        yield from _listed_names(result, self._entries_prefix, groups=groups)

    def keys(self) -> Iterator[str]:
        """List immediate entry keys in this group without downloading their values.

        Yields nothing if the group prefix does not exist yet.

        Yields:
            Entry key names directly under this group.
        """
        return self._names(groups=False)

    def groups(self) -> Iterator[str]:
        """List immediate subgroup names nested under this group.

        Yields nothing if the group prefix does not exist yet.

        Yields:
            Direct child subgroup names relative to this group.
        """
        return self._names(groups=True)

    def items(self) -> Iterator[tuple[str, Any]]:
        """Iterate over immediate `(key, value)` pairs in this group, fetching each value on demand.

        Yields:
            Tuples of `(key, decoded_value)` for every direct entry in this group.
        """
        for key in self.keys():
            yield key, self[key]

    def __iter__(self) -> Iterator[str]:
        return self.keys()


class CacheView(CacheGroup):
    """Root job-scoped synchronous cache view exposed via `context.cache` and `context.caches[name]`."""

    def __init__(self, registry: _CacheRegistry, cache_name: str, job_id: UUID, job_root: str) -> None:
        super().__init__(registry, cache_name, job_id, f"{job_root}/entries")
        self._raw_prefix = f"{job_root}/raw"

    def open_store(self) -> ObjectStore:
        """Open a raw `obstore` `ObjectStore` scoped to this job's binary file namespace.

        Objects written to this store live under `<job_root>/raw`, separate from key-value cache
        entries stored under `<job_root>/entries`.

        Returns:
            Writable `obstore` `ObjectStore` prefixed to this job's raw object namespace.
        """
        backend = self._registry.backend(self._cache_name)
        return backend.raw_store_for_job(self._job_id, self._raw_prefix)


class AsyncCacheGroup:
    """Asynchronous key-value view over a job cache or nested subgroup.

    Instances are obtained from `context.aio.cache`, `context.aio.caches[name]`, or
    `AsyncCacheGroup.group()` rather than constructed directly.

    Args:
        registry: Internal cache registry managing backends and codecs.
        cache_name: Configured cache name within the runner.
        job_id: Job UUID isolating entries to a single job.
        entries_prefix: Relative storage prefix under which this group's entries are stored.
    """

    def __init__(self, registry: _CacheRegistry, cache_name: str, job_id: UUID, entries_prefix: str) -> None:
        self._registry = registry
        self._cache_name = cache_name
        self._job_id = job_id
        self._entries_prefix = entries_prefix

    def _entry_path(self, key: str) -> str:
        validated = _validate_relative_path(key, allow_empty=False, label="cache key")
        return f"{self._entries_prefix}/{validated}"

    async def _store(self) -> ObjectStore:
        return (await self._registry.backend_async(self._cache_name)).entries_for_job(self._job_id)

    def _codec(self) -> CacheCodec:
        return self._registry.codec(self._cache_name)

    async def contains(self, key: str) -> bool:
        """Check whether an entry exists at `key` using an object-store HEAD request.

        Args:
            key: Clean relative POSIX key path within this group.

        Returns:
            `True` if an entry exists at `key`, `False` otherwise.

        Raises:
            ValueError: If `key` is empty or not a valid relative POSIX path.
        """
        import obstore  # noqa: PLC0415

        path = self._entry_path(key)
        store = await self._store()
        try:
            await obstore.head_async(store, path)
        except Exception as err:
            if _is_missing_error(store, path, err):
                return False
            raise
        return True

    async def set(self, key: str, value: Any) -> None:
        """Encode `value` with this cache's codec and store it at `key`.

        Overwrites any existing entry at `key`.

        Args:
            key: Clean relative POSIX key path within this group.
            value: Raw `bytes` or any value supported by the configured cache codec.

        Raises:
            ValueError: If `key` is empty or not a valid relative POSIX path.
        """
        import obstore  # noqa: PLC0415

        path = self._entry_path(key)
        encoded = self._codec().dumps(value)
        await obstore.put_async(await self._store(), path, encoded)

    async def delete(self, key: str) -> None:
        """Delete a cache entry asynchronously.

        S3-compatible object stores treat deleting a missing key as a no-op; backends that report
        missing keys (such as local or memory stores) raise `KeyError`.

        Args:
            key: Clean relative POSIX key path within this group.

        Raises:
            KeyError: If the backing store reports that `key` does not exist.
            ValueError: If `key` is empty or not a valid relative POSIX path.
        """
        import obstore  # noqa: PLC0415

        path = self._entry_path(key)
        store = await self._store()
        try:
            await obstore.delete_async(store, path)
        except Exception as err:
            if _is_missing_error(store, path, err):
                raise KeyError(key) from None
            raise

    @overload
    async def get(self, key: str) -> Any: ...

    @overload
    async def get(self, key: str, default: Any) -> Any: ...

    @overload
    async def get(self, key: str, *, type: type[_T]) -> _T: ...

    @overload
    async def get(self, key: str, default: None, *, type: type[_T]) -> _T | None: ...

    @overload
    async def get(self, key: str, default: _T, *, type: type[_T]) -> _T: ...

    @overload
    async def get(self, key: str, default: Any = ..., *, type: Any) -> Any: ...

    async def get(self, key: str, default: Any = _MISSING, *, type: Any = _MISSING) -> Any:  # noqa: A002
        """Read and decode a cache entry asynchronously.

        When `type` is provided and the configured codec implements `loads_typed` (such as the
        default `"msgspec"` codec), decodes JSON payloads directly into `type`, including
        dataclasses and generic containers.

        Args:
            key: Clean relative POSIX key path within this group.
            default: Fallback value returned when `key` does not exist. Omit to raise `KeyError`
                on missing keys.
            type: Target Python type for typed decoding when supported by the codec.

        Returns:
            Decoded entry value when `key` exists, or `default` when `key` is missing and
            `default` was provided.

        Raises:
            KeyError: If `key` does not exist and no `default` was supplied.
            ValueError: If `key` is not a valid relative POSIX path or the stored bytes do not
                match the configured codec format.
        """
        import obstore  # noqa: PLC0415

        path = self._entry_path(key)
        store = await self._store()
        try:
            result = await obstore.get_async(store, path)
            raw = bytes(await result.bytes_async())
        except Exception as err:
            if _is_missing_error(store, path, err):
                if default is _MISSING:
                    raise KeyError(key) from None
                return default
            raise
        return _decode_value(self._codec(), raw, type)

    def group(self, name: str) -> "AsyncCacheGroup":
        """Return a lazy async view over a nested subgroup without making a network request.

        Args:
            name: Clean relative POSIX subgroup name or path.

        Returns:
            `AsyncCacheGroup` scoped to `<current_prefix>/<name>`.

        Raises:
            ValueError: If `name` is empty or not a valid relative POSIX path.
        """
        validated = _validate_relative_path(name, allow_empty=False, label="group name")
        return AsyncCacheGroup(self._registry, self._cache_name, self._job_id, f"{self._entries_prefix}/{validated}")

    async def _names(self, *, groups: bool) -> AsyncIterator[str]:
        import obstore  # noqa: PLC0415

        store = await self._store()
        try:
            result = await obstore.list_with_delimiter_async(store, self._entries_prefix)
        except Exception as err:
            if _is_missing_error(store, self._entries_prefix, err, group=True):
                return
            raise
        for name in _listed_names(result, self._entries_prefix, groups=groups):
            yield name

    def keys(self) -> AsyncIterator[str]:
        """List immediate entry keys in this group without downloading their values.

        Yields nothing if the group prefix does not exist yet.

        Yields:
            Entry key names directly under this group.
        """
        return self._names(groups=False)

    def groups(self) -> AsyncIterator[str]:
        """List immediate subgroup names nested under this group.

        Yields nothing if the group prefix does not exist yet.

        Yields:
            Direct child subgroup names relative to this group.
        """
        return self._names(groups=True)

    async def items(self) -> AsyncIterator[tuple[str, Any]]:
        """Iterate over immediate `(key, value)` pairs in this group, fetching each value on demand.

        Yields:
            Tuples of `(key, decoded_value)` for every direct entry in this group.
        """
        async for key in self.keys():
            yield key, await self.get(key)

    def __aiter__(self) -> AsyncIterator[str]:
        return self.keys()


class AsyncCacheView(AsyncCacheGroup):
    """Root job-scoped asynchronous cache view exposed via `context.aio.cache` and `context.aio.caches[name]`."""

    def __init__(self, registry: _CacheRegistry, cache_name: str, job_id: UUID, job_root: str) -> None:
        super().__init__(registry, cache_name, job_id, f"{job_root}/entries")
        self._raw_prefix = f"{job_root}/raw"

    async def open_store(self) -> ObjectStore:
        """Open a raw `obstore` `ObjectStore` scoped to this job's binary file namespace.

        Objects written to this store live under `<job_root>/raw`, separate from key-value cache
        entries stored under `<job_root>/entries`.

        Returns:
            Writable `obstore` `ObjectStore` prefixed to this job's raw object namespace.
        """
        backend = await self._registry.backend_async(self._cache_name)
        return await asyncio.to_thread(backend.raw_store_for_job, self._job_id, self._raw_prefix)
