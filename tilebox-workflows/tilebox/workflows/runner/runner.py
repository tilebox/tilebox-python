from collections.abc import Mapping
from copy import copy
from types import MappingProxyType
from typing import TYPE_CHECKING

from tilebox.workflows.cache import Cache, CacheLike, JobCache, _normalize_caches
from tilebox.workflows.data import RunnerContext, UnboundTaskIdentifier
from tilebox.workflows.task import Task, TaskMeta

if TYPE_CHECKING:
    from tilebox.workflows.client import Client
    from tilebox.workflows.clusters.client import ClusterSlugLike
    from tilebox.workflows.runner.task_runner import TaskRunner


class Runner:
    """Registry and process-level resources for executing workflow tasks.

    Register tasks and configure the runner before starting it. A worker runtime can execute several registered tasks
    concurrently; task classes and configured context and cache implementations must follow their concurrency contracts.
    """

    def __init__(
        self,
        *,
        tasks: list[type[Task]] | None = None,
        cache: CacheLike | JobCache | None = None,
        caches: Mapping[str, CacheLike] | None = None,
        context: type[RunnerContext] | None = None,
    ) -> None:
        self._caches, self._legacy_cache = _normalize_caches(cache=cache, caches=caches)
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
        """Validate that ``task`` is an executable :class:`Task` subclass and return its metadata."""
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
        """Register a task that can be executed by this runner."""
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
        """Create a task runner connected to a Tilebox workflows client.

        Args:
            client: The Tilebox workflows client to connect to.
            cluster: The cluster to run tasks on. If not provided, the default cluster will be used.
            load_cluster_environment: Whether to load the cluster's managed environment variables and secrets into
                ``os.environ`` during custom ``RunnerContext`` initialization, ``run_all()``, and ``run_forever()``.
                Defaults to ``True``.

        Returns:
            A task runner connected to the client's API services.
        """
        # Each connection may independently register additional tasks.
        runner = copy(self)
        runner._tasks_by_identifier = self._tasks_by_identifier.copy()  # noqa: SLF001
        return client._build_runner(runner, cluster, load_cluster_environment=load_cluster_environment)  # noqa: SLF001
