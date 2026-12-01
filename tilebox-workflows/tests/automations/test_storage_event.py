import re
from uuid import UUID

import pytest
from hypothesis import given
from hypothesis.strategies import uuids
from tests.proto.test_pb import SampleArgs

from tilebox.workflows.automations import StorageEventTask
from tilebox.workflows.data import StorageEventType


class ExampleStorageEventTask(StorageEventTask):
    name: str
    value: int


class ExampleProtoStorageEventTask(StorageEventTask):
    args: SampleArgs


def test_storage_event_task_serialization() -> None:
    assert ExampleStorageEventTask("test", 42)._serialize_args() == b'{"name":"test","value":42}'


def test_storage_event_task_serialization_protobuf() -> None:
    assert (
        ExampleProtoStorageEventTask(SampleArgs(some_string="test", some_int=42))._serialize_args()
        == b"\n\x04test\x10*"
    )


def test_storage_event_task_serialization_requires_trigger() -> None:
    with pytest.raises(
        ValueError, match=re.escape("StorageEventTask cannot be submitted without being triggered. Use task.once().")
    ):
        ExampleStorageEventTask("test", 42)._serialize()


@given(uuids())
def test_storage_event_task_de_serialization_roundtrip(storage_location_id: UUID) -> None:
    task = ExampleStorageEventTask("test", 42)
    triggered_task = task.once(storage_location_id, "FM171/apid.json", StorageEventType.CREATED)

    serialized = triggered_task._serialize()
    restored = ExampleStorageEventTask._deserialize(serialized)
    assert restored == triggered_task
    assert restored.trigger.storage_location_id == storage_location_id
    assert restored.trigger.object_key == "FM171/apid.json"
    assert restored.trigger.type == StorageEventType.CREATED


@given(uuids())
def test_storage_event_task_de_serialization_roundtrip_protobuf(storage_location_id: UUID) -> None:
    task = ExampleProtoStorageEventTask(SampleArgs(some_string="test", some_int=42))
    triggered_task = task.once(storage_location_id, "FM171/apid.json")

    serialized = triggered_task._serialize()
    assert ExampleProtoStorageEventTask._deserialize(serialized) == triggered_task
