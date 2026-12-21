from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tilebox.storage._sync import (
        ASFStorageClient,
        CopernicusStorageClient,
        LocalFileSystemStorageClient,
        UmbraStorageClient,
        USGSLandsatStorageClient,
    )
    from tilebox.storage.data import (
        AWSS3BucketReference,
        AzureBlobReference,
        GCSBucketReference,
        LifecycleRule,
        LifecycleRuleDict,
        LifecycleRuleLike,
        LocalReference,
        PresignedURL,
        R2BucketReference,
        S3CompatibleBucketReference,
        StorageLocation,
        StorageLocationReference,
        StorageLocationStats,
        StorageRegion,
        StorageRegionLike,
        StorageRegionLiteral,
        StorageSubscriptionEvent,
        TigrisBucketReference,
        TileboxHostedBucketReference,
        TriggeredJob,
    )
    from tilebox.storage.events import StorageEventType
    from tilebox.storage.objects import AssetAccessPolicy, ResolvedAsset, parse_tbx_uri, tbx_uri
    from tilebox.storage.sync import AssetClient, Client, LocationStorage

__all__ = [
    "ASFStorageClient",
    "AWSS3BucketReference",
    "AssetAccessPolicy",
    "AssetClient",
    "AzureBlobReference",
    "Client",
    "CopernicusStorageClient",
    "GCSBucketReference",
    "LifecycleRule",
    "LifecycleRuleDict",
    "LifecycleRuleLike",
    "LocalFileSystemStorageClient",
    "LocalReference",
    "LocationStorage",
    "PresignedURL",
    "R2BucketReference",
    "ResolvedAsset",
    "S3CompatibleBucketReference",
    "StorageEventType",
    "StorageLocation",
    "StorageLocationReference",
    "StorageLocationStats",
    "StorageRegion",
    "StorageRegionLike",
    "StorageRegionLiteral",
    "StorageSubscriptionEvent",
    "TigrisBucketReference",
    "TileboxHostedBucketReference",
    "TriggeredJob",
    "USGSLandsatStorageClient",
    "UmbraStorageClient",
    "parse_tbx_uri",
    "tbx_uri",
]


def __getattr__(name: str) -> Any:
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None

    match name:
        case "AssetClient" | "Client" | "LocationStorage":
            module = "tilebox.storage.sync"
        case "AssetAccessPolicy" | "ResolvedAsset" | "parse_tbx_uri" | "tbx_uri":
            module = "tilebox.storage.objects"
        case "StorageEventType":
            module = "tilebox.storage.events"
        case (
            "AWSS3BucketReference"
            | "AzureBlobReference"
            | "GCSBucketReference"
            | "LifecycleRule"
            | "LifecycleRuleDict"
            | "LifecycleRuleLike"
            | "LocalReference"
            | "PresignedURL"
            | "R2BucketReference"
            | "S3CompatibleBucketReference"
            | "StorageLocation"
            | "StorageLocationReference"
            | "StorageLocationStats"
            | "StorageRegion"
            | "StorageRegionLike"
            | "StorageRegionLiteral"
            | "StorageSubscriptionEvent"
            | "TigrisBucketReference"
            | "TileboxHostedBucketReference"
            | "TriggeredJob"
        ):
            module = "tilebox.storage.data"
        case _:
            module = "tilebox.storage._sync"
    storage_client = getattr(import_module(module), name)
    # Cache the resolved export so subsequent access uses normal module lookup instead of calling __getattr__ again.
    globals()[name] = storage_client
    return storage_client


def __dir__() -> list[str]:
    # Include public lazy exports in dir(module) before they have been loaded.
    return sorted(set(globals()) | set(__all__))
