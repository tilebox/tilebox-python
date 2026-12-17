import logging
import os
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from typing import TYPE_CHECKING, TypeAlias

from tilebox.workflows.data import Cluster
from tilebox.workflows.v1.workflows_connect import WorkflowsServiceClientSync
from tilebox.workflows.v1.workflows_pb import (
    CreateClusterRequest,
    DeleteClusterRequest,
    GetClusterRequest,
    GetClusterRunnerEnvironmentRequest,
    ListClustersRequest,
    UpdateClusterRequest,
)

if TYPE_CHECKING:
    from tilebox.workflows.observability._logging import StructuredLogger

ClusterSlugLike: TypeAlias = Cluster | str

# Runner-owned bootstrap and worker-session variables that managed cluster environments cannot override.
_PROTECTED_ENV_VARS: frozenset[str] = frozenset(
    {
        "PYTHONUNBUFFERED",
        "TILEBOX_API_KEY",
        "TILEBOX_API_URL",
        "TILEBOX_DEBUG",
        "TILEBOX_LOG_FD",
        "TILEBOX_LOG_LEVEL",
        "TILEBOX_RUNTIME_DIR",
        "TILEBOX_RUNTIME_ID",
        "TILEBOX_RUNTIME_TOKEN",
        "TILEBOX_WORKER_ADDRESS",
    }
)


class _ClusterEnvironment:
    """In-memory snapshot of resolved cluster environment variables that can be applied offline via a context manager."""

    __slots__ = ("_skipped", "_variables", "_warned_skipped", "cluster")

    def __init__(self, cluster: Cluster, variables: Mapping[str, str]) -> None:
        self.cluster = cluster
        self._variables: dict[str, str] = {}
        skipped: list[str] = []
        for name, value in variables.items():
            if name.upper() in _PROTECTED_ENV_VARS:
                skipped.append(name)
            else:
                self._variables[name] = value
        self._skipped = tuple(sorted(skipped))
        self._warned_skipped = False

    def __repr__(self) -> str:
        return f"_ClusterEnvironment(cluster={self.cluster.slug!r}, count={len(self._variables)})"

    @contextmanager
    def apply(self, runner_logger: "StructuredLogger | None" = None) -> Generator[None, None, None]:
        """Temporarily apply the saved cluster environment variables to ``os.environ`` and restore on exit."""
        applied: dict[str, str | None] = {}
        try:
            for name, value in self._variables.items():
                env_key = name.upper() if os.name == "nt" else name
                if env_key not in applied:
                    applied[env_key] = os.environ.get(name)
                os.environ[name] = value

            if runner_logger is not None:
                if applied:
                    runner_logger.debug(
                        f"Loaded {len(applied)} cluster environment variable(s)",
                        cluster=self.cluster.slug,
                        count=len(applied),
                    )
                if self._skipped and not self._warned_skipped and runner_logger.is_enabled_for(logging.WARNING):
                    self._warned_skipped = True
                    runner_logger.warning(
                        "Skipped protected environment variable(s) from cluster environment",
                        cluster=self.cluster.slug,
                        names=list(self._skipped),
                    )

            yield
        finally:
            for name, previous in applied.items():
                if previous is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = previous


class ClusterClient:
    def __init__(self, service: WorkflowsServiceClientSync) -> None:
        """Create a new cluster client.

        Args:
            service: The service to use for cluster operations.
        """
        self._service = service

    def create(self, name: str, description: str | None = None, slug: str | None = None) -> Cluster:
        """Create a new workflow cluster.

        Generates a unique slug on the server when `slug` is omitted.

        Args:
            name: Display name for the cluster.
            description: Human-readable cluster description.
            slug: Explicit cluster slug. Auto-generated when `None`.

        Returns:
            Created `Cluster` with its assigned slug.
        """
        request = CreateClusterRequest(name=name, description=description or "", slug=slug or "")
        return Cluster.from_message(self._service.create_cluster(request))

    def update(
        self,
        cluster_or_slug: ClusterSlugLike,
        name: str | None = None,
        description: str | None = None,
    ) -> Cluster:
        """Update a cluster's display name and description.

        Args:
            cluster_or_slug: `Cluster` object or cluster slug to update.
            name: New display name. Leaves the current name unchanged when `None`.
            description: New description. Leaves the current description unchanged when `None`.

        Returns:
            Updated `Cluster`.
        """
        request = UpdateClusterRequest(
            cluster_slug=to_cluster_slug(cluster_or_slug), name=name, description=description
        )
        return Cluster.from_message(self._service.update_cluster(request))

    def all(self) -> list[Cluster]:
        """List all clusters visible to the current account.

        Returns:
            All accessible `Cluster` records.
        """
        response = self._service.list_clusters(ListClustersRequest())
        return [Cluster.from_message(cluster) for cluster in response.clusters]

    def find(self, cluster_or_slug: ClusterSlugLike) -> Cluster:
        """Fetch a single cluster by slug or refresh an existing `Cluster` object.

        Args:
            cluster_or_slug: `Cluster` object or cluster slug to look up.

        Returns:
            Matching `Cluster` with its current metadata and deployed workflows.

        Raises:
            NotFoundError: If no cluster matches `cluster_or_slug`.
        """
        return Cluster.from_message(
            self._service.get_cluster(GetClusterRequest(cluster_slug=to_cluster_slug(cluster_or_slug)))
        )

    def _runner_environment(self, cluster_or_slug: ClusterSlugLike) -> _ClusterEnvironment:
        slug = to_cluster_slug(cluster_or_slug)
        response = self._service.get_cluster_runner_environment(GetClusterRunnerEnvironmentRequest(cluster_slug=slug))
        if response.cluster is None:
            raise ValueError(f"Cluster runner environment response for {slug!r} is missing cluster metadata.")
        return _ClusterEnvironment(
            Cluster.from_message(response.cluster, include_deployed_workflows=False),
            {variable.name: variable.value for variable in response.environment_variables},
        )

    def delete(self, cluster_or_slug: ClusterSlugLike) -> None:
        """Delete a cluster identified by a `Cluster` object or slug.

        Args:
            cluster_or_slug: `Cluster` object or cluster slug to delete.

        Raises:
            NotFoundError: If no cluster matches `cluster_or_slug`.
        """
        self._service.delete_cluster(DeleteClusterRequest(cluster_slug=to_cluster_slug(cluster_or_slug)))


def to_cluster_slug(cluster: Cluster | str) -> str:
    return cluster.slug if isinstance(cluster, Cluster) else cluster
