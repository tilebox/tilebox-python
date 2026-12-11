import asyncio
import os
import re
import subprocess
import sys
import warnings
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import assert_type
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import pytest
from obstore.store import MemoryStore

from _tilebox.replay import Record, Replay
from tilebox.datasets import Client as DatasetsClient
from tilebox.datasets.aio import Client as AsyncDatasetsClient
from tilebox.storage import Client as StorageClient
from tilebox.storage.aio import Client as AsyncStorageClient
from tilebox.workflows import ExecutionContext, Runner, Task
from tilebox.workflows.client import Client
from tilebox.workflows.data import (
    ComputedTask,
    ExecutionStats,
    FailedTask,
    Job,
    JobState,
    ProgressIndicator,
    RunnerContext,
    TaskIdentifier,
    TaskState,
)
from tilebox.workflows.data import Task as TaskData
from tilebox.workflows.jobs.client import JobClient
from tilebox.workflows.observability.tracing import NoopWorkflowTracer
from tilebox.workflows.runner.executor import ExecutionContext as RunnerExecutionContext
from tilebox.workflows.runner.executor import TaskExecutor
from tilebox.workflows.runner.task_runner import TaskRunner
from tilebox.workflows.task import AsyncClients, _TaskClients
from tilebox.workflows.testing import TestRunner


@pytest.fixture(autouse=True)
def offline_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    # Offline runner tests must not start background network log exporters.
    monkeypatch.setattr("tilebox.workflows.client.initialize_logging", MagicMock())


def _test_job(job_id: UUID | None = None) -> Job:
    return Job(
        id=job_id or uuid4(),
        name="test-job",
        trace_parent="",
        state=JobState.RUNNING,
        submitted_at=datetime.now(UTC),
        progress=[],
        execution_stats=ExecutionStats(None, None, timedelta(), timedelta(), 0.0, 1, {}),
    )


def _test_executor(tasks: list[type[Task]]) -> TaskExecutor:
    return TaskExecutor(
        runner=Runner(tasks=tasks),
        cache=None,
        tracer=NoopWorkflowTracer(),
        task_logger=MagicMock(),
        runner_context=RunnerContext(),
        fallback_cluster="test-cluster",
        clients=_TaskClients(
            datasets=MagicMock(),
            storage=MagicMock(),
            jobs=MagicMock(),
            aio=AsyncClients(datasets=MagicMock(), storage=MagicMock()),
        ),
    )


def test_public_execution_context_attributes() -> None:
    seen_job_ids: list[UUID] = []

    class RenameTask(Task):
        def execute(self, context: ExecutionContext) -> None:
            assert context.display == "Queued"
            context.display = "Processing"
            assert_type(context.job_id, UUID)
            seen_job_ids.append(context.job_id)
            context.cache["result"] = b"processed"

    job_id = uuid4()
    context = TestRunner().context(display="Queued", job_id=job_id)

    RenameTask().execute(context)

    assert context.display == "Processing"
    assert seen_job_ids == [job_id]
    assert context.caches["default"] is context.cache
    assert context.cache["result"] == b"processed"
    with pytest.raises(AttributeError):
        context.job_id = uuid4()  # ty: ignore[invalid-assignment]


def test_execution_context_display_and_job_id_in_executor() -> None:
    seen: list[tuple[UUID, str | None]] = []

    class SucceedTask(Task):
        def execute(self, context: ExecutionContext) -> None:
            seen.append((context.job_id, context.display))
            context.display = f"Done {context.job_id}"
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                context.submit_subtask(SucceedTask())
            assert not any(issubclass(w.category, DeprecationWarning) for w in caught)

    class FailAfterRenameTask(Task):
        def execute(self, context: ExecutionContext) -> None:
            context.display = "BeforeBoom"
            raise RuntimeError("boom")

    executor = _test_executor([SucceedTask, FailAfterRenameTask])
    job = _test_job()
    workflow_id = uuid4()

    succeed_task = TaskData(
        uuid4(),
        TaskIdentifier("SucceedTask", "v0.0", workflow_id),
        display="SucceedTask",
        job=job,
    )
    computed = executor.execute_task(succeed_task)
    assert isinstance(computed, ComputedTask)
    assert computed.display == f"Done {job.id}"
    assert succeed_task.display == "SucceedTask"
    assert seen == [(job.id, "SucceedTask")]
    assert computed.sub_tasks is not None
    assert computed.sub_tasks.identifier_lookup[0].workflow_id == workflow_id

    fail_task = TaskData(uuid4(), TaskIdentifier("FailAfterRenameTask", "v0.0"), display="Initial", job=job)
    failed = executor.execute_task(fail_task)
    assert isinstance(failed, FailedTask)
    assert failed.display == "BeforeBoom\nRuntimeError('boom')"
    assert fail_task.display == "Initial"


def test_deprecated_current_task_proxy() -> None:
    class LegacyTask(Task):
        def execute(self, context: ExecutionContext) -> None:
            with pytest.warns(DeprecationWarning, match="ExecutionContext.current_task is deprecated"):
                job_id = context.current_task.job.id
            with pytest.warns(DeprecationWarning, match="ExecutionContext.current_task is deprecated"):
                context.current_task.display = f"Legacy {job_id}"
            assert context.display == f"Legacy {job_id}"
            with pytest.warns(DeprecationWarning, match="ExecutionContext.current_task is deprecated"):
                assert context.current_task.display == f"Legacy {job_id}"

    executor = _test_executor([LegacyTask])
    job = _test_job()
    task = TaskData(uuid4(), TaskIdentifier("LegacyTask", "v0.0"), display="LegacyTask", job=job)
    computed = executor.execute_task(task)
    assert isinstance(computed, ComputedTask)
    assert computed.display == f"Legacy {job.id}"
    assert task.display == "LegacyTask"


def test_job_id_without_job_raises() -> None:
    context = RunnerExecutionContext()
    with pytest.raises(RuntimeError, match="No job is associated"):
        _ = context.job_id


@pytest.mark.parametrize("token", ["runner-key", None])
def test_task_clients_use_runner_connection(token: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[tuple[str, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            requests.append((self.path, self.headers.get("authorization")))
            self.send_response(200)
            self.send_header("Content-Type", "application/proto")
            self.send_header("Content-Length", "0")
            self.end_headers()

    class ReadCatalog(Task):
        async def execute(self, context: ExecutionContext) -> None:
            assert_type(context.datasets, DatasetsClient).datasets()
            assert assert_type(context.storage, StorageClient).locations() == []
            await assert_type(context.aio.datasets, AsyncDatasetsClient).datasets()
            assert await assert_type(context.aio.storage, AsyncStorageClient).locations() == []
            assert assert_type(context.jobs, JobClient).query() == []

    monkeypatch.delenv("TILEBOX_API_KEY", raising=False)
    with (
        ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server,
        patch("tilebox.workflows.client.WorkflowTracer", return_value=NoopWorkflowTracer()),
    ):
        client = Client(url=f"http://127.0.0.1:{server.server_port}", token=token, transport="http1")
        with patch.object(client, "clusters"):
            runner = Runner(tasks=[ReadCatalog]).connect_to(client)
            monkeypatch.setenv("TILEBOX_API_KEY", "unrelated-key")
            monkeypatch.setenv("TILEBOX_API_URL", "http://wrong.invalid")
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                asyncio.run(ReadCatalog().execute(RunnerExecutionContext(clients=runner._executor.clients)))
            finally:
                server.shutdown()
                thread.join()

    authorization = f"Bearer {token}" if token else None
    assert [(path.rsplit("/", 1)[-1], header) for path, header in requests] == [
        ("ListDatasets", authorization),
        ("ListStorageLocations", authorization),
    ] * 2 + [("QueryJobs", authorization)]


@pytest.mark.parametrize("grpc_verbosity", [None, "DEBUG"])
def test_task_authoring_imports_are_lazy(monkeypatch: pytest.MonkeyPatch, grpc_verbosity: str | None) -> None:
    monkeypatch.delenv("GRPC_VERBOSITY", raising=False)
    if grpc_verbosity is not None:
        monkeypatch.setenv("GRPC_VERBOSITY", grpc_verbosity)
    code = (
        "import os\n"
        "import sys\n"
        "import tilebox.workflows as workflows\n"
        f"assert os.environ.get('GRPC_VERBOSITY') == {grpc_verbosity!r}\n"
        "assert 'grpc' not in sys.modules\n"
        "heavy = {'pandas', 'xarray', 'boto3', 'google.cloud.storage', 'google.auth', 'azure.identity', 'obstore', 'cloudpickle', 'ipywidgets', 'opentelemetry.sdk'}\n"
        "assert not heavy & sys.modules.keys()\n"
        "assert set(workflows.__all__) <= set(dir(workflows))\n"
        "task = workflows.Task\n"
        "cache = workflows.Cache('results', codec='cloudpickle')\n"
        "runner = workflows.Runner(cache=cache)\n"
        "assert runner.caches['default'] == cache\n"
        "assert not heavy & sys.modules.keys()\n"
        "assert workflows.Task is task\n"
        "assert 'Task' in vars(workflows)\n"
        "assert 'Cache' in vars(workflows)\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603


class FibonacciTask(Task):
    n: int

    async def execute(self, context: ExecutionContext) -> None:
        await asyncio.sleep(0)
        key = f"fib_{self.n}"
        if await context.aio.cache.contains(key):
            # If the result is already in the cache, we can skip the calculation
            return

        if self.n <= 2:  # Base cases: fib(1) = fib(2) = 1
            await context.aio.cache.set(key, 1)
        else:
            # Calculate fib(n) = fib(n-1) + fib(n-2)
            fib_n_1 = context.submit_subtask(FibonacciTask(self.n - 1))
            fib_n_2 = context.submit_subtask(FibonacciTask(self.n - 2))

            # Sum up results in a final task
            context.submit_subtask(SumResultTask(self.n), depends_on=[fib_n_1, fib_n_2])


class SumResultTask(Task):
    n: int

    def execute(self, context: ExecutionContext) -> None:
        fib_n_1 = context.cache.get(f"fib_{self.n - 1}", type=int)
        fib_n_2 = context.cache.get(f"fib_{self.n - 2}", type=int)

        # Calculate and store result
        context.cache[f"fib_{self.n}"] = fib_n_1 + fib_n_2


@pytest.mark.asyncio
async def test_runner_with_fibonacci_workflow() -> None:
    client = replay_client("fibonacci_workflow.rpcs.bin")
    n = 7  # compute fib(7)
    with patch("tilebox.workflows.jobs.client.get_trace_parent_of_current_span") as get_trace_parent_mock:
        # we hardcode the trace parent for the job, which allows us to assert that every single outgoing request
        # matches exactly byte for byte
        get_trace_parent_mock.return_value = "00-f8d3b65869f638c5bfe173ffb3b3e5a0-ccf5709467cafc52-01"
        job = client.jobs().submit("fibonacci", FibonacciTask(n))

    store = MemoryStore()
    runner = Runner(tasks=[FibonacciTask, SumResultTask], cache=store).connect_to(client)
    runner.run_all()

    sync_caches, _ = runner._executor.cache_registry.for_job(job.id)
    job_cache = sync_caches["default"]
    fibonacci_numbers = [job_cache.get(f"fib_{i}", type=int) for i in range(1, n + 1)]
    assert fibonacci_numbers == [1, 1, 2, 3, 5, 8, 13]


class FlakyTask(Task):
    async def execute(self, context: ExecutionContext) -> None:
        await asyncio.sleep(0)
        if await context.aio.cache.contains("succeed"):
            return  # finally succeed

        raise ValueError("This task always fails if the cache doesn't contain 'succeed'")


def test_runner_with_flaky_task() -> None:
    client = replay_client("flaky_task.rpcs.bin")
    job_client = client.jobs()

    with patch("tilebox.workflows.jobs.client.get_trace_parent_of_current_span") as get_trace_parent_mock:
        # we hardcode the trace parent for the job, which allows us to assert that every single outgoing request
        # matches exactly byte for byte
        get_trace_parent_mock.return_value = "00-9680c9bfd602c4befe7b65a33a7b886d-3de78304f4cfbc40-01"
        job = client.jobs().submit("flaky-task", FlakyTask())

    store = MemoryStore()
    runner = Runner(tasks=[FlakyTask], cache=store).connect_to(client)

    runner.run_all()  # task will fail
    job = job_client.find(job)  # load current job state
    assert job.state == JobState.FAILED

    job_client.retry(job)
    job = job_client.find(job)  # load current job state
    assert job.state == JobState.RUNNING

    runner.run_all()  # task will still fail
    job = job_client.find(job)  # load current job state
    assert job.state == JobState.FAILED  # since it failed

    job_client.retry(job)
    job = job_client.find(job)  # load current job state
    assert job.state == JobState.RUNNING

    sync_caches, _ = runner._executor.cache_registry.for_job(job.id)
    sync_caches["default"]["succeed"] = True
    runner.run_all()  # now task will succeed
    job = job_client.find(job)  # load current job state
    assert job.state == JobState.COMPLETED


class ProgressTask(Task):
    n: int

    def execute(self, context: ExecutionContext) -> None:
        context.progress("test").add(self.n)
        context.submit_subtasks([ProgressLeafTask(i) for i in range(self.n)])


class ProgressLeafTask(Task):
    i: int

    def execute(self, context: ExecutionContext) -> None:
        context.progress("test").done(1)


def test_runner_with_workflow_tracking_progress() -> None:
    client = replay_client("progress.rpcs.bin")
    job_client = client.jobs()

    with patch("tilebox.workflows.jobs.client.get_trace_parent_of_current_span") as get_trace_parent_mock:
        # we hardcode the trace parent for the job, which allows us to assert that every single outgoing request
        # matches exactly byte for byte
        get_trace_parent_mock.return_value = "00-98b9c13dbc61637ffb36f592a8236088-bc29f6909f0b7c5b-01"
        job = client.jobs().submit("progress-task", ProgressTask(4))

    runner = Runner(tasks=[ProgressTask, ProgressLeafTask], cache=MemoryStore()).connect_to(client)

    runner.run_all()
    job = job_client.find(job)  # load current job state
    assert job.state == JobState.COMPLETED
    assert job.progress == [ProgressIndicator("test", 4, 4)]


def replay_client(replay_file: str, assert_request_matches: bool = True) -> Client:
    replay = Path(__file__).parent / "testdata" / "recordings" / replay_file
    interceptor = Replay(replay, assert_request_matches)

    with (
        patch("tilebox.workflows.client.WorkflowTracer", return_value=NoopWorkflowTracer()),
    ):
        return Client(
            url="https://api.tilebox.com",
            token="token",  # noqa: S106
            interceptors=[interceptor],
        )


def record_client(recording_file: str) -> Client:
    recording = Path(__file__).parent / "testdata" / "recordings" / recording_file
    return Client(
        url="https://api.tilebox.com",
        token=os.environ["TILEBOX_OPENDATA_ONLY_API_KEY"],
        interceptors=[Record(recording)],
    )


class ExplicitIdentifierTaskV1(Task):
    @classmethod
    def identifier(cls) -> tuple[str, str]:
        return "tilebox.com/explicit", "v1.0"

    def execute(self, context: ExecutionContext) -> None:
        pass


class ExplicitIdentifierTaskV2(Task):
    @classmethod
    def identifier(cls) -> tuple[str, str]:
        return "tilebox.com/explicit", "v2.0"

    def execute(self, context: ExecutionContext) -> None:
        pass


def _mock_task_runner() -> TaskRunner:
    return TaskRunner(
        MagicMock(),
        "dummy-cluster",
        Runner(),
        NoopWorkflowTracer(),
        MagicMock(),
        RunnerContext(NoopWorkflowTracer()),
        MagicMock(),
        MagicMock(),
        clients=MagicMock(),
    )


def test_runner_disallow_duplicate_task_identifiers() -> None:
    runner = _mock_task_runner()

    runner.register(FlakyTask)
    with pytest.raises(
        ValueError,
        match=re.escape("Duplicate task identifier: A task 'FlakyTask' with version 'v0.0' is already registered."),
    ):
        runner.register(FlakyTask)

    runner.register(SumResultTask)
    with pytest.raises(
        ValueError,
        match=re.escape("Duplicate task identifier: A task 'SumResultTask' with version 'v0.0' is already registered."),
    ):
        runner.register(SumResultTask)

    runner.register(ExplicitIdentifierTaskV1)
    with pytest.raises(
        ValueError,
        match=re.escape(
            "Duplicate task identifier: A task 'tilebox.com/explicit' with version 'v1.0' is already registered."
        ),
    ):
        runner.register(ExplicitIdentifierTaskV1)

    runner.register(ExplicitIdentifierTaskV2)  # this one has a different version, so it's fine
    with pytest.raises(
        ValueError,
        match=re.escape(
            "Duplicate task identifier: A task 'tilebox.com/explicit' with version 'v2.0' is already registered."
        ),
    ):
        runner.register(ExplicitIdentifierTaskV2)


class OptionalSubbranch(Task):
    def execute(self, context: ExecutionContext) -> None:
        context.submit_subtask(OptionalSubtasks(False), optional=True)
        context.submit_subtask(SucceedingTask())


class OptionalSubtasks(Task):
    failing_task_optional: bool

    def execute(self, context: ExecutionContext) -> None:
        f = context.submit_subtask(FailingTask(), optional=self.failing_task_optional)
        context.submit_subtask(SucceedingTask(), depends_on=[f])


class FailingTask(Task):
    def execute(self, context: ExecutionContext) -> None:
        context.cache["failing_task"] = b"1"  # to make sure it actually ran
        raise ValueError("This task always fails")


class SucceedingTask(Task):
    def execute(self, context: ExecutionContext) -> None:
        context.cache["succeeding_task"] = b"1"  # to make sure it actually ran


def test_runner_optional_subbranch() -> None:
    client = replay_client("optional_subbranch.rpcs.bin")
    job_client = client.jobs()

    with patch("tilebox.workflows.jobs.client.get_trace_parent_of_current_span") as get_trace_parent_mock:
        # we hardcode the trace parent for the job, which allows us to assert that every single outgoing request
        # matches exactly byte for byte
        get_trace_parent_mock.return_value = "00-42fe17a0cc6752adf16a5a326d37f51c-795dd6a3bc5a0b81-01"
        job = client.jobs().submit("optional-subbranch-test", OptionalSubbranch())

    runner = Runner(
        tasks=[OptionalSubbranch, OptionalSubtasks, FailingTask, SucceedingTask], cache=MemoryStore()
    ).connect_to(client)

    runner.run_all()
    job = job_client.find(job)  # load current job state
    assert job.state == JobState.COMPLETED

    assert job.execution_stats.tasks_by_state[TaskState.COMPUTED] == 3
    assert job.execution_stats.tasks_by_state[TaskState.FAILED_OPTIONAL] == 1
    assert job.execution_stats.tasks_by_state[TaskState.SKIPPED] == 1

    sync_caches, _ = runner._executor.cache_registry.for_job(job.id)
    assert sync_caches["default"]["failing_task"] == b"1"
    assert sync_caches["default"]["succeeding_task"] == b"1"


def test_runner_optional_subtask() -> None:
    client = replay_client("optional_subtask.rpcs.bin")
    job_client = client.jobs()

    with patch("tilebox.workflows.jobs.client.get_trace_parent_of_current_span") as get_trace_parent_mock:
        # we hardcode the trace parent for the job, which allows us to assert that every single outgoing request
        # matches exactly byte for byte
        get_trace_parent_mock.return_value = "00-154ffe629cc5b746584825bfbb37963d-3ed10512af70309c-01"
        job = client.jobs().submit("optional-subtasks-test", OptionalSubtasks(True))

    runner = Runner(tasks=[OptionalSubtasks, FailingTask, SucceedingTask], cache=MemoryStore()).connect_to(client)

    runner.run_all()
    job = job_client.find(job)  # load current job state
    assert job.state == JobState.COMPLETED

    assert job.execution_stats.tasks_by_state[TaskState.COMPUTED] == 2
    assert job.execution_stats.tasks_by_state[TaskState.FAILED_OPTIONAL] == 1

    sync_caches, _ = runner._executor.cache_registry.for_job(job.id)
    assert sync_caches["default"]["failing_task"] == b"1"
    assert sync_caches["default"]["succeeding_task"] == b"1"
