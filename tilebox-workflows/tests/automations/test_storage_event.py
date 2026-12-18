import re
from typing import Any
from uuid import UUID

import pytest
from hypothesis import given
from hypothesis.strategies import uuids
from tests.proto.test_pb import SampleArgs

from tilebox.storage import StorageEventType, StorageLocation
from tilebox.workflows.automations import StorageEventTask
from tilebox.workflows.data import TriggeredStorageEvent

_NON_NIL_UUIDS = uuids().filter(lambda u: u.int != 0)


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


@given(_NON_NIL_UUIDS)
def test_storage_event_task_de_serialization_roundtrip(storage_location_id: UUID) -> None:
    task = ExampleStorageEventTask("test", 42)
    triggered_task = task.once("tbx://scene-archive/FM171/apid.json", StorageEventType.CREATED)
    resolved_task = triggered_task._with_resolved_location(storage_location_id)

    serialized = resolved_task._serialize()
    restored = ExampleStorageEventTask._deserialize(serialized)
    assert restored == resolved_task
    assert restored.trigger.storage_location_id == storage_location_id
    assert restored.trigger.object_key == "FM171/apid.json"
    assert restored.trigger.type == StorageEventType.CREATED


def test_storage_event_task_once_decodes_uri_and_requires_resolution() -> None:
    original = ExampleStorageEventTask("test", 42)
    triggered_task = original.once("tbx://scene-archive/dir/my%20file.json", StorageEventType.UNSPECIFIED)

    assert original._storage_location_slug is None
    assert triggered_task._storage_location_slug == "scene-archive"
    assert triggered_task.trigger.object_key == "dir/my file.json"
    assert triggered_task.trigger.type == StorageEventType.UNSPECIFIED

    with pytest.raises(ValueError, match="must be resolved before serialization"):
        triggered_task._serialize()


@pytest.mark.parametrize(
    "invalid_uri",
    [
        "",
        "scene-archive",
        "tbx://scene-archive",
        "tbx://scene-archive/",
        "s3://scene-archive/FM171/apid.json",
        "tbx://bad slug/FM171/apid.json",
        "tbx://scene-archive/../escape.json",
    ],
)
def test_storage_event_task_once_rejects_invalid_uri(invalid_uri: str) -> None:
    with pytest.raises(ValueError, match=r"(?i)expected a"):
        ExampleStorageEventTask("test", 42).once(invalid_uri)


@pytest.mark.parametrize(
    "invalid_value",
    [
        None,
        123,
        UUID(int=1),
        StorageLocation(id=UUID(int=1), slug="scene-archive", name="Scene Archive", reference=None),
    ],
)
def test_storage_event_task_once_rejects_non_string_uri(invalid_value: Any) -> None:
    with pytest.raises(TypeError, match="tbx://"):
        ExampleStorageEventTask("test", 42).once(invalid_value)


def test_storage_event_task_resolve_rejects_nil_uuid() -> None:
    triggered = ExampleStorageEventTask("test", 42).once("tbx://scene-archive/FM171/apid.json")
    with pytest.raises(ValueError, match="must not be Nil"):
        triggered._with_resolved_location(UUID(int=0))


def test_storage_event_task_custom_post_init_without_super() -> None:
    location_id = UUID(int=42)

    class CustomPostInitTask(StorageEventTask):
        name: str

        def __post_init__(self) -> None:
            self.name = self.name.strip()

    with pytest.raises(ValueError, match="cannot be submitted without being triggered"):
        CustomPostInitTask("  test  ")._serialize()

    task = CustomPostInitTask("  test  ")
    task.trigger = TriggeredStorageEvent(location_id, StorageEventType.CREATED, "FM171/apid.json")
    restored = CustomPostInitTask._deserialize(task._serialize())
    assert restored.name == "test"
    assert restored.trigger.storage_location_id == location_id


@given(_NON_NIL_UUIDS)
def test_storage_event_task_de_serialization_roundtrip_protobuf(storage_location_id: UUID) -> None:
    task = ExampleProtoStorageEventTask(SampleArgs(some_string="test", some_int=42))
    triggered_task = task.once("tbx://scene-archive/FM171/apid.json")._with_resolved_location(storage_location_id)

    serialized = triggered_task._serialize()
    assert ExampleProtoStorageEventTask._deserialize(serialized) == triggered_task
