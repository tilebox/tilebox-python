from typing import TypeAlias
from uuid import UUID

from _tilebox.pagination import Pagination as PaginationProtocol
from _tilebox.pagination import paginated_request
from _tilebox.uuid import uuid_message_to_optional_uuid, uuid_to_uuid_message
from tilebox.query.id_interval import IDInterval, IDIntervalLike
from tilebox.query.pagination import Pagination
from tilebox.query.time_interval import TimeInterval, TimeIntervalLike
from tilebox.storage.proto.workflows.v1.storage_location_connect import StorageLocationServiceClientSync
from tilebox.storage.proto.workflows.v1.storage_location_pb import GetStorageLocationRequest
from tilebox.workflows.automations.storage_event import StorageEventTask
from tilebox.workflows.clusters.client import ClusterSlugLike, to_cluster_slug
from tilebox.workflows.data import (
    Job,
    JobState,
    LogRecords,
    LogSeverity,
    LogSeverityLiteral,
    QueryFilters,
    QueryJobLogsResponse,
    QueryJobSpansResponse,
    QueryJobsResponse,
    Spans,
    TaskState,
)
from tilebox.workflows.formatting.job import JobWidget, RichDisplayJob
from tilebox.workflows.observability.tracing import WorkflowTracer, get_trace_parent_of_current_span, start_job_span
from tilebox.workflows.task import FutureTask, merge_future_tasks_to_submissions
from tilebox.workflows.task import Task as TaskInstance
from tilebox.workflows.v1.core_pb import Job as JobMessage
from tilebox.workflows.v1.diagram_pb import RenderOptions
from tilebox.workflows.v1.job_connect import JobServiceClientSync
from tilebox.workflows.v1.job_pb import (
    CancelJobRequest,
    GetJobRequest,
    QueryJobsRequest,
    RetryJobRequest,
    SubmitJobRequest,
    VisualizeJobRequest,
)
from tilebox.workflows.v1.telemetry_connect import TelemetryQueryServiceClientSync
from tilebox.workflows.v1.telemetry_pb import LogQueryFilters, QueryJobLogsRequest, QueryJobSpansRequest
from tilebox.workflows.v1.workflows_connect import WorkflowsServiceClientSync
from tilebox.workflows.workflows.client import WorkflowReferenceLike, resolve_workflow_id, to_workflow_slug

JobIDLike: TypeAlias = Job | UUID | str


class JobClient:
    def __init__(
        self,
        service: JobServiceClientSync,
        telemetry_service: TelemetryQueryServiceClientSync,
        tracer: WorkflowTracer,
        workflow_service: WorkflowsServiceClientSync | None = None,
        storage_location_service: StorageLocationServiceClientSync | None = None,
    ) -> None:
        """Create a new job client.

        Args:
            service: The native client to use for job operations.
            telemetry_service: The native client to use for job telemetry queries.
            tracer: The tracer to use for tracing.
            workflow_service: The native client used to resolve workflow references for submissions.
            storage_location_service: The native client used to resolve storage location slugs for
                `StorageEventTask.once(...)` submissions.
        """
        self._service = service
        self._telemetry_service = telemetry_service
        self._tracer = tracer
        self._workflow_service = workflow_service
        self._storage_location_service = storage_location_service

    def submit(
        self,
        job_name: str,
        root_task_or_tasks: TaskInstance | list[TaskInstance],
        cluster: ClusterSlugLike | list[ClusterSlugLike] | None = None,
        max_retries: int = 0,
        *,
        workflow: WorkflowReferenceLike | None = None,
    ) -> Job:
        """Submit a new workflow job with one or more root tasks.

        Starts a root trace span for the job and attaches its trace context to the submission.

        Args:
            job_name: Display name for the job.
            root_task_or_tasks: Single root `Task` or nonempty list of root `Task` instances.
            cluster: Target cluster or slug for all root tasks, or a list with one cluster per root
                task. Uses the account's default cluster when `None`.
            max_retries: Maximum retry attempts for each root task after failure.
            workflow: Workflow reference or `Workflow` object to scope all root tasks to. When
                `None`, submits unscoped tasks even when called from inside a scoped task; a
                missing workflow reference fails instead of falling back to unscoped submission.

        Returns:
            Submitted `Job` with its server-assigned ID, initial state, and task summaries.

        Raises:
            ValueError: If `root_task_or_tasks` is empty or a list of `cluster` values does not
                match the number of root tasks.
        """
        tasks = root_task_or_tasks if isinstance(root_task_or_tasks, list) else [root_task_or_tasks]

        default_cluster = ""
        if isinstance(cluster, ClusterSlugLike | None):
            slugs = [to_cluster_slug(cluster or default_cluster)] * len(tasks)
        else:
            slugs = [to_cluster_slug(c) for c in cluster]

        if len(tasks) != len(slugs):
            raise ValueError(
                f"Mismatch in number of provided clusters and tasks. Expected either one cluster to use for each task, "
                f"or exactly one cluster per task. But got {len(tasks)} tasks and {len(slugs)} clusters."
            )

        workflow_id = resolve_workflow_id(workflow, self._workflow_service)
        resolved_tasks = _resolve_storage_event_tasks(tasks, self._storage_location_service)
        task_submissions = [
            FutureTask(i, task, [], slugs[i], max_retries, optional=False, workflow_id=workflow_id)
            for i, task in enumerate(resolved_tasks)
        ]
        submissions_merged = merge_future_tasks_to_submissions(task_submissions, default_cluster)
        if submissions_merged is None:
            raise ValueError("At least one task must be submitted.")

        with self._tracer.span(f"job/{job_name}"):
            trace_parent = get_trace_parent_of_current_span()
            request = SubmitJobRequest(
                job_name=job_name, trace_parent=trace_parent, tasks=submissions_merged.to_message()
            )
            return self._job_from_message(self._service.submit_job(request))

    def retry(self, job_or_id: JobIDLike) -> int:
        """Reschedule failed tasks in a job for another attempt.

        When given a job ID instead of a `Job` object, fetches the job first to link the retry
        span to the job's trace.

        Args:
            job_or_id: `Job` object, job UUID, or UUID string to retry.

        Returns:
            Number of failed tasks rescheduled by the server.

        Raises:
            ValueError: If `job_or_id` is a string that is not a valid UUID.
            NotFoundError: If no job matches `job_or_id`.
        """
        # in case we only get an ID we fetch the job here, since we need the traceparent in order to start a span
        job = self.find(_to_uuid(job_or_id)) if not isinstance(job_or_id, Job) else job_or_id

        with start_job_span(self._tracer, job, "retry_job") as span:
            num_rescheduled = self._service.retry_job(
                RetryJobRequest(job_id=uuid_to_uuid_message(job.id))
            ).num_tasks_rescheduled
            span.add_event("retried_succeeded", {"num_tasks_rescheduled": num_rescheduled})
            return num_rescheduled

    def cancel(self, job_or_id: JobIDLike) -> None:
        """Cancel a queued or running job and its unfinished tasks.

        When given a job ID instead of a `Job` object, fetches the job first to link the cancel
        span to the job's trace.

        Args:
            job_or_id: `Job` object, job UUID, or UUID string to cancel.

        Raises:
            ValueError: If `job_or_id` is a string that is not a valid UUID.
            NotFoundError: If no job matches `job_or_id`.
        """
        # in case we only get an ID we fetch the job here, since we need the traceparent in order to start a span
        job = self.find(_to_uuid(job_or_id)) if not isinstance(job_or_id, Job) else job_or_id

        with start_job_span(self._tracer, job, "cancel_job") as cancel_job:
            self._service.cancel_job(CancelJobRequest(job_id=uuid_to_uuid_message(job.id)))
            cancel_job.add_event("cancel_succeeded")

    def find(self, job_id: JobIDLike) -> Job:
        """Fetch a job by ID, or refresh an existing `Job` object with its latest state.

        Args:
            job_id: Job UUID, UUID string, or existing `Job` object to refresh.

        Returns:
            Current `Job` details including task summaries and progress.

        Raises:
            ValueError: If `job_id` is a string that is not a valid UUID.
            NotFoundError: If no job matches `job_id`.
        """
        return self._job_from_message(
            self._service.get_job(GetJobRequest(job_id=uuid_to_uuid_message(_to_uuid(job_id))))
        )

    def _job_from_message(self, message: JobMessage) -> RichDisplayJob:
        """Attach notebook formatting and refresh through this client's find operation."""
        return RichDisplayJob.from_message(message, _widget=JobWidget(self.find))

    def query_logs(
        self,
        job_id: JobIDLike,
        *,
        task_id: UUID | str | None = None,
        level: LogSeverity | LogSeverityLiteral | list[LogSeverity] | list[LogSeverityLiteral] | None = None,
    ) -> LogRecords:
        """Fetch all telemetry log records emitted while running a job.

        Paginates through all matching log pages and combines them into a single `LogRecords` list.

        Args:
            job_id: `Job` object, job UUID, or UUID string.
            task_id: Task UUID or UUID string to restrict logs to a single task.
            level: Single `LogSeverity` or level name (such as `"info"`, `"warning"`, `"error"`),
                or a list of levels to include.

        Returns:
            `LogRecords` containing all matching log entries for the job.

        Raises:
            ValueError: If `job_id` or `task_id` is an invalid UUID string, or `level` contains
                an unrecognized severity name.
        """

        task_uuid = UUID(task_id) if isinstance(task_id, str) else task_id
        levels = level if isinstance(level, list) else [level] if level is not None else []
        try:
            severity_levels = [
                LogSeverity[severity.upper()] if isinstance(severity, str) else severity for severity in levels
            ]
        except KeyError as error:
            raise ValueError(f"Invalid log severity level: {error.args[0].lower()}") from None

        def request(page: PaginationProtocol) -> QueryJobLogsResponse:
            query_page = Pagination(page.limit, page.starting_after)
            request = QueryJobLogsRequest(
                job_id=uuid_to_uuid_message(_to_uuid(job_id)),
                page=query_page.to_message(),
                task_id=uuid_to_uuid_message(task_uuid) if task_uuid is not None else None,
                filters=LogQueryFilters(severity_levels=[severity.value for severity in severity_levels])
                if severity_levels
                else None,
            )
            return QueryJobLogsResponse.from_message(self._telemetry_service.query_job_logs(request))

        pages = paginated_request(request, Pagination())

        logs = LogRecords()
        for page in pages:
            logs.extend(page.logs)
        return logs

    def query_spans(self, job_id: JobIDLike, *, task_id: UUID | str | None = None) -> Spans:
        """Fetch all tracing spans recorded while running a job.

        Paginates through all matching span pages and combines them into a single `Spans` list.

        Args:
            job_id: `Job` object, job UUID, or UUID string.
            task_id: Task UUID or UUID string to restrict spans to a single task.

        Returns:
            `Spans` containing all matching tracing spans for the job.

        Raises:
            ValueError: If `job_id` or `task_id` is an invalid UUID string.
        """

        task_uuid = UUID(task_id) if isinstance(task_id, str) else task_id

        def request(page: PaginationProtocol) -> QueryJobSpansResponse:
            query_page = Pagination(page.limit, page.starting_after)
            request = QueryJobSpansRequest(
                job_id=uuid_to_uuid_message(_to_uuid(job_id)),
                page=query_page.to_message(),
                task_id=uuid_to_uuid_message(task_uuid) if task_uuid is not None else None,
            )
            return QueryJobSpansResponse.from_message(self._telemetry_service.query_job_spans(request))

        pages = paginated_request(request, Pagination())

        spans = Spans()
        for page in pages:
            spans.extend(page.spans)
        return spans

    def display(self, job_id: JobIDLike, direction: str = "down", layout: str = "dagre", sketchy: bool = True) -> None:
        """Render a job's task dependency graph as SVG and display it inline in IPython/Jupyter.

        Args:
            job_id: `Job` object, job UUID, or UUID string to render.
            direction: D2 layout direction (`"down"`, `"up"`, `"right"`, or `"left"`).
            layout: D2 layout engine (`"dagre"` or `"elk"`).
            sketchy: Render edges and boxes in a hand-drawn style when `True`.

        Raises:
            RuntimeError: If `IPython` is not installed.
        """
        try:
            from IPython.display import HTML, display  # noqa: PLC0415
        except ImportError as error:
            raise RuntimeError("IPython is not available. Diagram can only be displayed in a notebook.") from error

        display(HTML(self.visualize(job_id, direction, layout, sketchy)))

    def visualize(self, job: JobIDLike, direction: str = "down", layout: str = "dagre", sketchy: bool = True) -> str:
        """Render a job's task dependency graph as an SVG string.

        Args:
            job: `Job` object, job UUID, or UUID string to render.
            direction: D2 layout direction (`"down"`, `"up"`, `"right"`, or `"left"`).
            layout: D2 layout engine (`"dagre"` or `"elk"`).
            sketchy: Render edges and boxes in a hand-drawn style when `True`.

        Returns:
            UTF-8 SVG markup for the job diagram.
        """
        request = VisualizeJobRequest(
            job_id=uuid_to_uuid_message(_to_uuid(job)),
            render_options=RenderOptions(sketchy=sketchy, padding=5, layout=layout, direction=direction),
        )
        return self._service.visualize_job(request).svg.decode("utf-8")

    def query(  # noqa: C901, PLR0913, PLR0917
        self,
        temporal_extent: "TimeIntervalLike | IDIntervalLike | None" = None,
        automation_ids: UUID | list[UUID] | None = None,
        job_states: JobState | list[JobState] | None = None,
        name: str | None = None,
        task_states: TaskState | list[TaskState] | None = None,
        clusters: ClusterSlugLike | list[ClusterSlugLike] | None = None,
        *,
        workflows: WorkflowReferenceLike | list[WorkflowReferenceLike] | None = None,
    ) -> list[Job]:
        """Query jobs across all pages matching the supplied filters.

        Args:
            temporal_extent: Creation-time interval (`TimeInterval`, single timestamp, or `(start, end)`
                pair) or job-ID interval (`IDInterval` or `(start_uuid, end_uuid)` pair). Omit to skip
                time and ID filtering.
            automation_ids: Single automation UUID or list of UUIDs; matches jobs triggered by any of them.
            job_states: Single `JobState` or list of states; matches jobs in any of the listed states.
            name: Case-insensitive fuzzy substring filter on job name.
            task_states: Single `TaskState` or list of states; matches jobs that contain at least one
                task in any of the listed states.
            clusters: Single `Cluster` or explicit slug, or a list of them; matches jobs submitted to
                any listed cluster.
            workflows: Single workflow reference or `Workflow` object, or a list of them; matches jobs
                containing at least one task scoped to any listed workflow. Unscoped tasks do not match;
                omit to disable workflow filtering.

        Returns:
            All matching `Job` records collected across result pages.

        Raises:
            ValueError: If `clusters` includes an empty slug string.
        """
        time_interval: TimeInterval | None = None
        id_interval: IDInterval | None = None
        match temporal_extent:
            case None:
                pass
            case (str(), str()):
                # ty doesn't narrow types on match statements yet, once it does we can remove this cast
                str_temporal_extent: tuple[str, str] = temporal_extent  # ty: ignore[invalid-assignment]
                # this is either a tuple of datetimes or a tuple of UUIDs
                try:
                    id_interval = IDInterval.parse(str_temporal_extent)
                except ValueError:
                    dataset_time_interval = TimeInterval.parse(str_temporal_extent)
                    time_interval = TimeInterval(
                        start=dataset_time_interval.start,
                        end=dataset_time_interval.end,
                        start_exclusive=dataset_time_interval.start_exclusive,
                        end_inclusive=dataset_time_interval.end_inclusive,
                    )
            case IDInterval() as interval:
                id_interval = interval
            case (UUID() as start_id, UUID() as end_id):
                id_interval = IDInterval.parse((start_id, end_id))
            case _:
                dataset_time_interval = TimeInterval.parse(temporal_extent)
                time_interval = TimeInterval(
                    start=dataset_time_interval.start,
                    end=dataset_time_interval.end,
                    start_exclusive=dataset_time_interval.start_exclusive,
                    end_inclusive=dataset_time_interval.end_inclusive,
                )

        automation_ids = automation_ids or []
        if not isinstance(automation_ids, list):
            automation_ids = [automation_ids]

        job_states = job_states or []
        if not isinstance(job_states, list):
            job_states = [job_states]

        task_states = task_states or []
        if not isinstance(task_states, list):
            task_states = [task_states]

        cluster_slugs = _to_cluster_filter_slugs(clusters)
        selected_workflows = workflows if isinstance(workflows, list) else [workflows] if workflows is not None else []

        filters = QueryFilters(
            time_interval=time_interval,
            id_interval=id_interval,
            automation_ids=automation_ids,
            job_states=job_states,
            name=name,
            task_states=task_states,
            cluster_slugs=cluster_slugs,
            workflow_references=[to_workflow_slug(workflow) for workflow in selected_workflows],
        )

        def request(page: PaginationProtocol) -> QueryJobsResponse:
            query_page = Pagination(page.limit, page.starting_after)
            request = QueryJobsRequest(filters=filters.to_message(), page=query_page.to_message())
            return QueryJobsResponse.from_message(self._service.query_jobs(request), job_factory=self._job_from_message)

        initial_page = Pagination()
        pages = paginated_request(request, initial_page)

        jobs = []
        for page in pages:
            jobs.extend(page.jobs)
        return jobs


def _to_uuid(job_or_id: Job | UUID | str) -> UUID:
    if isinstance(job_or_id, Job):
        return job_or_id.id
    if isinstance(job_or_id, str):
        return UUID(job_or_id)
    return job_or_id


def _to_cluster_filter_slugs(clusters: ClusterSlugLike | list[ClusterSlugLike] | None) -> list[str]:
    if clusters is None:
        return []
    if isinstance(clusters, ClusterSlugLike):
        cluster_slugs = [to_cluster_slug(clusters)]
    else:
        cluster_slugs = [to_cluster_slug(cluster) for cluster in clusters]
    if any(cluster_slug == "" for cluster_slug in cluster_slugs):
        raise ValueError("Cluster filters must use explicit cluster slugs")
    return cluster_slugs


def _resolve_storage_event_tasks(
    tasks: list[TaskInstance],
    storage_location_service: StorageLocationServiceClientSync | None,
) -> list[TaskInstance]:
    resolved_slugs: dict[str, UUID] = {}
    resolved_tasks: list[TaskInstance] = []
    for task in tasks:
        if isinstance(task, StorageEventTask):
            slug: str | None = getattr(task, "_storage_location_slug", None)
            if slug is not None:
                location_id = resolved_slugs.get(slug)
                if location_id is None:
                    if storage_location_service is None:
                        raise ValueError("A storage location service is required to resolve storage location slugs")
                    location = storage_location_service.get_storage_location(GetStorageLocationRequest(slug=slug))
                    location_id = uuid_message_to_optional_uuid(location.id)
                    if location_id is None or location_id.int == 0:
                        raise ValueError(f"Storage location {slug!r} has no valid ID")
                    resolved_slugs[slug] = location_id
                task = task.once(location_id, task.trigger.object_key, task.trigger.type)  # noqa: PLW2901
        resolved_tasks.append(task)
    return resolved_tasks
