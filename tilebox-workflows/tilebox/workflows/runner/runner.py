from collections.abc import Mapping
from copy import copy
from types import MappingProxyType
from typing import TYPE_CHECKING

from tilebox.workflows.cache import (
    _DEFAULT_HOSTED_CACHE,
    _UNSET,
    Cache,
    CacheLike,
    JobCache,
    _normalize_caches,
)
from tilebox.workflows.data import RunnerContext, UnboundTaskIdentifier
from tilebox.workflows.task import Task, TaskMeta

if TYPE_CHECKING:
    from tilebox.workflows.client import Client
    from tilebox.workflows.clusters.client import ClusterSlugLike
    from tilebox.workflows.runner.task_runner import TaskRunner


class Runner:
    """Task registry and process-level configuration for executing Tilebox workflow tasks.

    Register tasks and configure caches and runner context before calling `connect_to()`.
    Worker runtimes can execute multiple registered tasks concurrently across threads or event
    loops, so custom `RunnerContext` state and caches must be concurrency-safe.

    Args:
        tasks: Initial `Task` subclasses to validate and register.
        cache: Default job cache (`Cache(...)`, `"tbx://<slug>[/<prefix>]"` URI, storage location UUID, local `Path`, or
            `obstore` store). Defaults lazily to `"tbx://default/cache"` when both `cache` and `caches` are omitted;
            pass `None` to disable the default cache. Mutually exclusive with `caches`. Legacy `JobCache` is deprecated.
        caches: Named job caches keyed by cache name. Mutually exclusive with `cache`.
        context: Custom `RunnerContext` subclass instantiated once per connected runner.

    Raises:
        ValueError: If both `cache` and `caches` are specified, or any task in `tasks` is invalid
            or duplicates an existing `(name, version)` identifier.
    """

    def __init__(
        self,
        *,
        tasks: list[type[Task]] | None = None,
        cache: CacheLike | JobCache | None = _UNSET,
        caches: Mapping[str, CacheLike] | None = None,
        context: type[RunnerContext] | None = None,
    ) -> None:
        if cache is _UNSET and caches is None:
            resolved_cache: CacheLike | JobCache | None = _DEFAULT_HOSTED_CACHE
        elif cache is _UNSET:
            resolved_cache = None
        else:
            resolved_cache = cache
        self._caches, self._legacy_cache = _normalize_caches(cache=resolved_cache, caches=caches)
        self.context = context
        self._tasks_by_identifier: dict[UnboundTaskIdentifier, type[Task]] = {}

        for task in tasks or []:
            self.register(task)

    @property
    def cache(self) -> Cache | JobCache | None:
        """Default cache configuration registered on this runner, if any."""
        return self._legacy_cache if self._legacy_cache is not None else self._caches.get("default")

    @property
    def caches(self) -> Mapping[str, Cache]:
        """Normalized named cache configurations registered on this runner."""
        return MappingProxyType(self._caches)

    @staticmethod
    def validate_task(task: type[Task]) -> TaskMeta:
        """Validate that `task` is an executable `Task` subclass and return its metadata.

        Args:
            task: `Task` subclass to inspect.

        Returns:
            `TaskMeta` containing the task's unbound identifier and executable flag.

        Raises:
            ValueError: If `task` does not implement an `execute` method or is not a valid task class.
        """
        meta = TaskMeta.for_task(task)  # ensures that this is a valid task
        if not meta.executable:
            task_repr = task.__name__
            if meta.identifier.name != task.__name__:
                task_repr += f" ({meta.identifier.name})"
            raise ValueError(
                f"Task {task_repr} is not executable. It must have an execute method in order to "
                f"register it with a task runner."
            )
        return meta

    def register(self, task: type[Task]) -> None:
        """Validate and register a `Task` subclass on this runner.

        Args:
            task: Executable `Task` subclass to register.

        Raises:
            ValueError: If `task` is not executable or another task with the same `(name, version)`
                identifier is already registered.
        """
        meta = self.validate_task(task)
        if meta.identifier in self._tasks_by_identifier:
            raise ValueError(
                f"Duplicate task identifier: A task '{meta.identifier.name}' with version '{meta.identifier.version}' "
                f"is already registered."
            )
        self._tasks_by_identifier[meta.identifier] = task

    @property
    def tasks(self) -> tuple[type[Task], ...]:
        """Registered task classes on this runner."""
        return tuple(self._tasks_by_identifier.values())

    @property
    def task_identifiers(self) -> list[UnboundTaskIdentifier]:
        return list(self._tasks_by_identifier)

    @property
    def tasks_by_identifier(self) -> dict[UnboundTaskIdentifier, type[Task]]:
        return self._tasks_by_identifier

    def connect_to(
        self,
        client: "Client",
        cluster: "ClusterSlugLike | None" = None,
        *,
        load_cluster_environment: bool = True,
    ) -> "TaskRunner":
        """Bind a copy of this runner definition to a Tilebox workflows `Client` and cluster.

        Each returned `TaskRunner` gets an independent copy of the task registry, so registering
        more tasks later does not affect other connections.

        Args:
            client: Connected `tilebox.workflows.Client` supplying API services, credentials, and tracing.
            cluster: Target cluster or slug. Uses the account's default cluster when `None`.
            load_cluster_environment: When `True`, injects the cluster's managed environment
                variables and secrets into `os.environ` during custom `RunnerContext` initialization,
                `run_all()`, and `run_forever()`, restoring previous values on exit.

        Returns:
            Connected `TaskRunner` ready for `run_all()` or `run_forever()`.
        """
        # Each connection may independently register additional tasks.
        runner = copy(self)
        runner._tasks_by_identifier = self._tasks_by_identifier.copy()  # noqa: SLF001
        return client._build_runner(runner, cluster, load_cluster_environment=load_cluster_environment)  # noqa: SLF001
