"""Shared ``tbx://`` storage URI and bucket-relative path parsing and formatting helpers."""

import re
from pathlib import PurePosixPath
from urllib.parse import quote, unquote
from uuid import UUID

_SLUG_RE = re.compile(r"[a-zA-Z0-9-]{1,100}")


def validate_slug(slug: str) -> str:
    """Validate a Tilebox storage location slug (1-100 ASCII letters, digits, or hyphens)."""
    if not isinstance(slug, str):
        raise TypeError(f"Expected a storage location slug string, got {type(slug).__name__}")
    if not _SLUG_RE.fullmatch(slug):
        raise ValueError("Expected a storage location slug (1-100 letters, digits or hyphens)")
    return slug


def validate_location_key(location: str | UUID) -> str | UUID:
    """Validate a storage location identifier (slug string or UUID)."""
    if isinstance(location, UUID):
        return location
    if isinstance(location, str):
        return validate_slug(location)
    raise TypeError(f"Expected a storage location slug or UUID, got {type(location).__name__}")


def object_path(path: str | PurePosixPath) -> str:
    """Validate and return a clean bucket-relative POSIX object key."""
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
    """Validate and normalize a bucket-relative directory prefix (``""`` for root)."""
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
    """Join a non-empty relative directory prefix onto ``base``."""
    sub = clean_prefix(child)
    if not sub:
        raise ValueError("expected a non-empty relative directory path")
    return f"{base}/{sub}" if base else sub


def join_object_key(prefix: str, path: str | PurePosixPath) -> str:
    """Join a clean relative object key onto an optional directory prefix."""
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
