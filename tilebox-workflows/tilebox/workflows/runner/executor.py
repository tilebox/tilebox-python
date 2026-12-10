import asyncio
import inspect
import json
import logging
from collections.abc import Awaitable, Callable, Generator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager
from contextvars import copy_context
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID
from warnings import warn

from opentelemetry.trace.status import StatusCode

from tilebox.workflows.cache import (
    AsyncCacheView,
    CacheView,
    JobCache,
    _CacheRegistry,
    _default_cache,
    _NoLegacyCache,
)
from tilebox.workflows.data import (
    ComputedTask,
    FailedTask,
    ProgressIndicator,
    Task,
)
from tilebox.workflows.observability._logging import StructuredLogger
from tilebox.workflows.observability.tracing import NoopWorkflowTracer, WorkflowTracer, start_job_span
from tilebox.workflows.runner.runner import Runner
from tilebox.workflows.task import (
    AsyncClients,
    CurrentTask,
    FutureTask,
    ProgressUpdate,
    RunnerContext,
    merge_future_tasks_to_submissions,
)
from tilebox.workflows.task import ExecutionContext as ExecutionContextBase
from tilebox.workflows.task import Task as TaskInstance

if TYPE_CHECKING:
    from tilebox.workflows.task import _TaskClients

_MAX_TASK_PROGRESS_INDICATORS = 1000


class TaskExecutor:
    def __init__(  # noqa: PLR0913, PLR0917
        self,
        runner: Runner,
        cache: JobCache | None,
        tracer: WorkflowTracer,
        task_logger: StructuredLogger,
        runner_context: RunnerContext,
        fallback_cluster: str,
        clients: "_TaskClients",
        *,
        cache_registry: _CacheRegistry | None = None,
    ) -> None:
        self.clients = clients
        self.runner = runner
        self.cache = cache
        self.cache_registry = cache_registry or _CacheRegistry(
            runner.caches, clients.storage if clients is not None else None
        )
        self.tracer = tracer
        self.task_logger = task_logger
        self.fallback_cluster = fallback_cluster
        self.runner_context = runner_context

    def execute_task(
        self,
        task: Task,
        wrap_execute_context_manager: "Callable[[Task, ExecutionContext], AbstractContextManager[None]] | None" = None,
    ) -> ComputedTask | FailedTask:
        context: ExecutionContext | None = None
        try:
            if task.job is None:
                self.task_logger.error(f"Task {task.id} has no job associated with it.", task_id=str(task.id))
                return FailedTask(task.id, task.display, was_workflow_error=False, progress_updates=[])

            try:
                task_class = self.runner.tasks_by_identifier[task.identifier.unbind()]
            except KeyError:
                self.task_logger.error(
                    f"Task {task.id} has unknown identifier {task.identifier}.",
                    task_id=str(task.id),
                    identifier=str(task.identifier),
                )
                return FailedTask(task.id, task.display, was_workflow_error=False, progress_updates=[])

            sync_caches, async_caches = self.cache_registry.for_job(task.job.id)
            legacy_cache = self.cache.group(str(task.job.id)) if self.cache is not None else None
            context = ExecutionContext(
                job_id=task.job.id,
                display=task.display,
                workflow_id=task.identifier.workflow_id,
                clients=self.clients,
                caches=sync_caches,
                async_caches=async_caches,
                logger=self.task_logger.bind(task_id=str(task.id)),
                tracer=self.tracer,
                runner_context=self.runner_context,
                legacy_task=task,
                legacy_job_cache=legacy_cache,
            )
            if wrap_execute_context_manager is None:
                wrap_execute_context_manager = _noop_context_manager

            with start_job_span(self.tracer, task.job, f"task/{task.id}") as span:
                task_repr = task_class.__name__
                span.update_name(f"task/{task_repr}")
                span.set_attribute("task_id", str(task.id))
                span.set_attribute("identifier.name", task.identifier.name)
                span.set_attribute("identifier.version", task.identifier.version)

                try:
                    task_instance = task_class._deserialize(task.input, self.runner_context)  # noqa: SLF001
                    with wrap_execute_context_manager(task, context):
                        _execute(task_instance, context)

                    return ComputedTask(
                        id=task.id,
                        display=context.display,
                        sub_tasks=merge_future_tasks_to_submissions(
                            context._sub_tasks,  # noqa: SLF001
                            self.fallback_cluster,
                        ),
                        progress_updates=_finalize_mutable_progress_trackers(context._progress_indicators),  # noqa: SLF001
                    )
                except json.JSONDecodeError:
                    workflow_error = ValueError(f"Failed to deserialize input for task execution {task.id}")
                    span.record_exception(workflow_error)
                    span.set_status(StatusCode.ERROR, "Task failed with exception")
                    return FailedTask.from_task_error(
                        task,
                        workflow_error,
                        was_workflow_error=True,
                        progress_updates=_finalize_mutable_progress_trackers(context._progress_indicators),  # noqa: SLF001
                        display=context.display,
                    )
                except Exception as error:  # noqa: BLE001
                    span.record_exception(error)
                    span.set_status(StatusCode.ERROR, "Task failed with exception")
                    return FailedTask.from_task_error(
                        task,
                        error,
                        was_workflow_error=True,
                        progress_updates=_finalize_mutable_progress_trackers(context._progress_indicators),  # noqa: SLF001
                        display=context.display,
                    )
        except Exception as error:  # noqa: BLE001
            progress_updates = []
            display = task.display
            if context is not None:
                progress_updates = _finalize_mutable_progress_trackers(context._progress_indicators)  # noqa: SLF001
                display = context.display
            return FailedTask.from_task_error(
                task,
                error,
                was_workflow_error=False,
                progress_updates=progress_updates,
                display=display,
            )


class _LegacyCurrentTask:
    """Compatibility proxy for deprecated ``ExecutionContext.current_task``."""

    def __init__(self, context: "ExecutionContext", task: Task) -> None:
        self._context = context
        self._task = task

    @property
    def display(self) -> str | None:
        return self._context.display

    @display.setter
    def display(self, value: str | None) -> None:
        self._context.display = value

    def __getattr__(self, name: str) -> Any:
        return getattr(self._task, name)


class ExecutionContext(ExecutionContextBase):
    def __init__(  # noqa: PLR0913
        self,
        *,
        job_id: UUID | None = None,
        display: str | None = None,
        workflow_id: UUID | None = None,
        clients: "_TaskClients | None" = None,
        caches: Mapping[str, CacheView] | None = None,
        async_caches: Mapping[str, AsyncCacheView] | None = None,
        logger: StructuredLogger | None = None,
        tracer: WorkflowTracer | None = None,
        runner_context: RunnerContext | None = None,
        legacy_task: Task | None = None,
        legacy_job_cache: JobCache | None = None,
    ) -> None:
        self._job_id = job_id
        self._display = display
        self._workflow_id = workflow_id
        self._caches: Mapping[str, CacheView] = caches if caches is not None else MappingProxyType({})
        self._logger = logger if logger is not None else StructuredLogger(logging.getLogger("tilebox.workflows.noop"))
        self._tracer: WorkflowTracer = tracer if tracer is not None else NoopWorkflowTracer()
        self._runner_context = runner_context if runner_context is not None else RunnerContext()
        # Only retained for the deprecated current_task and job_cache properties.
        self._legacy_task = legacy_task
        self._legacy_job_cache = legacy_job_cache
        self._sub_tasks: list[FutureTask] = []
        self._progress_indicators: dict[str | None, ProgressUpdate] = {}
        if clients is not None:
            self.datasets = clients.datasets
            self.storage = clients.storage
            self.jobs = clients.jobs
            self.aio = AsyncClients(
                datasets=clients.aio.datasets,
                storage=clients.aio.storage,
                caches=async_caches if async_caches is not None else MappingProxyType({}),
            )

    @property
    def display(self) -> str | None:
        return self._display

    @display.setter
    def display(self, value: str | None) -> None:
        self._display = value

    @property
    def job_id(self) -> UUID:
        if self._job_id is None:
            raise RuntimeError("No job is associated with this execution context.")
        return self._job_id

    @property
    def current_task(self) -> CurrentTask:
        warn(
            "ExecutionContext.current_task is deprecated; use ExecutionContext.display and ExecutionContext.job_id "
            "instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        if self._legacy_task is None:
            raise RuntimeError("No task is associated with this execution context.")
        return cast(CurrentTask, _LegacyCurrentTask(self, self._legacy_task))

    @property
    def cache(self) -> CacheView:
        return _default_cache(self._caches)

    @property
    def caches(self) -> Mapping[str, CacheView]:
        return self._caches

    @property
    def job_cache(self) -> JobCache:
        warn(
            "ExecutionContext.job_cache is deprecated; use ExecutionContext.cache or ExecutionContext.caches instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        if self._legacy_job_cache is not None:
            return self._legacy_job_cache
        return _NoLegacyCache()

    def submit_subtask(
        self,
        task: TaskInstance,
        depends_on: FutureTask | list[FutureTask] | None = None,
        cluster: str | None = None,
        max_retries: int = 0,
        optional: bool = False,
    ) -> FutureTask:
        dependencies: list[int] = []

        if depends_on is None:
            depends_on = []
        elif isinstance(depends_on, FutureTask):
            depends_on = [depends_on]
        elif not isinstance(depends_on, list):
            raise TypeError(f"Invalid dependency. Expected FutureTask or list[FutureTask], got {type(depends_on)}")

        for dep in depends_on:
            if not isinstance(dep, FutureTask):
                raise TypeError(f"Invalid dependency. Expected FutureTask, got {type(dep)}")
            if dep.index >= len(self._sub_tasks):
                raise ValueError(f"Dependent task {dep.index} does not exist")
            dependencies.append(dep.index)
        subtask = FutureTask(
            index=len(self._sub_tasks),
            task=task,
            # cyclic dependencies are not allowed, they are detected by the server and will result in an error
            depends_on=dependencies,
            cluster=cluster,
            max_retries=max_retries,
            optional=optional,
            workflow_id=self._workflow_id,
        )
        self._sub_tasks.append(subtask)
        return subtask

    def submit_subtasks(
        self,
        tasks: Sequence[TaskInstance],
        depends_on: FutureTask | list[FutureTask] | None = None,
        cluster: str | None = None,
        max_retries: int = 0,
        optional: bool = False,
    ) -> list[FutureTask]:
        return [
            self.submit_subtask(
                task, cluster=cluster, max_retries=max_retries, depends_on=depends_on, optional=optional
            )
            for task in tasks
        ]

    def submit_batch(
        self, tasks: Sequence[TaskInstance], cluster: str | None = None, max_retries: int = 0
    ) -> list[FutureTask]:
        warn(
            "submit_batch is deprecated, use submit_subtasks instead",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.submit_subtasks(tasks, cluster=cluster, max_retries=max_retries)

    def progress(self, label: str | None = None) -> ProgressUpdate:
        if label == "":
            label = None

        if label in self._progress_indicators:
            return self._progress_indicators[label]

        # this is our server side limit to prevent mistakes / abuse, so let's not allow to go beyond that already
        # client side
        if len(self._progress_indicators) > _MAX_TASK_PROGRESS_INDICATORS:
            raise ValueError(f"Cannot create more than {_MAX_TASK_PROGRESS_INDICATORS} progress indicators per task.")

        progress_bar = ProgressUpdate(label)
        self._progress_indicators[label] = progress_bar
        return progress_bar

    @property
    def runner_context(self) -> RunnerContext:
        return self._runner_context

    @property
    def logger(self) -> StructuredLogger:
        return self._logger

    @property
    def tracer(self) -> WorkflowTracer:
        return self._tracer


def _finalize_mutable_progress_trackers(
    progress_bars: dict[str | None, ProgressUpdate],
) -> list[ProgressIndicator]:
    return [ProgressIndicator(label, bar._total, bar._done) for label, bar in progress_bars.items()]  # noqa: SLF001


def _execute(task: TaskInstance, context: ExecutionContext) -> None:
    result = task.execute(context)
    if inspect.isawaitable(result):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(_await_execute(result))
        else:
            # The caller's loop cannot make progress while the synchronous runner is blocking its thread.
            # Run the task on a separate thread with the current tracing and logging context instead.
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(copy_context().run, asyncio.run, _await_execute(result)).result()


async def _await_execute(result: Awaitable[None]) -> None:
    await result


@contextmanager
def _noop_context_manager(task: Task, context: ExecutionContext) -> Generator[None, None, None]:  # noqa: ARG001
    yield
