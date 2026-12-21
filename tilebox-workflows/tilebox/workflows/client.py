import logging
import os
import warnings
from collections.abc import Mapping, Sequence
from typing import Self, TypedDict
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from connectrpc.interceptor import InterceptorSync, MetadataInterceptor, UnaryInterceptor

from _tilebox.client import Connection, Transport
from tilebox.datasets import Client as DatasetsClient
from tilebox.datasets.aio import Client as AsyncDatasetsClient
from tilebox.storage import Client as StorageClient
from tilebox.storage.aio import Client as AsyncStorageClient
from tilebox.storage.proto.workflows.v1.storage_location_connect import StorageLocationServiceClientSync
from tilebox.workflows.automations.client import AutomationClient
from tilebox.workflows.cache import _UNSET, CacheLike, JobCache
from tilebox.workflows.clusters.client import ClusterClient, ClusterSlugLike, to_cluster_slug
from tilebox.workflows.data import (
    RunnerContext,
)
from tilebox.workflows.jobs.client import JobClient
from tilebox.workflows.observability._logging import StructuredLogger, internal_logger, task_logger
from tilebox.workflows.observability.logging import (
    initialize_logging,
)
from tilebox.workflows.observability.tracing import WorkflowTracer
from tilebox.workflows.runner.runner import Runner
from tilebox.workflows.runner.task_runner import TaskRunner, _LeaseRenewer
from tilebox.workflows.runner.task_service import TaskService
from tilebox.workflows.task import AsyncClients, Task, _TaskClients
from tilebox.workflows.v1.automation_connect import AutomationServiceClientSync
from tilebox.workflows.v1.job_connect import JobServiceClientSync
from tilebox.workflows.v1.task_connect import TaskServiceClientSync
from tilebox.workflows.v1.telemetry_connect import TelemetryQueryServiceClientSync
from tilebox.workflows.v1.workflows_connect import WorkflowsServiceClientSync
from tilebox.workflows.workflows.client import WorkflowClient


class _ClientAuth(TypedDict):
    url: str
    token: str | None


class Client:
    """Entry point for managing Tilebox jobs, clusters, workflows, automations, and task runners."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        url: str | None = None,
        token: str | None = None,
        name: str | None = None,
        client_id: UUID | None = None,
        transport: Transport = "http2",
        interceptors: Sequence[InterceptorSync] = (),
    ) -> None:
        """Connect to the Tilebox Workflows API over HTTP/2 by default.

        Reads `TILEBOX_API_URL` and `TILEBOX_API_KEY` from the environment when `url` or `token`
        is omitted.

        Args:
            url: Tilebox API base URL. Defaults to `TILEBOX_API_URL` or `"https://api.tilebox.com"`.
            token: Tilebox API key. Defaults to `TILEBOX_API_KEY` from the environment.
            name: Service name attached to emitted traces (`service.name`). Defaults to the name
                configured via `configure_otel_tracing`, or `"tilebox-python"`.
            client_id: Unique client UUID. Generates a random UUID when omitted.
            transport: Connect transport protocol: `"http2"` (default), `"http1"` for proxies that
                block HTTP/2, or legacy alias `"grpc"`.
            interceptors: Connect interceptors applied to every API request.

        Raises:
            ValueError: If connecting to `api.tilebox.com` without `token` or `TILEBOX_API_KEY`.
        """
        if url is None:
            url = os.environ.get("TILEBOX_API_URL") or "https://api.tilebox.com"
        token = _token_from_env(url, token)
        self._auth: _ClientAuth = {"token": token, "url": url}
        self._interceptors = tuple(interceptors)
        self._connection = Connection(url, token, transport=transport, interceptors=interceptors)
        self._job_service = self._connection.client(JobServiceClientSync)
        self._telemetry_service = self._connection.client(TelemetryQueryServiceClientSync)
        self._cluster_service = self._connection.client(WorkflowsServiceClientSync)
        self._workflow_service = self._cluster_service
        self._automation_service = self._connection.client(AutomationServiceClientSync)
        self._task_service = self._connection.client(TaskServiceClientSync)
        self._storage_location_service = self._connection.client(StorageLocationServiceClientSync)

        self._client_id = client_id or uuid4()
        self._name = name
        self._task_logger = StructuredLogger(task_logger)
        self._runner_logger = StructuredLogger(internal_logger)
        self._tracer = WorkflowTracer(service=name, url=url, token=token)

    def _task_clients(self) -> _TaskClients:
        # An explicit empty token preserves an anonymous runner if the environment has changed.
        auth: _ClientAuth = {"url": self._auth["url"], "token": self._auth["token"] or ""}
        transport = self._connection.transport
        async_interceptors = tuple(
            i for i in self._interceptors if isinstance(i, (UnaryInterceptor, MetadataInterceptor))
        )
        return _TaskClients(
            datasets=DatasetsClient(**auth, transport=transport, interceptors=self._interceptors),
            storage=StorageClient(**auth, transport=transport, interceptors=self._interceptors),
            jobs=self.jobs(),
            aio=AsyncClients(
                datasets=AsyncDatasetsClient(**auth, transport=transport, interceptors=async_interceptors),
                storage=AsyncStorageClient(**auth, transport=transport, interceptors=async_interceptors),
            ),
        )

    def close(self) -> None:
        """Flush the client's tracing exporter and close the underlying API connection."""
        try:
            self._tracer.close()
        finally:
            self._connection.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def configure_logging(self, level: int | logging.Logger, runner_level: int | None = None) -> None:  # noqa: ARG002
        """Deprecated compatibility no-op. Runner logging is initialized automatically."""
        warnings.warn(
            "Client.configure_logging() is deprecated and no longer needed; logging is initialized automatically. "
            "This call has no effect. Use tilebox.workflows.observability.logging.configure_log_level() "
            "or TILEBOX_LOG_LEVEL / TILEBOX_DEBUG to change process-wide thresholds.",
            DeprecationWarning,
            stacklevel=2,
        )

    def jobs(self) -> JobClient:
        """Return a `JobClient` for submitting, querying, retrying, canceling, and inspecting jobs.

        Returns:
            `JobClient` sharing this client's connection and tracer.
        """

        return JobClient(
            self._job_service,
            self._telemetry_service,
            self._tracer,
            self._workflow_service,
            self._storage_location_service,
        )

    def runner(  # noqa: PLR0913
        self,
        cluster: ClusterSlugLike | None = None,
        tasks: list[type[Task]] | None = None,
        cache: CacheLike | JobCache | None = _UNSET,
        context: type[RunnerContext] | None = None,
        *,
        caches: Mapping[str, CacheLike] | None = None,
        load_cluster_environment: bool = True,
    ) -> TaskRunner:
        """Create a `TaskRunner` connected to a cluster and ready to execute registered tasks.

        Initializes runner logging, resolves `cluster`, optionally loads its managed environment
        variables and secrets into `os.environ` during execution, and instantiates `context`.

        Args:
            cluster: Target cluster or slug. Uses the account's default cluster when `None`.
            tasks: `Task` subclasses this runner can execute.
            cache: Default job cache (`Cache(...)`, `"tbx://<slug>[/<prefix>]"` URI, storage location UUID, local `Path`,
                or `obstore` store). Defaults lazily to `"tbx://default/cache"` when both `cache` and `caches` are
                omitted; pass `None` to disable the default cache. Mutually exclusive with `caches`. Legacy `JobCache`
                is deprecated.
            context: Custom `RunnerContext` subclass instantiated once per runner for shared
                resources. Defaults to `RunnerContext`.
            caches: Named job cache configurations keyed by cache name. Mutually exclusive with `cache`.
            load_cluster_environment: When `True`, injects the cluster's managed environment
                variables and secrets into `os.environ` during `RunnerContext` initialization,
                `run_all()`, and `run_forever()`, restoring previous values on exit.

        Returns:
            Connected `TaskRunner` ready for `run_all()` or `run_forever()`.

        Raises:
            ValueError: If both `cache` and `caches` are set, or if `tasks` contains invalid definitions.
        """
        return self._build_runner(
            Runner(tasks=tasks, cache=cache, caches=caches, context=context),
            cluster,
            load_cluster_environment=load_cluster_environment,
        )

    def _build_runner(
        self,
        runner: Runner,
        cluster: ClusterSlugLike | None,
        *,
        load_cluster_environment: bool = True,
    ) -> TaskRunner:
        # Stage 3: direct runners have no initialization RPC. Configure API + stdout
        # logging here, before API calls or the lease-renewal process are started.
        initialize_logging(**self._auth, service=self._name)

        cluster_slug = to_cluster_slug(cluster or "")
        if load_cluster_environment:
            cluster_environment = self.clusters()._runner_environment(cluster_slug)  # noqa: SLF001
            found_cluster = cluster_environment.cluster
        else:
            cluster_environment = None
            found_cluster = self.clusters().find(cluster_slug)

        if runner.context is not None and cluster_environment is not None:
            with cluster_environment.apply(self._runner_logger):
                runner_context = runner.context(self._tracer)
        else:
            runner_context = (runner.context or RunnerContext)(self._tracer)

        return TaskRunner(
            TaskService(self._task_service),
            found_cluster.slug,
            runner,
            self._tracer,
            _LeaseRenewer(**self._auth, transport=self._connection.transport),
            runner_context,
            clients=self._task_clients(),
            task_logger=self._task_logger,
            runner_logger=self._runner_logger,
            cluster_environment=cluster_environment,
        )

    def clusters(self) -> ClusterClient:
        """Return a `ClusterClient` for creating, updating, listing, and deleting clusters.

        Returns:
            `ClusterClient` sharing this client's connection.
        """
        return ClusterClient(self._cluster_service)

    def workflows(self) -> WorkflowClient:
        """Return a `WorkflowClient` for managing workflows and their releases.

        Returns:
            `WorkflowClient` sharing this client's connection.
        """
        return WorkflowClient(self._workflow_service)

    def automations(self) -> AutomationClient:
        """Return an `AutomationClient` for managing cron and storage-event automations.

        Returns:
            `AutomationClient` sharing this client's connection.
        """
        return AutomationClient(self._automation_service, self._workflow_service)


def _token_from_env(url: str, token: str | None) -> str | None:
    if token is None:  # if no token is provided, try to get it from the environment
        token = os.environ.get("TILEBOX_API_KEY", None)

    if not token and urlsplit(url if "://" in url else f"https://{url}").hostname == "api.tilebox.com":
        raise ValueError(
            "No API key provided and no TILEBOX_API_KEY environment variable set. Please specify an API key using "
            "the token argument. For example: `Client(token='YOUR_TILEBOX_API_KEY')`"
        )

    return token or None
