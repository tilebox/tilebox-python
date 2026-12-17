from dataclasses import replace
from typing import Self, TypeAlias
from uuid import UUID

from tilebox.storage.data import StorageLocation
from tilebox.storage.objects import validate_slug
from tilebox.storage.proto.workflows.v1.storage_location_pb import (
    TriggeredStorageEvent as TriggeredStorageEventMessage,
)
from tilebox.workflows.data import (
    StorageEventType,
    TriggeredStorageEvent,
)
from tilebox.workflows.task import RunnerContext, Task, deserialize_task, serialize_task
from tilebox.workflows.v1.automation_pb import Automation as AutomationMessage

StorageLocationLike: TypeAlias = StorageLocation | UUID | str

_NIL_UUID = UUID(int=0)

_NOT_TRIGGERED = TriggeredStorageEvent(
    _NIL_UUID,
    StorageEventType.CREATED,
    "",
)


class StorageEventTask(Task):
    """Base class for tasks triggered by object events on a Tilebox storage location.

    When executed by a storage-event automation, `self.trigger` contains the
    `TriggeredStorageEvent` identifying the storage location, event type, and object key.
    Submitting a `StorageEventTask` directly via `JobClient.submit` raises `ValueError`
    unless you call `task.once(...)` first to attach a synthetic trigger event.

    Attributes:
        trigger: `TriggeredStorageEvent` populated when the task fires or via `once()`.
    """

    def __post_init__(self) -> None:
        self.trigger = _NOT_TRIGGERED
        self._storage_location_slug: str | None = None

    def _serialize_args(self) -> bytes:
        return serialize_task(self)

    def _serialize(self) -> bytes:
        pending_slug: str | None = getattr(self, "_storage_location_slug", None)
        if pending_slug is not None:
            raise ValueError(
                f"StorageEventTask trigger slug {pending_slug!r} must be resolved before "
                "serialization. Submit via JobClient.submit() or pass a StorageLocation or UUID to task.once()."
            )
        trigger: TriggeredStorageEvent = getattr(self, "trigger", _NOT_TRIGGERED)
        if trigger == _NOT_TRIGGERED:
            raise ValueError("StorageEventTask cannot be submitted without being triggered. Use task.once().")
        event = trigger.to_message()
        args = self._serialize_args()
        message = AutomationMessage(
            trigger_event=event.to_binary(),
            args=args,
        )
        return message.to_binary()

    @classmethod
    def _deserialize(cls, task_input: bytes, context: RunnerContext | None = None) -> Self:  # noqa: ARG003
        message = AutomationMessage.from_binary(task_input)

        task = deserialize_task(cls, message.args)

        event_message = TriggeredStorageEventMessage.from_binary(message.trigger_event)
        task.trigger = TriggeredStorageEvent.from_message(event_message)
        task._storage_location_slug = None  # noqa: SLF001
        return task

    def once(
        self,
        storage_location: StorageLocationLike,
        object_key: str,
        event_type: StorageEventType = StorageEventType.CREATED,
    ) -> Self:
        """Return a copy of this task armed with a one-off synthetic storage event.

        Args:
            storage_location: `StorageLocation`, storage location UUID, or storage location slug.
                Slugs are resolved to a UUID when submitted through `JobClient.submit()`.
            object_key: Bucket-relative object key for the synthetic event.
            event_type: Kind of storage event to simulate. Defaults to `StorageEventType.CREATED`.

        Returns:
            Copy of this task with its synthetic trigger attached.

        Raises:
            TypeError: If `storage_location` is not a `StorageLocation`, `UUID`, or `str`.
            ValueError: If `storage_location` is an invalid slug string or a nil UUID.
        """
        if isinstance(storage_location, str):
            slug = validate_slug(storage_location)
            copy = replace(self)
            copy._storage_location_slug = slug  # noqa: SLF001
            copy.trigger = TriggeredStorageEvent(_NIL_UUID, event_type, object_key)
            return copy

        if isinstance(storage_location, StorageLocation):
            location_id = storage_location.id
        elif isinstance(storage_location, UUID):
            location_id = storage_location
        else:
            raise TypeError(
                "Expected storage_location to be a StorageLocation, UUID, or slug string, "
                f"got {type(storage_location).__name__}"
            )

        if not isinstance(location_id, UUID):
            raise TypeError(f"Expected StorageLocation.id to be a UUID, got {type(location_id).__name__}")
        if location_id == _NIL_UUID:
            raise ValueError("Storage location UUID must not be Nil")

        copy = replace(self)
        copy._storage_location_slug = None  # noqa: SLF001
        copy.trigger = TriggeredStorageEvent(location_id, event_type, object_key)
        return copy
