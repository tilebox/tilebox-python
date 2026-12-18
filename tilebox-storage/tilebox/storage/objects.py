"""Shared asset resolution, object paths, and store-level I/O helpers."""

import functools
import inspect
import os
import re
import threading
import warnings
from collections.abc import AsyncIterator, Callable, Generator, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from os import PathLike
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, BinaryIO, Literal, TypeVar, cast
from urllib.parse import quote, unquote
from uuid import UUID, uuid4

from tilebox.storage.assets import Registry, StoreSpec, uri_scheme

if TYPE_CHECKING:
    from async_geotiff import GeoTIFF
    from obstore.store import ObjectStore, S3CredentialProvider

    from tilebox.datasets.assets.assets import Asset, AssetLocation
    from tilebox.datasets.stac.v1.authentication_pb import AuthenticationScheme
    from tilebox.datasets.stac.v1.storage_pb import StorageScheme


@dataclass(frozen=True, slots=True)
class AssetAccessPolicy:
    """Scheme preference order used by `AssetClient.resolve` when choosing among an asset's locations.

    Default order prefers `tbx`, `file`, `s3`, `gs`, `gcs`, `az`, `azure`, `abfs`, `abfss`,
    `https`, then `http`. Any scheme not listed in `preferred_schemes` is tried last.

    Args:
        preferred_schemes: Ordered tuple of lowercase URI schemes to try first.
    """

    preferred_schemes: tuple[str, ...] = (
        "tbx",
        "file",
        "s3",
        "gs",
        "gcs",
        "az",
        "azure",
        "abfs",
        "abfss",
        "https",
        "http",
    )


@dataclass(frozen=True, slots=True)
class ResolvedAsset:
    """Dataset asset paired with the location, object store, and path chosen to read it.

    Attributes:
        asset: Original `Asset` passed to `AssetClient.resolve`.
        location: Selected primary or alternate `AssetLocation`.
        store: Ready-to-use `obstore` `ObjectStore` opened for `location`.
        path: Object key within `store`.
        storage_scheme: Matching STAC storage scheme metadata for `location`, or `None`.
        authentication_scheme: Matching STAC authentication scheme metadata for `location`, or `None`.
    """

    asset: "Asset"
    location: "AssetLocation"
    store: "ObjectStore"
    path: str
    storage_scheme: "StorageScheme | None"
    authentication_scheme: "AuthenticationScheme | None"

    @property
    def href(self) -> str:
        """The original selected location, never a refreshed signed URL."""
        return self.location.href


def _as_asset_location(location: "str | AssetLocation") -> "AssetLocation":
    if isinstance(location, str):
        from tilebox.datasets.assets.assets import AssetLocation  # noqa: PLC0415

        return AssetLocation(href=location)
    return location


class AssetResolver:
    """Shared candidate ordering, registry lookup, and external store caching for asset clients."""

    def __init__(
        self,
        *,
        policy: AssetAccessPolicy | None = None,
        s3_credentials: "Mapping[str, S3CredentialProvider] | None" = None,
    ) -> None:
        self.policy = policy or AssetAccessPolicy()
        self._registry = Registry.default(s3_credentials=s3_credentials)
        self._stores: dict[StoreSpec, ObjectStore] = {}
        self._stores_lock = threading.Lock()

    def _ordered_candidates(self, asset: "Asset") -> "list[tuple[str, AssetLocation]]":
        candidates = [
            ("primary", _as_asset_location(asset.primary)),
            *((key, _as_asset_location(location)) for key, location in asset.alternates.items()),
        ]
        rank = {scheme: index for index, scheme in enumerate(self.policy.preferred_schemes)}
        candidates.sort(key=lambda item: rank.get(uri_scheme(item[1].href), len(rank)))
        return candidates

    def _store_for(self, spec: StoreSpec) -> "ObjectStore":
        with self._stores_lock:
            store = self._stores.get(spec)
            if store is None:
                store = self._registry.create_store(spec)
                self._stores[spec] = store
        return store


def validate_slug(slug: str) -> str:
    if not isinstance(slug, str):
        raise TypeError(f"Expected a storage location slug string, got {type(slug).__name__}")
    if not re.fullmatch(r"[a-zA-Z0-9-]{1,100}", slug):
        raise ValueError("Expected a storage location slug (1-100 letters, digits or hyphens)")
    return slug


def validate_location_key(location: str | UUID) -> str | UUID:
    if isinstance(location, UUID):
        return location
    if isinstance(location, str):
        return validate_slug(location)
    raise TypeError(f"Expected a storage location slug or UUID, got {type(location).__name__}")


def object_path(path: str | PurePosixPath) -> str:
    if isinstance(path, PurePosixPath):
        raw = str(path)
    elif isinstance(path, str):
        raw = path
    else:
        raise TypeError("a storage location requires an object path")
    if "://" in raw:
        raise ValueError(
            "expected a bucket-relative object path, not a URI; call client methods directly with a 'tbx://' URI"
        )
    if (
        not raw
        or raw.startswith("/")
        or raw.endswith("/")
        or "\\" in raw
        or "\x00" in raw
        or any(part in {"", ".", ".."} for part in raw.split("/"))
    ):
        raise ValueError("expected a bucket-relative object path")
    return raw


def clean_prefix(prefix: str | PurePosixPath) -> str:
    if isinstance(prefix, PurePosixPath):
        raw = "" if str(prefix) == "." else str(prefix)
    elif isinstance(prefix, str):
        raw = prefix
    else:
        raise TypeError("prefix must be a str or PurePosixPath")
    if "://" in raw:
        raise ValueError("expected a bucket-relative directory path, not a URI")
    if raw == "":
        return ""
    if raw.endswith("/") and not raw.endswith("//"):
        raw = raw[:-1]
    return object_path(raw)


def join_prefix(base: str, child: str | PurePosixPath) -> str:
    sub = clean_prefix(child)
    if not sub:
        raise ValueError("expected a non-empty relative directory path")
    return f"{base}/{sub}" if base else sub


def join_object_key(prefix: str, path: str | PurePosixPath) -> str:
    key = object_path(path)
    return f"{prefix}/{key}" if prefix else key


def _split_tbx_uri(uri: str, expected_format: str) -> tuple[str, str, str]:
    if not isinstance(uri, str):
        raise TypeError(f"expected a tbx:// URI string, got {type(uri).__name__}")
    if any(ch in uri for ch in ("?", "#", "\r", "\n", "\t")):
        raise ValueError(f"expected a {expected_format} URI without query, fragment, or control characters")
    scheme, sep, rest = uri.partition("://")
    if not sep or scheme.lower() != "tbx":
        raise ValueError(f"expected a {expected_format} URI")
    slug, slash, raw_path = rest.partition("/")
    return validate_slug(slug), slash, raw_path


def parse_tbx_uri(uri: str) -> tuple[str, PurePosixPath]:
    """Parse a ``tbx://<slug>/<path>`` URI into its location slug and relative POSIX path.

    Args:
        uri: Tilebox storage URI pointing to an object, such as ``"tbx://results/2026/ndvi.tif"``.

    Returns:
        Tuple of ``(location_slug, PurePosixPath(object_key))``.

    Raises:
        TypeError: If ``uri`` is not a ``str``.
        ValueError: If ``uri`` is not a valid ``tbx://<slug>/<path>`` URI.
    """
    slug, slash, raw_path = _split_tbx_uri(uri, "tbx://<slug>/<path>")
    if not slash:
        raise ValueError("expected a tbx://<slug>/<path> URI with an object path")
    return slug, PurePosixPath(object_path(unquote(raw_path)))


def is_tbx_uri(value: str | PurePosixPath) -> bool:
    """Return True when `value` is a string starting with `tbx://`."""
    return isinstance(value, str) and value.startswith("tbx://")


def resolve_scoped_tbx_uri(uri: str, expected_slug: str, prefix: str) -> str:
    """Validate a `tbx://` URI against a scoped location slug and prefix, returning its full object key."""
    slug, path = parse_tbx_uri(uri)
    if slug != expected_slug:
        raise ValueError(
            f"URI location {slug!r} does not match this LocationStorage ({expected_slug!r}); "
            "call client methods directly to access another location."
        )
    if prefix:
        prefix_path = PurePosixPath(prefix)
        if not path.is_relative_to(prefix_path) or path == prefix_path:
            raise ValueError(
                f"URI path {path.as_posix()!r} is outside prefix {prefix!r}; "
                "call client methods directly to access objects outside this directory."
            )
    return path.as_posix()


def parse_tbx_store_uri(uri: str) -> tuple[str, str]:
    """Parse a ``tbx://<slug>`` or ``tbx://<slug>/<prefix>`` URI for opening an object store."""
    slug, slash, raw_prefix = _split_tbx_uri(uri, "tbx://<slug>[/<prefix>]")
    if not slash or raw_prefix == "":
        return slug, ""
    return slug, clean_prefix(unquote(raw_prefix))


def tbx_uri(location: str, path: str | PurePosixPath) -> str:
    """Format a saved storage location slug and relative object path as a ``tbx://`` URI.

    Args:
        location: Saved storage location slug (1-100 ASCII letters, digits, or hyphens).
        path: Bucket-relative POSIX object path.

    Returns:
        Canonical percent-encoded ``"tbx://<slug>/<path>"`` URI string.

    Raises:
        TypeError: If ``location`` is not a string or ``path`` is not a ``str`` or ``PurePosixPath``.
        ValueError: If ``location`` is not a valid slug or ``path`` is not a clean relative path.
    """
    slug = validate_slug(location)
    key = object_path(path)
    return f"tbx://{slug}/{quote(key, safe='/')}"


def put_args(
    store: "ObjectStore",
    *,
    content_type: str | None,
    overwrite: bool,
) -> tuple[dict[str, str] | None, Literal["create", "overwrite"]]:
    from obstore.store import LocalStore  # noqa: PLC0415

    # LocalStore does not support put attributes and raises NotImplementedError.
    attributes = {"Content-Type": content_type} if content_type and not isinstance(store, LocalStore) else None
    mode: Literal["create", "overwrite"] = "overwrite" if overwrite else "create"
    return attributes, mode


@contextmanager
def atomic_output(destination: Path, *, overwrite: bool) -> Generator[BinaryIO, None, None]:
    if destination.exists() and not overwrite:
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as output:
            yield output
        if overwrite:
            temporary.replace(destination)
        else:
            os.link(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def check_size(size: int | None, max_bytes: int | None) -> None:
    if max_bytes is not None and size is not None and size > max_bytes:
        raise ValueError(f"asset size {size} exceeds max_bytes={max_bytes}")


def read_store_bytes(store: "ObjectStore", key: str, *, max_bytes: int | None = None) -> bytes:
    import obstore  # noqa: PLC0415

    result = obstore.get(store, key)
    if max_bytes is None:
        return bytes(result.bytes())
    check_size(result.meta.get("size"), max_bytes)
    chunks: list[bytes] = []
    total = 0
    for chunk in result:
        total += len(chunk)
        check_size(total, max_bytes)
        chunks.append(chunk)
    return chunks[0] if len(chunks) == 1 else b"".join(chunks)


def iter_store_bytes(store: "ObjectStore", key: str) -> Iterator[bytes]:
    import obstore  # noqa: PLC0415

    yield from obstore.get(store, key)


def download_store_object(
    store: "ObjectStore",
    key: str,
    destination: str | PathLike[str],
    *,
    overwrite: bool = True,
) -> Path:
    target = Path(destination)
    with atomic_output(target, overwrite=overwrite) as output:
        for chunk in iter_store_bytes(store, key):
            output.write(chunk)
    return target


async def read_store_bytes_async(store: "ObjectStore", key: str, *, max_bytes: int | None = None) -> bytes:
    import obstore  # noqa: PLC0415

    result = await obstore.get_async(store, key)
    if max_bytes is None:
        return bytes(await result.bytes_async())
    check_size(result.meta.get("size"), max_bytes)
    chunks: list[bytes] = []
    total = 0
    async for chunk in result:
        total += len(chunk)
        check_size(total, max_bytes)
        chunks.append(chunk)
    return chunks[0] if len(chunks) == 1 else b"".join(chunks)


async def iter_store_bytes_async(store: "ObjectStore", key: str) -> AsyncIterator[bytes]:
    import obstore  # noqa: PLC0415

    result = await obstore.get_async(store, key)
    async for chunk in result:
        yield chunk


async def download_store_object_async(
    store: "ObjectStore",
    key: str,
    destination: str | PathLike[str],
    *,
    overwrite: bool = True,
) -> Path:
    from anyio import wrap_file  # noqa: PLC0415

    target = Path(destination)
    with atomic_output(target, overwrite=overwrite) as output:
        writer = wrap_file(output)
        async for chunk in iter_store_bytes_async(store, key):
            await writer.write(chunk)
    return target


async def open_store_geotiff(
    store: "ObjectStore",
    key: str,
    *,
    prefetch: int = 32768,
    multiplier: float = 2.0,
) -> "GeoTIFF":
    from async_geotiff import GeoTIFF  # noqa: PLC0415

    return await GeoTIFF.open(key, store=store, prefetch=prefetch, multiplier=multiplier)


_F = TypeVar("_F", bound=Callable[..., Any])


def _is_asset_call(args: tuple[Any, ...], kwargs: dict[str, Any]) -> bool:
    if "asset" in kwargs and not args and "uri" not in kwargs:
        return True
    if not args:
        return False
    first = args[0]
    return not isinstance(first, (str, UUID)) and hasattr(first, "primary") and hasattr(first, "alternates")


def deprecate_asset_shortcut(method: _F) -> _F:
    """Forward legacy ``Client.<method>(asset, ...)`` calls to ``client.assets.<method>()`` at runtime.

    Preserves the wrapped method's exact signature and type annotations so passing an ``Asset`` does not type-check.
    """
    name: str = cast(Any, method).__name__
    message = f"Passing an Asset to Client.{name}() is deprecated; use client.assets.{name}() instead."

    if inspect.iscoroutinefunction(method):

        @functools.wraps(method)
        async def async_wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
            if _is_asset_call(args, kwargs):
                warnings.warn(message, DeprecationWarning, stacklevel=2)
                return await getattr(self.assets, name)(*args, **kwargs)
            return await method(self, *args, **kwargs)

        return cast(_F, async_wrapper)

    @functools.wraps(method)
    def sync_wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        if _is_asset_call(args, kwargs):
            warnings.warn(message, DeprecationWarning, stacklevel=2)
            return getattr(self.assets, name)(*args, **kwargs)
        return method(self, *args, **kwargs)

    return cast(_F, sync_wrapper)
