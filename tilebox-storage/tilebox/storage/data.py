"""Domain data models for saved Tilebox storage locations and subscription events."""

from dataclasses import dataclass
from datetime import datetime
from typing import Self, TypeAlias
from uuid import UUID

from _tilebox.time import timestamp_to_datetime
from _tilebox.uuid import uuid_message_to_uuid
from tilebox.storage.events import StorageEventType
from tilebox.storage.proto.workflows.v1 import storage_location_pb as pb


@dataclass(frozen=True, slots=True)
class AWSS3BucketReference:
    """Reference to an Amazon S3 bucket.

    Attributes:
        bucket: S3 bucket name.
        region: AWS region.
        requester_pays: Whether signed requests acknowledge Requester Pays charges.
    """

    bucket: str
    region: str = ""
    requester_pays: bool = False


@dataclass(frozen=True, slots=True)
class GCSBucketReference:
    """Reference to a Google Cloud Storage bucket.

    Attributes:
        bucket: GCS bucket name.
        project_id: Google Cloud project ID that owns the bucket.
        location: Bucket location, such as ``europe-west2`` or ``EU``.
    """

    bucket: str
    project_id: str = ""
    location: str = ""


@dataclass(frozen=True, slots=True)
class AzureBlobReference:
    """Reference to an Azure Blob Storage container.

    Attributes:
        storage_account_resource_id: Full ARM resource ID of the storage account.
        container: Container name.
        region: Storage account region, such as ``westeurope``.
    """

    storage_account_resource_id: str
    container: str
    region: str = ""


@dataclass(frozen=True, slots=True)
class LocalReference:
    """Reference to a local directory.

    Attributes:
        path: Directory path on disk.
    """

    path: str


@dataclass(frozen=True, slots=True)
class S3CompatibleBucketReference:
    """Reference to a bucket on an S3-compatible endpoint.

    Attributes:
        bucket: Bucket name.
        endpoint: HTTP or HTTPS origin URL.
        region: Signing region.
        force_path_style: Whether requests use path-style bucket URLs.
    """

    bucket: str
    endpoint: str
    region: str = ""
    force_path_style: bool = False


@dataclass(frozen=True, slots=True)
class R2BucketReference:
    """Reference to a Cloudflare R2 bucket.

    Attributes:
        bucket: Bucket name.
        endpoint: R2 S3 endpoint URL.
    """

    bucket: str
    endpoint: str


@dataclass(frozen=True, slots=True)
class TigrisBucketReference:
    """Reference to a Tigris bucket.

    Attributes:
        bucket: Bucket name.
    """

    bucket: str


StorageLocationReference: TypeAlias = (
    AWSS3BucketReference
    | GCSBucketReference
    | AzureBlobReference
    | LocalReference
    | S3CompatibleBucketReference
    | R2BucketReference
    | TigrisBucketReference
)


def _reference_from_message(reference: pb.StorageLocationReference) -> StorageLocationReference | None:
    result: StorageLocationReference | None = None
    if (s3 := reference.aws_s3_bucket) is not None:
        result = AWSS3BucketReference(bucket=s3.bucket, region=s3.region, requester_pays=s3.requester_pays)
    elif (gcs := reference.gcs_bucket) is not None:
        result = GCSBucketReference(bucket=gcs.bucket, project_id=gcs.project_id, location=gcs.location)
    elif (azure := reference.azure_blob) is not None:
        result = AzureBlobReference(
            storage_account_resource_id=azure.storage_account_resource_id,
            container=azure.container,
            region=azure.region,
        )
    elif (local := reference.local) is not None:
        result = LocalReference(path=local.path)
    elif (s3_compat := reference.s3_compatible_bucket) is not None:
        result = S3CompatibleBucketReference(
            bucket=s3_compat.bucket,
            endpoint=s3_compat.endpoint,
            region=s3_compat.region,
            force_path_style=s3_compat.force_path_style,
        )
    elif (r2 := reference.r2_bucket) is not None:
        result = R2BucketReference(bucket=r2.bucket, endpoint=r2.endpoint)
    elif (tigris := reference.tigris_bucket) is not None:
        result = TigrisBucketReference(bucket=tigris.bucket)
    return result


@dataclass(frozen=True, slots=True)
class StorageLocation:
    """Metadata for a configured Tilebox storage location.

    Attributes:
        id: Stable location UUID.
        slug: URL-safe slug used to address the location in API calls and `tbx://` hrefs.
        name: Human-readable display name.
        reference: Provider bucket/prefix coordinates without credentials, or `None` if the
            provider type is unrecognized by this client version.
        default_prefix: Default folder prefix for browsing, or `""` for the bucket root.
            Object paths passed to storage methods remain bucket-relative.
    """

    id: UUID
    slug: str
    name: str
    reference: StorageLocationReference | None
    default_prefix: str = ""

    @classmethod
    def from_message(cls, location: pb.StorageLocation) -> Self:
        """Convert a Tilebox API location to its Python representation.

        Args:
            location: Storage location returned by the API.
        """
        if location.reference is None:
            raise ValueError("Storage location response has no reference")
        return cls(
            id=uuid_message_to_uuid(location.id),
            slug=location.slug,
            name=location.name,
            reference=_reference_from_message(location.reference),
            default_prefix=location.reference.default_prefix,
        )


@dataclass(frozen=True, slots=True)
class TriggeredJob:
    """A job submitted in response to a storage event.

    Attributes:
        job_id: UUID of the submitted job.
        automation_id: UUID of the automation that submitted it.
        glob_pattern: Object-key pattern that matched the event.
    """

    job_id: UUID
    automation_id: UUID
    glob_pattern: str


@dataclass(frozen=True, slots=True)
class StorageSubscriptionEvent:
    """Object change event delivered to a storage location subscription.

    Attributes:
        id: Event UUID, usable as `starting_after` in `Client.list_events`.
        object_key: Bucket-relative key of the created or modified object.
        type: Event type reported by the subscription.
        event_time: Timestamp reported by the cloud storage provider, or `None` if unavailable.
        received_at: Timestamp when Tilebox ingested the event.
        triggered_jobs: Workflow jobs submitted in response to this event.
        storage_subscription_id: UUID of the subscription that recorded the event.
    """

    id: UUID
    object_key: str
    type: StorageEventType
    event_time: datetime | None
    received_at: datetime
    triggered_jobs: list[TriggeredJob]
    storage_subscription_id: UUID

    @classmethod
    def from_message(cls, event: pb.StorageSubscriptionEvent) -> Self:
        """Convert a Tilebox API event to its Python representation.

        Args:
            event: Storage subscription event returned by the API.
        """
        return cls(
            id=uuid_message_to_uuid(event.id),
            object_key=event.object_key,
            type=StorageEventType(event.type),
            event_time=timestamp_to_datetime(event.event_time) if event.event_time is not None else None,
            received_at=timestamp_to_datetime(event.received_at),
            triggered_jobs=[
                TriggeredJob(
                    uuid_message_to_uuid(job.job_id), uuid_message_to_uuid(job.automation_id), job.glob_pattern
                )
                for job in event.triggered_jobs
            ],
            storage_subscription_id=uuid_message_to_uuid(event.storage_subscription_id),
        )
