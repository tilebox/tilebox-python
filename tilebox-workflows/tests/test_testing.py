from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, assert_type
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from obstore.store import MemoryStore

from tilebox.datasets.assets import Asset
from tilebox.datasets.data.datasets import DatasetKind
from tilebox.errors import NotFoundError
from tilebox.workflows import Cache, ExecutionContext, Runner, Task
from tilebox.workflows.cache import NoCacheError
from tilebox.workflows.data import JobState, ProgressIndicator, RunnerContext, TaskState
from tilebox.workflows.testing import (
    DatasetFind,
    DatasetIngest,
    DatasetQuery,
    InMemoryDatasets,
    InMemoryJobClient,
    InMemoryStorage,
    LogEntry,
    SubmittedTask,
    TaskResult,
    TestRunner,
)


class LeafTask(Task):
    label: str
    value: int

    def execute(self, context: ExecutionContext) -> None:
        context.display = f"leaf:{self.label}"
        context.cache[self.label] = self.value
        context.progress("items").add(1)
        context.progress("items").done(1)
        context.logger.info("computed leaf", label=self.label, value=self.value)


class AsyncLeafTask(Task):
    label: str
    value: int

    async def execute(self, context: ExecutionContext) -> None:
        await asyncio.sleep(0)
        await context.aio.cache.set(self.label, self.value)
        await context.aio.storage["results"].write_bytes(f"{context.job_id}/{self.label}.txt", str(self.value).encode())
        context.logger.info("async leaf done", label=self.label)


class ParentTask(Task):
    count: int

    def execute(self, context: ExecutionContext) -> None:
        context.progress("items").add(self.count)
        leaves = context.submit_subtasks(
            [LeafTask(label=f"k{i}", value=i + 1) for i in range(self.count)],
            cluster="workers",
            max_retries=1,
        )
        context.submit_subtask(SumTask(keys=[f"k{i}" for i in range(self.count)]), depends_on=leaves)


class SumTask(Task):
    keys: list[str]

    def execute(self, context: ExecutionContext) -> None:
        total = sum(context.cache.get(key, type=int) for key in self.keys)
        context.cache["total"] = total
        context.storage["results"].write_bytes(f"{context.job_id}/total.txt", str(total).encode())


class FibonacciTask(Task):
    n: int

    async def execute(self, context: ExecutionContext) -> None:
        await asyncio.sleep(0)
        key = f"fib_{self.n}"
        if await context.aio.cache.contains(key):
            return
        if self.n <= 2:
            await context.aio.cache.set(key, 1)
            return
        left = context.submit_subtask(FibonacciTask(self.n - 1))
        right = context.submit_subtask(FibonacciTask(self.n - 2))
        context.submit_subtask(SumFibTask(self.n), depends_on=[left, right])


class SumFibTask(Task):
    n: int

    def execute(self, context: ExecutionContext) -> None:
        a = context.cache.get(f"fib_{self.n - 1}", type=int)
        b = context.cache.get(f"fib_{self.n - 2}", type=int)
        context.cache[f"fib_{self.n}"] = a + b


class FailingTask(Task):
    message: str = "boom"

    def execute(self, context: ExecutionContext) -> None:
        context.progress("steps").add(1)
        context.display = "failed-display"
        context.logger.error("task failing", reason=self.message)
        context.submit_subtask(LeafTask(label="should-be-discarded", value=999))
        raise ValueError(self.message)


class SucceedingTask(Task):
    marker: str = "ok"

    def execute(self, context: ExecutionContext) -> None:
        context.cache[self.marker] = True


class OptionalSubtasks(Task):
    failing_optional: bool

    def execute(self, context: ExecutionContext) -> None:
        first = context.submit_subtask(FailingTask("optional failure"), optional=self.failing_optional)
        second = context.submit_subtask(SucceedingTask("after_first"), depends_on=[first])
        context.submit_subtask(SucceedingTask("transitive_after_second"), depends_on=[second])


class OptionalSubbranch(Task):
    def execute(self, context: ExecutionContext) -> None:
        branch = context.submit_subtask(OptionalSubtasks(failing_optional=False), optional=True)
        context.submit_subtask(SucceedingTask("after_branch"), depends_on=[branch])


class FlakyTask(Task):
    fail_times: int

    def execute(self, context: ExecutionContext) -> None:
        attempts = context.cache.get("attempts", 0, type=int) + 1
        context.cache["attempts"] = attempts
        context.logger.warning("attempt", number=attempts)
        if attempts <= self.fail_times:
            raise RuntimeError(f"transient failure #{attempts}")
        context.cache["succeeded_on"] = attempts


class RetryParentTask(Task):
    fail_times: int
    max_retries: int

    def execute(self, context: ExecutionContext) -> None:
        context.submit_subtask(FlakyTask(fail_times=self.fail_times), max_retries=self.max_retries)


class InfiniteLoopTask(Task):
    depth: int = 0

    def execute(self, context: ExecutionContext) -> None:
        context.submit_subtask(InfiniteLoopTask(depth=self.depth + 1))


class UnserializableTask(Task):
    bad: Any

    def execute(self, context: ExecutionContext) -> None:
        pass


class SubmitsUnserializableTask(Task):
    def execute(self, context: ExecutionContext) -> None:
        context.submit_subtask(UnserializableTask(bad=object()))


def test_run_task_sync_captures_result_logs_progress_display_and_subtasks(caplog: pytest.LogCaptureFixture) -> None:
    test_runner = TestRunner()

    with caplog.at_level(logging.INFO, logger="tilebox.workflows.tasks"):
        result = test_runner.run_task(LeafTask(label="alpha", value=42))

    assert_type(result, TaskResult[LeafTask])
    assert result.state == TaskState.COMPUTED
    assert result.task == LeafTask(label="alpha", value=42)
    assert result.display == "leaf:alpha"
    assert result.attempts == 1
    assert result.error is None
    assert result.subtasks == ()
    assert result.progress == (ProgressIndicator(label="items", total=1, done=1),)
    assert result.logs == (
        LogEntry(level=logging.INFO, message="computed leaf", attributes={"label": "alpha", "value": 42}),
    )
    assert any(record.getMessage() == "computed leaf" for record in caplog.records)
    assert test_runner.cache.get("alpha", type=int) == 42


def test_run_task_subtasks_are_recorded_without_executing_them() -> None:
    test_runner = TestRunner()
    result = test_runner.run_task(ParentTask(count=2))

    assert result.state == TaskState.COMPUTED
    assert result.subtasks == (
        SubmittedTask(
            task=LeafTask(label="k0", value=1), depends_on=(), cluster="workers", max_retries=1, optional=False
        ),
        SubmittedTask(
            task=LeafTask(label="k1", value=2), depends_on=(), cluster="workers", max_retries=1, optional=False
        ),
        SubmittedTask(task=SumTask(keys=["k0", "k1"]), depends_on=(0, 1), cluster=None, max_retries=0, optional=False),
    )
    assert "k0" not in test_runner.cache
    assert "total" not in test_runner.cache


@pytest.mark.asyncio
async def test_run_task_async_inside_running_event_loop_shares_cache_and_storage() -> None:
    test_runner = TestRunner()
    result = test_runner.run_task(AsyncLeafTask(label="beta", value=7))

    assert result.state == TaskState.COMPUTED
    assert test_runner.cache.get("beta", type=int) == 7
    assert test_runner.storage["results"].read_bytes(f"{test_runner.job_id}/beta.txt") == b"7"
    assert test_runner.storage.read_bytes(f"tbx://results/{test_runner.job_id}/beta.txt") == b"7"
    assert result.logs == (LogEntry(level=logging.INFO, message="async leaf done", attributes={"label": "beta"}),)


def test_run_task_raises_by_default_and_captures_when_raise_on_failure_false() -> None:
    test_runner = TestRunner()

    with pytest.raises(ValueError, match="boom"):
        test_runner.run_task(FailingTask("boom"))

    failed = test_runner.run_task(FailingTask("soft boom"), raise_on_failure=False)
    assert failed.state == TaskState.FAILED
    assert isinstance(failed.error, ValueError)
    assert str(failed.error) == "soft boom"
    assert failed.subtasks == ()  # subtasks submitted before raising are discarded
    assert failed.display == "failed-display"
    assert failed.progress == (ProgressIndicator(label="steps", total=1, done=0),)
    assert len(failed.logs) == 1
    assert failed.logs[0].level == logging.ERROR
    assert failed.logs[0].attributes == {"reason": "soft boom"}


def test_run_task_catches_non_serializable_inputs_and_subtasks() -> None:
    test_runner = TestRunner()

    with pytest.raises(TypeError):
        test_runner.run_task(UnserializableTask(bad=object()))

    with pytest.raises(TypeError):
        test_runner.run_task(SubmitsUnserializableTask())


def test_run_job_drains_dag_and_isolates_caches_per_job() -> None:
    test_runner = TestRunner()

    first = test_runner.run_job(ParentTask(count=3))
    second = test_runner.run_job(ParentTask(count=2))

    assert first.job_id != second.job_id
    assert first.state == JobState.COMPLETED
    assert second.state == JobState.COMPLETED

    assert [type(r.task) for r in first.tasks] == [ParentTask, LeafTask, LeafTask, LeafTask, SumTask]
    assert first.cache.get("total", type=int) == 6
    assert second.cache.get("total", type=int) == 3
    assert "k2" in first.cache
    assert "k2" not in second.cache

    assert test_runner.storage["results"].read_bytes(f"{first.job_id}/total.txt") == b"6"
    assert test_runner.storage.read_bytes(f"tbx://results/{second.job_id}/total.txt") == b"3"
    assert first.progress == (ProgressIndicator(label="items", total=6, done=3),)

    leaves = first.get_tasks(LeafTask)
    assert_type(leaves, tuple[TaskResult[LeafTask], ...])
    assert [r.task.label for r in leaves] == ["k0", "k1", "k2"]


def test_run_job_handles_recursive_subtree_dependencies() -> None:
    test_runner = TestRunner()
    result = test_runner.run_job(FibonacciTask(7))

    assert result.state == JobState.COMPLETED
    assert [result.cache.get(f"fib_{i}", type=int) for i in range(1, 8)] == [1, 1, 2, 3, 5, 8, 13]
    assert len(result.get_tasks(SumFibTask, state=TaskState.COMPUTED)) == 5


def test_run_job_optional_subtask_and_optional_subbranch_semantics() -> None:
    test_runner = TestRunner()

    # Optional subtask fails -> dependent still runs
    direct = test_runner.run_job(OptionalSubtasks(failing_optional=True))
    assert direct.state == JobState.COMPLETED
    assert len(direct.get_tasks(state=TaskState.COMPUTED)) == 3
    failed_opt = direct.get_tasks(state=TaskState.FAILED_OPTIONAL)
    assert len(failed_opt) == 1
    assert isinstance(failed_opt[0].error, ValueError)
    assert direct.get_tasks(state=TaskState.SKIPPED) == ()
    assert direct.cache.get("after_first", type=bool) is True
    assert direct.cache.get("transitive_after_second", type=bool) is True

    # Mandatory failure inside an optional subbranch -> transitive dependents in branch skipped,
    # outer sibling depending on optional branch still runs
    branch = test_runner.run_job(OptionalSubbranch())
    assert branch.state == JobState.COMPLETED
    assert len(branch.get_tasks(state=TaskState.COMPUTED)) == 3
    assert len(branch.get_tasks(FailingTask, state=TaskState.FAILED_OPTIONAL)) == 1
    skipped = branch.get_tasks(state=TaskState.SKIPPED)
    assert [r.task.marker for r in skipped if isinstance(r.task, SucceedingTask)] == [
        "after_first",
        "transitive_after_second",
    ]
    assert all(r.attempts == 0 for r in skipped)
    assert "after_first" not in branch.cache
    assert branch.cache.get("after_branch", type=bool) is True


def test_run_job_mandatory_failure_with_raise_on_failure_false_and_multiple_roots() -> None:
    test_runner = TestRunner()

    with pytest.raises(ValueError, match="optional failure"):
        test_runner.run_job(OptionalSubtasks(failing_optional=False))

    result = test_runner.run_job(
        [OptionalSubtasks(failing_optional=False), LeafTask("never", 1)], raise_on_failure=False
    )
    assert result.state == JobState.FAILED
    assert len(result.get_tasks(state=TaskState.FAILED)) == 1
    assert len(result.get_tasks(state={TaskState.FAILED, TaskState.FAILED_OPTIONAL})) == 1
    skipped_types = [type(r.task) for r in result.get_tasks(state=TaskState.SKIPPED)]
    assert skipped_types == [SucceedingTask, SucceedingTask, LeafTask]
    assert "never" not in result.cache


def test_run_job_retries_and_max_tasks_guard() -> None:
    test_runner = TestRunner()

    succeeded = test_runner.run_job(RetryParentTask(fail_times=2, max_retries=2))
    assert succeeded.state == JobState.COMPLETED
    flaky_runs = succeeded.get_tasks(FlakyTask)
    assert len(flaky_runs) == 1
    assert flaky_runs[0].attempts == 3
    assert len(flaky_runs[0].logs) == 3
    assert succeeded.cache.get("succeeded_on", type=int) == 3

    with pytest.raises(RuntimeError, match="transient failure #2"):
        test_runner.run_job(RetryParentTask(fail_times=2, max_retries=1))

    with pytest.raises(RuntimeError, match="Exceeded max_tasks limit"):
        test_runner.run_job(InfiniteLoopTask(), max_tasks=5)


def test_runner_tasks_registration_validation() -> None:
    prod_runner = Runner(tasks=[ParentTask, LeafTask])
    assert prod_runner.tasks == (ParentTask, LeafTask)

    test_runner = TestRunner(tasks=prod_runner.tasks)
    assert test_runner.run_task(LeafTask("ok", 1)).state == TaskState.COMPUTED

    # ParentTask submits SumTask which is missing from prod_runner.tasks
    with pytest.raises(ValueError, match=r"SumTask.*not registered"):
        test_runner.run_task(ParentTask(count=1))

    with pytest.raises(ValueError, match=r"SumTask.*not registered"):
        test_runner.run_job(SumTask(keys=[]))

    class NonExecutableTask(Task):
        x: int

    with pytest.raises(ValueError, match="not executable"):
        TestRunner().run_task(NonExecutableTask(x=1))

    # Invalid root sequence fails upfront before executing earlier roots
    bad_runner = TestRunner()
    with pytest.raises(TypeError, match="Expected every root task to be a Task"):
        bad_runner.run_job([LeafTask("should-not-run", 1), "not-a-task"])  # ty: ignore[invalid-argument-type]
    assert "should-not-run" not in bad_runner.cache


def test_local_folder_storage_and_cache(tmp_path: Path) -> None:
    storage_dir = tmp_path / "storage"
    cache_dir = tmp_path / "cache"
    inputs_dir = tmp_path / "inputs"
    inputs_dir.mkdir()
    (inputs_dir / "input.bin").write_bytes(b"hello-from-disk")

    # Root folder storage + folder cache
    runner_from_dirs = TestRunner(storage=storage_dir, cache=cache_dir)
    assert not runner_from_dirs.storage.exists("tbx://never-touched/missing.txt")
    assert runner_from_dirs.storage.list_keys("tbx://never-touched") == []
    assert not (storage_dir / "never-touched").exists()
    assert runner_from_dirs.storage.opened == ()

    job = runner_from_dirs.run_job(AsyncLeafTask(label="persisted", value=123))
    output_key = f"{job.job_id}/persisted.txt"
    assert (storage_dir / "results" / output_key).read_bytes() == b"123"
    opened_before_check = runner_from_dirs.storage.opened
    assert runner_from_dirs.storage.exists(f"tbx://results/{output_key}")
    assert not runner_from_dirs.storage.exists(f"tbx://results/{output_key}/nested")
    assert runner_from_dirs.storage.list_keys("tbx://results") == [output_key]
    assert runner_from_dirs.storage.list_keys(f"tbx://results/{job.job_id}") == [output_key]
    assert runner_from_dirs.storage.opened == opened_before_check
    assert job.cache.get("persisted", type=int) == 123
    assert any(cache_dir.rglob("*"))

    # Per-location mix: LocalStore / Path for inputs + MemoryStore for results
    mixed = TestRunner(storage={"inputs": inputs_dir, "results": MemoryStore()})
    assert mixed.storage.opened == ()
    assert mixed.storage["inputs"].read_bytes("input.bin") == b"hello-from-disk"
    uri = mixed.storage["results"].write_bytes("out.bin", b"in-ram")
    assert uri == "tbx://results/out.bin"
    assert mixed.storage.read_bytes(uri) == b"in-ram"
    assert mixed.storage.opened == (("inputs", False), ("results", True))
    assert mixed.storage.exists(uri)
    assert not mixed.storage.exists("tbx://results/missing.bin")
    assert mixed.storage.list_keys("tbx://results") == ["out.bin"]


def test_cache_disabled_and_named_caches() -> None:
    no_cache = TestRunner(cache=None)
    with pytest.raises(NoCacheError):
        _ = no_cache.cache
    job = no_cache.run_job(SucceedingTask("x"), raise_on_failure=False)
    assert job.state == JobState.FAILED
    assert isinstance(job.get_tasks(state=TaskState.FAILED)[0].error, NoCacheError)
    with pytest.raises(NoCacheError):
        _ = job.cache

    named = TestRunner(caches={"scratch": MemoryStore()})
    assert "scratch" in named.caches
    named.caches["scratch"]["item"] = "val"
    assert named.caches["scratch"].get("item", type=str) == "val"


def test_context_helper_for_standalone_functions(tmp_path: Path) -> None:
    def write_artifact(context: ExecutionContext, payload: bytes) -> str:
        path = f"{context.job_id}/artifact.bin"
        uri = context.storage["results"].write_bytes(path, payload)
        context.cache["artifact_uri"] = uri
        return uri

    test_runner = TestRunner(storage=tmp_path)
    ctx = test_runner.context()
    uri = write_artifact(ctx, b"payload-bytes")

    assert ctx.display == "test-task"
    assert ctx.job_id == test_runner.job_id
    assert test_runner.storage.read_bytes(uri) == b"payload-bytes"
    assert test_runner.cache.get("artifact_uri", type=str) == uri

    custom_job_id = uuid4()
    task_ctx = test_runner.context(LeafTask("a", 1), job_id=custom_job_id)
    assert task_ctx.display == "LeafTask"
    assert task_ctx.job_id == custom_job_id


def test_in_memory_storage_tbx_asset_resolution() -> None:
    storage = InMemoryStorage()
    uri = storage["scenes"].write_bytes("2026/band.bin", b"pixels")
    assert uri == "tbx://scenes/2026/band.bin"

    asset = Asset(key="band", primary=uri)
    assert storage.assets.read_bytes(asset) == b"pixels"


def test_in_memory_datasets_sync_and_async_shared_fixtures_and_recording() -> None:
    dp_id = uuid4()
    other_id = uuid4()

    @dataclass
    class _FakeArray:
        values: list[str]
        dims: tuple[str, ...] = ("time",)

    @dataclass
    class _FakeDataset:
        coords: dict[str, Any]
        data_vars: dict[str, Any]
        rows: list[dict[str, Any]]

        def isel(self, indexers: dict[str, int]) -> dict[str, Any]:
            return self.rows[indexers["time"]]

    fake_xr = _FakeDataset(
        coords={"id": _FakeArray([str(dp_id)])},
        data_vars={},
        rows=[{"stac_id": "S2A_001"}],
    )

    datasets = InMemoryDatasets()
    datasets.add("open_data.sentinel2", "L2A", query=fake_xr)
    datasets.add(
        "open_data.custom",
        "scenes",
        query=lambda **kw: {"filtered": kw.get("temporal_extent")},
        by_id={other_id: {"stac_id": "CUSTOM_002"}},
    )

    class QueryAndIngestTask(Task):
        async def execute(self, context: ExecutionContext) -> None:
            s2 = context.datasets.dataset("open_data.sentinel2").collection("L2A")
            queried = s2.query(temporal_extent=("2026-01-01", "2026-01-02"))
            assert queried is fake_xr
            assert s2.find(dp_id) == {"stac_id": "S2A_001"}

            custom_ds = await context.aio.datasets.dataset("open_data.custom")
            custom_col = await custom_ds.collection("scenes")
            assert await custom_col.find(other_id) == {"stac_id": "CUSTOM_002"}
            assert await custom_col.query(temporal_extent="2026-02") == {"filtered": "2026-02"}

            out_ds = context.datasets.create_or_update_dataset(DatasetKind.SPATIOTEMPORAL, "derived.outputs")
            out_col = out_ds.get_or_create_collection("v1")
            ids = out_col.ingest(row for row in [{"a": 1}, {"a": 2}])
            assert len(ids) == 2

    test_runner = TestRunner(datasets=datasets)
    result = test_runner.run_task(QueryAndIngestTask())
    assert result.state == TaskState.COMPUTED

    assert datasets.queries == (
        DatasetQuery("open_data.sentinel2", "L2A", {"temporal_extent": ("2026-01-01", "2026-01-02")}),
        DatasetQuery("open_data.custom", "scenes", {"temporal_extent": "2026-02"}),
    )
    assert datasets.finds == (
        DatasetFind("open_data.sentinel2", "L2A", dp_id, False),
        DatasetFind("open_data.custom", "scenes", other_id, False),
    )
    assert datasets.ingested == (DatasetIngest("derived.outputs", "v1", [{"a": 1}, {"a": 2}], True),)

    with pytest.raises(NotFoundError, match="not configured"):
        datasets.dataset("missing.dataset")


def test_in_memory_job_client_and_custom_overrides() -> None:
    class SubmitChildJobTask(Task):
        def execute(self, context: ExecutionContext) -> None:
            submitted = context.jobs.submit("follow-up", LeafTask("child", 5), cluster="gpu", max_retries=2)
            assert context.jobs.find(submitted.id).name == "follow-up"
            context.jobs.cancel(submitted)
            assert context.jobs.find(submitted.id).state == JobState.CANCELED

    test_runner = TestRunner()
    result = test_runner.run_task(SubmitChildJobTask())
    assert result.state == TaskState.COMPUTED
    assert isinstance(test_runner.jobs, InMemoryJobClient)
    assert len(test_runner.jobs.submitted) == 1
    assert test_runner.jobs.submitted[0].tasks == (LeafTask("child", 5),)
    assert test_runner.jobs.submitted[0].clusters == ("gpu",)
    assert test_runner.jobs.submitted[0].max_retries == 2

    # Custom sync override without aio override raises a clear RuntimeError if aio counterpart is touched
    class UsesAsyncStorage(Task):
        async def execute(self, context: ExecutionContext) -> None:
            await context.aio.storage.read_bytes("tbx://bucket/key")

    override_runner = TestRunner(storage=MagicMock())
    with pytest.raises(RuntimeError, match="No aio_storage client is configured"):
        override_runner.run_task(UsesAsyncStorage())


def test_custom_runner_context_and_storage_slug_cache() -> None:
    class CustomRunnerContext(RunnerContext):
        def __init__(self, scale: int) -> None:
            super().__init__()
            self.scale = scale

    class ScaledTask(Task):
        value: int

        def execute(self, context: ExecutionContext) -> None:
            assert isinstance(context.runner_context, CustomRunnerContext)
            context.cache["scaled"] = self.value * context.runner_context.scale

    # Storage-location cache URI resolves automatically through InMemoryStorage
    test_runner = TestRunner(cache=Cache("tbx://prod-cache-slug/cache"), runner_context=CustomRunnerContext(scale=10))
    job = test_runner.run_job(ScaledTask(value=4))
    assert job.cache.get("scaled", type=int) == 40
    assert ("prod-cache-slug", True) in test_runner.storage.opened


def test_storage_event_task_once_runs_in_test_runner() -> None:
    from tilebox.workflows.automations import StorageEventTask  # noqa: PLC0415

    class ProcessUpload(StorageEventTask):
        def execute(self, context: ExecutionContext) -> None:
            loc = context.storage[self.trigger.storage_location_id]
            raw = loc.read_bytes(self.trigger.object_key)
            uri = loc.write_bytes("processed.txt", raw.upper())
            context.cache["uri"] = uri

    storage = InMemoryStorage()
    storage.write_bytes("tbx://scene-archive/2026/a.txt", b"hello")
    test_runner = TestRunner(storage=storage)

    job = test_runner.run_job(ProcessUpload().once("tbx://scene-archive/2026/a.txt"))
    assert job.state == JobState.COMPLETED
    assert job.cache.get("uri", type=str) == "tbx://scene-archive/processed.txt"
    assert storage.read_bytes("tbx://scene-archive/processed.txt") == b"HELLO"

    # InMemoryJobClient.submit also accepts StorageEventTask.once("tbx://...")
    submitted = test_runner.jobs.submit("backfill", ProcessUpload().once("tbx://scene-archive/2026/a.txt"))
    assert submitted.state == JobState.SUBMITTED


def test_in_memory_storage_default_and_presigned_urls() -> None:
    class PresignTask(Task):
        async def execute(self, context: ExecutionContext) -> None:
            uri = context.storage.default.write_bytes("outputs/result.txt", b"ok")
            sync_url = context.storage.create_presigned_url(uri)
            async_url = await context.aio.storage.default.dir("outputs").create_presigned_url("result.txt")
            assert sync_url.url == async_url.url
            assert sync_url.url == "https://in-memory.tilebox.invalid/default/outputs/result.txt"
            assert sync_url.expires_at is not None
            context.cache["url"] = sync_url.url

    storage = InMemoryStorage()
    test_runner = TestRunner(storage=storage)
    job = test_runner.run_job(PresignTask())
    assert job.state == JobState.COMPLETED
    assert job.cache.get("url", type=str) == "https://in-memory.tilebox.invalid/default/outputs/result.txt"
    assert storage.default.read_bytes("outputs/result.txt") == b"ok"
