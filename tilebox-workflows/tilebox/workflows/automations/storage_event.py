from dataclasses import replace
from typing import Self
from uuid import UUID

from _tilebox.storage_uri import parse_tbx_uri
from tilebox.storage.proto.workflows.v1.storage_location_pb import (
    TriggeredStorageEvent as TriggeredStorageEventMessage,
)
from tilebox.workflows.data import (
    StorageEventType,
    TriggeredStorageEvent,
)
from tilebox.workflows.task import RunnerContext, Task, deserialize_task, serialize_task
from tilebox.workflows.v1.automation_pb import Automation as AutomationMessage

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
                "serialization. Submit via JobClient.submit() or run via TestRunner."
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
        uri: str,
        event_type: StorageEventType = StorageEventType.CREATED,
    ) -> Self:
        """Return a copy of this task armed with a one-off synthetic storage event.

        Args:
            uri: Tilebox storage URI pointing to the object, such as ``"tbx://scene-archive/2026/scene.tif"``.
                The location slug is resolved to its UUID when submitted through ``JobClient.submit()``
                or run through ``TestRunner``.
            event_type: Kind of storage event to simulate. Defaults to ``StorageEventType.CREATED``.

        Returns:
            Copy of this task with its synthetic trigger attached.

        Raises:
            TypeError: If ``uri`` is not a ``str``.
            ValueError: If ``uri`` is not a valid ``tbx://<slug>/<path>`` URI.
        """
        slug, path = parse_tbx_uri(uri)
        copy = replace(self)
        copy._storage_location_slug = slug  # noqa: SLF001
        copy.trigger = TriggeredStorageEvent(_NIL_UUID, event_type, path.as_posix())
        return copy

    def _with_resolved_location(self, location_id: UUID) -> Self:
        """Return a copy with ``trigger.storage_location_id`` bound to ``location_id``."""
        if not isinstance(location_id, UUID):
            raise TypeError(f"Expected location_id to be a UUID, got {type(location_id).__name__}")
        if location_id == _NIL_UUID:
            raise ValueError("Storage location UUID must not be Nil")
        copy = replace(self)
        copy._storage_location_slug = None  # noqa: SLF001
        copy.trigger = replace(self.trigger, storage_location_id=location_id)
        return copy
