import re
import warnings
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from functools import total_ordering
from typing import TYPE_CHECKING, Any, Literal, Self, TypeAlias, cast
from uuid import UUID

from protobuf import Oneof
from protobuf.wkt.google.protobuf.duration_pb import Duration

from _tilebox.time import (
    datetime_to_timestamp,
    duration_to_timedelta,
    timedelta_to_duration,
    timestamp_to_datetime,
)
from _tilebox.uuid import must_uuid_to_uuid_message, uuid_message_to_uuid, uuid_to_uuid_message
from tilebox.query.id_interval import IDInterval
from tilebox.query.pagination import Pagination
from tilebox.query.time_interval import TimeInterval
from tilebox.storage import StorageEventType
from tilebox.workflows._otel.opentelemetry.proto.common.v1 import common_pb
from tilebox.workflows._otel.opentelemetry.proto.logs.v1 import logs_pb
from tilebox.workflows._otel.opentelemetry.proto.resource.v1 import resource_pb
from tilebox.workflows._otel.opentelemetry.proto.trace.v1 import trace_pb

if TYPE_CHECKING:
    from tilebox.workflows.observability.tracing import WorkflowTracer
else:
    WorkflowTracer = Any

from tilebox.storage.proto.workflows.v1 import storage_location_pb as storage_pb
from tilebox.workflows.v1 import automation_pb, core_pb, job_pb, task_pb, telemetry_pb, workflows_pb

_VERSION_PATTERN = re.compile(r"^v(\d+)\.(\d+)$")  # matches a version string in the format "v3.2"


class TaskState(Enum):
    UNSPECIFIED = 0
    QUEUED = 1
    RUNNING = 2
    COMPUTED = 3
    FAILED = 4
    SKIPPED = 5
    FAILED_OPTIONAL = 6


_TASK_STATES = {state.value: state for state in TaskState}


@dataclass(order=True, frozen=True)
class UnboundTaskIdentifier:
    """A task implementation's name and version, independent of workflow scope."""

    name: str
    version: str

    @classmethod
    def from_message(cls, identifier: core_pb.UnboundTaskIdentifier) -> Self:
        return cls(name=identifier.name, version=identifier.version)

    def to_message(self) -> core_pb.UnboundTaskIdentifier:
        return core_pb.UnboundTaskIdentifier(name=self.name, version=self.version)

    def bind(self, workflow_id: UUID | None = None) -> "TaskIdentifier":
        """Create an execution identifier; None selects unscoped execution."""
        return TaskIdentifier(self.name, self.version, workflow_id)

    @classmethod
    def from_name_and_version(cls, name: str, version: str) -> Self:
        """Construct an implementation identifier, validating its name and version."""
        if name == "":
            raise ValueError("A task name is required")
        if len(name) > 256:
            raise ValueError("The task name is too long")
        _parse_version(version)
        return cls(name=name, version=version)


@total_ordering
@dataclass(frozen=True)
class TaskIdentifier:
    name: str
    version: str
    workflow_id: UUID | None = None

    def __post_init__(self) -> None:
        if self.workflow_id is not None and self.workflow_id.int == 0:
            raise ValueError("Workflow ID must not be Nil")

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, TaskIdentifier):
            return NotImplemented
        return (self.name, self.version, self.workflow_id.int if self.workflow_id else 0) < (
            other.name,
            other.version,
            other.workflow_id.int if other.workflow_id else 0,
        )

    @classmethod
    def from_message(cls, identifier: core_pb.TaskIdentifier) -> Self:
        return cls(
            name=identifier.name,
            version=identifier.version,
            workflow_id=uuid_message_to_uuid(identifier.workflow_id) if identifier.workflow_id is not None else None,
        )

    def to_message(self) -> core_pb.TaskIdentifier:
        return core_pb.TaskIdentifier(
            name=self.name, version=self.version, workflow_id=uuid_to_uuid_message(self.workflow_id)
        )

    def unbind(self) -> UnboundTaskIdentifier:
        """Return the implementation identifier without execution scope."""
        return UnboundTaskIdentifier(self.name, self.version)

    @classmethod
    def from_name_and_version(cls, name: str, version: str) -> Self:
        """
        Construct a TaskIdentifier object from a task name and version, and perform some client-side validation
        on those values.

        Args:
            name: The task name
            version: The task version in the format "vMajor.Minor", e.g. v3.2

        Raises:
            ValueError: If the task name is empty or the version string is invalid.

        Returns:
            Task metadata
        """
        identifier = UnboundTaskIdentifier.from_name_and_version(name, version)
        return cls(name=identifier.name, version=identifier.version)


@dataclass
class TaskLease:
    lease: int
    recommended_wait_until_next_extension: int

    @classmethod
    def from_message(cls, computed_task: core_pb.TaskLease) -> "TaskLease":
        """Convert a TaskLease protobuf message to a TaskLease object."""
        return cls(
            lease=int((computed_task.lease or Duration()).to_seconds()),
            recommended_wait_until_next_extension=int(
                (computed_task.recommended_wait_until_next_extension or Duration()).to_seconds()
            ),
        )

    def to_message(self) -> core_pb.TaskLease:
        """Convert a TaskLease object to a TaskLease protobuf message."""
        return core_pb.TaskLease(
            lease=Duration(seconds=self.lease),
            recommended_wait_until_next_extension=Duration(seconds=self.recommended_wait_until_next_extension),
        )


@dataclass(order=True)
class ProgressIndicator:
    label: str | None
    total: int
    done: int

    @classmethod
    def from_message(cls, progress_indicator: core_pb.Progress) -> "ProgressIndicator":
        """Convert a ProgressIndicator protobuf message to a ProgressIndicator object."""
        return cls(label=progress_indicator.label or None, total=progress_indicator.total, done=progress_indicator.done)

    def to_message(self) -> core_pb.Progress:
        """Convert a ProgressIndicator object to a ProgressIndicator protobuf message."""
        return core_pb.Progress(label=self.label or "", total=self.total, done=self.done)


@dataclass(order=True)
class Task:
    id: UUID
    identifier: TaskIdentifier
    state: TaskState = field(default=TaskState.QUEUED)
    input: bytes = field(default=b"")
    display: str | None = field(default=None)
    job: "Job | None" = field(default=None)
    parent_id: UUID | None = field(default=None)
    depends_on: list[UUID] = field(default_factory=list)
    lease: TaskLease | None = field(default=None)
    retry_count: int = field(default=0)

    @classmethod
    def from_message(cls, task: core_pb.Task) -> Self:
        """Convert a Task protobuf message to a Task object."""
        return cls(
            id=uuid_message_to_uuid(task.id),
            identifier=TaskIdentifier.from_message(task.identifier or core_pb.TaskIdentifier()),
            state=_TASK_STATES[task.state],
            input=task.input,
            display=task.display if task.has_field("display") else None,
            job=Job.from_message(task.job) if task.job else None,
            parent_id=uuid_message_to_uuid(task.parent_id) if task.parent_id and task.parent_id.uuid else None,
            depends_on=[uuid_message_to_uuid(uuid) for uuid in task.depends_on],
            lease=TaskLease.from_message(task.lease) if task.lease else None,
            retry_count=task.retry_count,
        )

    def to_message(self) -> core_pb.Task:
        """Convert a Task object to a Task protobuf message."""
        depends_on = [uuid_to_uuid_message(uuid) for uuid in self.depends_on]
        depends_on_valid = [uuid for uuid in depends_on if uuid is not None]

        return core_pb.Task(
            id=uuid_to_uuid_message(self.id),
            identifier=self.identifier.to_message(),
            state=cast(core_pb.TaskState, self.state.value),
            input=self.input,
            display=self.display,
            job=self.job.to_message() if self.job else None,
            parent_id=uuid_to_uuid_message(self.parent_id) if self.parent_id else None,
            depends_on=depends_on_valid,
            lease=self.lease.to_message() if self.lease else None,
            retry_count=self.retry_count,
        )


@dataclass(order=True)
class Idling:
    suggested_idling_duration: timedelta

    @classmethod
    def from_message(cls, idling: task_pb.IdlingResponse) -> "Idling":
        """Convert a Idling protobuf message to a Idling object."""
        return cls(suggested_idling_duration=duration_to_timedelta(idling.suggested_idling_duration or Duration()))

    def to_message(self) -> task_pb.IdlingResponse:
        """Convert a Idling object to a Idling protobuf message."""
        return task_pb.IdlingResponse(suggested_idling_duration=timedelta_to_duration(self.suggested_idling_duration))


class JobState(Enum):
    UNSPECIFIED = 0
    SUBMITTED = 1
    RUNNING = 2
    STARTED = 3
    COMPLETED = 4
    FAILED = 5
    CANCELED = 6


_JOB_STATES = {state.value: state for state in JobState}

# JobState.QUEUED is deprecated and has been renamed to SUBMITTED, but we keep it around for backwards compatibility
JobState.QUEUED = JobState.SUBMITTED  # ty: ignore[missing-attribute]


@dataclass(order=True, frozen=True)
class ExecutionStats:
    first_task_started_at: datetime | None
    last_task_stopped_at: datetime | None
    compute_time: timedelta
    elapsed_time: timedelta
    parallelism: float
    total_tasks: int
    tasks_by_state: dict[TaskState, int]

    @classmethod
    def from_message(cls, execution_stats: core_pb.ExecutionStats) -> "ExecutionStats":
        """Convert a ExecutionStats protobuf message to a ExecutionStats object."""
        return cls(
            first_task_started_at=timestamp_to_datetime(execution_stats.first_task_started_at)
            if execution_stats.has_field("first_task_started_at")
            else None,
            last_task_stopped_at=timestamp_to_datetime(execution_stats.last_task_stopped_at)
            if execution_stats.has_field("last_task_stopped_at")
            else None,
            compute_time=duration_to_timedelta(execution_stats.compute_time or Duration()),
            elapsed_time=duration_to_timedelta(execution_stats.elapsed_time or Duration()),
            parallelism=execution_stats.parallelism,
            total_tasks=execution_stats.total_tasks,
            tasks_by_state={_TASK_STATES[state.state]: state.count for state in execution_stats.tasks_by_state},
        )

    def to_message(self) -> core_pb.ExecutionStats:
        """Convert a ExecutionStats object to a ExecutionStats protobuf message."""
        return core_pb.ExecutionStats(
            first_task_started_at=datetime_to_timestamp(self.first_task_started_at)
            if self.first_task_started_at
            else None,
            last_task_stopped_at=datetime_to_timestamp(self.last_task_stopped_at)
            if self.last_task_stopped_at
            else None,
            compute_time=timedelta_to_duration(self.compute_time),
            elapsed_time=timedelta_to_duration(self.elapsed_time),
            parallelism=self.parallelism,
            total_tasks=self.total_tasks,
            tasks_by_state=[
                core_pb.TaskStateCount(state=cast(core_pb.TaskState, state.value), count=count)
                for state, count in self.tasks_by_state.items()
            ],
        )


@total_ordering
@dataclass(frozen=True)
class Job:
    id: UUID
    name: str
    trace_parent: str
    state: JobState
    submitted_at: datetime
    progress: list[ProgressIndicator]
    execution_stats: ExecutionStats

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, Job):
            return NotImplemented
        return (self.id, self.state.value, self.name, self.execution_stats.total_tasks) < (
            other.id,
            other.state.value,
            other.name,
            other.execution_stats.total_tasks,
        )

    @classmethod
    def from_message(cls, job: core_pb.Job, **extra_kwargs: Any) -> Self:
        """Convert a Job protobuf message to a Job object."""
        return cls(
            id=uuid_message_to_uuid(job.id),
            name=job.name,
            trace_parent=job.trace_parent,
            state=_JOB_STATES[job.state],
            submitted_at=timestamp_to_datetime(job.submitted_at),
            progress=[ProgressIndicator.from_message(progress) for progress in job.progress],
            execution_stats=ExecutionStats.from_message(job.execution_stats or core_pb.ExecutionStats()),
            **extra_kwargs,
        )

    def to_message(self) -> core_pb.Job:
        """Convert a Job object to a Job protobuf message."""
        return core_pb.Job(
            id=uuid_to_uuid_message(self.id),
            name=self.name,
            trace_parent=self.trace_parent,
            state=cast(core_pb.JobState, self.state.value),
            submitted_at=datetime_to_timestamp(self.submitted_at),
            progress=[progress.to_message() for progress in self.progress],
            execution_stats=self.execution_stats.to_message(),
        )

    @property
    def canceled(self) -> bool:
        warnings.warn(
            "The canceled property on a job has been deprecated, and will be removed in a future version. "
            "Use job.state == JobState.CANCELED, or job.state == JobState.FAILED instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        # the deprecated canceled property was also true for failed jobs, so we keep that behavior
        return self.state in (JobState.CANCELED, JobState.FAILED)

    @property
    def started_at(self) -> datetime | None:
        warnings.warn(
            "The started_at property on a job has been deprecated, use `job.execution_stats.first_task_started_at` "
            "instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.execution_stats.first_task_started_at


@dataclass(order=True)
class Cluster:
    slug: str
    display_name: str
    deletable: bool
    description: str | None = None
    deployed_workflows: list["Workflow"] = field(default_factory=list)

    @classmethod
    def from_message(cls, cluster: workflows_pb.Cluster, *, include_deployed_workflows: bool = True) -> Self:
        """Convert a Cluster protobuf message to a Cluster object."""
        return cls(
            slug=cluster.slug,
            display_name=cluster.display_name,
            deletable=cluster.deletable,
            description=cluster.description or None,
            deployed_workflows=[Workflow.from_message(workflow) for workflow in cluster.deployed_releases]
            if include_deployed_workflows
            else [],
        )

    def to_message(self) -> workflows_pb.Cluster:
        """Convert a Cluster object to a Cluster protobuf message."""
        return workflows_pb.Cluster(
            slug=self.slug,
            display_name=self.display_name,
            deletable=self.deletable,
            description=self.description or "",
            deployed_releases=[workflow.to_message() for workflow in self.deployed_workflows],
        )


@dataclass(order=True, frozen=True)
class Artifact:
    id: UUID
    digest: str

    @classmethod
    def from_message(cls, artifact: workflows_pb.Artifact) -> "Artifact":
        """Convert an Artifact protobuf message to an Artifact object."""
        return cls(id=uuid_message_to_uuid(artifact.id), digest=artifact.digest)

    def to_message(self) -> workflows_pb.Artifact:
        """Convert an Artifact object to an Artifact protobuf message."""
        return workflows_pb.Artifact(id=uuid_to_uuid_message(self.id), digest=self.digest)


@dataclass(order=True, frozen=True)
class FilesystemNode:
    path: str
    directory: bool = False
    children: list["FilesystemNode"] = field(default_factory=list)

    @classmethod
    def from_message(cls, path: workflows_pb.Path) -> "FilesystemNode":
        """Convert a Path protobuf message to a FilesystemNode object."""
        return cls(
            path=path.path,
            directory=path.directory,
            children=[cls.from_message(child) for child in path.children],
        )

    def to_message(self) -> workflows_pb.Path:
        """Convert a FilesystemNode object to a Path protobuf message."""
        return workflows_pb.Path(
            path=self.path,
            directory=self.directory,
            children=[child.to_message() for child in self.children],
        )


@dataclass(order=True, frozen=True)
class ReleaseContent:
    fingerprint: str
    tasks: list[UnboundTaskIdentifier]
    files: list[FilesystemNode] = field(default_factory=list)
    runner_object_path: str = ""
    command_override: list[str] = field(default_factory=list)

    @classmethod
    def from_message(cls, content: workflows_pb.ReleaseContent) -> "ReleaseContent":
        """Convert a ReleaseContent protobuf message to a ReleaseContent object."""
        return cls(
            fingerprint=content.fingerprint,
            tasks=[UnboundTaskIdentifier.from_message(task) for task in content.tasks],
            files=[FilesystemNode.from_message(path) for path in content.files],
            runner_object_path=content.runner_object_path,
            command_override=list(content.command_override),
        )

    def to_message(self) -> workflows_pb.ReleaseContent:
        """Convert a ReleaseContent object to a ReleaseContent protobuf message."""
        return workflows_pb.ReleaseContent(
            fingerprint=self.fingerprint,
            tasks=[task.to_message() for task in self.tasks],
            files=[path.to_message() for path in self.files],
            runner_object_path=self.runner_object_path,
            command_override=self.command_override,
        )


@dataclass(order=True, frozen=True)
class WorkflowPresentation:
    image_url: str = ""
    image_alt: str = ""
    imagery_type: list[str] = field(default_factory=list)
    use_case: list[str] = field(default_factory=list)
    dataset_label: list[str] = field(default_factory=list)

    @classmethod
    def from_message(cls, presentation: workflows_pb.WorkflowPresentation) -> "WorkflowPresentation":
        return cls(
            image_url=presentation.image_url,
            image_alt=presentation.image_alt,
            imagery_type=list(presentation.imagery_type),
            use_case=list(presentation.use_case),
            dataset_label=list(presentation.dataset_label),
        )

    def to_message(self) -> workflows_pb.WorkflowPresentation:
        return workflows_pb.WorkflowPresentation(
            image_url=self.image_url,
            image_alt=self.image_alt,
            imagery_type=self.imagery_type,
            use_case=self.use_case,
            dataset_label=self.dataset_label,
        )


@dataclass(frozen=True)
class Workflow:
    reference: str
    name: str
    description: str
    releases: list["WorkflowRelease"] = field(default_factory=list)
    summary: str = ""
    presentation: WorkflowPresentation | None = field(default=None, compare=False)
    id: UUID | None = None
    project_slug: str = ""
    legacy_task_aliases: bool | None = None

    @property
    def slug(self) -> str:
        """Compatibility alias for the remote workflow reference."""
        return self.reference

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, Workflow):
            return NotImplemented
        return (self.reference, self.name, self.id.int if self.id is not None else -1) < (
            other.reference,
            other.name,
            other.id.int if other.id is not None else -1,
        )

    def __le__(self, other: object) -> bool:
        if not isinstance(other, Workflow):
            return NotImplemented
        return not other < self

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, Workflow):
            return NotImplemented
        return other < self

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, Workflow):
            return NotImplemented
        return not self < other

    @classmethod
    def from_message(cls, workflow: workflows_pb.Workflow) -> "Workflow":
        """Convert a Workflow protobuf message to a Workflow object."""
        return cls(
            reference=workflow.reference,
            name=workflow.name,
            description=workflow.description,
            releases=[WorkflowRelease.from_message(release) for release in workflow.releases],
            summary=workflow.summary,
            presentation=WorkflowPresentation.from_message(workflow.presentation)
            if workflow.presentation is not None
            else None,
            id=uuid_message_to_uuid(workflow.id) if workflow.id is not None else None,
            project_slug=workflow.project_slug,
            legacy_task_aliases=workflow.legacy_task_aliases if workflow.has_field("legacy_task_aliases") else None,
        )

    def to_message(self) -> workflows_pb.Workflow:
        """Convert a Workflow object to a Workflow protobuf message."""
        return workflows_pb.Workflow(
            reference=self.reference,
            name=self.name,
            description=self.description,
            releases=[release.to_message() for release in self.releases],
            summary=self.summary,
            presentation=self.presentation.to_message() if self.presentation is not None else None,
            id=uuid_to_uuid_message(self.id),
            project_slug=self.project_slug,
            legacy_task_aliases=self.legacy_task_aliases,
        )


@dataclass(order=True, frozen=True)
class WorkflowRelease:
    id: UUID
    artifact: Artifact | None
    content: ReleaseContent | None
    created_at: datetime | None
    clusters: list[Cluster] = field(default_factory=list)

    @classmethod
    def from_message(cls, release: workflows_pb.WorkflowRelease) -> "WorkflowRelease":
        """Convert a WorkflowRelease protobuf message to a WorkflowRelease object."""
        return cls(
            id=uuid_message_to_uuid(release.id),
            artifact=Artifact.from_message(release.artifact) if release.artifact is not None else None,
            content=ReleaseContent.from_message(release.content) if release.content is not None else None,
            created_at=timestamp_to_datetime(release.created_at) if release.has_field("created_at") else None,
            clusters=[Cluster.from_message(cluster, include_deployed_workflows=False) for cluster in release.clusters],
        )

    def to_message(self) -> workflows_pb.WorkflowRelease:
        """Convert a WorkflowRelease object to a WorkflowRelease protobuf message."""
        return workflows_pb.WorkflowRelease(
            id=uuid_to_uuid_message(self.id),
            artifact=self.artifact.to_message() if self.artifact is not None else None,
            content=self.content.to_message() if self.content is not None else None,
            created_at=datetime_to_timestamp(self.created_at) if self.created_at is not None else None,
            clusters=[cluster.to_message() for cluster in self.clusters],
        )


@dataclass(order=True, frozen=True)
class WorkflowReleaseDeployment:
    release: WorkflowRelease
    clusters: list[Cluster]

    @classmethod
    def from_deploy_message(cls, deployment: workflows_pb.DeployWorkflowReleaseResponse) -> "WorkflowReleaseDeployment":
        """Convert a DeployWorkflowReleaseResponse protobuf message to a WorkflowReleaseDeployment object."""
        return cls(
            release=WorkflowRelease.from_message(deployment.release or workflows_pb.WorkflowRelease()),
            clusters=[Cluster.from_message(cluster) for cluster in deployment.clusters],
        )

    @classmethod
    def from_undeploy_message(
        cls, deployment: workflows_pb.UndeployWorkflowReleaseResponse
    ) -> "WorkflowReleaseDeployment":
        """Convert an UndeployWorkflowReleaseResponse protobuf message to a WorkflowReleaseDeployment object."""
        return cls(
            release=WorkflowRelease.from_message(deployment.release or workflows_pb.WorkflowRelease()),
            clusters=[Cluster.from_message(cluster) for cluster in deployment.clusters],
        )


@dataclass
class NextTaskToRun:
    cluster_slug: str
    identifiers: dict[UnboundTaskIdentifier, type[Any]]

    # from message not needed, as we never return this from the server

    def to_message(self) -> task_pb.NextTaskToRun:
        """Convert a NextTaskToRun object to a NextTaskToRun protobuf message."""
        return task_pb.NextTaskToRun(
            cluster_slug=self.cluster_slug,
            identifiers=[identifier.bind().to_message() for identifier in self.identifiers],
        )


@dataclass
class TaskSubmissionGroup:
    dependencies_on_other_groups: list[int]
    inputs: list[bytes] = field(default_factory=list)
    identifier_pointers: list[int] = field(default_factory=list)
    cluster_slug_pointers: list[int] = field(default_factory=list)
    display_pointers: list[int] = field(default_factory=list)
    max_retries_values: list[int] = field(default_factory=list)
    optional_values: list[bool] = field(default_factory=list)

    @classmethod
    def from_message(cls, group: core_pb.TaskSubmissionGroup) -> "TaskSubmissionGroup":
        """Convert a TaskSubmissionGroup protobuf message to a TaskSubmissionGroup object."""
        return cls(
            dependencies_on_other_groups=list(group.dependencies_on_other_groups),
            inputs=list(group.inputs),
            identifier_pointers=list(group.identifier_pointers),
            cluster_slug_pointers=list(group.cluster_slug_pointers),
            display_pointers=list(group.display_pointers),
            max_retries_values=list(group.max_retries_values),
            optional_values=list(group.optional_values),
        )

    def to_message(self) -> core_pb.TaskSubmissionGroup:
        """Convert a TaskSubmissionGroup object to a TaskSubmissionGroup protobuf message."""
        return core_pb.TaskSubmissionGroup(
            dependencies_on_other_groups=self.dependencies_on_other_groups,
            inputs=self.inputs,
            identifier_pointers=self.identifier_pointers,
            cluster_slug_pointers=self.cluster_slug_pointers,
            display_pointers=self.display_pointers,
            max_retries_values=self.max_retries_values,
            optional_values=self.optional_values,
        )


@dataclass
class TaskSubmissions:
    task_groups: list[TaskSubmissionGroup]
    cluster_slug_lookup: list[str]
    identifier_lookup: list[TaskIdentifier]
    display_lookup: list[str]

    @classmethod
    def from_message(cls, sub_task: core_pb.TaskSubmissions) -> "TaskSubmissions":
        """Convert a TaskSubmission protobuf message to a TaskSubmission object."""
        return cls(
            task_groups=[TaskSubmissionGroup.from_message(group) for group in sub_task.task_groups],
            cluster_slug_lookup=list(sub_task.cluster_slug_lookup),
            identifier_lookup=[TaskIdentifier.from_message(identifier) for identifier in sub_task.identifier_lookup],
            display_lookup=list(sub_task.display_lookup),
        )

    def to_message(self) -> core_pb.TaskSubmissions:
        """Convert a TaskSubmissions object to a TaskSubmissions protobuf message."""
        return core_pb.TaskSubmissions(
            task_groups=[group.to_message() for group in self.task_groups],
            cluster_slug_lookup=self.cluster_slug_lookup,
            identifier_lookup=[identifier.to_message() for identifier in self.identifier_lookup],
            display_lookup=self.display_lookup,
        )


@dataclass
class SingleTaskSubmission:
    """A submission of a single task. Used for automations."""

    cluster_slug: str
    identifier: TaskIdentifier
    input: bytes
    dependencies: list[int]
    display: str
    max_retries: int = 0

    @classmethod
    def from_message(cls, sub_task: core_pb.SingleTaskSubmission) -> "SingleTaskSubmission":
        """Convert a TaskSubmission protobuf message to a SingleTaskSubmission object."""
        return cls(
            cluster_slug=sub_task.cluster_slug,
            identifier=TaskIdentifier.from_message(sub_task.identifier or core_pb.TaskIdentifier()),
            input=sub_task.input,
            dependencies=list(sub_task.dependencies),
            display=sub_task.display,
            max_retries=sub_task.max_retries,
        )

    def to_message(self) -> core_pb.SingleTaskSubmission:
        """Convert a SingleTaskSubmission object to a TaskSubmission protobuf message."""
        return core_pb.SingleTaskSubmission(
            cluster_slug=self.cluster_slug,
            identifier=self.identifier.to_message(),
            input=self.input,
            dependencies=self.dependencies,
            display=self.display,
            max_retries=self.max_retries,
        )


@dataclass
class ComputedTask:
    id: UUID
    display: str | None
    sub_tasks: TaskSubmissions | None
    progress_updates: list[ProgressIndicator]

    @classmethod
    def from_message(cls, computed_task: task_pb.ComputedTask) -> "ComputedTask":
        """Convert a ComputedTask protobuf message to a ComputedTask object."""
        return cls(
            id=uuid_message_to_uuid(computed_task.id),
            display=computed_task.display,
            sub_tasks=TaskSubmissions.from_message(computed_task.sub_tasks)
            if computed_task.sub_tasks is not None
            else None,
            progress_updates=[ProgressIndicator.from_message(progress) for progress in computed_task.progress_updates],
        )

    def to_message(self) -> task_pb.ComputedTask:
        """Convert a ComputedTask object to a ComputedTask protobuf message."""
        return task_pb.ComputedTask(
            id=uuid_to_uuid_message(self.id),
            display=self.display or "",
            sub_tasks=self.sub_tasks.to_message() if self.sub_tasks else None,
            progress_updates=[progress.to_message() for progress in self.progress_updates],
        )


_UNSET_DISPLAY: Any = object()


@dataclass
class FailedTask:
    task_id: UUID
    display: str | None
    was_workflow_error: bool
    progress_updates: list[ProgressIndicator]

    @classmethod
    def from_message(cls, failed_task: task_pb.TaskFailedRequest) -> "FailedTask":
        """Convert a TaskFailedRequest protobuf message to a FailedTask object."""
        return cls(
            task_id=uuid_message_to_uuid(failed_task.task_id),
            display=failed_task.display,
            was_workflow_error=failed_task.was_workflow_error,
            progress_updates=[ProgressIndicator.from_message(progress) for progress in failed_task.progress_updates],
        )

    @classmethod
    def from_task_error(
        cls,
        task: Task,
        error: Exception,
        was_workflow_error: bool,
        progress_updates: list[ProgressIndicator],
        *,
        display: str | None = _UNSET_DISPLAY,
    ) -> "FailedTask":
        task_display = task.display if display is _UNSET_DISPLAY else display
        # job output is limited to 1KB, so truncate the error message if necessary
        error_message = repr(error)[: (1024 - len(task_display or "None") - 1)]
        formatted_display = f"{task_display}" if error_message == "" else f"{task_display}\n{error_message}"
        return cls(
            task_id=task.id,
            display=formatted_display,
            was_workflow_error=was_workflow_error,
            progress_updates=progress_updates,
        )

    def to_message(self) -> task_pb.TaskFailedRequest:
        """Convert a FailedTask object to a TaskFailedRequest protobuf message."""
        return task_pb.TaskFailedRequest(
            task_id=uuid_to_uuid_message(self.task_id),
            display=self.display or "",
            was_workflow_error=self.was_workflow_error,
            progress_updates=[progress.to_message() for progress in self.progress_updates],
        )


def _parse_version(version: str) -> tuple[int, int]:
    """
    Parse the major and minor version from a string in the format "vMajor.Minor" and returns them as tuple of ints.

    Args:
        version: The version string to parse.

    Returns:
        Tuple of major and minor version.
    """
    if match := _VERSION_PATTERN.match(version):
        return int(match.group(1)), int(match.group(2))

    raise ValueError(f"Invalid version string: {version}")


class LogSeverity(Enum):
    TRACE = telemetry_pb.LogSeverityGroup.TRACE
    DEBUG = telemetry_pb.LogSeverityGroup.DEBUG
    INFO = telemetry_pb.LogSeverityGroup.INFO
    WARNING = telemetry_pb.LogSeverityGroup.WARNING
    ERROR = telemetry_pb.LogSeverityGroup.ERROR


LogSeverityLiteral: TypeAlias = Literal["trace", "debug", "info", "warning", "error"]


@dataclass
class LogRecord:
    time: datetime
    severity_number: int
    severity_text: str
    body: str
    trace_id: str | None
    span_id: str | None
    attributes: dict[str, Any]
    runner_attributes: dict[str, Any]

    @classmethod
    def from_message(cls, log_record: logs_pb.ResourceLogs) -> "LogRecord":
        try:
            log_record_message = log_record.scope_logs[0].log_records[0]
        except IndexError:
            raise ValueError("ResourceLogs does not contain a log record.") from None

        body = _any_value_to_python(log_record_message.body) if log_record_message.body is not None else ""
        return cls(
            time=_datetime_from_unix_nanos(log_record_message.time_unix_nano),
            severity_number=int(log_record_message.severity_number),
            severity_text=log_record_message.severity_text,
            body=body if isinstance(body, str) else str(body),
            trace_id=log_record_message.trace_id.hex() or None,
            span_id=log_record_message.span_id.hex() or None,
            attributes=_key_values_to_dict(log_record_message.attributes),
            runner_attributes=_key_values_to_dict(log_record.resource.attributes)
            if log_record.resource is not None
            else {},
        )

    def to_message(self) -> logs_pb.ResourceLogs:
        return logs_pb.ResourceLogs(
            resource=resource_pb.Resource(attributes=_dict_to_key_values(self.runner_attributes)),
            scope_logs=[
                logs_pb.ScopeLogs(
                    log_records=[
                        logs_pb.LogRecord(
                            time_unix_nano=_datetime_to_unix_nanos(self.time),
                            severity_number=logs_pb.SeverityNumber(self.severity_number),
                            severity_text=self.severity_text,
                            body=_python_to_any_value(self.body),
                            attributes=_dict_to_key_values(self.attributes),
                            trace_id=bytes.fromhex(self.trace_id) if self.trace_id else b"",
                            span_id=bytes.fromhex(self.span_id) if self.span_id else b"",
                        )
                    ]
                )
            ],
        )


class LogRecords(list[LogRecord]):
    def to_pandas(self) -> Any:
        """Convert log records to a pandas DataFrame."""
        import pandas as pd  # noqa: PLC0415

        return pd.DataFrame([asdict(record) for record in self])


@dataclass
class Span:
    start_time: datetime
    end_time: datetime
    trace_id: str
    span_id: str
    parent_span_id: str | None
    name: str
    status_code: str
    status_message: str
    attributes: dict[str, Any]
    runner_attributes: dict[str, Any]
    events: list[dict[str, Any]]

    @property
    def duration(self) -> timedelta:
        return self.end_time - self.start_time

    @classmethod
    def from_message(cls, span: trace_pb.ResourceSpans) -> "Span":
        try:
            span_message = span.scope_spans[0].spans[0]
        except IndexError:
            raise ValueError("ResourceSpans does not contain a span.") from None

        return cls(
            start_time=_datetime_from_unix_nanos(span_message.start_time_unix_nano),
            end_time=_datetime_from_unix_nanos(span_message.end_time_unix_nano),
            trace_id=span_message.trace_id.hex(),
            span_id=span_message.span_id.hex(),
            parent_span_id=span_message.parent_span_id.hex() or None,
            name=span_message.name,
            status_code="STATUS_CODE_" + (span_message.status or trace_pb.Status()).code.name,
            status_message=(span_message.status or trace_pb.Status()).message,
            attributes=_key_values_to_dict(span_message.attributes),
            runner_attributes=_key_values_to_dict(span.resource.attributes) if span.resource is not None else {},
            events=[
                {
                    "time": _datetime_from_unix_nanos(event.time_unix_nano),
                    "name": event.name,
                    "attributes": _key_values_to_dict(event.attributes),
                }
                for event in span_message.events
            ],
        )

    def to_message(self) -> trace_pb.ResourceSpans:
        return trace_pb.ResourceSpans(
            resource=resource_pb.Resource(attributes=_dict_to_key_values(self.runner_attributes)),
            scope_spans=[
                trace_pb.ScopeSpans(
                    spans=[
                        trace_pb.Span(
                            start_time_unix_nano=_datetime_to_unix_nanos(self.start_time),
                            end_time_unix_nano=_datetime_to_unix_nanos(self.end_time),
                            trace_id=bytes.fromhex(self.trace_id),
                            span_id=bytes.fromhex(self.span_id),
                            parent_span_id=bytes.fromhex(self.parent_span_id) if self.parent_span_id else b"",
                            name=self.name,
                            status=trace_pb.Status(
                                code=_status_code_from_name(self.status_code),
                                message=self.status_message,
                            ),
                            attributes=_dict_to_key_values(self.attributes),
                            events=[_span_event_to_message(event) for event in self.events],
                        )
                    ]
                )
            ],
        )


class Spans(list[Span]):
    def to_pandas(self) -> Any:
        """Convert spans to a pandas DataFrame."""
        import pandas as pd  # noqa: PLC0415

        rows = []
        for span in self:
            row = asdict(span)
            row["duration"] = span.duration
            rows.append(row)
        return pd.DataFrame(rows)


def _datetime_from_unix_nanos(unix_nanos: int) -> datetime:
    return datetime.fromtimestamp(unix_nanos / 1_000_000_000, tz=UTC)


def _datetime_to_unix_nanos(value: datetime) -> int:
    return int(value.timestamp() * 1_000_000_000)


def _any_value_to_python(value: common_pb.AnyValue | None) -> Any:
    if value is None or value.value is None:
        return None
    selected = value.value
    if selected.field == "array_value":
        return [_any_value_to_python(item) for item in selected.value.values]  # noqa: PD011
    if selected.field == "kvlist_value":
        return _key_values_to_dict(selected.value.values)
    return selected.value


def _python_to_any_value(value: Any) -> common_pb.AnyValue:  # noqa: PLR0911
    if isinstance(value, bool):
        return common_pb.AnyValue(value=Oneof("bool_value", value))
    if isinstance(value, str):
        return common_pb.AnyValue(value=Oneof("string_value", value))
    if isinstance(value, int):
        return common_pb.AnyValue(value=Oneof("int_value", value))
    if isinstance(value, float):
        return common_pb.AnyValue(value=Oneof("double_value", value))
    if isinstance(value, bytes):
        return common_pb.AnyValue(value=Oneof("bytes_value", value))
    if isinstance(value, list | tuple):
        return common_pb.AnyValue(
            value=Oneof("array_value", common_pb.ArrayValue(values=[_python_to_any_value(item) for item in value]))
        )
    if isinstance(value, dict):
        return common_pb.AnyValue(
            value=Oneof("kvlist_value", common_pb.KeyValueList(values=_dict_to_key_values(value)))
        )
    return common_pb.AnyValue(value=Oneof("string_value", str(value)))


def _key_values_to_dict(key_values: Iterable[common_pb.KeyValue]) -> dict[str, Any]:
    return {key_value.key: _any_value_to_python(key_value.value) for key_value in key_values}


def _dict_to_key_values(attributes: dict[str, Any]) -> list[common_pb.KeyValue]:
    return [common_pb.KeyValue(key=key, value=_python_to_any_value(value)) for key, value in attributes.items()]


def _status_code_from_name(status_code: str) -> trace_pb.Status.StatusCode:
    try:
        return trace_pb.Status.StatusCode[status_code.removeprefix("STATUS_CODE_")]
    except KeyError:
        return trace_pb.Status.StatusCode.UNSET


def _span_event_to_message(event: dict[str, Any]) -> trace_pb.Span.Event:
    time = event.get("time")
    attributes = event.get("attributes", {})
    if not isinstance(attributes, dict):
        attributes = {}
    return trace_pb.Span.Event(
        time_unix_nano=_datetime_to_unix_nanos(time) if isinstance(time, datetime) else 0,
        name=str(event.get("name", "")),
        attributes=_dict_to_key_values(attributes),
    )


@dataclass(frozen=True)
class QueryJobLogsResponse:
    logs: LogRecords
    next_page: Pagination

    @classmethod
    def from_message(cls, page: telemetry_pb.PaginatedLogsData) -> "QueryJobLogsResponse":
        return cls(
            logs=LogRecords(LogRecord.from_message(log_record) for log_record in page.resource_logs),
            next_page=Pagination.from_message(page.next_page),
        )


@dataclass(frozen=True)
class QueryJobSpansResponse:
    spans: Spans
    next_page: Pagination

    @classmethod
    def from_message(cls, page: telemetry_pb.PaginatedSpansData) -> "QueryJobSpansResponse":
        return cls(
            spans=Spans(Span.from_message(span) for span in page.resource_spans),
            next_page=Pagination.from_message(page.next_page),
        )


@dataclass(order=True)
class StorageEventTrigger:
    id: UUID
    storage_location_slug: str
    glob_pattern: str

    @classmethod
    def from_message(cls, trigger: automation_pb.StorageEventTrigger) -> "StorageEventTrigger":
        """Convert a StorageEventTrigger protobuf message to a StorageEventTrigger object."""
        return cls(
            id=uuid_message_to_uuid(trigger.id),
            storage_location_slug=trigger.storage_location.slug if trigger.storage_location else "",
            glob_pattern=trigger.glob_pattern,
        )

    def to_message(self) -> automation_pb.StorageEventTrigger:
        """Convert a StorageEventTrigger object to a StorageEventTrigger protobuf message."""
        return automation_pb.StorageEventTrigger(
            id=uuid_to_uuid_message(self.id),
            storage_location=storage_pb.StorageLocation(slug=self.storage_location_slug),
            glob_pattern=self.glob_pattern,
        )


@dataclass(order=True)
class TriggeredStorageEvent:
    storage_location_id: UUID
    type: StorageEventType
    object_key: str

    @classmethod
    def from_message(cls, event: storage_pb.TriggeredStorageEvent) -> "TriggeredStorageEvent":
        """Convert a TriggeredStorageEvent protobuf message to a TriggeredStorageEvent object."""
        return cls(
            storage_location_id=uuid_message_to_uuid(event.storage_location_id),
            type=StorageEventType(event.type),
            object_key=event.object_key,
        )

    def to_message(self) -> storage_pb.TriggeredStorageEvent:
        """Convert a TriggeredStorageEvent object to a TriggeredStorageEvent protobuf message."""
        return storage_pb.TriggeredStorageEvent(
            storage_location_id=uuid_to_uuid_message(self.storage_location_id),
            type=self.type.value,
            object_key=self.object_key,
        )


@dataclass(order=True)
class CronTrigger:
    id: UUID
    schedule: str

    @classmethod
    def from_message(cls, trigger: automation_pb.CronTrigger) -> "CronTrigger":
        """Convert a CronTrigger protobuf message to a CronTrigger object."""
        return cls(id=uuid_message_to_uuid(trigger.id), schedule=trigger.schedule)

    def to_message(self) -> automation_pb.CronTrigger:
        """Convert a CronTrigger object to a CronTrigger protobuf message."""
        return automation_pb.CronTrigger(id=uuid_to_uuid_message(self.id), schedule=self.schedule)


@dataclass(order=True)
class TriggeredCronEvent:
    time: datetime

    @classmethod
    def from_message(cls, event: automation_pb.TriggeredCronEvent) -> "TriggeredCronEvent":
        """Convert a TriggeredCronEvent protobuf message to a TriggeredCronEvent object."""
        return cls(time=timestamp_to_datetime(event.trigger_time))

    def to_message(self) -> automation_pb.TriggeredCronEvent:
        """Convert a TriggeredCronEvent object to a TriggeredCronEvent protobuf message."""
        return automation_pb.TriggeredCronEvent(trigger_time=datetime_to_timestamp(self.time))


@dataclass(order=True)
class AutomationPrototype:
    id: UUID
    name: str
    prototype: SingleTaskSubmission
    storage_event_triggers: list[StorageEventTrigger]
    cron_triggers: list[CronTrigger]

    @classmethod
    def from_message(cls, task: automation_pb.AutomationPrototype) -> "AutomationPrototype":
        """Convert a AutomationPrototype protobuf message to a AutomationPrototype object."""
        return cls(
            id=uuid_message_to_uuid(task.id),
            name=task.name,
            prototype=SingleTaskSubmission.from_message(task.prototype or core_pb.SingleTaskSubmission()),
            storage_event_triggers=[
                StorageEventTrigger.from_message(trigger) for trigger in task.storage_event_triggers
            ],
            cron_triggers=[CronTrigger.from_message(trigger) for trigger in task.cron_triggers],
        )

    def to_message(self) -> automation_pb.AutomationPrototype:
        """Convert a AutomationPrototype object to a AutomationPrototype protobuf message."""
        return automation_pb.AutomationPrototype(
            id=uuid_to_uuid_message(self.id),
            name=self.name,
            prototype=self.prototype.to_message(),
            storage_event_triggers=[trigger.to_message() for trigger in self.storage_event_triggers],
            cron_triggers=[trigger.to_message() for trigger in self.cron_triggers],
        )


class RunnerContext:
    """Process-level context shared by task executions in a runner.

    A runner creates one context instance during initialization. Worker runtimes may access that instance concurrently
    from multiple threads, so subclasses must synchronize mutable state and use clients that support concurrent access.
    """

    def __init__(self, tracer: WorkflowTracer | None = None) -> None:
        if tracer is None:
            from tilebox.workflows.observability.tracing import NoopWorkflowTracer  # noqa: PLC0415

            tracer = NoopWorkflowTracer()
        self.tracer = tracer


@dataclass(frozen=True)
class QueryJobsResponse:
    jobs: list[Job]
    next_page: Pagination

    @classmethod
    def from_message(
        cls,
        page: job_pb.QueryJobsResponse,
        job_factory: Callable[[core_pb.Job], Job] = Job.from_message,
    ) -> "QueryJobsResponse":
        return cls(
            jobs=[job_factory(job) for job in page.jobs],
            next_page=Pagination.from_message(page.next_page),
        )

    def to_message(self) -> job_pb.QueryJobsResponse:
        return job_pb.QueryJobsResponse(
            jobs=[job.to_message() for job in self.jobs],
            next_page=self.next_page.to_message(),
        )


@dataclass(frozen=True)
class QueryFilters:
    time_interval: TimeInterval | None
    id_interval: IDInterval | None
    automation_ids: list[UUID]
    job_states: list[JobState]
    name: str | None
    task_states: list[TaskState]
    cluster_slugs: list[str] = field(default_factory=list)
    workflow_references: list[str] = field(default_factory=list)

    @classmethod
    def from_message(cls, filters: job_pb.QueryFilters) -> "QueryFilters":
        return cls(
            time_interval=TimeInterval.from_message(filters.time_interval)
            if filters.time_interval is not None
            else None,
            id_interval=IDInterval.from_message(filters.id_interval) if filters.id_interval is not None else None,
            automation_ids=[uuid_message_to_uuid(uuid) for uuid in filters.automation_ids],
            job_states=[_JOB_STATES[state] for state in filters.states],
            name=filters.name or None,
            task_states=[_TASK_STATES[state] for state in filters.task_states],
            cluster_slugs=list(filters.cluster_slugs),
            workflow_references=list(filters.workflow_references),
        )

    def to_message(self) -> job_pb.QueryFilters:
        return job_pb.QueryFilters(
            time_interval=self.time_interval.to_message() if self.time_interval else None,
            id_interval=self.id_interval.to_message() if self.id_interval else None,
            automation_ids=[must_uuid_to_uuid_message(uuid) for uuid in self.automation_ids]
            if self.automation_ids
            else None,
            states=[cast(core_pb.JobState, state.value) for state in self.job_states] if self.job_states else None,
            name=self.name or "",
            task_states=[cast(core_pb.TaskState, state.value) for state in self.task_states]
            if self.task_states
            else None,
            cluster_slugs=self.cluster_slugs or None,
            workflow_references=self.workflow_references or None,
        )
