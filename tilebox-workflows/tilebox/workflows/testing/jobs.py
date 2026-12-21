"""In-memory recording stub for ``context.jobs``."""

from __future__ import annotations

import os
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from tilebox.errors import NotFoundError
from tilebox.workflows.clusters.client import ClusterSlugLike, to_cluster_slug
from tilebox.workflows.data import ExecutionStats, Job, JobState, TaskState
from tilebox.workflows.task import Task
from tilebox.workflows.testing.storage import _resolve_storage_event_task


def _uuid7() -> UUID:
    """Generate an RFC 9562 UUIDv7 whose top 48 bits encode UTC Unix milliseconds."""
    timestamp_ms = time.time_ns() // 1_000_000
    rand_bytes = os.urandom(10)
    rand_a = int.from_bytes(rand_bytes[:2], "big") & 0x0FFF
    rand_b = int.from_bytes(rand_bytes[2:], "big") & ((1 << 62) - 1)
    value = ((timestamp_ms & ((1 << 48) - 1)) << 80) | (0x7 << 76) | (rand_a << 64) | (0x2 << 62) | rand_b
    return UUID(int=value)


def _to_job_id(job_or_id: Job | UUID | str) -> UUID:
    if isinstance(job_or_id, Job):
        return job_or_id.id
    if isinstance(job_or_id, UUID):
        return job_or_id
    return UUID(job_or_id)


@dataclass(frozen=True, slots=True)
class SubmittedJob:
    """Record of a job submitted through :class:`InMemoryJobClient`."""

    job: Job
    tasks: tuple[Task, ...]
    clusters: tuple[str, ...]
    max_retries: int
    workflow: Any = None


class InMemoryJobClient:
    """In-memory stand-in for `tilebox.workflows.jobs.client.JobClient` used in tests.

    Round-trips submitted tasks through serialization to catch non-serializable inputs, records
    every submission in `submitted`, and supports `find()`, `query()`, `retry()`, and `cancel()`.
    """

    def __init__(self) -> None:
        self._submitted: list[SubmittedJob] = []
        self._jobs: dict[UUID, Job] = {}

    @property
    def submitted(self) -> tuple[SubmittedJob, ...]:
        """Jobs submitted via :meth:`submit`, in submission order."""
        return tuple(self._submitted)

    def submit(
        self,
        job_name: str,
        root_task_or_tasks: Task | Sequence[Task],
        cluster: ClusterSlugLike | Sequence[ClusterSlugLike] | None = None,
        max_retries: int = 0,
        *,
        workflow: Any = None,
    ) -> Job:
        tasks = [root_task_or_tasks] if isinstance(root_task_or_tasks, Task) else list(root_task_or_tasks)
        if not tasks:
            raise ValueError("At least one task must be submitted.")

        if cluster is None or isinstance(cluster, ClusterSlugLike):
            slugs = [to_cluster_slug(cluster or "")] * len(tasks)
        else:
            slugs = [to_cluster_slug(c) for c in cluster]

        if len(tasks) != len(slugs):
            raise ValueError(
                f"Mismatch in number of provided clusters and tasks. Expected either one cluster to use for each task, "
                f"or exactly one cluster per task. But got {len(tasks)} tasks and {len(slugs)} clusters."
            )

        # Round-trip each task to catch non-serializable inputs in tests.
        deserialized = tuple(
            type(task)._deserialize(_resolve_storage_event_task(task)._serialize())  # noqa: SLF001
            for task in tasks
        )

        job_id = _uuid7()
        job = Job(
            id=job_id,
            name=job_name,
            trace_parent=f"00-{job_id.hex}-{os.urandom(8).hex()}-01",
            state=JobState.SUBMITTED,
            submitted_at=datetime.now(UTC),
            progress=[],
            execution_stats=ExecutionStats(
                None,
                None,
                timedelta(),
                timedelta(),
                0.0,
                len(deserialized),
                {TaskState.QUEUED: len(deserialized)},
            ),
        )
        self._jobs[job_id] = job
        self._submitted.append(
            SubmittedJob(
                job=job,
                tasks=deserialized,
                clusters=tuple(slugs),
                max_retries=max_retries,
                workflow=workflow,
            )
        )
        return job

    def find(self, job_id: Job | UUID | str) -> Job:
        uid = _to_job_id(job_id)
        job = self._jobs.get(uid)
        if job is None:
            raise NotFoundError(f"Job {uid} not found.")
        return job

    def cancel(self, job_or_id: Job | UUID | str) -> None:
        uid = _to_job_id(job_or_id)
        job = self.find(uid)
        self._jobs[uid] = replace(job, state=JobState.CANCELED)

    def retry(self, job_or_id: Job | UUID | str) -> int:
        self.find(job_or_id)
        return 0
