import asyncio
import gzip
import logging
import os
import re
import subprocess
import sys
import warnings
from collections.abc import Generator, Iterator, MutableMapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import assert_type
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import pytest
from obstore.store import MemoryStore
from protobuf.wkt.google.protobuf.duration_pb import Duration

from _tilebox.replay import Record, Replay
from _tilebox.uuid import uuid_to_uuid_message
from tilebox.datasets import Client as DatasetsClient
from tilebox.datasets.aio import Client as AsyncDatasetsClient
from tilebox.storage import Client as StorageClient
from tilebox.storage.aio import Client as AsyncStorageClient
from tilebox.workflows import ExecutionContext, Runner, Task
from tilebox.workflows.client import Client
from tilebox.workflows.clusters.client import _ClusterEnvironment
from tilebox.workflows.data import (
    Cluster,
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
from tilebox.workflows.observability._logging import internal_logger
from tilebox.workflows.observability.tracing import NoopWorkflowTracer, WorkflowTracer
from tilebox.workflows.runner.executor import ExecutionContext as RunnerExecutionContext
from tilebox.workflows.runner.executor import TaskExecutor
from tilebox.workflows.runner.task_runner import TaskRunner
from tilebox.workflows.task import AsyncClients, _TaskClients
from tilebox.workflows.testing import TestRunner
from tilebox.workflows.v1 import core_pb, resource_pb, task_pb, workflows_pb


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
            assert assert_type(context.storage, StorageClient).list_locations() == []
            await assert_type(context.aio.datasets, AsyncDatasetsClient).datasets()
            assert await assert_type(context.aio.storage, AsyncStorageClient).list_locations() == []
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
        "cache = workflows.Cache('tbx://results/cache', codec='cloudpickle')\n"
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
    runner = Runner(tasks=[FibonacciTask, SumResultTask], cache=store).connect_to(
        client, load_cluster_environment=False
    )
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
    runner = Runner(tasks=[FlakyTask], cache=store).connect_to(client, load_cluster_environment=False)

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

    runner = Runner(tasks=[ProgressTask, ProgressLeafTask], cache=MemoryStore()).connect_to(
        client, load_cluster_environment=False
    )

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
    ).connect_to(client, load_cluster_environment=False)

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

    runner = Runner(tasks=[OptionalSubtasks, FailingTask, SucceedingTask], cache=MemoryStore()).connect_to(
        client, load_cluster_environment=False
    )

    runner.run_all()
    job = job_client.find(job)  # load current job state
    assert job.state == JobState.COMPLETED

    assert job.execution_stats.tasks_by_state[TaskState.COMPUTED] == 2
    assert job.execution_stats.tasks_by_state[TaskState.FAILED_OPTIONAL] == 1

    sync_caches, _ = runner._executor.cache_registry.for_job(job.id)
    assert sync_caches["default"]["failing_task"] == b"1"
    assert sync_caches["default"]["succeeding_task"] == b"1"


@contextmanager
def _cluster_env_server(
    resolved_slug: str,
    env_vars: list[resource_pb.RunnerEnvironmentVariable],
    task_class: type[Task],
    *,
    pending_tasks: int = 1,
    include_cluster: bool = True,
) -> Generator[tuple[Client, list[str], list[str], dict[str, int]], None, None]:
    """Run a local Connect HTTP/1 server serving GetCluster, GetClusterRunnerEnvironment, and NextTask."""
    env_requests: list[str] = []
    rpc_paths: list[str] = []
    state = {"pending_tasks": pending_tasks}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002, ARG002
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            if self.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            rpc_paths.append(self.path)

            if self.path == "/workflows.v1.WorkflowsService/GetCluster":
                response_bytes = workflows_pb.Cluster(slug=resolved_slug, display_name="Dev").to_binary()
            elif self.path == "/workflows.v1.WorkflowsService/GetClusterRunnerEnvironment":
                req = workflows_pb.GetClusterRunnerEnvironmentRequest.from_binary(body)
                env_requests.append(req.cluster_slug)
                cluster_msg = (
                    workflows_pb.Cluster(
                        slug=resolved_slug,
                        display_name="Dev",
                        deployed_releases=[workflows_pb.Workflow(reference="org/wf", name="wf")],
                    )
                    if include_cluster
                    else None
                )
                response_bytes = workflows_pb.GetClusterRunnerEnvironmentResponse(
                    cluster=cluster_msg,
                    environment_variables=env_vars,
                ).to_binary()
            elif self.path == "/workflows.v1.TaskService/NextTask":
                req = task_pb.NextTaskRequest.from_binary(body)
                if req.has_field("computed_task") or state["pending_tasks"] <= 0:
                    response_bytes = task_pb.NextTaskResponse(
                        idling=task_pb.IdlingResponse(suggested_idling_duration=Duration(seconds=1))
                    ).to_binary()
                else:
                    state["pending_tasks"] -= 1
                    task_msg = core_pb.Task(
                        id=uuid_to_uuid_message(uuid4()),
                        identifier=core_pb.TaskIdentifier(name=task_class.__name__, version="v0.0"),
                        input=task_class()._serialize(),
                        job=core_pb.Job(id=uuid_to_uuid_message(uuid4()), name="env-test"),
                        lease=core_pb.TaskLease(
                            lease=Duration(seconds=60), recommended_wait_until_next_extension=Duration(seconds=30)
                        ),
                    )
                    response_bytes = task_pb.NextTaskResponse(next_task=task_msg).to_binary()
            else:
                response_bytes = b""

            self.send_response(200)
            self.send_header("Content-Type", "application/proto")
            self.send_header("Content-Length", str(len(response_bytes)))
            self.end_headers()
            self.wfile.write(response_bytes)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with (
            patch("tilebox.workflows.client.WorkflowTracer", return_value=NoopWorkflowTracer()),
            patch("tilebox.workflows.client._LeaseRenewer", return_value=MagicMock()),
        ):
            client = Client(url=f"http://127.0.0.1:{server.server_port}", token="runner-token", transport="http1")  # noqa: S106
            yield client, env_requests, rpc_paths, state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_direct_runner_loads_and_restores_cluster_environment(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    observed_in_context: list[dict[str, str | None]] = []
    observed_in_task: list[dict[str, str | None]] = []

    def _snapshot() -> dict[str, str | None]:
        return {
            key: os.environ.get(key)
            for key in (
                "LOCAL_ONLY",
                "SHARED_VAR",
                "CLUSTER_ONLY",
                "PROVIDER_SECRET",
                "TILEBOX_API_KEY",
                "TILEBOX_API_URL",
                "TILEBOX_DEBUG",
                "PYTHONUNBUFFERED",
                "TILEBOX_RUNTIME_TOKEN",
            )
        }

    class EnvAwareContext(RunnerContext):
        def __init__(self, tracer: WorkflowTracer | None = None) -> None:
            super().__init__(tracer)
            self.init_value = os.environ.get("PROVIDER_SECRET")
            observed_in_context.append(_snapshot())

    class InspectEnvTask(Task):
        def execute(self, context: ExecutionContext) -> None:
            assert isinstance(context.runner_context, EnvAwareContext)
            assert context.runner_context.init_value == "top-secret-v1"
            observed_in_task.append(_snapshot())

    host_env = {
        "LOCAL_ONLY": "keep-local",
        "SHARED_VAR": "local-value",
        "TILEBOX_API_KEY": "host-api-key",
        "TILEBOX_API_URL": "https://host.example",
        "TILEBOX_DEBUG": "false",
    }
    for key, val in host_env.items():
        monkeypatch.setenv(key, val)
    for key in ("CLUSTER_ONLY", "PROVIDER_SECRET", "PYTHONUNBUFFERED", "TILEBOX_RUNTIME_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    restored_expected = {
        **host_env,
        "CLUSTER_ONLY": None,
        "PROVIDER_SECRET": None,
        "PYTHONUNBUFFERED": None,
        "TILEBOX_RUNTIME_TOKEN": None,
    }

    env_vars = [
        resource_pb.RunnerEnvironmentVariable(name="SHARED_VAR", value="cluster-v1", is_secret=False),
        resource_pb.RunnerEnvironmentVariable(name="CLUSTER_ONLY", value="from-cluster", is_secret=False),
        resource_pb.RunnerEnvironmentVariable(name="PROVIDER_SECRET", value="top-secret-v1", is_secret=True),
        resource_pb.RunnerEnvironmentVariable(name="TILEBOX_API_KEY", value="injected-api-key", is_secret=True),
        resource_pb.RunnerEnvironmentVariable(name="TILEBOX_API_URL", value="https://evil.invalid", is_secret=False),
        resource_pb.RunnerEnvironmentVariable(name="tilebox_debug", value="1", is_secret=False),
        resource_pb.RunnerEnvironmentVariable(name="PYTHONUNBUFFERED", value="0", is_secret=False),
        resource_pb.RunnerEnvironmentVariable(
            name="TILEBOX_RUNTIME_TOKEN", value="injected-runtime-tok", is_secret=True
        ),
    ]

    caplog.set_level(logging.DEBUG, logger=internal_logger.name)
    with _cluster_env_server("resolved-default-slug", env_vars, InspectEnvTask, pending_tasks=1) as (
        client,
        env_requests,
        rpc_paths,
        state,
    ):
        task_runner = Runner(tasks=[InspectEnvTask], context=EnvAwareContext).connect_to(client)

        assert env_requests == [""]
        assert "/workflows.v1.WorkflowsService/GetCluster" not in rpc_paths
        assert _snapshot() == restored_expected
        assert task_runner._cluster_environment is not None
        assert task_runner._cluster_environment.cluster.deployed_workflows == []
        assert "top-secret-v1" not in repr(task_runner._cluster_environment)

        task_runner.run_all()
        assert env_requests == [""]
        assert _snapshot() == restored_expected

        # A second run_all() reuses the saved snapshot offline; client.runner() shares the same default behavior.
        state["pending_tasks"] = 1
        task_runner.run_all()
        assert env_requests == [""]
        assert _snapshot() == restored_expected

        state["pending_tasks"] = 1
        client.runner(tasks=[InspectEnvTask], context=EnvAwareContext).run_all()
        assert env_requests == ["", ""]
        assert _snapshot() == restored_expected

    active_expected = {
        **restored_expected,
        "SHARED_VAR": "cluster-v1",
        "CLUSTER_ONLY": "from-cluster",
        "PROVIDER_SECRET": "top-secret-v1",
    }
    assert observed_in_context == [active_expected, active_expected]
    assert observed_in_task == [active_expected, active_expected, active_expected]

    rendered_logs = " ".join(f"{record.getMessage()} {record.__dict__}" for record in caplog.records)
    for forbidden in ("top-secret-v1", "injected-api-key", "https://evil.invalid", "injected-runtime-tok"):
        assert forbidden not in rendered_logs
    skipped_warnings = [r for r in caplog.records if "Skipped protected environment variable" in r.getMessage()]
    # Once per connected runner (not repeated across RunnerContext init and multiple run_all calls).
    assert len(skipped_warnings) == 2


def test_direct_runner_restores_env_when_custom_context_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHARED_VAR", "before-error")
    monkeypatch.delenv("CLUSTER_ONLY", raising=False)
    seen_during_init: list[tuple[str | None, str | None]] = []

    class FailingContext(RunnerContext):
        def __init__(self, tracer: WorkflowTracer | None = None) -> None:
            super().__init__(tracer)
            seen_during_init.append((os.environ.get("SHARED_VAR"), os.environ.get("CLUSTER_ONLY")))
            raise RuntimeError("boom during context init")

    env_vars = [
        resource_pb.RunnerEnvironmentVariable(name="SHARED_VAR", value="from-cluster", is_secret=False),
        resource_pb.RunnerEnvironmentVariable(name="CLUSTER_ONLY", value="temp-value", is_secret=False),
    ]
    with (
        _cluster_env_server("dev", env_vars, Task, pending_tasks=0) as (client, _, _, _),
        pytest.raises(RuntimeError, match="boom during context init"),
    ):
        Runner(context=FailingContext).connect_to(client, cluster="dev")

    assert seen_during_init == [("from-cluster", "temp-value")]
    assert os.environ["SHARED_VAR"] == "before-error"
    assert "CLUSTER_ONLY" not in os.environ


def test_direct_runner_opt_out_skips_cluster_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    observed_in_context: list[str | None] = []
    observed_in_task: list[str | None] = []

    class NoEnvContext(RunnerContext):
        def __init__(self, tracer: WorkflowTracer | None = None) -> None:
            super().__init__(tracer)
            observed_in_context.append(os.environ.get("CLUSTER_ONLY"))

    class ReadVarTask(Task):
        def execute(self, context: ExecutionContext) -> None:  # noqa: ARG002
            observed_in_task.append(os.environ.get("CLUSTER_ONLY"))

    monkeypatch.delenv("CLUSTER_ONLY", raising=False)
    env_vars = [resource_pb.RunnerEnvironmentVariable(name="CLUSTER_ONLY", value="should-not-load", is_secret=False)]

    with _cluster_env_server("dev", env_vars, ReadVarTask, pending_tasks=1) as (
        client,
        env_requests,
        rpc_paths,
        state,
    ):
        Runner(tasks=[ReadVarTask], context=NoEnvContext).connect_to(
            client, cluster="dev", load_cluster_environment=False
        ).run_all()
        state["pending_tasks"] = 1
        client.runner(
            cluster="dev", tasks=[ReadVarTask], context=NoEnvContext, load_cluster_environment=False
        ).run_all()

    assert env_requests == []
    assert "/workflows.v1.WorkflowsService/GetClusterRunnerEnvironment" not in rpc_paths
    assert observed_in_context == [None, None]
    assert observed_in_task == [None, None]
    assert "CLUSTER_ONLY" not in os.environ


def test_direct_runner_run_forever_applies_and_restores_on_interrupt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHARED_VAR", "before-interrupt")
    monkeypatch.delenv("TEMP_SECRET", raising=False)
    seen_during_run: list[tuple[str | None, str | None]] = []

    def _interrupt_after_checking_env(*_args: object, **_kwargs: object) -> None:
        seen_during_run.append((os.environ.get("SHARED_VAR"), os.environ.get("TEMP_SECRET")))
        raise KeyboardInterrupt

    service = MagicMock()
    service.next_task.side_effect = _interrupt_after_checking_env
    cluster_environment = _ClusterEnvironment(
        Cluster(slug="dev", display_name="Dev", deletable=False),
        {"SHARED_VAR": "from-cluster", "TEMP_SECRET": "secret-val"},
    )

    runner = TaskRunner(
        service,
        "dev",
        Runner(),
        NoopWorkflowTracer(),
        MagicMock(),
        RunnerContext(NoopWorkflowTracer()),
        MagicMock(),
        MagicMock(),
        clients=MagicMock(),
        cluster_environment=cluster_environment,
    )

    with pytest.raises(KeyboardInterrupt):
        runner.run_forever()

    assert seen_during_run == [("from-cluster", "secret-val")]
    assert os.environ["SHARED_VAR"] == "before-interrupt"
    assert "TEMP_SECRET" not in os.environ


def test_cluster_environment_missing_cluster_and_windows_case_collision(monkeypatch: pytest.MonkeyPatch) -> None:
    with (
        _cluster_env_server("dev", [], Task, pending_tasks=0, include_cluster=False) as (client, _, _, _),
        pytest.raises(ValueError, match="missing cluster metadata"),
    ):
        Runner().connect_to(client, cluster="dev")

    class _WindowsEnviron(MutableMapping[str, str]):
        def __init__(self, initial: dict[str, str]) -> None:
            self._data = {key.upper(): value for key, value in initial.items()}

        def __getitem__(self, key: str) -> str:
            return self._data[key.upper()]

        def __setitem__(self, key: str, value: str) -> None:
            self._data[key.upper()] = value

        def __delitem__(self, key: str) -> None:
            del self._data[key.upper()]

        def __iter__(self) -> Iterator[str]:
            return iter(self._data)

        def __len__(self) -> int:
            return len(self._data)

    fake_environ = _WindowsEnviron({"HOST_ONLY": "keep", "SHARED": "host-val"})
    monkeypatch.setattr(os, "environ", fake_environ)
    monkeypatch.setattr(os, "name", "nt")

    env = _ClusterEnvironment(
        Cluster(slug="dev", display_name="Dev", deletable=False),
        {"custom_var": "val1", "CUSTOM_VAR": "val2", "shared": "cluster1", "SHARED": "cluster2"},
    )
    with env.apply():
        assert fake_environ["CUSTOM_VAR"] == "val2"
        assert fake_environ["SHARED"] == "cluster2"

    assert dict(fake_environ) == {"HOST_ONLY": "keep", "SHARED": "host-val"}
