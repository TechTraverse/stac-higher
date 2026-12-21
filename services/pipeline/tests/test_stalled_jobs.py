"""#227: a job abandoned by a dead worker, of any type, runs again."""

import logging

from pipeline.config import Settings
from pipeline.jobs import stalled_jobs
from pipeline.jobs.process import JOB_TRIGGER
from pipeline.queue.memory import InMemoryQueue

SETTINGS = Settings.from_env(env={})


async def test_a_job_abandoned_mid_run_is_picked_up_again():
    """The issue's case: a process trigger's item batch exists only in the
    job's arguments, so nothing but the queue can bring it back."""
    queue = InMemoryQueue()
    stalled_jobs.register(queue, SETTINGS)
    ran: list[tuple[str, list[str]]] = []

    async def process_trigger(source_id, process_id, items):
        ran.append((process_id, [i["item_id"] for i in items]))

    queue.register_task(process_trigger, name=JOB_TRIGGER, timeout_seconds=None)
    job = await queue.enqueue(
        JOB_TRIGGER,
        {"source_id": "s1", "process_id": "p1", "items": [{"item_id": "a"}, {"item_id": "b"}]},
    )
    queue.strand(job.job_id)  # SIGKILL mid-job: running, on a dead worker
    await queue.run_pending()
    assert ran == []  # nothing runs a stranded job by itself

    await queue.run_periodic(stalled_jobs.JOB_NAME, timestamp=0)
    await queue.run_pending()
    assert ran == [("p1", ["a", "b"])]


async def test_a_stranded_job_a_waiting_one_covers_is_closed_not_rerun():
    queue = InMemoryQueue()
    stalled_jobs.register(queue, SETTINGS)
    ran: list[int] = []
    queue.register_task(lambda n: ran.append(n), name="jobs.tick", timeout_seconds=None)
    first = await queue.enqueue("jobs.tick", {"n": 1}, queueing_lock="tick")
    queue.strand(first.job_id)
    await queue.enqueue("jobs.tick", {"n": 2}, queueing_lock="tick")
    await queue.run_periodic(stalled_jobs.JOB_NAME, timestamp=0)
    await queue.run_pending()
    assert ran == [2]
    assert [j.status for j in queue.jobs] == ["failed", "done"]


async def test_live_jobs_are_left_alone():
    queue = InMemoryQueue()
    stalled_jobs.register(queue, SETTINGS)
    queue.register_task(lambda: None, name="jobs.live", timeout_seconds=None)
    job = await queue.enqueue("jobs.live", {})
    queue.jobs[0].status = "running"  # running on a LIVE worker (not stranded)
    assert await stalled_jobs.recover_stalled_jobs(queue) == 0
    assert queue.jobs[0].status == "running" and job.job_id == queue.jobs[0].id


async def test_the_tick_logs_what_it_handled(caplog):
    queue = InMemoryQueue()
    stalled_jobs.register(queue, SETTINGS)
    queue.register_task(lambda: None, name="jobs.any", timeout_seconds=None)
    job = await queue.enqueue("jobs.any", {})
    queue.strand(job.job_id)
    with caplog.at_level(logging.WARNING, logger="pipeline.jobs.stalled_jobs"):
        await queue.run_periodic(stalled_jobs.JOB_NAME, timestamp=1700000000)
    [record] = [r for r in caplog.records if r.name == "pipeline.jobs.stalled_jobs"]
    assert (record.jobs, record.scheduled_timestamp) == (1, 1700000000)


def test_it_runs_every_minute():
    queue = InMemoryQueue()
    stalled_jobs.register(queue, SETTINGS)
    assert queue.periodic[stalled_jobs.JOB_NAME].cron == "* * * * *"
