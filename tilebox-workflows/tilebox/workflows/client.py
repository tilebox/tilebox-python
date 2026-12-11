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
from tilebox.workflows.automations.client import AutomationClient
from tilebox.workflows.cache import CacheLike, JobCache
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
        """
        Create a Tilebox workflows client.

        Args:
            url: Tilebox API URL. If not set, uses the `TILEBOX_API_URL` environment variable,
                or defaulting to "https://api.tilebox.com".
            token: The API Key to authenticate with. If not set the `TILEBOX_API_KEY` environment variable will be used.
            name: An optional name of the client, used as service.name for telemetry. If not set, defaults to
                the service name provided by `tilebox.workflows.observability.tracing.configure_otel_tracing`,
                or "tilebox-python" if no external tracer is configured.
            client_id: An optional client identifier. Logging is shared across the process.
            transport: Connect HTTP version: "http2" (default), or "http1" for proxies that block HTTP/2.
                The legacy "grpc" spelling is an alias for "http2".
            interceptors: Connect interceptors applied to API requests.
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
        """Close the API connection and flush this client's tracing exporter."""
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
        """Get a client for the jobs service.

        Returns:
            A client for the jobs service.
        """

        return JobClient(self._job_service, self._telemetry_service, self._tracer, self._workflow_service)

    def runner(  # noqa: PLR0913
        self,
        cluster: ClusterSlugLike | None = None,
        tasks: list[type[Task]] | None = None,
        cache: CacheLike | JobCache | None = None,
        context: type[RunnerContext] | None = None,
        *,
        caches: Mapping[str, CacheLike] | None = None,
        load_cluster_environment: bool = True,
    ) -> TaskRunner:
        """Initialize a task runner.

        Args:
            cluster: The cluster to run tasks on. If not provided, the default cluster will be used.
            tasks: A list of task the runner is able to execute.
            cache: Default job cache configuration (a storage location slug, UUID, local ``Path``, obstore store, or
                ``Cache(...)``). Passing a legacy ``JobCache`` instance is deprecated.
            context: The type of the runner context to use. Defaults to RunnerContext.
            caches: Named job cache configurations. Mutually exclusive with ``cache``.
            load_cluster_environment: Whether to load the cluster's managed environment variables and secrets into
                ``os.environ`` during custom ``RunnerContext`` initialization, ``run_all()``, and ``run_forever()``.
                Defaults to ``True``.

        Returns:
            A task runner.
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
        """
        Get a client for the clusters service.

        Returns:
            A client for the clusters service.
        """
        return ClusterClient(self._cluster_service)

    def workflows(self) -> WorkflowClient:
        """
        Get a client for the workflows service.

        Returns:
            A client for the workflows service.
        """
        return WorkflowClient(self._workflow_service)

    def automations(self) -> AutomationClient:
        """
        Get a client for the automations service.

        Returns:
            A client for the automations service.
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
