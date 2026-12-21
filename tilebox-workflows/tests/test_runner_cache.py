import asyncio
import gzip
import pickle
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Annotated, Any, Literal, TypedDict, assert_type
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import msgspec
import obstore
import pytest
from obstore.exceptions import GenericError
from obstore.store import LocalStore, MemoryStore, S3Store
from protobuf.wkt.google.protobuf.empty_pb import Empty

from _tilebox.time import datetime_to_timestamp
from _tilebox.uuid import must_uuid_to_uuid_message
from tilebox.datasets.assets import Asset, AssetCollection
from tilebox.storage.location_stores import SharedCredentialState
from tilebox.storage.proto.workflows.v1 import storage_access_pb as access_pb
from tilebox.workflows import Cache, Client, ExecutionContext, Runner, Task
from tilebox.workflows.cache import (
    AsyncCacheGroup,
    AsyncCacheView,
    CacheGroup,
    CacheView,
    InMemoryCache,
    LocalFileSystemCache,
    NoCache,
    NoCacheError,
    ObstoreCache,
    _CacheRegistry,
)
from tilebox.workflows.data import ComputedTask, ExecutionStats, Job, JobState, TaskIdentifier
from tilebox.workflows.data import Task as TaskData
from tilebox.workflows.observability.tracing import NoopWorkflowTracer
from tilebox.workflows.runner.executor import TaskExecutor
from tilebox.workflows.runner.worker_server import WorkerServer
from tilebox.workflows.task import TaskMeta
from tilebox.workflows.testing import InMemoryStorage, TestRunner
from tilebox.workflows.v1 import core_pb, worker_pb
from tilebox.workflows.v1.worker_connect import WorkerServiceClientSync


def _ulid_uuid(dt: datetime, rand_bits: int = 1) -> UUID:
    ms = int(dt.timestamp() * 1000)
    return UUID(int=(ms << 80) | (rand_bits & ((1 << 80) - 1)))


def _make_job(job_id: UUID | None = None) -> Job:
    return Job(
        id=job_id or _ulid_uuid(datetime(2026, 12, 3, 15, 30, tzinfo=UTC)),
        name="cache-test-job",
        trace_parent="00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01",
        state=JobState.RUNNING,
        submitted_at=datetime(2026, 12, 3, 15, 30, tzinfo=UTC),
        progress=[],
        execution_stats=ExecutionStats(None, None, timedelta(), timedelta(), 0.0, 1, {}),
    )


def _task_message(task: Task, job: Job) -> core_pb.Task:
    meta = TaskMeta.for_task(type(task))
    return core_pb.Task(
        id=must_uuid_to_uuid_message(uuid4()),
        identifier=meta.identifier.bind(None).to_message(),
        input=task._serialize(),
        display=type(task).__name__,
        job=core_pb.Job(
            id=must_uuid_to_uuid_message(job.id),
            name=job.name,
            trace_parent=job.trace_parent,
        ),
    )


def _views_for_job(
    definitions: dict[str, Cache],
    job_id: UUID,
    storage: Any = None,
) -> tuple[dict[str, CacheView], dict[str, AsyncCacheView], _CacheRegistry]:
    registry = _CacheRegistry(definitions, storage)
    sync_map, async_map = registry.for_job(job_id)
    return dict(sync_map), dict(async_map), registry


@dataclass
class _SceneSummary:
    scene_id: str
    tiles: int
    cloud_fraction: float


class _AssetTask(Task):
    collections: list[AssetCollection]
    band: Asset

    def execute(self, context: ExecutionContext) -> None:
        del context


class _ReversingCodec:
    """Custom codec that stores JSON bytes reversed to verify custom dumps/loads dispatch."""

    def dumps(self, value: Any) -> bytes:
        return msgspec.json.encode(value)[::-1]

    def loads(self, data: bytes) -> Any:
        return msgspec.json.decode(data[::-1])

    def loads_typed(self, data: bytes, target_type: Any) -> Any:
        return msgspec.json.decode(data[::-1], type=target_type)


def test_runner_default_hosted_cache() -> None:
    runner_default = Runner()
    assert runner_default.caches == {"default": Cache("tbx://default/cache", codec="msgspec")}
    assert runner_default.cache == Cache("tbx://default/cache")

    runner_disabled = Runner(cache=None)
    assert runner_disabled.caches == {}
    assert runner_disabled.cache is None

    runner_named_only = Runner(caches={"scratch": "tbx://scratch/tmp"})
    assert runner_named_only.caches == {"scratch": Cache("tbx://scratch/tmp")}
    assert runner_named_only.cache is None

    runner_empty_named = Runner(caches={})
    assert runner_empty_named.caches == {}
    assert runner_empty_named.cache is None


def test_cache_config_validation_and_normalization() -> None:
    store = MemoryStore()
    loc_id = uuid4()

    runner_uri = Runner(cache="tbx://results/cache")
    assert runner_uri.caches == {"default": Cache("tbx://results/cache", codec="msgspec")}
    assert runner_uri.cache == Cache("tbx://results/cache")

    runner_root = Runner(cache="tbx://results")
    assert runner_root.caches == {"default": Cache("tbx://results")}

    runner_uuid = Runner(cache=loc_id)
    assert runner_uuid.caches == {"default": Cache(loc_id)}

    runner_store = Runner(cache=store)
    assert runner_store.caches == {"default": Cache(store)}

    cache_dir = Path("/tmp/tilebox-cache-validation-only")  # noqa: S108
    runner_path = Runner(cache=cache_dir)
    assert runner_path.caches == {"default": Cache(cache_dir)}
    assert not cache_dir.exists()

    runner_named = Runner(
        caches={
            "default": "tbx://results/cache",
            "scratch": Cache("tbx://scratch-bucket/tmp", codec="cloudpickle"),
            "custom": Cache(store, codec=_ReversingCodec()),
        }
    )
    assert set(runner_named.caches) == {"default", "scratch", "custom"}
    assert runner_named.caches["scratch"].target == "tbx://scratch-bucket/tmp"
    assert runner_named.caches["scratch"].codec == "cloudpickle"

    with pytest.raises(ValueError, match="not both"):
        Runner(cache="tbx://a", caches={"b": "tbx://b"})

    with pytest.raises(ValueError, match="'Scratch' and 'scratch' differ only by case"):
        Runner(caches={"Scratch": store, "scratch": store})

    with pytest.raises(ValueError, match="Invalid cache name"):
        Runner(caches={"bad/name": "tbx://results"})

    with pytest.raises(ValueError, match="Invalid cache name"):
        Runner(caches={"-bad": "tbx://results"})

    with pytest.raises(ValueError, match="Invalid cache name"):
        Runner(caches={"a" * 65: "tbx://results"})

    for bad_uri in (
        "results",
        "/var/cache/tilebox",
        "s3://results/cache",
        "tbx://bad slug/cache",
        "tbx://results/a/../b",
        "tbx://results/a//b",
        "tbx://results/a/./b",
        "tbx://results/a\\b",
        "tbx://results/a\x00b",
    ):
        with pytest.raises(ValueError, match=r"(?i)expected a"):
            Cache(bad_uri)

    with pytest.raises(ValueError, match="Nil"):
        Cache(UUID(int=0))

    with pytest.raises(TypeError, match="Invalid cache target"):
        Cache(123)  # ty: ignore[invalid-argument-type]

    with pytest.raises(ValueError, match="Unknown cache codec"):
        Cache("tbx://results", codec="pickle")  # ty: ignore[invalid-argument-type]

    with pytest.raises(TypeError, match="Invalid cache codec"):
        Cache("tbx://results", codec=object())  # ty: ignore[invalid-argument-type]

    with pytest.warns(DeprecationWarning, match="InMemoryCache"):
        legacy = InMemoryCache()
    with pytest.raises(TypeError, match="not supported in 'caches'"):
        Runner(caches={"default": legacy})  # ty: ignore[invalid-argument-type]


def test_path_cache_target_opens_lazily_as_local_store(tmp_path: Path) -> None:
    cache_dir = tmp_path / "nested" / "cache"
    job_id = _ulid_uuid(datetime(2026, 12, 3, 15, 30, tzinfo=UTC))
    runner = Runner(cache=cache_dir)
    sync_views, async_views, _ = _views_for_job(dict(runner.caches), job_id)

    assert not cache_dir.exists()

    sync_views["default"]["greeting"] = "hello"
    assert cache_dir.is_dir()
    assert asyncio.run(async_views["default"].get("greeting")) == "hello"

    raw_store = sync_views["default"].open_store()
    obstore.put(raw_store, "cube/0", b"raw-bytes")
    assert bytes(obstore.get(raw_store, "cube/0").bytes()) == b"raw-bytes"


def test_client_runner_rejects_conflicting_cache_args_before_networking(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tilebox.workflows.client.initialize_logging", MagicMock())
    with patch("tilebox.workflows.client.WorkflowTracer", return_value=NoopWorkflowTracer()):
        client = Client(url="http://127.0.0.1:1", token="tok")  # noqa: S106
    with patch.object(client, "clusters") as clusters:
        with pytest.raises(ValueError, match="not both"):
            client.runner(cache="tbx://a", caches={"b": "tbx://b"})
        clusters.assert_not_called()


def test_msgspec_codec_roundtrip_and_typed_get() -> None:
    cache = TestRunner().cache

    cache["raw"] = b"\x00\x01hello"
    cache["none_val"] = None
    cache["primitives"] = {"int": 42, "float": 3.5, "bool": True, "list": [1, "two", None]}
    cache["summary"] = _SceneSummary("S2A-01", 12, 0.15)

    assert cache["raw"] == b"\x00\x01hello"
    assert cache.get("raw", type=bytes) == b"\x00\x01hello"
    assert cache["none_val"] is None
    assert cache.get("none_val") is None
    assert cache.get("none_val", "fallback") is None
    assert cache["primitives"] == {"int": 42, "float": 3.5, "bool": True, "list": [1, "two", None]}
    assert cache["summary"] == {"scene_id": "S2A-01", "tiles": 12, "cloud_fraction": 0.15}

    decoded = assert_type(cache.get("summary", type=_SceneSummary), _SceneSummary)
    assert decoded == _SceneSummary("S2A-01", 12, 0.15)

    maybe = assert_type(cache.get("missing", None, type=_SceneSummary), _SceneSummary | None)
    assert maybe is None

    fallback = _SceneSummary("default", 0, 0.0)
    resolved = assert_type(cache.get("missing", fallback, type=_SceneSummary), _SceneSummary)
    assert resolved == fallback

    with pytest.raises(KeyError):
        cache["missing"]
    with pytest.raises(KeyError):
        cache.get("missing")
    with pytest.raises(KeyError):
        cache.get("missing", type=_SceneSummary)

    with pytest.raises(msgspec.ValidationError, match="bytes"):
        cache.get("raw", type=_SceneSummary)
    with pytest.raises(msgspec.ValidationError):
        cache.get("primitives", type=list[int])

    class Unserializable:
        pass

    with pytest.raises(TypeError):
        cache["bad"] = Unserializable()


def test_default_reader_rejects_cloudpickle_and_arbitrary_blobs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    job_id = _ulid_uuid(datetime(2026, 12, 3, 15, 30, tzinfo=UTC))
    store = LocalStore(tmp_path)
    monkeypatch.setitem(sys.modules, "cloudpickle", pickle)

    pickled_views, _, _ = _views_for_job({"default": Cache(store, codec="cloudpickle")}, job_id)
    msgspec_views, _, _ = _views_for_job({"default": Cache(store, codec="msgspec")}, job_id)

    pickled_views["default"]["obj"] = _SceneSummary("S2B", 4, 0.2)
    assert assert_type(pickled_views["default"].get("obj", type=_SceneSummary), _SceneSummary) == _SceneSummary(
        "S2B", 4, 0.2
    )
    pickled_views["default"]["nums"] = [1, 2, 3]
    # Codecs without loads_typed treat type= as a static hint and accept parameterized generics.
    assert pickled_views["default"].get("nums", type=list[int]) == [1, 2, 3]

    # Default msgspec reader must never execute or accept a cloudpickle blob.
    with pytest.raises(ValueError, match="codec 'msgspec'"):
        msgspec_views["default"]["obj"]

    # Reverse: cloudpickle reader must reject msgspec JSON blobs.
    msgspec_views["default"]["json_entry"] = {"a": 1}
    with pytest.raises(ValueError, match="codec 'cloudpickle'"):
        pickled_views["default"]["json_entry"]

    # Raw unframed bytes placed directly in entries/ must also be rejected.
    obstore.put(store, f"20261203/{job_id}/default/entries/rogue", pickle.dumps({"evil": True}))
    with pytest.raises(ValueError, match="codec 'msgspec'"):
        msgspec_views["default"]["rogue"]


def test_cloudpickle_fast_paths_raw_bytes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    job_id = _ulid_uuid(datetime(2026, 12, 3, 15, 30, tzinfo=UTC))
    store = LocalStore(tmp_path)
    # Even without cloudpickle installed, raw bytes bypass pickling completely.
    monkeypatch.setitem(sys.modules, "cloudpickle", None)

    pickled_views, _, _ = _views_for_job({"default": Cache(store, codec="cloudpickle")}, job_id)
    payload = b"\x00\x01\xffraster-bytes"
    pickled_views["default"]["tile.tif"] = payload
    assert pickled_views["default"].get("tile.tif", type=bytes) == payload

    raw_stored = bytes(obstore.get(store, f"20261203/{job_id}/default/entries/tile.tif").bytes())
    assert raw_stored == b"\x01B" + payload


def test_msgspec_codec_supports_workflow_and_asset_collection_types(tmp_path: Path) -> None:
    from tilebox.datasets.assets import AssetLocation, Band, MediaType  # noqa: PLC0415
    from tilebox.datasets.stac.v1.asset_pb import DataType, KnownAssetRole  # noqa: PLC0415
    from tilebox.datasets.stac.v1.authentication_pb import AuthenticationScheme  # noqa: PLC0415
    from tilebox.datasets.stac.v1.storage_pb import KnownStorageType, StorageScheme  # noqa: PLC0415
    from tilebox.query import TimeInterval  # noqa: PLC0415

    cache = TestRunner(cache=tmp_path).cache

    collection = AssetCollection.from_assets(
        [
            Asset(
                key="red",
                primary=AssetLocation(
                    href="s3://bucket/scene/B04.tif",
                    storage_schemes={"aws": StorageScheme(known_type=KnownStorageType.AWS_S3, region="eu-central-1")},
                    authentication_schemes={"s3": AuthenticationScheme(name="s3-creds")},
                ),
                media_type=MediaType.CLOUD_OPTIMIZED_GEOTIFF,
                roles=frozenset({KnownAssetRole.DATA}),
                bands=(Band(name="B04", data_type=DataType.UINT16),),
            )
        ]
    )
    interval = TimeInterval(datetime(2026, 3, 1, tzinfo=UTC), datetime(2026, 3, 2, tzinfo=UTC))

    cache["assets"] = [collection]
    cache["single_asset"] = collection["red"]
    cache["window"] = interval
    cache["path"] = Path("nested/output.tif")

    assert cache.get("assets", type=list[AssetCollection]) == [collection]
    assert cache.get("single_asset", type=Asset) == collection["red"]
    assert cache.get("window", type=TimeInterval) == interval
    assert cache.get("path", type=Path) == Path("nested/output.tif")

    # Task serialization also round-trips AssetCollection and Asset via the shared codec registry.
    task = _AssetTask(collections=[collection], band=collection["red"])
    restored = _AssetTask._deserialize(task._serialize())
    assert restored == task


def test_local_store_backend_recreates_removed_directory(tmp_path: Path) -> None:
    job_id = _ulid_uuid(datetime(2026, 12, 3, 15, 30, tzinfo=UTC))
    cache_dir = tmp_path / "cache-root"
    store = LocalStore(cache_dir, mkdir=True)
    cache_dir.rmdir()
    assert not cache_dir.exists()

    sync_views, _, _ = _views_for_job({"default": Cache(store)}, job_id)
    sync_views["default"]["k"] = "ok"
    assert cache_dir.is_dir()
    assert sync_views["default"]["k"] == "ok"


def test_cloudpickle_missing_dependency_error_message(monkeypatch: pytest.MonkeyPatch) -> None:
    job_id = _ulid_uuid(datetime(2026, 12, 3, 15, 30, tzinfo=UTC))
    store = MemoryStore()
    monkeypatch.setitem(sys.modules, "cloudpickle", None)

    sync_views, _, _ = _views_for_job({"default": Cache(store, codec="cloudpickle")}, job_id)
    with pytest.raises(ImportError, match="cloudpickle"):
        sync_views["default"]["x"] = {"a": 1}


def test_custom_codec_roundtrip_and_type_check(tmp_path: Path) -> None:
    job_id = _ulid_uuid(datetime(2026, 12, 3, 15, 30, tzinfo=UTC))
    store = LocalStore(tmp_path)
    sync_views, _, _ = _views_for_job({"default": Cache(store, codec=_ReversingCodec())}, job_id)
    cache = sync_views["default"]

    cache["payload"] = {"nums": [1, 2, 3]}
    raw = bytes(obstore.get(store, f"20261203/{job_id}/default/entries/payload").bytes())
    assert raw == msgspec.json.encode({"nums": [1, 2, 3]})[::-1]
    assert cache.get("payload", type=dict[str, list[int]]) == {"nums": [1, 2, 3]}
    with pytest.raises(msgspec.ValidationError):
        cache.get("payload", type=dict[str, list[str]])


def test_date_partitioned_key_layout_and_groups(tmp_path: Path) -> None:
    job_id = _ulid_uuid(datetime(2026, 12, 3, 15, 30, tzinfo=UTC))
    store = LocalStore(tmp_path)
    storage = InMemoryStorage(root=tmp_path)
    sync_views, _, _ = _views_for_job(
        {
            "default": Cache(store),
            "prefixed": Cache("tbx://bucket/team/cache"),
            "root": Cache("tbx://bucket"),
        },
        job_id,
        storage=storage,
    )
    cache = sync_views["default"]
    prefixed = sync_views["prefixed"]
    root = sync_views["root"]

    cache["top"] = {"kind": "exact"}
    scene = cache.group("scene")
    assert isinstance(scene, CacheGroup)
    assert not hasattr(scene, "open_store")
    scene["summary"] = {"tiles": 12}
    scene.group("sub")["leaf"] = 99
    prefixed["item"] = "ok"
    root["item"] = "at-root"

    # Physical paths on disk match [<uri-prefix>/]YYYYMMDD/<job-id>/<cache-name>/entries/...
    assert (tmp_path / "20261203" / str(job_id) / "default" / "entries" / "top").is_file()
    assert (tmp_path / "20261203" / str(job_id) / "default" / "entries" / "scene" / "summary").is_file()
    assert (
        tmp_path / "bucket" / "team" / "cache" / "20261203" / str(job_id) / "prefixed" / "entries" / "item"
    ).is_file()
    assert (tmp_path / "bucket" / "20261203" / str(job_id) / "root" / "entries" / "item").is_file()

    # Exact lookup vs group listing
    assert cache["top"] == {"kind": "exact"}
    assert cache["scene/summary"] == {"tiles": 12}
    assert "scene/summary" in cache
    assert "scene/missing" not in cache
    assert list(cache.keys()) == ["top"]
    assert list(cache.groups()) == ["scene"]
    assert dict(scene.items()) == {"summary": {"tiles": 12}}
    assert list(scene.groups()) == ["sub"]

    # Object-store backends allow a key and a subgroup with the exact same name without conflating them
    mem_views, _, _ = _views_for_job({"default": Cache(MemoryStore())}, job_id)
    mem_cache = mem_views["default"]
    mem_cache["scene"] = {"kind": "exact"}
    mem_cache.group("scene")["summary"] = {"tiles": 7}
    assert mem_cache["scene"] == {"kind": "exact"}
    assert mem_cache["scene/summary"] == {"tiles": 7}
    assert list(mem_cache.keys()) == ["scene"]
    assert list(mem_cache.groups()) == ["scene"]

    # LocalStore file-as-parent and directory-as-entry behave as missing, not GenericError
    assert "scene/summary/below_file" not in cache
    with pytest.raises(KeyError):
        _ = cache["scene/summary/below_file"]
    with pytest.raises(KeyError):
        del cache["scene/summary/below_file"]
    with pytest.raises(KeyError):
        del cache["scene"]
    assert list(cache.group("top/sub").keys()) == []
    assert list(cache.group("top/sub").groups()) == []

    del scene["summary"]
    assert "summary" not in scene
    with pytest.raises(KeyError):
        del scene["summary"]


def test_date_overflow_and_key_validation(tmp_path: Path) -> None:
    store = LocalStore(tmp_path)
    # Out-of-range non-ULID UUID falls back cleanly to 00000000 instead of overflowing
    overflow_id = UUID(int=(0xFFFFFFFFFFFF << 80) | 1)
    overflow_views, _, _ = _views_for_job({"default": Cache(store)}, overflow_id)
    overflow_views["default"]["k"] = 1
    assert (tmp_path / "00000000" / str(overflow_id) / "default" / "entries" / "k").is_file()

    # Key & group validation prevents path traversal
    cache = overflow_views["default"]
    for bad in ("", "/abs", "trail/", "a//b", "../escape", "a/./b", "a\\b", "a\x00b"):
        with pytest.raises(ValueError, match="cache key"):
            _ = cache[bad]
        with pytest.raises(ValueError, match="group name"):
            cache.group(bad)


def test_open_store_raw_isolation_local_and_memory(tmp_path: Path) -> None:
    job1 = _ulid_uuid(datetime(2026, 12, 3, 15, 30, tzinfo=UTC), rand_bits=1)
    job2 = _ulid_uuid(datetime(2026, 12, 3, 15, 30, tzinfo=UTC), rand_bits=2)

    # LocalStore: prefixed to .../raw, isolated from entries and other jobs, open_reader works
    local_registry = _CacheRegistry({"default": Cache(LocalStore(tmp_path))}, None)
    j1_sync, _ = local_registry.for_job(job1)
    j2_sync, _ = local_registry.for_job(job2)

    j1_sync["default"]["meta"] = {"v": 1}
    raw1 = j1_sync["default"].open_store()
    raw1_again = j1_sync["default"].open_store()
    assert raw1 is raw1_again

    obstore.put(raw1, "scene/weather.zarr/0.0", b"chunk-data")
    assert bytes(obstore.get(raw1, "scene/weather.zarr/0.0").bytes()) == b"chunk-data"
    assert obstore.open_reader(raw1, "scene/weather.zarr/0.0").read() == b"chunk-data"
    assert (
        tmp_path / "20261203" / str(job1) / "default" / "raw" / "scene" / "weather.zarr" / "0.0"
    ).read_bytes() == b"chunk-data"

    # Raw files never leak into entries listing; entries never leak into raw listing
    assert list(j1_sync["default"].keys()) == ["meta"]
    assert list(j1_sync["default"].groups()) == []
    assert [obj["path"] for batch in obstore.list(raw1) for obj in batch] == ["scene/weather.zarr/0.0"]

    obstore.delete(raw1, "scene/weather.zarr/0.0")
    assert not (tmp_path / "cache" / "20261203" / str(job1) / "default" / "raw" / "scene").exists()
    j1_sync["default"]["nested/key"] = 1
    del j1_sync["default"]["nested/key"]
    assert list(j1_sync["default"].groups()) == []

    # Job 2 sees neither Job 1's entries nor Job 1's raw objects
    assert "meta" not in j2_sync["default"]
    raw2 = j2_sync["default"].open_store()
    assert [obj["path"] for batch in obstore.list(raw2) for obj in batch] == []

    # MemoryStore: separate per-job raw MemoryStore shared within a job, isolated across jobs & entries
    mem_registry = _CacheRegistry({"default": Cache(MemoryStore())}, None)
    mj1, _ = mem_registry.for_job(job1)
    mj2, _ = mem_registry.for_job(job2)

    mj1["default"]["k"] = "v"
    mraw1 = mj1["default"].open_store()
    obstore.put(mraw1, "cube/0", b"mem-chunk")
    assert mj1["default"].open_store() is mraw1
    assert bytes(obstore.get(mj1["default"].open_store(), "cube/0").bytes()) == b"mem-chunk"
    assert list(mj1["default"].keys()) == ["k"]
    assert list(mj1["default"].groups()) == []
    assert [obj["path"] for batch in obstore.list(mj2["default"].open_store()) for obj in batch] == []


@pytest.mark.asyncio
async def test_memory_cache_evicts_entries_and_raw_together() -> None:
    registry = _CacheRegistry({"default": Cache(MemoryStore())}, None)
    jobs = [registry.for_job(uuid4()) for _ in range(33)]
    for sync, _ in jobs[:32]:
        view = sync["default"]
        view.group("nested")["value"] = 42
        obstore.put(view.open_store(), "chunk", b"data")

    # An async entry read protects job 0; opening job 32 evicts job 1 instead.
    assert await jobs[0][1]["default"].get("nested/value") == 42
    await jobs[32][1]["default"].open_store()
    assert bytes(obstore.get(jobs[0][0]["default"].open_store(), "chunk").bytes()) == b"data"
    evicted = jobs[1][0]["default"]
    assert "nested/value" not in evicted
    with pytest.raises(FileNotFoundError):
        obstore.get(evicted.open_store(), "chunk")


@pytest.mark.asyncio
async def test_sync_and_async_cache_parity(tmp_path: Path) -> None:
    ctx = TestRunner(cache=tmp_path).context()
    sync_cache = ctx.cache
    async_cache = ctx.aio.cache

    assert isinstance(async_cache, AsyncCacheView)
    assert isinstance(async_cache.group("scene"), AsyncCacheGroup)
    assert not hasattr(async_cache.group("scene"), "open_store")

    await async_cache.set("root_key", {"count": 3})
    await async_cache.group("scene").set("summary", _SceneSummary("S2", 5, 0.1))

    assert sync_cache["root_key"] == {"count": 3}
    assert await async_cache.contains("scene/summary")
    assert not await async_cache.contains("scene/missing")
    assert await async_cache.get("scene/summary", type=_SceneSummary) == _SceneSummary("S2", 5, 0.1)
    assert await async_cache.get("scene/missing", None, type=_SceneSummary) is None
    with pytest.raises(KeyError):
        await async_cache.get("scene/missing")

    keys = [k async for k in async_cache]
    assert keys == [k async for k in async_cache.keys()]  # noqa: SIM118
    groups = [g async for g in async_cache.groups()]
    items = [item async for item in async_cache.group("scene").items()]
    assert keys == ["root_key"]
    assert groups == ["scene"]
    assert items == [("summary", {"scene_id": "S2", "tiles": 5, "cloud_fraction": 0.1})]

    # Sync and async open_store return the exact same job-scoped raw store
    raw_async = await async_cache.open_store()
    assert raw_async is sync_cache.open_store()
    await obstore.put_async(raw_async, "tile.bin", b"async-raw")
    assert bytes(obstore.get(sync_cache.open_store(), "tile.bin").bytes()) == b"async-raw"

    await async_cache.delete("root_key")
    assert "root_key" not in sync_cache
    with pytest.raises(KeyError):
        await async_cache.delete("root_key")
    with pytest.raises(KeyError):
        await async_cache.delete("scene")
    assert [k async for k in async_cache.group("scene/summary/sub").keys()] == []  # noqa: SIM118
    assert [g async for g in async_cache.group("scene/summary/sub").groups()] == []


def test_non_missing_backend_errors_propagate() -> None:
    job_id = _ulid_uuid(datetime(2026, 12, 3, 15, 30, tzinfo=UTC))
    sync_views, async_views, _ = _views_for_job({"default": Cache(MemoryStore())}, job_id)
    cache = sync_views["default"]
    acache = async_views["default"]

    for error in (PermissionError("denied"), GenericError("500 internal")):
        with patch("obstore.get", side_effect=error), pytest.raises(type(error)):
            _ = cache["k"]
        with patch("obstore.head", side_effect=error), pytest.raises(type(error)):
            _ = "k" in cache
        with patch("obstore.delete", side_effect=error), pytest.raises(type(error)):
            del cache["k"]
        with patch("obstore.get_async", side_effect=error), pytest.raises(type(error)):
            asyncio.run(acache.get("k"))
        with patch("obstore.head_async", side_effect=error), pytest.raises(type(error)):
            asyncio.run(acache.contains("k"))
        with patch("obstore.delete_async", side_effect=error), pytest.raises(type(error)):
            asyncio.run(acache.delete("k"))


def test_named_only_and_unconfigured_cache_errors() -> None:
    # No caches configured
    ctx_empty = TestRunner(cache=None).context()
    with pytest.raises(NoCacheError, match="No cache configured"):
        _ = ctx_empty.cache
    with pytest.raises(NoCacheError, match="No cache configured"):
        _ = ctx_empty.aio.cache
    with pytest.raises(KeyError):
        _ = ctx_empty.caches["default"]

    # Named-only caches: context.cache must NOT silently pick the first key
    ctx_named = TestRunner(caches={"scratch": MemoryStore()}).context()
    ctx_named.caches["scratch"]["k"] = 123
    assert ctx_named.caches["scratch"]["k"] == 123
    with pytest.raises(NoCacheError, match="'scratch'"):
        _ = ctx_named.cache
    with pytest.raises(NoCacheError, match="'scratch'"):
        _ = ctx_named.aio.cache


def _make_fake_s3_handler(
    objects: dict[str, bytes], auth_headers: list[tuple[str, str, str]], lock: threading.Lock
) -> type[BaseHTTPRequestHandler]:
    class FakeS3Handler(BaseHTTPRequestHandler):
        def do_PUT(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            with lock:
                objects[self.path] = body
                auth_headers.append(("PUT", self.path, self.headers.get("Authorization", "")))
            self.send_response(200)
            self.send_header("ETag", '"etag1"')
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            with lock:
                auth_headers.append(("GET", self.path, self.headers.get("Authorization", "")))
                body = objects.get(self.path)
            if body is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_HEAD(self) -> None:
            with lock:
                auth_headers.append(("HEAD", self.path, self.headers.get("Authorization", "")))
                body = objects.get(self.path)
            self.send_response(404 if body is None else 200)
            self.send_header("Content-Length", "0" if body is None else str(len(body)))
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

    return FakeS3Handler


def _make_fake_session_api_handler(
    location_id: UUID,
    s3_port_holder: list[int],
    session_calls: list[tuple[access_pb.CreateStorageAccessSessionRequest, str | None]],
    lock: threading.Lock,
) -> type[BaseHTTPRequestHandler]:
    class FakeAPIHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_req = self.rfile.read(length)
            if self.headers.get("Content-Encoding") == "gzip":
                raw_req = gzip.decompress(raw_req)
            req = access_pb.CreateStorageAccessSessionRequest.from_binary(raw_req)
            with lock:
                call_idx = len(session_calls)
                session_calls.append((req, self.headers.get("authorization")))
            if call_idx == 0:
                access_key = "ak-initial"
                expiry = datetime.now(UTC) - timedelta(seconds=1)
            else:
                access_key = "ak-renewed"
                expiry = datetime.now(UTC) + timedelta(hours=1)
            resp = access_pb.StorageAccessSession(
                storage_location_id=must_uuid_to_uuid_message(location_id),
                expires_at=datetime_to_timestamp(expiry),
                s3=access_pb.StorageS3Connection(
                    endpoint=f"http://127.0.0.1:{s3_port_holder[0]}",
                    bucket="cache-bucket",
                    region="us-east-1",
                    force_path_style=True,
                    access_key_id=access_key,
                    secret_access_key="secret",  # noqa: S106
                    session_token="tok",  # noqa: S106
                    credential_mode=access_pb.StorageCredentialMode.TILEBOX_MANAGED,
                ),
            )
            payload = resp.to_binary()
            self.send_response(200)
            self.send_header("Content-Type", "application/proto")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

    return FakeAPIHandler


def test_storage_location_lazy_open_write_access_renewal_and_worker_server(  # noqa: PLR0915
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify end-to-end storage location cache through WorkerServer:
    - zero RPCs at Runner construction
    - lazy single CreateStorageAccessSession(write=True) across concurrent tasks
    - runner-bound credentials (ignoring modified env vars)
    - both entries and prefixed open_store() hit real S3 HTTP paths and share credential renewal
    """
    s3_objects: dict[str, bytes] = {}
    s3_auth_headers: list[tuple[str, str, str]] = []
    location_id = uuid4()
    session_calls: list[tuple[access_pb.CreateStorageAccessSessionRequest, str | None]] = []
    s3_port_holder: list[int] = []

    barrier = threading.Barrier(2)

    class WriteTask(Task):
        label: str

        def execute(self, context: ExecutionContext) -> None:
            barrier.wait(timeout=5)
            context.cache[self.label] = {"from": self.label}
            raw_store = context.cache.open_store()
            assert isinstance(raw_store, S3Store)
            obstore.put(raw_store, f"{self.label}.bin", self.label.encode())

    class ReadAfterRenewalTask(Task):
        def execute(self, context: ExecutionContext) -> None:
            assert context.cache["a"] == {"from": "a"}
            assert context.cache["b"] == {"from": "b"}
            raw_store = context.cache.open_store()
            assert bytes(obstore.get(raw_store, "a.bin").bytes()) == b"a"

    # Standalone Runner construction performs zero RPCs
    runner = Runner(tasks=[WriteTask, ReadAfterRenewalTask], cache="tbx://results/cache")
    assert session_calls == []

    monkeypatch.setenv("TILEBOX_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("TILEBOX_RUNTIME_TOKEN", "rt-token")
    monkeypatch.setenv("TILEBOX_API_KEY", "wrong-env-key")
    monkeypatch.setenv("TILEBOX_API_URL", "http://wrong.invalid")

    def http1_client(**kwargs: Any) -> Client:
        return Client(**kwargs, transport="http1")

    s3_handler = _make_fake_s3_handler(s3_objects, s3_auth_headers, threading.Lock())
    api_handler = _make_fake_session_api_handler(location_id, s3_port_holder, session_calls, threading.Lock())

    with (
        ThreadingHTTPServer(("127.0.0.1", 0), s3_handler) as s3_server,
        ThreadingHTTPServer(("127.0.0.1", 0), api_handler) as api_server,
        patch("tilebox.workflows.client.WorkflowTracer", return_value=NoopWorkflowTracer()),
        patch("tilebox.workflows.runner.worker_service.initialize_logging"),
        patch("tilebox.workflows.runner.worker_service.Client", side_effect=http1_client),
    ):
        s3_port_holder.append(s3_server.server_port)
        s3_thread = Thread(target=s3_server.serve_forever)
        api_thread = Thread(target=api_server.serve_forever)
        s3_thread.start()
        api_thread.start()

        server = WorkerServer(runner, "127.0.0.1:0")
        headers = {"authorization": "Bearer rt-token"}
        try:
            server.start()
            stub = WorkerServiceClientSync(f"http://127.0.0.1:{server._port}", timeout_ms=5000)
            stub.initialize_worker(
                worker_pb.InitializeRunnerRequest(
                    runner_id=must_uuid_to_uuid_message(uuid4()),
                    api_connection=worker_pb.TileboxAPIConnection(
                        url=f"http://127.0.0.1:{api_server.server_port}",
                        token="worker-secret-token",  # noqa: S106
                    ),
                ),
                headers=headers,
            )
            # Still zero session RPCs until a task actually touches the cache
            assert session_calls == []

            job = _make_job()
            with ThreadPoolExecutor(max_workers=2) as pool:
                futs = [
                    pool.submit(stub.execute_task, _task_message(WriteTask(lbl), job), headers=headers)
                    for lbl in ("a", "b")
                ]
                results = [f.result() for f in futs]
            assert [r.failed_task for r in results] == [None, None]
            assert all(r.computed_task is not None for r in results)

            # Second task reads entries and raw objects, exercising renewed credentials
            read_res = stub.execute_task(_task_message(ReadAfterRenewalTask(), job), headers=headers)
            assert read_res.failed_task is None
            assert read_res.computed_task is not None

            stub.shutdown_worker(Empty(), headers=headers)
            stub.close()
            server.wait()
        finally:
            s3_server.shutdown()
            api_server.shutdown()
            s3_thread.join()
            api_thread.join()

    # Initial open used slug="results", READ_WRITE, and runner's token; renewal used location_id UUID.
    assert len(session_calls) == 2
    first_req, first_auth = session_calls[0]
    assert first_req.slug == "results"
    assert first_req.access == access_pb.StorageAccessPermission.READ_WRITE
    assert first_auth == "Bearer worker-secret-token"

    renew_req, renew_auth = session_calls[1]
    assert renew_req.id == must_uuid_to_uuid_message(location_id)
    assert renew_req.access == access_pb.StorageAccessPermission.READ_WRITE
    assert renew_auth == "Bearer worker-secret-token"

    # Exact date-partitioned S3 object paths for entries and prefixed raw store
    assert f"/cache-bucket/cache/20261203/{job.id}/default/entries/a" in s3_objects
    assert f"/cache-bucket/cache/20261203/{job.id}/default/entries/b" in s3_objects
    assert s3_objects[f"/cache-bucket/cache/20261203/{job.id}/default/raw/a.bin"] == b"a"
    assert s3_objects[f"/cache-bucket/cache/20261203/{job.id}/default/raw/b.bin"] == b"b"

    # Renewed credentials appeared on the wire
    assert any("Credential=ak-renewed/" in auth for _, _, auth in s3_auth_headers)


def test_deprecated_legacy_caches_warn_and_keep_working(tmp_path: Path) -> None:
    with pytest.warns(DeprecationWarning, match="InMemoryCache"):
        mem = InMemoryCache()
    with pytest.warns(DeprecationWarning, match="ObstoreCache"):
        ObstoreCache(MemoryStore())
    with pytest.warns(DeprecationWarning, match="LocalFileSystemCache"):
        LocalFileSystemCache(tmp_path)
    with pytest.warns(DeprecationWarning, match="NoCache"):
        NoCache()

    class LegacyTask(Task):
        def execute(self, context: ExecutionContext) -> None:
            with pytest.warns(DeprecationWarning, match="job_cache is deprecated"):
                context.job_cache["legacy"] = b"ok"

    with pytest.warns(DeprecationWarning, match="InMemoryCache"):
        runner = Runner(tasks=[LegacyTask], cache=mem)

    executor = TaskExecutor(
        runner,
        mem,
        NoopWorkflowTracer(),
        MagicMock(),
        MagicMock(),
        "default",
        MagicMock(),
    )
    job = _make_job()
    task = TaskData(uuid4(), TaskIdentifier("LegacyTask", "v0.0"), input=LegacyTask()._serialize(), job=job)
    result = executor.execute_task(task)
    assert isinstance(result, ComputedTask)
    assert result.id == task.id
    assert mem.group(str(job.id))["legacy"] == b"ok"


@pytest.mark.asyncio
async def test_shared_credential_state_handles_async_provider() -> None:
    calls = 0

    async def provider() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {
            "access_key_id": f"key-{calls}",
            "secret_access_key": "secret",
            "token": f"tok-{calls}",
            "expires_at": datetime.now(UTC) + timedelta(hours=1),
        }

    shared = SharedCredentialState(provider)
    entries_cb = shared.for_store()
    raw_cb = shared.for_store()

    cancelled = asyncio.create_task(entries_cb())
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled

    # Both stores request a grant before either has received one.
    first, second = await asyncio.wait_for(asyncio.gather(entries_cb(), raw_cb()), timeout=2)
    assert first["access_key_id"] == "key-1"
    assert second == first
    assert calls == 1

    # When the first store asks again (refresh triggered), provider is called once and shared with the second store.
    refreshed = await entries_cb()
    assert refreshed["access_key_id"] == "key-2"
    assert calls == 2
    assert raw_cb() == refreshed
    assert calls == 2


def test_msgspec_typed_get_supports_non_type_typing_forms() -> None:
    class MetaDict(TypedDict):
        mode: Literal["fast", "accurate"]
        count: int

    cache = TestRunner().cache

    cache["meta"] = {"mode": "fast", "count": 3}
    cache["raw"] = b"abc"
    cache["flag"] = True

    assert cache.get("meta", type=MetaDict) == {"mode": "fast", "count": 3}
    assert cache.get("raw", type=Annotated[bytes, "tag"]) == b"abc"
    with pytest.raises(msgspec.ValidationError):
        cache.get("raw", type=Annotated[bytes, msgspec.Meta(min_length=4)])
    assert cache.get("flag", type=bool | str) is True
    with pytest.raises(msgspec.ValidationError):
        cache.get("flag", type=int)


def test_runner_cache_property_readonly_connect_no_double_warn_and_executor_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = Runner(cache=MemoryStore())
    with pytest.raises(AttributeError):
        runner.cache = None  # ty: ignore[invalid-assignment]

    # Direct TaskExecutor uses runner.caches without needing cache_registry passed explicitly.
    class WriteTask(Task):
        def execute(self, context: ExecutionContext) -> None:
            context.cache["direct"] = "yes"

    runner.register(WriteTask)
    executor = TaskExecutor(runner, None, NoopWorkflowTracer(), MagicMock(), MagicMock(), "default", MagicMock())
    job = _make_job()
    task = TaskData(uuid4(), TaskIdentifier("WriteTask", "v0.0"), input=WriteTask()._serialize(), job=job)
    res = executor.execute_task(task)
    assert isinstance(res, ComputedTask)
    assert executor.cache_registry.for_job(job.id)[0]["default"]["direct"] == "yes"

    # Runner(cache=legacy).connect_to(client) warns once at Runner creation, not again in connect_to.
    monkeypatch.setattr("tilebox.workflows.client.initialize_logging", MagicMock())
    with pytest.warns(DeprecationWarning, match="InMemoryCache"):
        legacy = InMemoryCache()
    with pytest.warns(DeprecationWarning, match="InMemoryCache"):
        legacy_runner = Runner(cache=legacy)
    with patch("tilebox.workflows.client.WorkflowTracer", return_value=NoopWorkflowTracer()):
        client = Client(url="http://127.0.0.1:1", token="tok")  # noqa: S106
    with patch.object(client, "clusters"):
        # pytest runs with -Werror; a second DeprecationWarning here would fail the test.
        connected = legacy_runner.connect_to(client)
        assert connected._executor.cache is legacy
