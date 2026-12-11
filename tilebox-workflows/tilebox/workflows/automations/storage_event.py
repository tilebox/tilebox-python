from dataclasses import replace
from typing import Self
from uuid import UUID

from tilebox.storage.proto.workflows.v1.storage_location_pb import (
    TriggeredStorageEvent as TriggeredStorageEventMessage,
)
from tilebox.workflows.data import (
    StorageEventType,
    TriggeredStorageEvent,
)
from tilebox.workflows.task import RunnerContext, Task, deserialize_task, serialize_task
from tilebox.workflows.v1.automation_pb import Automation as AutomationMessage

_NOT_TRIGGERED = TriggeredStorageEvent(
    UUID(int=0),
    StorageEventType.CREATED,
    "",
)


class StorageEventTask(Task):
    def __post_init__(self) -> None:
        self.trigger = _NOT_TRIGGERED

    def _serialize_args(self) -> bytes:
        return serialize_task(self)

    def _serialize(self) -> bytes:
        if self.trigger == _NOT_TRIGGERED:
            raise ValueError("StorageEventTask cannot be submitted without being triggered. Use task.once().")
        event = self.trigger.to_message()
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
        return task

    def once(
        self,
        storage_location_id: UUID,
        object_key: str,
        event_type: StorageEventType = StorageEventType.CREATED,
    ) -> Self:
        copy = replace(self)
        copy.trigger = TriggeredStorageEvent(storage_location_id, event_type, object_key)
        return copy
