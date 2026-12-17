from typing import TypeAlias
from uuid import UUID

from _tilebox.uuid import must_uuid_to_uuid_message
from tilebox.workflows.clusters.client import ClusterSlugLike, to_cluster_slug
from tilebox.workflows.data import Workflow, WorkflowRelease, WorkflowReleaseDeployment
from tilebox.workflows.v1.workflows_connect import WorkflowsServiceClientSync
from tilebox.workflows.v1.workflows_pb import (
    CreateWorkflowRequest,
    DeleteWorkflowRequest,
    DeployWorkflowReleaseRequest,
    GetWorkflowRequest,
    ListWorkflowsRequest,
    UndeployWorkflowReleaseRequest,
    UnpublishWorkflowReleaseRequest,
    UpdateWorkflowRequest,
)

WorkflowReferenceLike: TypeAlias = Workflow | str
WorkflowSlugLike: TypeAlias = WorkflowReferenceLike
WorkflowReleaseLike: TypeAlias = WorkflowRelease | UUID | str


class WorkflowClient:
    def __init__(self, service: WorkflowsServiceClientSync) -> None:
        """Create a new workflow client.

        Args:
            service: The service to use for workflow operations.
        """
        self._service = service

    def create(
        self,
        name: str,
        summary: str,
        description: str = "",
        *,
        project_slug: str = "",
    ) -> Workflow:
        """Create a new scoped workflow in the current account.

        Args:
            name: Display name for the workflow.
            summary: Short one-line summary shown in workflow listings.
            description: Detailed workflow description.
            project_slug: Local project name associated with the workflow, not a remote workflow reference.

        Returns:
            Created `Workflow` with its assigned ID and reference slug.
        """
        return Workflow.from_message(
            self._service.create_workflow(
                CreateWorkflowRequest(
                    name=name,
                    summary=summary,
                    description=description,
                    project_slug=project_slug,
                    legacy_task_aliases=False,
                )
            )
        )

    def all(self) -> list[Workflow]:
        """List all workflows visible to the current account.

        Returns:
            All accessible `Workflow` records.
        """
        response = self._service.list_workflows(ListWorkflowsRequest())
        return [Workflow.from_message(workflow) for workflow in response.workflows]

    def find(self, workflow_or_slug: WorkflowSlugLike) -> Workflow:
        """Fetch a single workflow by reference slug or refresh an existing `Workflow` object.

        Args:
            workflow_or_slug: `Workflow` object or workflow reference slug.

        Returns:
            Matching `Workflow` with its releases and metadata.

        Raises:
            NotFoundError: If no workflow matches `workflow_or_slug`.
        """
        return Workflow.from_message(
            self._service.get_workflow(GetWorkflowRequest(workflow_reference=to_workflow_slug(workflow_or_slug)))
        )

    def update(
        self,
        workflow_or_slug: WorkflowSlugLike,
        name: str | None = None,
        summary: str | None = None,
        description: str | None = None,
    ) -> Workflow:
        """Update a workflow's display name, summary, or description.

        Args:
            workflow_or_slug: `Workflow` object or workflow reference slug.
            name: New display name. Leaves the current name unchanged when `None`.
            summary: New short summary. Leaves it unchanged when `None`; clears it when `""`.
            description: New description. Leaves it unchanged when `None`; clears it when `""`.

        Returns:
            Updated `Workflow`.
        """
        request = UpdateWorkflowRequest(
            workflow_reference=to_workflow_slug(workflow_or_slug), name=name, summary=summary, description=description
        )
        return Workflow.from_message(self._service.update_workflow(request))

    def delete(self, workflow_or_slug: WorkflowSlugLike) -> None:
        """Delete a workflow identified by a `Workflow` object or reference slug.

        Args:
            workflow_or_slug: `Workflow` object or workflow reference slug.

        Raises:
            NotFoundError: If no workflow matches `workflow_or_slug`.
        """
        self._service.delete_workflow(DeleteWorkflowRequest(workflow_reference=to_workflow_slug(workflow_or_slug)))

    def unpublish_release(self, workflow_or_slug: WorkflowSlugLike, release_or_id: WorkflowReleaseLike) -> None:
        """Unpublish a release so it can no longer be deployed to clusters.

        Args:
            workflow_or_slug: `Workflow` object or reference slug owning the release.
            release_or_id: `WorkflowRelease` object, release UUID, or UUID string.

        Raises:
            ValueError: If `release_or_id` is a string that is not a valid UUID.
        """
        self._service.unpublish_workflow_release(
            UnpublishWorkflowReleaseRequest(
                workflow_reference=to_workflow_slug(workflow_or_slug),
                release_id=must_uuid_to_uuid_message(release_id(release_or_id)),
            )
        )

    def deploy_release(
        self,
        workflow_or_slug: WorkflowSlugLike,
        release_or_id: WorkflowReleaseLike,
        clusters: ClusterSlugLike | list[ClusterSlugLike] | None = None,
    ) -> WorkflowReleaseDeployment:
        """Deploy a published workflow release to one or more clusters.

        Args:
            workflow_or_slug: `Workflow` object or reference slug owning the release.
            release_or_id: `WorkflowRelease` object, release UUID, or UUID string.
            clusters: Single `Cluster` or slug, or a list of them. Deploys to the account's
                default cluster when `None`.

        Returns:
            `WorkflowReleaseDeployment` listing the deployed release and updated clusters.

        Raises:
            ValueError: If `release_or_id` is a string that is not a valid UUID.
        """
        request = DeployWorkflowReleaseRequest(
            workflow_reference=to_workflow_slug(workflow_or_slug),
            release_id=must_uuid_to_uuid_message(release_id(release_or_id)),
            cluster_slugs=_to_cluster_slugs(clusters),
        )
        return WorkflowReleaseDeployment.from_deploy_message(self._service.deploy_workflow_release(request))

    def undeploy_release(
        self,
        workflow_or_slug: WorkflowSlugLike,
        release_or_id: WorkflowReleaseLike,
        clusters: ClusterSlugLike | list[ClusterSlugLike] | None = None,
    ) -> WorkflowReleaseDeployment:
        """Remove a deployed workflow release from one or more clusters.

        Args:
            workflow_or_slug: `Workflow` object or reference slug owning the release.
            release_or_id: `WorkflowRelease` object, release UUID, or UUID string.
            clusters: Single `Cluster` or slug, or a list of them. Targets the account's
                default cluster when `None`.

        Returns:
            `WorkflowReleaseDeployment` listing the release and clusters it was removed from.

        Raises:
            ValueError: If `release_or_id` is a string that is not a valid UUID.
        """
        request = UndeployWorkflowReleaseRequest(
            workflow_reference=to_workflow_slug(workflow_or_slug),
            release_id=must_uuid_to_uuid_message(release_id(release_or_id)),
            cluster_slugs=_to_cluster_slugs(clusters),
        )
        return WorkflowReleaseDeployment.from_undeploy_message(self._service.undeploy_workflow_release(request))


def to_workflow_slug(workflow: WorkflowSlugLike) -> str:
    return workflow.reference if isinstance(workflow, Workflow) else workflow


def resolve_workflow_id(
    workflow: WorkflowReferenceLike | None, service: WorkflowsServiceClientSync | None
) -> UUID | None:
    if workflow is None:
        return None
    if isinstance(workflow, str):
        if not workflow:
            raise ValueError("A workflow reference is required")
        if service is None:
            raise ValueError("A workflow service is required to resolve workflow references")
        workflow = Workflow.from_message(service.get_workflow(GetWorkflowRequest(workflow_reference=workflow)))
    if workflow.id is None or workflow.id.int == 0:
        raise ValueError("Workflow must have a non-Nil ID to scope tasks")
    return workflow.id


def release_id(release_or_id: WorkflowReleaseLike) -> UUID:
    if isinstance(release_or_id, WorkflowRelease):
        return release_or_id.id
    return UUID(release_or_id) if isinstance(release_or_id, str) else release_or_id


def _to_cluster_slugs(clusters: ClusterSlugLike | list[ClusterSlugLike] | None) -> list[str]:
    clusters = clusters or []
    if isinstance(clusters, ClusterSlugLike):
        clusters = [clusters]
    return [to_cluster_slug(cluster) for cluster in clusters]
