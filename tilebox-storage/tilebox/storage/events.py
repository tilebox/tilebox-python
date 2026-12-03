from enum import Enum

from _tilebox.workflows.v1 import storage_location_pb as pb


class StorageEventType(Enum):
    """Kind of object event recorded in subscription history and passed to workflow triggers."""

    UNSPECIFIED = pb.StorageEventType.UNSPECIFIED
    CREATED = pb.StorageEventType.CREATED
