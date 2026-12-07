from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tilebox.storage._locations import (
        StorageLocation,
        StorageSubscriptionEvent,
        TriggeredJob,
    )
    from tilebox.storage._objects import AssetAccessPolicy, ResolvedAsset
    from tilebox.storage._sync import (
        ASFStorageClient,
        CopernicusStorageClient,
        LocalFileSystemStorageClient,
        UmbraStorageClient,
        USGSLandsatStorageClient,
    )
    from tilebox.storage.events import StorageEventType
    from tilebox.storage.sync import AssetClient, Client

__all__ = [
    "ASFStorageClient",
    "AssetAccessPolicy",
    "AssetClient",
    "Client",
    "CopernicusStorageClient",
    "LocalFileSystemStorageClient",
    "ResolvedAsset",
    "StorageEventType",
    "StorageLocation",
    "StorageSubscriptionEvent",
    "TriggeredJob",
    "USGSLandsatStorageClient",
    "UmbraStorageClient",
]


def __getattr__(name: str) -> Any:
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None

    match name:
        case "AssetClient" | "Client":
            module = "tilebox.storage.sync"
        case "AssetAccessPolicy" | "ResolvedAsset":
            module = "tilebox.storage._objects"
        case "StorageEventType":
            module = "tilebox.storage.events"
        case "StorageLocation" | "StorageSubscriptionEvent" | "TriggeredJob":
            module = "tilebox.storage._locations"
        case _:
            module = "tilebox.storage._sync"
    storage_client = getattr(import_module(module), name)
    # Cache the resolved export so subsequent access uses normal module lookup instead of calling __getattr__ again.
    globals()[name] = storage_client
    return storage_client


def __dir__() -> list[str]:
    # Include public lazy exports in dir(module) before they have been loaded.
    return sorted(set(globals()) | set(__all__))
