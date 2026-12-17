import re
from typing import Any
from uuid import UUID

import pytest
from hypothesis import given
from hypothesis.strategies import uuids
from tests.proto.test_pb import SampleArgs

from tilebox.storage import StorageEventType, StorageLocation
from tilebox.storage.proto.workflows.v1.storage_location_pb import StorageLocation as StorageLocationMessage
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
    triggered_task = task.once(storage_location_id, "FM171/apid.json", StorageEventType.CREATED)

    serialized = triggered_task._serialize()
    restored = ExampleStorageEventTask._deserialize(serialized)
    assert restored == triggered_task
    assert restored.trigger.storage_location_id == storage_location_id
    assert restored.trigger.object_key == "FM171/apid.json"
    assert restored.trigger.type == StorageEventType.CREATED


@given(_NON_NIL_UUIDS)
def test_storage_event_task_once_accepts_storage_location(storage_location_id: UUID) -> None:
    location = StorageLocation(id=storage_location_id, slug="scene-archive", name="Scene Archive", reference=None)
    triggered_task = ExampleStorageEventTask("test", 42).once(location, "FM171/apid.json", StorageEventType.CREATED)

    restored = ExampleStorageEventTask._deserialize(triggered_task._serialize())
    assert restored == triggered_task
    assert restored.trigger.storage_location_id == storage_location_id
    assert restored.trigger.object_key == "FM171/apid.json"
    assert restored.trigger.type == StorageEventType.CREATED


@pytest.mark.parametrize("object_key", ["FM171/apid.json", ""])
def test_storage_event_task_slug_requires_resolution_before_serialization(object_key: str) -> None:
    triggered_task = ExampleStorageEventTask("test", 42).once("scene-archive", object_key)

    with pytest.raises(ValueError, match="must be resolved before serialization"):
        triggered_task._serialize()


@pytest.mark.parametrize("invalid_slug", ["", "bad/slug", "tbx://scene-archive", "has spaces"])
def test_storage_event_task_once_rejects_invalid_slug(invalid_slug: str) -> None:
    with pytest.raises(ValueError, match="storage location slug"):
        ExampleStorageEventTask("test", 42).once(invalid_slug, "FM171/apid.json")


@pytest.mark.parametrize("invalid_value", [None, 123, StorageLocationMessage(slug="scene-archive")])
def test_storage_event_task_once_rejects_invalid_type(invalid_value: Any) -> None:
    with pytest.raises(TypeError, match="StorageLocation, UUID, or slug string"):
        ExampleStorageEventTask("test", 42).once(invalid_value, "FM171/apid.json")


@pytest.mark.parametrize(
    "nil_location",
    [
        UUID(int=0),
        StorageLocation(id=UUID(int=0), slug="scene-archive", name="Scene Archive", reference=None),
    ],
)
def test_storage_event_task_once_rejects_nil_uuid(nil_location: UUID | StorageLocation) -> None:
    with pytest.raises(ValueError, match="must not be Nil"):
        ExampleStorageEventTask("test", 42).once(nil_location, "FM171/apid.json")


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


def test_storage_event_task_once_overriding_slug_with_uuid_clears_pending_slug() -> None:
    location_id = UUID(int=42)
    slug_task = ExampleStorageEventTask("test", 42).once("scene-archive", "FM171/apid.json")
    resolved_task = slug_task.once(location_id, "FM171/apid.json")

    restored = ExampleStorageEventTask._deserialize(resolved_task._serialize())
    assert restored.trigger.storage_location_id == location_id
    with pytest.raises(ValueError, match="must be resolved before serialization"):
        slug_task._serialize()


@given(_NON_NIL_UUIDS)
def test_storage_event_task_de_serialization_roundtrip_protobuf(storage_location_id: UUID) -> None:
    task = ExampleProtoStorageEventTask(SampleArgs(some_string="test", some_int=42))
    triggered_task = task.once(storage_location_id, "FM171/apid.json")

    serialized = triggered_task._serialize()
    assert ExampleProtoStorageEventTask._deserialize(serialized) == triggered_task
