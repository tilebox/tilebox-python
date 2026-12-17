from uuid import UUID

from protobuf.wkt.google.protobuf.empty_pb import Empty

from _tilebox.uuid import must_uuid_to_uuid_message, uuid_to_uuid_message
from tilebox.workflows.automations.cron import CronTask
from tilebox.workflows.automations.storage_event import StorageEventTask
from tilebox.workflows.clusters.client import ClusterSlugLike, to_cluster_slug
from tilebox.workflows.data import (
    AutomationPrototype,
    CronTrigger,
    SingleTaskSubmission,
    StorageEventTrigger,
)
from tilebox.workflows.task import _task_meta
from tilebox.workflows.v1.automation_connect import AutomationServiceClientSync
from tilebox.workflows.v1.automation_pb import DeleteAutomationRequest
from tilebox.workflows.v1.workflows_connect import WorkflowsServiceClientSync
from tilebox.workflows.workflows.client import WorkflowReferenceLike, resolve_workflow_id


class AutomationClient:
    def __init__(
        self, service: AutomationServiceClientSync, workflow_service: WorkflowsServiceClientSync | None = None
    ) -> None:
        self._service = service
        self._workflow_service = workflow_service

    def all(self) -> list[AutomationPrototype]:
        """List all registered automations in the current account.

        Returns:
            All configured `AutomationPrototype` records.
        """
        response = self._service.list_automations(Empty())
        return [AutomationPrototype.from_message(automation) for automation in response.automations]

    def find(self, automation_id: UUID | str) -> AutomationPrototype:
        """Fetch a single automation by ID.

        Args:
            automation_id: UUID of the automation to look up.

        Returns:
            Matching `AutomationPrototype`.

        Raises:
            ValueError: If `automation_id` is a string that is not a valid UUID.
            NotFoundError: If no automation matches `automation_id`.
        """
        if isinstance(automation_id, str):
            automation_id = UUID(automation_id)
        return AutomationPrototype.from_message(self._service.get_automation(must_uuid_to_uuid_message(automation_id)))

    def create_cron_automation(  # noqa: PLR0913
        self,
        name: str,
        task: CronTask,
        cron_schedules: str | list[str],
        cluster: ClusterSlugLike | None = None,
        max_retries: int = 0,
        *,
        workflow: WorkflowReferenceLike | None = None,
    ) -> AutomationPrototype:
        """Create an automation that submits `task` on one or more cron schedules.

        Args:
            name: Display name for the automation.
            task: `CronTask` prototype whose arguments are serialized and replayed on each trigger.
            cron_schedules: One cron expression string or a nonempty list of cron expressions.
            cluster: Target cluster or slug for triggered jobs. Uses the default cluster when `None`.
            max_retries: Maximum retry attempts for the triggered root task after failure.
            workflow: Workflow reference or `Workflow` object to scope the task prototype to.
                When `None`, leaves the prototype unscoped.

        Returns:
            Created `AutomationPrototype` including assigned IDs and trigger definitions.

        Raises:
            ValueError: If `cron_schedules` is empty.
        """
        if isinstance(cron_schedules, str):
            cron_schedules = [cron_schedules]

        if not cron_schedules:
            raise ValueError("At least one cron trigger schedule must be provided.")

        workflow_id = resolve_workflow_id(workflow, self._workflow_service)
        automation = AutomationPrototype(
            id=UUID(int=0),
            name=name,
            prototype=SingleTaskSubmission(
                cluster_slug=to_cluster_slug(cluster or ""),
                identifier=_task_meta(task).identifier.bind(workflow_id),
                input=task._serialize_args(),  # noqa: SLF001
                dependencies=[],
                display=task.__class__.__name__,
                max_retries=max_retries,
            ),
            storage_event_triggers=[],
            cron_triggers=[CronTrigger(id=UUID(int=0), schedule=s) for s in cron_schedules],
        )
        return AutomationPrototype.from_message(self._service.create_automation(automation.to_message()))

    def create_storage_event_automation(  # noqa: PLR0913
        self,
        name: str,
        task: StorageEventTask,
        triggers: list[tuple[str, str]] | tuple[str, str],
        cluster: ClusterSlugLike | None = None,
        max_retries: int = 0,
        *,
        workflow: WorkflowReferenceLike | None = None,
    ) -> AutomationPrototype:
        """Create an automation that submits `task` when matching objects arrive in storage.

        Args:
            name: Display name for the automation.
            task: `StorageEventTask` prototype whose arguments are serialized and replayed on each event.
            triggers: One `(storage_location_slug, glob_pattern)` tuple or a nonempty list of tuples.
            cluster: Target cluster or slug for triggered jobs. Uses the default cluster when `None`.
            max_retries: Maximum retry attempts for the triggered root task after failure.
            workflow: Workflow reference or `Workflow` object to scope the task prototype to.
                When `None`, leaves the prototype unscoped.

        Returns:
            Created `AutomationPrototype` including assigned IDs and storage triggers.

        Raises:
            ValueError: If `triggers` is empty.
        """
        if not isinstance(triggers, list):
            triggers = [triggers]

        if not triggers:
            raise ValueError("At least one bucket trigger must be provided.")

        workflow_id = resolve_workflow_id(workflow, self._workflow_service)
        automation = AutomationPrototype(
            id=UUID(int=0),
            name=name,
            prototype=SingleTaskSubmission(
                cluster_slug=to_cluster_slug(cluster or ""),
                identifier=_task_meta(task).identifier.bind(workflow_id),
                input=task._serialize_args(),  # noqa: SLF001
                dependencies=[],
                display=task.__class__.__name__,
                max_retries=max_retries,
            ),
            storage_event_triggers=[
                StorageEventTrigger(id=UUID(int=0), storage_location_slug=slug, glob_pattern=pattern)
                for slug, pattern in triggers
            ],
            cron_triggers=[],
        )
        return AutomationPrototype.from_message(self._service.create_automation(automation.to_message()))

    def delete(self, automation_or_id: AutomationPrototype | UUID | str, cancel_jobs: bool = False) -> None:
        """Delete an automation so it no longer triggers future jobs.

        Args:
            automation_or_id: `AutomationPrototype`, automation UUID, or UUID string to delete.
            cancel_jobs: When `True`, cancels all queued and running jobs created by this automation.
                When `False`, existing jobs continue running.

        Raises:
            ValueError: If `automation_or_id` is a string that is not a valid UUID.
        """
        if isinstance(automation_or_id, str):
            automation_id = UUID(automation_or_id)
        elif isinstance(automation_or_id, AutomationPrototype):
            automation_id = automation_or_id.id
        else:
            automation_id = automation_or_id

        self._service.delete_automation(
            DeleteAutomationRequest(automation_id=uuid_to_uuid_message(automation_id), cancel_jobs=cancel_jobs)
        )
