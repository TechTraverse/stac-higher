"""M3-G: the hourly prune of Procrastinate's own tables, keeping failures for a window."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from pipeline.config import Settings
from pipeline.jobs.queue_retention import CRON, JOB_NAME, register, retention_tick
from pipeline.queue.memory import InMemoryQueue


@dataclass
class RecordingQueue(InMemoryQueue):
    """An InMemoryQueue that records prune calls and serves scripted counts."""

    prunes: list[tuple[int, bool]] = field(default_factory=list)
    counts: list[dict[str, int]] = field(default_factory=list)

    async def delete_old_jobs(self, *, nb_hours: int, include_failed: bool) -> None:
        self.prunes.append((nb_hours, include_failed))

    async def count_jobs_by_status(self) -> dict[str, int]:
        return self.counts.pop(0) if self.counts else {}


@pytest.mark.asyncio
async def test_prunes_stragglers_then_failed_past_their_window():
    queue = RecordingQueue(counts=[{"succeeded": 10, "failed": 3}, {"succeeded": 0, "failed": 1}])
    result = await retention_tick(queue, retention_hours=24, failed_retention_hours=720)
    assert queue.prunes == [(24, False), (720, True)]
    assert result.before == {"succeeded": 10, "failed": 3}
    assert result.after == {"succeeded": 0, "failed": 1}


@pytest.mark.asyncio
async def test_zero_failed_retention_never_prunes_failed():
    queue = RecordingQueue(counts=[{"failed": 3}, {"failed": 3}])
    await retention_tick(queue, retention_hours=24, failed_retention_hours=0)
    assert queue.prunes == [(24, False)]


@pytest.mark.asyncio
async def test_rows_gauge_and_pruned_counter_are_set():
    from pipeline.metrics import QUEUE_JOBS_PRUNED, QUEUE_JOBS_ROWS

    queue = RecordingQueue(counts=[{"succeeded": 10, "failed": 3}, {"succeeded": 2, "failed": 3}])
    before = QUEUE_JOBS_PRUNED.labels(status="succeeded")._value.get()
    await retention_tick(queue, retention_hours=24, failed_retention_hours=720)
    assert QUEUE_JOBS_ROWS.labels(status="succeeded")._value.get() == 2
    assert QUEUE_JOBS_ROWS.labels(status="failed")._value.get() == 3
    assert QUEUE_JOBS_PRUNED.labels(status="succeeded")._value.get() - before == 8


@pytest.mark.asyncio
async def test_a_status_that_empties_is_zeroed_not_left_stale():
    from pipeline.metrics import QUEUE_JOBS_ROWS

    queue = RecordingQueue(counts=[{"cancelled": 4}, {}])
    await retention_tick(queue, retention_hours=24, failed_retention_hours=720)
    assert QUEUE_JOBS_ROWS.labels(status="cancelled")._value.get() == 0


def test_job_registered_hourly_offset():
    queue = InMemoryQueue()
    register(queue, Settings.from_env(env={}))
    assert JOB_NAME in queue.periodic
    assert queue.periodic[JOB_NAME].cron == CRON == "41 * * * *"


def test_build_queue_includes_queue_retention():
    from pipeline.main import build_queue

    queue = build_queue(Settings.from_env(env={}))
    assert JOB_NAME in set(queue.app.tasks)
