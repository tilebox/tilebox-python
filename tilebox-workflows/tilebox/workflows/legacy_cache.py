import contextlib
import os
import warnings
from abc import ABC, abstractmethod
from collections.abc import Iterator
from copy import copy
from datetime import timedelta
from pathlib import Path
from pathlib import PurePosixPath as ObjectPath
from threading import RLock
from typing import TYPE_CHECKING, Any, Self

if TYPE_CHECKING:
    from obstore.store import AzureStore, ObjectStore, S3Store
else:
    ObjectStore = Any


class NoCacheError(ValueError):
    """Raised when a task accesses a cache that has not been configured on the runner."""


def _warn_legacy_cache(class_name: str, stacklevel: int = 3) -> None:
    warnings.warn(
        f"{class_name} is deprecated; configure Runner(cache=...) with a 'tbx://<slug>[/<prefix>]' URI, "
        "obstore ObjectStore, or tilebox.workflows.Cache(...) and use context.cache instead.",
        DeprecationWarning,
        stacklevel=stacklevel,
    )


class JobCache(ABC):
    """Deprecated bytes-only cache interface shared by tasks belonging to the same job.

    Use ``tilebox.workflows.Cache`` with ``context.cache`` / ``context.caches`` instead.
    """

    @abstractmethod
    def __contains__(self, key: str) -> bool: ...
    @abstractmethod
    def __setitem__(self, key: str, value: bytes) -> None: ...
    @abstractmethod
    def __getitem__(self, key: str) -> bytes: ...
    @abstractmethod
    def __iter__(self) -> Iterator[str]: ...
    @abstractmethod
    def group(self, key: str) -> Self: ...

    def items(self) -> Iterator[tuple[str, bytes]]:
        for key in self:
            yield key, self[key]


class NoCache(JobCache):
    """Deprecated no-op cache that raises ``NoCacheError`` when used."""

    def __init__(self) -> None:
        if type(self) is NoCache:
            _warn_legacy_cache("NoCache")

    def __contains__(self, key: str) -> bool:
        raise NoCacheError(
            f"{key} is not cached: "
            "No cache configured! Specify a cache using the cache argument when instantiating the task runner."
        )

    def __setitem__(self, key: str, value: bytes) -> None:
        raise NoCacheError(
            f"Cannot save {key} with value of {len(value)} bytes: "
            "No cache configured! Specify a cache using the cache argument when instantiating the task runner. "
        )

    def __getitem__(self, key: str) -> bytes:
        raise NoCacheError(
            f"{key} is not cached: "
            "No cache configured! Specify a cache using the cache argument when instantiating the task runner."
        )

    def __iter__(self) -> Iterator[str]:
        raise NoCacheError(
            "No cache configured! Specify a cache using the cache argument when instantiating the task runner."
        )

    def group(self, key: str) -> Self:
        _ = key
        return self


class _NoLegacyCache(NoCache):
    """Internal silent NoCache backing deprecated context.job_cache when no legacy JobCache is configured."""

    def __init__(self) -> None:
        pass


class ObstoreCache(JobCache):
    def __init__(self, store: ObjectStore, prefix: str | ObjectPath = ObjectPath(".")) -> None:
        """Deprecated bytes-only cache backed by an obstore ObjectStore."""
        if type(self) is ObstoreCache:
            _warn_legacy_cache("ObstoreCache")
        self.store = store
        self.prefix = ObjectPath(prefix)

    def __contains__(self, key: str) -> bool:
        with contextlib.suppress(FileNotFoundError, NotADirectoryError):
            self.store.get(str(self.prefix / key))
            return True

        return False

    def __setitem__(self, key: str, value: bytes) -> None:
        self.store.put(str(self.prefix / key), value)

    def __delitem__(self, key: str) -> None:
        try:
            self.store.delete(str(self.prefix / key))
        except (FileNotFoundError, NotADirectoryError):
            raise KeyError(f"{key} is not cached!") from None

    def __getitem__(self, key: str) -> bytes:
        from obstore.exceptions import GenericError  # noqa: PLC0415
        from obstore.store import LocalStore  # noqa: PLC0415

        try:
            entry = self.store.get(str(self.prefix / key))
            return bytes(entry.bytes())
        except (FileNotFoundError, NotADirectoryError):
            raise KeyError(f"{key} is not cached!") from None
        except GenericError:
            if isinstance(self.store, LocalStore) and self.store.prefix is not None:
                try:
                    (self.store.prefix / self.prefix / key).stat()
                except NotADirectoryError:
                    raise KeyError(f"{key} is not cached!") from None
                except OSError:
                    pass
            raise

    def __iter__(self) -> Iterator[str]:
        prefix = "" if self.prefix == ObjectPath(".") else str(self.prefix)
        for obj in self.store.list_with_delimiter(prefix)["objects"]:
            path: str = obj["path"]
            yield path.removeprefix(str(self.prefix) + "/")

    def group(self, key: str) -> Self:
        group = copy(self)
        group.prefix = self.prefix / key
        return group


class InMemoryCache(JobCache):
    def __init__(self, *, _lock: Any | None = None) -> None:
        """Deprecated simple in-memory cache implementation."""
        if _lock is None:
            _warn_legacy_cache("InMemoryCache")
        self.cache: dict[str, bytes | InMemoryCache] = {}
        self._lock = _lock or RLock()

    def __contains__(self, key: str) -> bool:
        with self._lock:
            return key in self.cache

    def __setitem__(self, key: str, value: bytes) -> None:
        with self._lock:
            parent_group, key = self._resolve_slashes(key, create_missing=False)
            parent_group.cache[key] = value

    def __getitem__(self, key: str) -> bytes:
        with self._lock:
            parent_group, key = self._resolve_slashes(key, create_missing=False)
            item = parent_group.cache[key]
            if not isinstance(item, bytes):
                raise KeyError(f"{key} is not cached!")
            return item

    def __iter__(self) -> Iterator[str]:
        with self._lock:
            return iter([key for key, value in self.cache.items() if isinstance(value, bytes)])

    def group(self, key: str) -> "InMemoryCache":
        with self._lock:
            parent_group, key = self._resolve_slashes(key, create_missing=True)
            try:
                group = parent_group.cache[key]
            except KeyError:
                group = InMemoryCache(_lock=self._lock)
                parent_group.cache[key] = group

            if not isinstance(group, InMemoryCache):
                return InMemoryCache(_lock=self._lock)
            return group

    def _resolve_slashes(self, key: str, create_missing: bool = False) -> "tuple[InMemoryCache, str]":
        parts = key.split("/")
        group = self

        for part in parts[:-1]:
            try:
                sub_group = group.cache[part]
            except KeyError:
                if create_missing:
                    sub_group = InMemoryCache(_lock=self._lock)
                    group.cache[part] = sub_group
                else:
                    raise KeyError(f"{part} is not cached!") from None

            if isinstance(sub_group, InMemoryCache):
                group = sub_group
            else:
                raise KeyError(f"{part} is not cached!") from None

        return group, parts[-1]


class LocalFileSystemCache(JobCache):
    def __init__(self, root: Path | str = Path("cache"), *, _warn: bool = True) -> None:
        """Deprecated local filesystem cache implementation."""
        if _warn:
            _warn_legacy_cache("LocalFileSystemCache")
        self.root = Path(root)

    def __contains__(self, key: str) -> bool:
        return (self.root / key).exists()

    def __setitem__(self, key: str, value: bytes) -> None:
        file = self.root / key
        file.parent.mkdir(exist_ok=True, parents=True)
        with file.open("wb") as f:
            f.write(value)

    def __getitem__(self, key: str) -> bytes:
        file = self.root / key
        if not file.is_file():
            raise KeyError(f"{key} is not cached!")

        with file.open("rb") as f:
            return f.read()

    def __iter__(self) -> Iterator[str]:
        if not self.root.is_dir():
            return

        yield from sorted([str(f.relative_to(self.root)) for f in self.root.iterdir() if f.is_file()])

    def group(self, key: str) -> "LocalFileSystemCache":
        return LocalFileSystemCache(self.root / key, _warn=False)


class GoogleStorageCache(ObstoreCache):
    def __init__(self, bucket: str, prefix: str | ObjectPath = "jobs") -> None:
        """Deprecated Google Cloud Storage cache implementation."""
        _warn_legacy_cache("GoogleStorageCache")
        self.bucket = bucket

        import google.auth  # noqa: PLC0415
        from obstore.auth.google import GoogleCredentialProvider  # noqa: PLC0415
        from obstore.store import GCSStore  # noqa: PLC0415

        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/devstorage.read_write"])
        store = GCSStore(bucket, credential_provider=GoogleCredentialProvider(credentials=credentials))
        super().__init__(store, prefix)

    def group(self, key: str) -> Self:
        group = copy(self)
        group.prefix = self.prefix / key
        return group


class AmazonS3Cache(ObstoreCache):
    def __init__(self, bucket: str, prefix: str | ObjectPath = "jobs", *, region: str | None = None) -> None:
        """Deprecated Amazon S3 cache implementation."""
        _warn_legacy_cache("AmazonS3Cache")
        super().__init__(_s3_storage_client(bucket, region), prefix)


class AzureBlobCache(ObstoreCache):
    def __init__(self, account_name: str, container: str, prefix: str | ObjectPath = "jobs") -> None:
        """Deprecated Azure Blob Storage cache implementation."""
        _warn_legacy_cache("AzureBlobCache")
        super().__init__(_azure_storage_client(account_name, container), prefix)


def _s3_storage_client(bucket: str, region: str | None = None) -> "S3Store":
    import boto3  # noqa: PLC0415
    from botocore.exceptions import ClientError  # noqa: PLC0415
    from obstore.auth.boto3 import Boto3CredentialProvider  # noqa: PLC0415
    from obstore.store import S3Store  # noqa: PLC0415

    session = boto3.DEFAULT_SESSION or boto3.Session()
    if not region:
        with contextlib.closing(session.client("s3")) as client:
            try:
                response = client.head_bucket(Bucket=bucket)
            except ClientError as error:
                region = error.response.get("ResponseMetadata", {}).get("HTTPHeaders", {}).get("x-amz-bucket-region")
                if not region:
                    raise
            else:
                region = response.get("BucketRegion") or response.get("ResponseMetadata", {}).get(
                    "HTTPHeaders", {}
                ).get("x-amz-bucket-region")
        if not region:
            raise ValueError(f"S3 did not return a region for bucket {bucket!r}")
    return S3Store(
        bucket, region=region, credential_provider=Boto3CredentialProvider(session=session, ttl=timedelta(0))
    )


def _azure_storage_client(account_name: str, container: str) -> "AzureStore":
    from obstore.store import AzureStore  # noqa: PLC0415

    if any(
        name in os.environ
        for name in (
            "AZURE_STORAGE_ACCOUNT_KEY",
            "AZURE_STORAGE_ACCESS_KEY",
            "AZURE_STORAGE_MASTER_KEY",
            "AZURE_STORAGE_SAS_KEY",
            "AZURE_STORAGE_SAS_TOKEN",
        )
    ):
        return AzureStore(container, account_name=account_name)

    from obstore.auth.azure import AzureCredentialProvider  # noqa: PLC0415

    return AzureStore(container, account_name=account_name, credential_provider=AzureCredentialProvider())
