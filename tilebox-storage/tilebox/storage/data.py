"""Domain data models for saved Tilebox storage locations and subscription events."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal, NotRequired, Self, TypeAlias, TypedDict
from uuid import UUID

from _tilebox.storage_uri import validate_slug
from _tilebox.time import timestamp_to_datetime
from _tilebox.uuid import must_uuid_to_uuid_message, uuid_message_to_uuid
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


class StorageRegion(StrEnum):
    """Geographic region where a Tilebox-hosted storage location stores object data."""

    EU_CENTRAL = "eu-central"
    US_EAST = "us-east"
    US_WEST = "us-west"
    AP_SOUTHEAST = "ap-southeast"
    AP_NORTHEAST = "ap-northeast"


StorageRegionLiteral: TypeAlias = Literal["eu-central", "us-east", "us-west", "ap-southeast", "ap-northeast"]
StorageRegionLike: TypeAlias = StorageRegion | StorageRegionLiteral

_REGION_TO_PROTO: dict[StorageRegion, pb.TileboxHostedStorageRegion] = {
    StorageRegion.EU_CENTRAL: pb.TileboxHostedStorageRegion.EU_CENTRAL,
    StorageRegion.US_EAST: pb.TileboxHostedStorageRegion.US_EAST,
    StorageRegion.US_WEST: pb.TileboxHostedStorageRegion.US_WEST,
    StorageRegion.AP_SOUTHEAST: pb.TileboxHostedStorageRegion.AP_SOUTHEAST,
    StorageRegion.AP_NORTHEAST: pb.TileboxHostedStorageRegion.AP_NORTHEAST,
}
_PROTO_TO_REGION: dict[pb.TileboxHostedStorageRegion, StorageRegion] = {
    proto: region for region, proto in _REGION_TO_PROTO.items()
}


def _parse_storage_region(region: StorageRegionLike | None) -> pb.TileboxHostedStorageRegion:
    """Convert a `StorageRegion` enum or region string to its protobuf enum value."""
    if region is None:
        return pb.TileboxHostedStorageRegion.UNSPECIFIED
    if isinstance(region, StorageRegion):
        return _REGION_TO_PROTO[region]
    if isinstance(region, str):
        normalized = region.strip().lower().replace("_", "-")
        try:
            return _REGION_TO_PROTO[StorageRegion(normalized)]
        except ValueError:
            supported = ", ".join(r.value for r in StorageRegion)
            raise ValueError(f"Unknown storage region {region!r}; expected one of: {supported}") from None
    raise TypeError(f"Expected StorageRegion, str, or None, got {type(region).__name__}")


class LifecycleRuleDict(TypedDict):
    """Dictionary representation of an automatic object expiration rule.

    Attributes:
        prefix: Literal key prefix to match (for example `"tmp/"`). Omit or pass `""`
            to match all objects in the bucket.
        expiration_days: Permanently delete matching objects this many days after creation.
    """

    prefix: NotRequired[str]
    expiration_days: int


@dataclass(frozen=True, slots=True)
class LifecycleRule:
    """Automatic object expiration rule for a Tilebox-hosted storage location.

    Attributes:
        prefix: Literal key prefix to match (for example `"cache/"` or `"tmp/"`).
            Empty string `""` matches all objects in the bucket.
        expiration_days: Permanently delete matching objects this many days after creation
            (executed at midnight UTC).
    """

    prefix: str
    expiration_days: int


LifecycleRuleLike: TypeAlias = LifecycleRule | LifecycleRuleDict


def _lifecycle_rule_to_message(rule: LifecycleRuleLike) -> pb.TileboxHostedLifecycleRule:
    if isinstance(rule, LifecycleRule):
        prefix, expiration_days = rule.prefix, rule.expiration_days
    elif isinstance(rule, Mapping):
        unknown = set(rule) - {"prefix", "expiration_days"}
        if unknown:
            keys = ", ".join(sorted(repr(k) for k in unknown))
            raise ValueError(f"Unknown lifecycle rule field(s): {keys}")
        if "expiration_days" not in rule:
            raise ValueError("Lifecycle rule dict must include 'expiration_days'")
        prefix = rule.get("prefix", "")
        expiration_days = rule["expiration_days"]
    else:
        raise TypeError(f"Expected LifecycleRule or dict, got {type(rule).__name__}")

    if not isinstance(prefix, str):
        raise TypeError(f"Lifecycle rule prefix must be a str, got {type(prefix).__name__}")
    if isinstance(expiration_days, bool) or not isinstance(expiration_days, int):
        raise TypeError(f"Lifecycle rule expiration_days must be an int, got {type(expiration_days).__name__}")
    if expiration_days < 1:
        raise ValueError(f"Lifecycle rule expiration_days must be at least 1, got {expiration_days}")
    return pb.TileboxHostedLifecycleRule(prefix=prefix, expiration_days=expiration_days)


def _lifecycle_rules_to_message(rules: Sequence[LifecycleRuleLike]) -> pb.TileboxHostedLifecycleRules:
    if isinstance(rules, (str, bytes, Mapping)):
        raise TypeError(f"lifecycle_rules must be a sequence of LifecycleRule or dict, got {type(rules).__name__}")
    return pb.TileboxHostedLifecycleRules(rules=[_lifecycle_rule_to_message(rule) for rule in rules])


@dataclass(frozen=True, slots=True)
class TileboxHostedBucketReference:
    """Reference to a Tilebox-hosted object storage bucket.

    Attributes:
        bucket: Server-assigned bucket name.
        region: Geographic region where object data is stored, or `None` if unspecified or unrecognized.
        lifecycle_rules: Automatic object expiration rules configured on the bucket.
    """

    bucket: str
    region: StorageRegion | None = None
    lifecycle_rules: tuple[LifecycleRule, ...] = ()


@dataclass(frozen=True, slots=True)
class StorageLocationStats:
    """Periodically synced usage statistics for a Tilebox-hosted storage location.

    Attributes:
        size_bytes: Total stored size in bytes.
        object_count: Total number of stored objects.
        synced_at: Timestamp when these statistics were last synced, or `None` if unavailable.
    """

    size_bytes: int
    object_count: int
    synced_at: datetime | None = None

    @classmethod
    def from_message(cls, stats: pb.StorageLocationStats) -> Self:
        return cls(
            size_bytes=stats.size_bytes,
            object_count=stats.object_count,
            synced_at=timestamp_to_datetime(stats.synced_at) if stats.synced_at is not None else None,
        )


@dataclass(frozen=True, slots=True)
class PresignedURL:
    """Short-lived read-only HTTPS GET URL for a stored object.

    Attributes:
        url: HTTPS GET URL for reading the object directly from the storage provider.
        expires_at: Expiration time for signed URLs, or `None` for unsigned anonymous URLs.
    """

    url: str
    expires_at: datetime | None = None

    @classmethod
    def from_message(cls, response: pb.CreateStorageObjectURLResponse) -> Self:
        return cls(
            url=response.url,
            expires_at=timestamp_to_datetime(response.expires_at) if response.expires_at is not None else None,
        )


StorageLocationReference: TypeAlias = (
    AWSS3BucketReference
    | GCSBucketReference
    | AzureBlobReference
    | LocalReference
    | S3CompatibleBucketReference
    | R2BucketReference
    | TigrisBucketReference
    | TileboxHostedBucketReference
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
    elif (hosted := reference.tilebox_hosted_bucket) is not None:
        rules = (
            tuple(
                LifecycleRule(prefix=r.prefix, expiration_days=r.expiration_days) for r in hosted.lifecycle_rules.rules
            )
            if hosted.lifecycle_rules is not None
            else ()
        )
        result = TileboxHostedBucketReference(
            bucket=hosted.bucket,
            region=_PROTO_TO_REGION.get(hosted.region),
            lifecycle_rules=rules,
        )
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
        stats: Periodically synced usage statistics for Tilebox-hosted buckets, or `None` if unavailable.
    """

    id: UUID
    slug: str
    name: str
    reference: StorageLocationReference | None
    default_prefix: str = ""
    stats: StorageLocationStats | None = None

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
            stats=StorageLocationStats.from_message(location.stats) if location.stats is not None else None,
        )


def _location_slug(location: str | StorageLocation) -> str:
    if isinstance(location, StorageLocation):
        return validate_slug(location.slug)
    return validate_slug(location)


def _validate_name(name: str) -> str:
    if not isinstance(name, str):
        raise TypeError(f"name must be a str, got {type(name).__name__}")
    if not name.strip():
        raise ValueError("name must be a non-empty string")
    return name


def _build_create_location_request(
    slug: str,
    *,
    name: str | None = None,
    region: StorageRegionLike | None = None,
    default_prefix: str | None = None,
    lifecycle_rules: Sequence[LifecycleRuleLike] | None = None,
) -> pb.CreateStorageLocationRequest:
    validated_slug = validate_slug(slug)
    if validated_slug == "default":
        raise ValueError("The slug 'default' is reserved for the automatic default storage location.")
    resolved_name = validated_slug if name is None else _validate_name(name)
    if default_prefix is not None and not isinstance(default_prefix, str):
        raise TypeError(f"default_prefix must be a str or None, got {type(default_prefix).__name__}")
    hosted_ref = pb.TileboxHostedBucketReference(
        region=_parse_storage_region(region),
        lifecycle_rules=_lifecycle_rules_to_message(lifecycle_rules) if lifecycle_rules is not None else None,
    )
    return pb.CreateStorageLocationRequest(
        name=resolved_name,
        slug=validated_slug,
        reference=pb.StorageLocationReference(
            type=pb.StorageType.TILEBOX_HOSTED,
            default_prefix=default_prefix,
            tilebox_hosted_bucket=hosted_ref,
        ),
    )


def _build_update_location_request(
    location: str | StorageLocation,
    *,
    name: str | None = None,
    default_prefix: str | None = None,
    lifecycle_rules: Sequence[LifecycleRuleLike] | None = None,
) -> pb.UpdateStorageLocationRequest:
    slug = _location_slug(location)
    if name is None and default_prefix is None and lifecycle_rules is None:
        raise ValueError("At least one of name, default_prefix, or lifecycle_rules must be provided.")
    validated_name = _validate_name(name) if name is not None else None
    if default_prefix is not None and not isinstance(default_prefix, str):
        raise TypeError(f"default_prefix must be a str or None, got {type(default_prefix).__name__}")

    reference: pb.StorageLocationReference | None = None
    if default_prefix is not None or lifecycle_rules is not None:
        reference = pb.StorageLocationReference(
            type=pb.StorageType.TILEBOX_HOSTED,
            default_prefix=default_prefix,
            tilebox_hosted_bucket=pb.TileboxHostedBucketReference(
                lifecycle_rules=_lifecycle_rules_to_message(lifecycle_rules) if lifecycle_rules is not None else None,
            ),
        )
    return pb.UpdateStorageLocationRequest(slug=slug, name=validated_name, reference=reference)


def _build_delete_location_request(location: str | StorageLocation) -> pb.DeleteStorageLocationRequest:
    slug = _location_slug(location)
    if slug == "default":
        raise ValueError("The default storage location cannot be deleted.")
    return pb.DeleteStorageLocationRequest(slug=slug)


def _build_presigned_url_request(location: str | UUID, key: str) -> pb.CreateStorageObjectURLRequest:
    if isinstance(location, UUID):
        return pb.CreateStorageObjectURLRequest(
            id=must_uuid_to_uuid_message(location),
            object_key=key,
            download=False,
        )
    return pb.CreateStorageObjectURLRequest(
        slug=validate_slug(location),
        object_key=key,
        download=False,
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
