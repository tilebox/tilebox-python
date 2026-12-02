import asyncio
import os
import re
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import assert_type
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from _tilebox.replay import Record, Replay
from tilebox.datasets import Client as DatasetsClient
from tilebox.datasets.aio import Client as AsyncDatasetsClient
from tilebox.storage import Client as StorageClient
from tilebox.storage.aio import Client as AsyncStorageClient
from tilebox.workflows import ExecutionContext, Runner, Task
from tilebox.workflows.cache import InMemoryCache, JobCache
from tilebox.workflows.client import Client
from tilebox.workflows.data import JobState, ProgressIndicator, RunnerContext, TaskIdentifier, TaskState
from tilebox.workflows.data import Task as TaskData
from tilebox.workflows.jobs.client import JobClient
from tilebox.workflows.observability.tracing import NoopWorkflowTracer
from tilebox.workflows.runner.executor import ExecutionContext as RunnerExecutionContext
from tilebox.workflows.runner.task_runner import TaskRunner


@pytest.fixture(autouse=True)
def offline_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    # Offline runner tests must not start background network log exporters.
    monkeypatch.setattr("tilebox.workflows.client.initialize_logging", MagicMock())


def test_public_execution_context_attributes() -> None:
    class RenameTask(Task):
        def execute(self, context: ExecutionContext) -> None:
            context.current_task.display = "Processing"
            context.job_cache["result"] = b"processed"

    task = TaskData(uuid4(), TaskIdentifier("RenameTask", "v0.0"), display="Queued")
    cache = InMemoryCache()
    context = RunnerExecutionContext(MagicMock(), task, cache)

    RenameTask().execute(context)

    assert task.display == "Processing"
    assert cache["result"] == b"processed"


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
                task = TaskData(uuid4(), TaskIdentifier("ReadCatalog", "v0.0"))
                asyncio.run(ReadCatalog().execute(RunnerExecutionContext(runner._executor, task, InMemoryCache())))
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
        "heavy = {'pandas', 'xarray', 'boto3', 'google.cloud.storage', 'google.auth', 'azure.identity', 'obstore', 'ipywidgets', 'opentelemetry.sdk'}\n"
        "assert not heavy & sys.modules.keys()\n"
        "assert set(workflows.__all__) <= set(dir(workflows))\n"
        "task = workflows.Task\n"
        "assert not heavy & sys.modules.keys()\n"
        "assert workflows.Task is task\n"
        "assert 'Task' in vars(workflows)\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603


def int_to_bytes(n: int) -> bytes:
    return n.to_bytes()


def bytes_to_int(b: bytes) -> int:
    return int.from_bytes(b)


class FibonacciTask(Task):
    n: int

    async def execute(self, context: ExecutionContext) -> None:
        await asyncio.sleep(0)
        cache: JobCache = context.job_cache
        key = f"fib_{self.n}"
        if f"fib_{self.n}" in cache:
            # If the result is already in the cache, we can skip the calculation
            return

        if self.n <= 2:  # Base cases: fib(1) = fib(2) = 1
            cache[key] = int_to_bytes(1)
        else:
            # Calculate fib(n) = fib(n-1) + fib(n-2)
            fib_n_1 = context.submit_subtask(FibonacciTask(self.n - 1))
            fib_n_2 = context.submit_subtask(FibonacciTask(self.n - 2))

            # Sum up results in a final task
            context.submit_subtask(SumResultTask(self.n), depends_on=[fib_n_1, fib_n_2])


class SumResultTask(Task):
    n: int

    def execute(self, context: ExecutionContext) -> None:
        cache: JobCache = context.job_cache
        fib_n_1 = bytes_to_int(cache[f"fib_{self.n - 1}"])
        fib_n_2 = bytes_to_int(cache[f"fib_{self.n - 2}"])

        # Calculate and store result
        cache[f"fib_{self.n}"] = int_to_bytes(fib_n_1 + fib_n_2)


@pytest.mark.asyncio
async def test_runner_with_fibonacci_workflow() -> None:
    client = replay_client("fibonacci_workflow.rpcs.bin")
    n = 7  # compute fib(7)
    with patch("tilebox.workflows.jobs.client.get_trace_parent_of_current_span") as get_trace_parent_mock:
        # we hardcode the trace parent for the job, which allows us to assert that every single outgoing request
        # matches exactly byte for byte
        get_trace_parent_mock.return_value = "00-f8d3b65869f638c5bfe173ffb3b3e5a0-ccf5709467cafc52-01"
        job = client.jobs().submit("fibonacci", FibonacciTask(n))

    cache = InMemoryCache()
    runner = Runner(tasks=[FibonacciTask, SumResultTask], cache=cache).connect_to(client)
    runner.run_all()

    job_cache = cache.group(str(job.id))
    fibonacci_numbers = [bytes_to_int(job_cache[f"fib_{i}"]) for i in range(1, n + 1)]
    assert fibonacci_numbers == [1, 1, 2, 3, 5, 8, 13]


class FlakyTask(Task):
    async def execute(self, context: ExecutionContext) -> None:
        await asyncio.sleep(0)
        cache: JobCache = context.job_cache
        if "succeed" in cache:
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

    cache = InMemoryCache()
    runner = Runner(tasks=[FlakyTask], cache=cache).connect_to(client)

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

    cache.group(str(job.id))["succeed"] = b"1"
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

    cache = InMemoryCache()
    runner = Runner(tasks=[ProgressTask, ProgressLeafTask], cache=cache).connect_to(client)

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
        InMemoryCache(),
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
        cache = context.job_cache
        cache["failing_task"] = b"1"  # to make sure it actually ran
        raise ValueError("This task always fails")


class SucceedingTask(Task):
    def execute(self, context: ExecutionContext) -> None:
        cache = context.job_cache
        cache["succeeding_task"] = b"1"  # to make sure it actually ran


def test_runner_optional_subbranch() -> None:
    client = replay_client("optional_subbranch.rpcs.bin")
    job_client = client.jobs()

    with patch("tilebox.workflows.jobs.client.get_trace_parent_of_current_span") as get_trace_parent_mock:
        # we hardcode the trace parent for the job, which allows us to assert that every single outgoing request
        # matches exactly byte for byte
        get_trace_parent_mock.return_value = "00-42fe17a0cc6752adf16a5a326d37f51c-795dd6a3bc5a0b81-01"
        job = client.jobs().submit("optional-subbranch-test", OptionalSubbranch())

    cache = InMemoryCache()
    runner = Runner(tasks=[OptionalSubbranch, OptionalSubtasks, FailingTask, SucceedingTask], cache=cache).connect_to(
        client
    )

    runner.run_all()
    job = job_client.find(job)  # load current job state
    assert job.state == JobState.COMPLETED

    assert job.execution_stats.tasks_by_state[TaskState.COMPUTED] == 3
    assert job.execution_stats.tasks_by_state[TaskState.FAILED_OPTIONAL] == 1
    assert job.execution_stats.tasks_by_state[TaskState.SKIPPED] == 1

    assert cache.group(str(job.id))["failing_task"] == b"1"
    assert cache.group(str(job.id))["succeeding_task"] == b"1"


def test_runner_optional_subtask() -> None:
    client = replay_client("optional_subtask.rpcs.bin")
    job_client = client.jobs()

    with patch("tilebox.workflows.jobs.client.get_trace_parent_of_current_span") as get_trace_parent_mock:
        # we hardcode the trace parent for the job, which allows us to assert that every single outgoing request
        # matches exactly byte for byte
        get_trace_parent_mock.return_value = "00-154ffe629cc5b746584825bfbb37963d-3ed10512af70309c-01"
        job = client.jobs().submit("optional-subtasks-test", OptionalSubtasks(True))

    cache = InMemoryCache()
    runner = Runner(tasks=[OptionalSubtasks, FailingTask, SucceedingTask], cache=cache).connect_to(client)

    runner.run_all()
    job = job_client.find(job)  # load current job state
    assert job.state == JobState.COMPLETED

    assert job.execution_stats.tasks_by_state[TaskState.COMPUTED] == 2
    assert job.execution_stats.tasks_by_state[TaskState.FAILED_OPTIONAL] == 1

    assert cache.group(str(job.id))["failing_task"] == b"1"
    assert cache.group(str(job.id))["succeeding_task"] == b"1"
