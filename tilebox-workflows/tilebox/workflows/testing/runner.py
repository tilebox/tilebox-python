"""In-process test runner and result types for Tilebox workflow tasks and jobs."""

from __future__ import annotations

import logging
from collections.abc import Collection, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Generic, TypeVar, cast, overload
from uuid import UUID

from tilebox.workflows.cache import (
    AsyncCacheView,
    CacheLike,
    CacheView,
    _CacheRegistry,
    _default_cache,
    _normalize_caches,
)
from tilebox.workflows.data import JobState, ProgressIndicator, RunnerContext, TaskState
from tilebox.workflows.observability._logging import StructuredLogger, _record_attributes, task_logger
from tilebox.workflows.observability.tracing import NoopWorkflowTracer, WorkflowTracer
from tilebox.workflows.runner.executor import (
    ExecutionContext,
    _execute,
    _finalize_mutable_progress_trackers,
)
from tilebox.workflows.runner.runner import Runner
from tilebox.workflows.task import AsyncClients, Task, _TaskClients
from tilebox.workflows.testing.datasets import InMemoryDatasets
from tilebox.workflows.testing.jobs import InMemoryJobClient, _uuid7
from tilebox.workflows.testing.storage import InMemoryStorage, _resolve_storage_event_task

if TYPE_CHECKING:
    from obstore.store import ObjectStore

TaskT = TypeVar("TaskT", bound=Task)

_UNSET: Any = object()


class _UnconfiguredClient:
    """Placeholder raised when an async counterpart wasn't provided alongside a custom sync override."""

    def __init__(self, param_name: str) -> None:
        self._param_name = param_name

    def __getattr__(self, name: str) -> Any:
        raise RuntimeError(
            f"No {self._param_name} client is configured on this TestRunner (attempted to access '.{name}'). "
            f"Pass {self._param_name}=... to TestRunner(...)."
        )


@dataclass(frozen=True, slots=True)
class LogEntry:
    """Single structured log record emitted through `context.logger` during a test task run.

    Attributes:
        level: Numeric Python logging level (such as `logging.INFO` or `logging.WARNING`).
        message: Rendered log message text.
        attributes: Read-only mapping of structured key-value attributes attached to the record.
    """

    level: int
    message: str
    attributes: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class SubmittedTask:
    """Subtask enqueued via `context.submit_subtask` or `context.submit_subtasks` during a test run.

    Attributes:
        task: Round-tripped `Task` instance submitted by the parent task.
        depends_on: Zero-based indices into the parent's `subtasks` tuple that must finish first.
        cluster: Explicit target cluster slug, or `None` if inherited from the runner.
        max_retries: Configured retry limit for the subtask.
        optional: Whether failure in this subtask is allowed without failing the job.
    """

    task: Task
    depends_on: tuple[int, ...] = ()
    cluster: str | None = None
    max_retries: int = 0
    optional: bool = False


@dataclass(frozen=True, slots=True)
class TaskResult(Generic[TaskT]):
    """Outcome of running or skipping a single task in `TestRunner`.

    Attributes:
        task: Deserialized `Task` instance executed (or skipped).
        state: Final `TaskState` (`COMPUTED`, `FAILED`, `FAILED_OPTIONAL`, or `SKIPPED`).
        subtasks: Subtasks submitted by this task (empty on failure or skip).
        progress: Progress indicators reported during execution.
        display: Final task display label (`context.display`).
        logs: Structured log entries captured across all attempts.
        attempts: Number of execution attempts performed (`0` when skipped).
        error: Unhandled exception from the final failed attempt, or `None` on success or skip.
    """

    task: TaskT
    state: TaskState
    subtasks: tuple[SubmittedTask, ...]
    progress: tuple[ProgressIndicator, ...]
    display: str | None
    logs: tuple[LogEntry, ...] = ()
    attempts: int = 1
    error: Exception | None = None


@dataclass(frozen=True, slots=True)
class JobResult:
    """Aggregated outcome of running a multi-task job with `TestRunner.run_job`.

    Attributes:
        job_id: UUID of the executed job.
        state: Final `JobState` (`COMPLETED` if all mandatory tasks succeeded, otherwise `FAILED`).
        tasks: `TaskResult` records for every executed and skipped task in execution order.
        progress: Progress indicators summed across all tasks in the job by label.
        caches: Named job-scoped `CacheView` instances for inspecting cached outputs after the run.
    """

    job_id: UUID
    state: JobState
    tasks: tuple[TaskResult[Task], ...]
    progress: tuple[ProgressIndicator, ...]
    caches: Mapping[str, CacheView]

    @property
    def cache(self) -> CacheView:
        """Default job-scoped cache view for this job run."""
        return _default_cache(self.caches)

    @overload
    def get_tasks(
        self,
        task_type: type[TaskT],
        *,
        state: TaskState | Collection[TaskState] | None = None,
    ) -> tuple[TaskResult[TaskT], ...]: ...

    @overload
    def get_tasks(
        self,
        task_type: None = None,
        *,
        state: TaskState | Collection[TaskState] | None = None,
    ) -> tuple[TaskResult[Task], ...]: ...

    def get_tasks(
        self,
        task_type: type[TaskT] | None = None,
        *,
        state: TaskState | Collection[TaskState] | None = None,
    ) -> tuple[TaskResult[Any], ...]:
        """Filter this job's `TaskResult` records by task class and/or final `TaskState`.

        Args:
            task_type: `Task` subclass to match with `isinstance`. Matches all task classes when `None`.
            state: Single `TaskState` or collection of states to include. Matches all states when `None`.

        Returns:
            Matching `TaskResult` entries in job execution order.
        """
        allowed_states: set[TaskState] | None
        if state is None:
            allowed_states = None
        elif isinstance(state, TaskState):
            allowed_states = {state}
        else:
            allowed_states = set(state)

        matched: list[TaskResult[Any]] = []
        for result in self.tasks:
            if task_type is not None and not isinstance(result.task, task_type):
                continue
            if allowed_states is not None and result.state not in allowed_states:
                continue
            matched.append(result)
        return tuple(matched)


class _LogCaptureHandler(logging.Handler):
    def __init__(self, entries: list[LogEntry]) -> None:
        super().__init__()
        self._entries = entries

    def emit(self, record: logging.LogRecord) -> None:
        attributes = MappingProxyType(dict(_record_attributes(record)))
        self._entries.append(LogEntry(level=record.levelno, message=record.getMessage(), attributes=attributes))


@contextmanager
def _capture_logs(logger: Any, entries: list[LogEntry]) -> Generator[None, None, None]:
    if not isinstance(logger, StructuredLogger):
        yield
        return
    stdlib_logger = logger._logger  # noqa: SLF001
    handler = _LogCaptureHandler(entries)
    stdlib_logger.addHandler(handler)
    try:
        yield
    finally:
        stdlib_logger.removeHandler(handler)


def _aggregate_progress(results: Sequence[TaskResult[Any]]) -> tuple[ProgressIndicator, ...]:
    totals: dict[str | None, list[int]] = {}
    for result in results:
        for indicator in result.progress:
            acc = totals.get(indicator.label)
            if acc is None:
                totals[indicator.label] = [indicator.total, indicator.done]
            else:
                acc[0] += indicator.total
                acc[1] += indicator.done
    return tuple(ProgressIndicator(label=label, total=values[0], done=values[1]) for label, values in totals.items())


def _resolve_storage(
    storage: Path | Mapping[str | UUID, Path | ObjectStore] | Any,
    aio_storage: Any,
) -> tuple[Any, Any]:
    if storage is _UNSET:
        sync_storage: Any = InMemoryStorage()
    elif isinstance(storage, Path):
        sync_storage = InMemoryStorage(root=storage)
    elif isinstance(storage, Mapping):
        sync_storage = InMemoryStorage(stores=storage)
    else:
        sync_storage = storage

    if aio_storage is not None:
        async_storage = aio_storage
    elif isinstance(sync_storage, InMemoryStorage):
        async_storage = sync_storage.aio
    else:
        async_storage = _UnconfiguredClient("aio_storage")

    return sync_storage, async_storage


def _resolve_datasets(datasets: Any, aio_datasets: Any) -> tuple[Any, Any]:
    sync_datasets = InMemoryDatasets() if datasets is _UNSET else datasets
    if aio_datasets is not None:
        async_datasets = aio_datasets
    elif isinstance(sync_datasets, InMemoryDatasets):
        async_datasets = sync_datasets.aio
    else:
        async_datasets = _UnconfiguredClient("aio_datasets")
    return sync_datasets, async_datasets


class TestRunner:
    """In-process runner for unit- and integration-testing Tilebox workflow tasks and jobs.

    Round-trips tasks through serialization, captures logs and progress, and provides in-memory
    defaults for caches (`MemoryStore`), object storage (`InMemoryStorage`), datasets
    (`InMemoryDatasets`), and jobs (`InMemoryJobClient`).

    Args:
        tasks: Allowed `Task` subclasses. When provided, running or submitting an unregistered
            task raises `ValueError`; when `None`, any valid executable `Task` subclass is accepted.
        cache: Default job cache configuration. Defaults to an in-memory `MemoryStore()` when both
            `cache` and `caches` are omitted; pass `None` to disable the default cache.
        caches: Named job caches keyed by cache name. Mutually exclusive with `cache`.
        storage: Storage client backing `context.storage`. Defaults to `InMemoryStorage()`;
            passing a `Path` creates `InMemoryStorage(root=storage)`, and passing a mapping
            creates `InMemoryStorage(stores=storage)`.
        aio_storage: Async storage client backing `context.aio.storage`. Automatically wired to
            `storage.aio` when `storage` is an `InMemoryStorage`.
        datasets: Datasets client backing `context.datasets`. Defaults to `InMemoryDatasets()`.
        aio_datasets: Async datasets client backing `context.aio.datasets`. Automatically wired to
            `datasets.aio` when `datasets` is an `InMemoryDatasets`.
        jobs: Job client backing `context.jobs`. Defaults to `InMemoryJobClient()`.
        logger: `StructuredLogger` backing `context.logger`. Defaults to a logger wrapping `task_logger`.
        tracer: `WorkflowTracer` backing `context.tracer`. Defaults to `NoopWorkflowTracer()`.
        runner_context: `RunnerContext` instance backing `context.runner_context`. Defaults to
            `RunnerContext(tracer)`.
    """

    __test__ = False

    def __init__(  # noqa: PLR0913
        self,
        *,
        tasks: Sequence[type[Task]] | None = None,
        cache: CacheLike | None = _UNSET,
        caches: Mapping[str, CacheLike] | None = None,
        storage: Path | Mapping[str | UUID, Path | ObjectStore] | Any = _UNSET,
        aio_storage: Any = None,
        datasets: Any = _UNSET,
        aio_datasets: Any = None,
        jobs: Any = _UNSET,
        logger: StructuredLogger | None = None,
        tracer: WorkflowTracer | None = None,
        runner_context: RunnerContext | None = None,
    ) -> None:
        self._runner: Runner | None = Runner(tasks=list(tasks)) if tasks is not None else None

        self._storage, self._aio_storage = _resolve_storage(storage, aio_storage)
        self._datasets, self._aio_datasets = _resolve_datasets(datasets, aio_datasets)
        self._jobs: Any = InMemoryJobClient() if jobs is _UNSET else jobs

        if cache is _UNSET and caches is None:
            from obstore.store import MemoryStore  # noqa: PLC0415

            resolved_cache: CacheLike | None = MemoryStore()
        elif cache is _UNSET:
            resolved_cache = None
        else:
            resolved_cache = cache

        cache_definitions, _ = _normalize_caches(cache=resolved_cache, caches=caches)
        self._cache_registry = _CacheRegistry(cache_definitions, self._storage)

        self._tracer: WorkflowTracer = tracer if tracer is not None else NoopWorkflowTracer()
        self._logger: Any = logger if logger is not None else StructuredLogger(task_logger)
        self._runner_context = runner_context if runner_context is not None else RunnerContext(self._tracer)
        self._clients = _TaskClients(
            datasets=self._datasets,
            storage=self._storage,
            jobs=self._jobs,
            aio=AsyncClients(datasets=self._aio_datasets, storage=self._aio_storage),
        )
        self._default_job_id = _uuid7()

    @property
    def job_id(self) -> UUID:
        """Default job ID shared by :meth:`run_task`, :meth:`context`, and :attr:`cache`."""
        return self._default_job_id

    @property
    def cache(self) -> CacheView:
        """Default job-scoped cache view for :attr:`job_id`."""
        return _default_cache(self.caches)

    @property
    def caches(self) -> Mapping[str, CacheView]:
        """All named job-scoped cache views for :attr:`job_id`."""
        sync_caches, _ = self._cache_registry.for_job(self._default_job_id)
        return sync_caches

    @property
    def storage(self) -> Any:
        """Storage client backing ``context.storage`` (defaults to :class:`InMemoryStorage`)."""
        return self._storage

    @property
    def datasets(self) -> Any:
        """Datasets client backing ``context.datasets`` (defaults to :class:`InMemoryDatasets`)."""
        return self._datasets

    @property
    def jobs(self) -> Any:
        """Job client backing ``context.jobs`` (defaults to :class:`InMemoryJobClient`)."""
        return self._jobs

    def _check_registered(self, task: Task) -> None:
        meta = Runner.validate_task(type(task))
        if self._runner is None:
            return
        if meta.identifier not in self._runner.tasks_by_identifier:
            raise ValueError(
                f"Task {type(task).__name__} ({meta.identifier.name} {meta.identifier.version}) "
                "is not registered on this TestRunner."
            )

    def _round_trip(self, task: TaskT) -> TaskT:
        Runner.validate_task(type(task))
        resolved = _resolve_storage_event_task(task, self._storage)
        serialized = resolved._serialize()  # noqa: SLF001
        return cast(TaskT, type(task)._deserialize(serialized, self._runner_context))  # noqa: SLF001

    def _build_context(
        self,
        *,
        job_id: UUID,
        display: str | None,
    ) -> tuple[ExecutionContext, Mapping[str, CacheView], Mapping[str, AsyncCacheView]]:
        sync_caches, async_caches = self._cache_registry.for_job(job_id)
        ctx = ExecutionContext(
            job_id=job_id,
            display=display,
            clients=self._clients,
            caches=sync_caches,
            async_caches=async_caches,
            logger=self._logger,
            tracer=self._tracer,
            runner_context=self._runner_context,
        )
        return ctx, sync_caches, async_caches

    def context(
        self,
        task: Task | None = None,
        *,
        display: str | None = None,
        job_id: UUID | None = None,
    ) -> ExecutionContext:
        """Build an `ExecutionContext` wired to this runner's caches, clients, logger, and tracer.

        Use this to unit-test standalone helper functions that take an `ExecutionContext` without
        running a full task.

        Args:
            task: Optional `Task` instance whose class name supplies the default `display` label.
            display: Explicit `context.display` label. Defaults to `type(task).__name__` if `task`
                is given, otherwise `"test-task"`.
            job_id: Job UUID scoping caches for this context. Defaults to `self.job_id`.

        Returns:
            Configured `ExecutionContext` ready to pass into helper functions or `task.execute()`.
        """
        resolved_job_id = job_id if job_id is not None else self._default_job_id
        if display is not None:
            resolved_display: str | None = display
        elif task is not None:
            resolved_display = type(task).__name__
        else:
            resolved_display = "test-task"
        ctx, _, _ = self._build_context(job_id=resolved_job_id, display=resolved_display)
        return ctx

    def _run_task_attempts(
        self,
        task: TaskT,
        *,
        job_id: UUID,
        max_retries: int,
        optional: bool,
        raise_on_failure: bool,
    ) -> TaskResult[TaskT]:
        self._check_registered(task)
        resolved = _resolve_storage_event_task(task, self._storage)
        serialized = resolved._serialize()  # noqa: SLF001
        all_logs: list[LogEntry] = []

        for attempt in range(1, max_retries + 2):
            instance = cast(TaskT, type(task)._deserialize(serialized, self._runner_context))  # noqa: SLF001
            ctx, _, _ = self._build_context(job_id=job_id, display=type(task).__name__)
            try:
                with _capture_logs(self._logger, all_logs):
                    _execute(instance, ctx)
            except Exception as err:
                if attempt <= max_retries:
                    continue
                if not optional and raise_on_failure:
                    raise
                return TaskResult(
                    task=instance,
                    state=TaskState.FAILED_OPTIONAL if optional else TaskState.FAILED,
                    subtasks=(),
                    progress=tuple(_finalize_mutable_progress_trackers(ctx._progress_indicators)),  # noqa: SLF001
                    display=ctx.display,
                    logs=tuple(all_logs),
                    attempts=attempt,
                    error=err,
                )

            subtasks: list[SubmittedTask] = []
            for future in ctx._sub_tasks:  # noqa: SLF001
                self._check_registered(future.task)
                subtasks.append(
                    SubmittedTask(
                        task=self._round_trip(future.task),
                        depends_on=tuple(future.depends_on),
                        cluster=future.cluster,
                        max_retries=future.max_retries,
                        optional=future.optional,
                    )
                )

            return TaskResult(
                task=instance,
                state=TaskState.COMPUTED,
                subtasks=tuple(subtasks),
                progress=tuple(_finalize_mutable_progress_trackers(ctx._progress_indicators)),  # noqa: SLF001
                display=ctx.display,
                logs=tuple(all_logs),
                attempts=attempt,
                error=None,
            )

        raise AssertionError("unreachable")  # pragma: no cover

    def run_task(
        self,
        task: TaskT,
        *,
        job_id: UUID | None = None,
        raise_on_failure: bool = True,
    ) -> TaskResult[TaskT]:
        """Serialize, deserialize, and execute a single task in isolation without running its subtasks.

        Args:
            task: `Task` instance to execute.
            job_id: Job UUID scoping caches for this run. Defaults to `self.job_id`.
            raise_on_failure: When `True`, re-raises any exception thrown by `task.execute()`.
                When `False`, returns a `TaskResult` with `state=TaskState.FAILED` and `error` set.

        Returns:
            `TaskResult` containing the task's final state, submitted subtasks, progress, display
            label, captured logs, and any error.

        Raises:
            ValueError: If `tasks` was configured on this `TestRunner` and `task` (or any subtask
                it submits) is not registered.
        """
        resolved_job_id = job_id if job_id is not None else self._default_job_id
        return self._run_task_attempts(
            task,
            job_id=resolved_job_id,
            max_retries=0,
            optional=False,
            raise_on_failure=raise_on_failure,
        )

    def _skipped_result(self, task: Task) -> TaskResult[Task]:
        self._check_registered(task)
        return TaskResult(
            task=self._round_trip(task),
            state=TaskState.SKIPPED,
            subtasks=(),
            progress=(),
            display=type(task).__name__,
            logs=(),
            attempts=0,
            error=None,
        )

    def _run_job_subtree(  # noqa: PLR0913
        self,
        task: Task,
        *,
        job_id: UUID,
        max_retries: int,
        in_optional_branch: bool,
        raise_on_failure: bool,
        max_tasks: int,
        results: list[TaskResult[Task]],
        executed: list[int],
    ) -> bool:
        if executed[0] >= max_tasks:
            raise RuntimeError(
                f"Exceeded max_tasks limit ({max_tasks}) while executing job {job_id}. "
                "Check for unbounded recursive subtask submission or raise max_tasks."
            )
        executed[0] += 1

        task_result = self._run_task_attempts(
            task,
            job_id=job_id,
            max_retries=max_retries,
            optional=in_optional_branch,
            raise_on_failure=raise_on_failure,
        )
        results.append(task_result)

        if task_result.state != TaskState.COMPUTED:
            return False

        failed_mandatory: set[int] = set()
        subtree_failed = False

        for index, sub in enumerate(task_result.subtasks):
            dep_failed = any(dep in failed_mandatory for dep in sub.depends_on)
            if dep_failed or (subtree_failed and not in_optional_branch):
                results.append(self._skipped_result(sub.task))
                failed_mandatory.add(index)
                continue

            child_ok = self._run_job_subtree(
                sub.task,
                job_id=job_id,
                max_retries=sub.max_retries,
                in_optional_branch=in_optional_branch or sub.optional,
                raise_on_failure=raise_on_failure,
                max_tasks=max_tasks,
                results=results,
                executed=executed,
            )
            if not child_ok and not sub.optional:
                failed_mandatory.add(index)
                subtree_failed = True

        return not subtree_failed

    def run_job(
        self,
        root_task: Task | Sequence[Task],
        *,
        job_id: UUID | None = None,
        raise_on_failure: bool = True,
        max_tasks: int = 1000,
    ) -> JobResult:
        """Execute one or more root tasks and their entire subtask DAG sequentially in-process.

        Honors subtask `max_retries`, `depends_on` failure skipping, and `optional` branches,
        and round-trips every task through serialization before execution.

        Args:
            root_task: Single root `Task` or nonempty sequence of root `Task` instances.
            job_id: Explicit job UUID for this run. Generates a new UUIDv7 per call when `None`.
            raise_on_failure: When `True`, re-raises unhandled exceptions from mandatory tasks
                after their retries are exhausted. When `False`, marks dependent tasks `SKIPPED`
                and returns a `JobResult` with `state=JobState.FAILED`.
            max_tasks: Maximum number of task executions allowed before aborting with `RuntimeError`
                to guard against unbounded recursive submissions. Must be at least 1.

        Returns:
            `JobResult` summarizing final job state, all task results, aggregated progress, and
            job-scoped caches.

        Raises:
            TypeError: If `root_task` is not a `Task` or sequence of `Task` instances.
            ValueError: If `root_task` is empty, `max_tasks < 1`, or an unregistered task is run.
            RuntimeError: If total executed tasks exceed `max_tasks`.
        """
        roots = _normalize_root_tasks(root_task)
        if max_tasks < 1:
            raise ValueError(f"max_tasks must be at least 1, got {max_tasks}")

        resolved_job_id = job_id if job_id is not None else _uuid7()
        results: list[TaskResult[Task]] = []
        executed = [0]

        job_ok = True
        for root in roots:
            if not job_ok:
                results.append(self._skipped_result(root))
                continue
            job_ok = self._run_job_subtree(
                root,
                job_id=resolved_job_id,
                max_retries=0,
                in_optional_branch=False,
                raise_on_failure=raise_on_failure,
                max_tasks=max_tasks,
                results=results,
                executed=executed,
            )

        sync_caches, _ = self._cache_registry.for_job(resolved_job_id)
        return JobResult(
            job_id=resolved_job_id,
            state=JobState.COMPLETED if job_ok else JobState.FAILED,
            tasks=tuple(results),
            progress=_aggregate_progress(results),
            caches=sync_caches,
        )


def _normalize_root_tasks(root_task: Task | Sequence[Task]) -> list[Task]:
    if isinstance(root_task, Task):
        return [root_task]
    if isinstance(root_task, Sequence) and not isinstance(root_task, (str, bytes)):
        roots = list(root_task)
        if not roots:
            raise ValueError("At least one root task must be provided.")
        for item in roots:
            if not isinstance(item, Task):
                raise TypeError(f"Expected every root task to be a Task, got {type(item).__name__}")
        return roots
    raise TypeError(f"Expected a Task or sequence of Tasks, got {type(root_task).__name__}")
