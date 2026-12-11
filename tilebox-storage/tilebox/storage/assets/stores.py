"""STAC asset URI parsers and obstore store factories."""

import os
import re
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit, urlunsplit

from tilebox.storage.assets.registry import Registry, StoreSpec

if TYPE_CHECKING:
    from obstore.store import ObjectStore

    from tilebox.datasets.stac.v1.storage_pb import StorageScheme


def register_stores(registry: Registry) -> None:
    # None = no StorageScheme attached; "unspecified" = an empty StorageScheme() with UNSPECIFIED type.
    no_scheme_or_unspecified = (None, "unspecified")
    registry.register_backend(
        "tbx",
        uri_schemes=("tbx",),
        allowed_storage_schemes=(None,),
        parse=_tbx,
        create=_unsupported_tbx_store,
    )
    registry.register_backend(
        "file",
        uri_schemes=("file",),
        allowed_storage_schemes=no_scheme_or_unspecified,
        parse=_file,
        create=_local_store,
    )
    registry.register_backend(
        "s3",
        uri_schemes=("s3",),
        allowed_storage_schemes=(*no_scheme_or_unspecified, "aws_s3", "custom_s3"),
        parse=_s3,
        create=partial(_cloud_store, "S3Store"),
    )
    registry.register_backend(
        "gcs",
        uri_schemes=("gs", "gcs"),
        allowed_storage_schemes=(*no_scheme_or_unspecified, "google_cloud_storage"),
        parse=_gcs,
        create=partial(_cloud_store, "GCSStore"),
    )
    azure_factory = partial(_cloud_store, "AzureStore")
    registry.register_backend(
        "azure",
        uri_schemes=("az", "azure", "abfs", "abfss"),
        allowed_storage_schemes=(*no_scheme_or_unspecified, "microsoft_azure"),
        parse=_azure,
        create=azure_factory,
    )
    registry.register_backend(
        "azure",
        uri_schemes=("https",),
        allowed_storage_schemes=("microsoft_azure",),
        parse=_azure,
        create=azure_factory,
    )
    registry.register_backend(
        "http",
        uri_schemes=("http", "https"),
        allowed_storage_schemes=(*no_scheme_or_unspecified, "aws_s3", "custom_s3", "google_cloud_storage"),
        parse=_http,
        create=_http_store,
    )


def _split_unsigned_storage_uri(href: str) -> tuple[str, str, str]:
    """Split an unsigned ``<scheme>://<authority>[/<path>]`` storage URI without ``urlsplit``."""
    if any(ch in href for ch in ("?", "#", "\r", "\n", "\t")):
        raise ValueError("expected an unsigned storage URI without query, fragment, or control characters")
    scheme, sep, rest = href.partition("://")
    if not sep or not scheme:
        raise ValueError("expected an unsigned storage URI with a scheme and authority")
    authority, _, raw_path = rest.partition("/")
    if not authority:
        raise ValueError("expected an unsigned storage URI with a non-empty authority")
    return scheme.lower(), authority, raw_path


def _tbx(href: str, _storage: "StorageScheme | None") -> tuple[StoreSpec, str]:
    from tilebox.storage.objects import object_path, validate_slug  # noqa: PLC0415

    _, slug, raw_path = _split_unsigned_storage_uri(href)
    return StoreSpec("tbx", validate_slug(slug)), object_path(unquote(raw_path))


def _unsupported_tbx_store(_spec: StoreSpec) -> "ObjectStore":
    raise ValueError("Tilebox storage locations require a storage client")


_LOCAL_FILE_URI_RE = re.compile(r"(?i:file://(?:localhost)?)(/[^\r\n\t?#]*)")
_WINDOWS_DRIVE_RE = re.compile(r"^/([A-Za-z]:)")


def _file(href: str, _storage: "StorageScheme | None") -> tuple[StoreSpec, str]:
    # Switch to Path.from_uri() once we require Python >= 3.13.
    if href[:5].lower() == "file:":
        match = _LOCAL_FILE_URI_RE.fullmatch(href)
        if match is None:
            raise ValueError(
                "expected a local file:// URI without a remote host, query, fragment, or control characters"
            )
        local_path = unquote(match.group(1))
        if os.name == "nt":
            # RFC 8089 Windows URIs look like file:///C:/path, leaving a leading slash before the drive letter.
            local_path = _WINDOWS_DRIVE_RE.sub(r"\1", local_path)
    else:
        local_path = href
    path = Path(local_path).absolute()
    return StoreSpec("file", path.anchor), path.relative_to(path.anchor).as_posix()


def _s3(href: str, storage: "StorageScheme | None") -> tuple[StoreSpec, str]:
    _, bucket, raw_path = _split_unsigned_storage_uri(href)
    if "@" in bucket or ":" in bucket:
        raise ValueError("S3 URI must not contain credentials or a port")
    options: dict[str, str | bool] = {}
    if storage is not None:
        if storage.has_field("region"):
            options["region"] = storage.region
        if storage.has_field("requester_pays"):
            options["request_payer"] = storage.requester_pays
        if storage.known_type.name == "CUSTOM_S3":
            endpoint = urlsplit(storage.platform)
            if (
                endpoint.scheme != "https"
                or not endpoint.netloc
                or endpoint.username
                or endpoint.query
                or endpoint.fragment
            ):
                raise ValueError("custom S3 storage requires an HTTPS endpoint without credentials")
            options["aws_endpoint_url_s3"] = storage.platform
    return StoreSpec("s3", bucket, tuple(sorted(options.items()))), unquote(raw_path.lstrip("/"))


def _gcs(href: str, _storage: "StorageScheme | None") -> tuple[StoreSpec, str]:
    _, bucket, raw_path = _split_unsigned_storage_uri(href)
    if "@" in bucket or ":" in bucket:
        raise ValueError("GCS URI must not contain credentials or a port")
    return StoreSpec("gcs", bucket), unquote(raw_path.lstrip("/"))


def _azure(href: str, storage: "StorageScheme | None") -> tuple[StoreSpec, str]:
    scheme, authority, raw_path = _split_unsigned_storage_uri(href)
    account = storage.account if storage is not None else ""
    if scheme in {"abfs", "abfss"}:
        if "@" in authority:
            container, _, host = authority.partition("@")
            account = host.removesuffix(".dfs.core.windows.net")
            if host != f"{account}.dfs.core.windows.net":
                raise ValueError("unsupported Azure DFS authority")
        else:
            container = authority
        path = raw_path.lstrip("/")
    else:
        if scheme == "https":
            account = authority.removesuffix(".blob.core.windows.net")
            if authority != f"{account}.blob.core.windows.net":
                raise ValueError("expected an unsigned Azure href matching the account and container")
        else:
            account = authority
        container, _, path = raw_path.lstrip("/").partition("/")
    if not re.fullmatch(r"[a-z0-9]{3,24}", account) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", container):
        raise ValueError("Azure storage requires a valid account and container")
    origin = f"https://{account}.blob.core.windows.net"
    if storage is not None:
        declared_container = storage.additional_properties.get("container")
        if (
            (storage.account and storage.account != account)
            or (declared_container is not None and declared_container.to_python() != container)
            or (storage.platform and storage.platform not in {origin, "https://{account}.blob.core.windows.net"})
        ):
            raise ValueError("expected an unsigned Azure href matching the account and container")
    options = (("account_name", account), ("endpoint", origin), ("use_emulator", False))
    return StoreSpec("azure", container, options), unquote(path)


def _http(href: str, _storage: "StorageScheme | None") -> tuple[StoreSpec, str]:
    parsed = urlsplit(href)
    if not parsed.netloc or parsed.username or parsed.fragment:
        raise ValueError("HTTP locations require a host and no userinfo or fragment")
    # Queries stay on the base URL. Obstore appends and escapes only object path segments.
    origin = urlunsplit((parsed.scheme, parsed.netloc, "", parsed.query, ""))
    return StoreSpec("http", origin), unquote(parsed.path.lstrip("/"))


def _cloud_store(class_name: str, spec: StoreSpec) -> "ObjectStore":
    from obstore import store  # noqa: PLC0415

    options: dict[str, Any] = dict(spec.options)
    options["skip_signature"] = spec.credential_provider is None
    if spec.credential_provider is not None:
        options["credential_provider"] = spec.credential_provider
    elif spec.backend == "gcs":
        options["bearer_token"] = ""  # An unsigned read does not need application-default credentials.
    return getattr(store, class_name)(spec.root, **options)


def _local_store(spec: StoreSpec) -> "ObjectStore":
    from obstore.store import LocalStore  # noqa: PLC0415

    return LocalStore(spec.root)


def _http_store(spec: StoreSpec) -> "ObjectStore":
    from obstore.store import HTTPStore  # noqa: PLC0415

    return HTTPStore(spec.root, client_options={"allow_http": spec.root.startswith("http://")})
