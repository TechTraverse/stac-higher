"""Database integration tests — auto-skip unless DATABASE_URL is set.

Run locally against the compose Postgres:

    DATABASE_URL=postgresql://username:password@localhost:5433/postgis \
        uv run pytest tests/test_integration_db.py
"""

import os

import pytest

DATABASE_URL = os.environ.get("DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not DATABASE_URL, reason="DATABASE_URL not set — skipping DB integration tests"
)

SCHEMA = "procrastinate_itest"


@pytest.fixture
async def queue():
    import psycopg

    from pipeline.queue.procrastinate_backend import ProcrastinateQueue

    queue = ProcrastinateQueue(DATABASE_URL, schema=SCHEMA)
    yield queue
    async with await psycopg.AsyncConnection.connect(DATABASE_URL, autocommit=True) as conn:
        await conn.execute(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE')


async def test_setup_is_idempotent_and_enqueue_works(queue):
    await queue.setup()
    await queue.setup()  # second run must be a no-op, not an error
    await queue.check_connection()

    async def handler(**kw):
        pass

    queue.register_task(handler, name="jobs.itest", timeout_seconds=None)
    result = await queue.enqueue("jobs.itest", {"n": 1})
    assert result.job_id is not None and result.job_id.isdigit()
    assert result.coalesced is False

    batch_ids = await queue.enqueue_batch("jobs.itest", [{"n": 2}, {"n": 3}])
    assert len(batch_ids) == 2


async def test_queueing_lock_coalesces_and_lock_reaches_the_row(queue):
    """Spec §5.1 against real Procrastinate: the second defer with the same
    queueing_lock is coalesced (not raised), another lock is accepted, and
    both locks are stored on the job row."""
    import psycopg

    from pipeline.queue.interface import Enqueued

    await queue.setup()

    async def handler(**kw):
        pass

    queue.register_task(handler, name="jobs.locked", timeout_seconds=None)
    first = await queue.enqueue("jobs.locked", {"n": 1}, lock="cube:a", queueing_lock="cube:a")
    second = await queue.enqueue("jobs.locked", {"n": 2}, lock="cube:a", queueing_lock="cube:a")
    other = await queue.enqueue("jobs.locked", {"n": 3}, lock="cube:b", queueing_lock="cube:b")
    await queue.aclose()

    assert first.coalesced is False and first.job_id is not None
    assert second == Enqueued(job_id=None, coalesced=True)
    assert other.coalesced is False

    async with await psycopg.AsyncConnection.connect(DATABASE_URL) as conn:
        cur = await conn.execute(
            f'SELECT lock, queueing_lock FROM "{SCHEMA}".procrastinate_jobs WHERE id = %s',
            (int(first.job_id),),
        )
        assert await cur.fetchone() == ("cube:a", "cube:a")


async def test_retry_stalled_against_real_procrastinate(queue):
    """Decision 14 against real Procrastinate. A 'doing' job with no worker row
    (a dead worker, pruned) is requeued. One whose queueing_lock a waiting job
    already holds is closed as failed. A job on a live worker is left alone."""
    import psycopg

    await queue.setup()

    async def handler(**kw):
        pass

    queue.register_task(handler, name="jobs.locked", timeout_seconds=None)
    lone = await queue.enqueue("jobs.locked", {"n": 1}, lock="cube:a", queueing_lock="cube:a")
    covered = await queue.enqueue("jobs.locked", {"n": 2}, lock="cube:b", queueing_lock="cube:b")
    live = await queue.enqueue("jobs.locked", {"n": 3}, lock="cube:c", queueing_lock="cube:c")
    jobs = f'"{SCHEMA}".procrastinate_jobs'
    # Procrastinate's status trigger names its enum type unqualified, so the
    # raw connection needs the queue's search_path, like the backend's pool.
    async with await psycopg.AsyncConnection.connect(
        DATABASE_URL, autocommit=True, options=f"-c search_path={SCHEMA},public"
    ) as conn:
        await conn.execute(
            f"UPDATE {jobs} SET status = 'doing', worker_id = NULL WHERE id = ANY(%s)",
            ([int(lone.job_id), int(covered.job_id)],),
        )
        cur = await conn.execute(
            f'INSERT INTO "{SCHEMA}".procrastinate_workers DEFAULT VALUES RETURNING id'
        )
        worker_id = (await cur.fetchone())[0]
        await conn.execute(
            f"UPDATE {jobs} SET status = 'doing', worker_id = %s WHERE id = %s",
            (worker_id, int(live.job_id)),
        )
    # 'covered' is doing, so it holds no queueing lock: a new wake is accepted.
    waiting = await queue.enqueue("jobs.locked", {"n": 4}, lock="cube:b", queueing_lock="cube:b")
    assert waiting.coalesced is False

    assert await queue.retry_stalled("jobs.locked") == 2
    await queue.aclose()

    by_name = {"lone": lone, "covered": covered, "live": live, "waiting": waiting}
    ids = {int(result.job_id): name for name, result in by_name.items()}
    async with await psycopg.AsyncConnection.connect(DATABASE_URL) as conn:
        cur = await conn.execute(
            f"SELECT id, status::text FROM {jobs} WHERE id = ANY(%s)", (list(ids),)
        )
        statuses = {ids[row[0]]: row[1] for row in await cur.fetchall()}
    assert statuses == {"lone": "todo", "covered": "failed", "live": "doing", "waiting": "todo"}


async def test_a_handler_that_never_returns_is_cancelled_and_retried(queue):
    """#224 against real Procrastinate: the timeout fails the attempt, the
    task's RetrySpec retries it, and the job ends `failed` — not `doing`
    forever with its worker still beating (which retry_stalled never sees)."""
    import asyncio

    import psycopg

    from pipeline.queue.interface import RetrySpec

    await queue.setup()
    attempts = 0

    async def hang(**kw):
        nonlocal attempts
        attempts += 1
        await asyncio.Event().wait()

    queue.register_task(
        hang, name="jobs.hang", timeout_seconds=1, retry=RetrySpec(max_attempts=2)
    )
    job = await queue.enqueue("jobs.hang", {"n": 1})
    # wait=False: work until the queue is empty, then return. The retry is
    # scheduled immediately (wait_seconds=0), so both attempts run here.
    await asyncio.wait_for(
        queue.app.run_worker_async(
            concurrency=1, wait=False, install_signal_handlers=False
        ),
        timeout=30,
    )
    await queue.aclose()

    # Cancelled, then retried. Not `== 2`: Procrastinate's max_attempts counts
    # RETRIES, so a RetrySpec runs one attempt more than its documented total
    # (a pre-existing mapping bug, out of scope here) — this test asserts only
    # what #224 needs, and holds whichever way that is fixed.
    assert attempts >= 2
    async with await psycopg.AsyncConnection.connect(DATABASE_URL) as conn:
        cur = await conn.execute(
            f'SELECT status FROM "{SCHEMA}".procrastinate_jobs WHERE id = %s',
            (int(job.job_id),),
        )
        (status,) = await cur.fetchone()
    assert status == "failed"


async def test_stalled_job_recovery_requeues_every_task_type(queue):
    """#227 against real Procrastinate: 'doing' jobs of ANY task on a dead
    worker (row gone, or heartbeat older than the horizon) go back to
    'todo'; one at the stall cap is closed 'failed'; a live worker's job is
    left alone."""
    import psycopg

    from pipeline.config import Settings
    from pipeline.jobs import stalled_jobs
    from pipeline.queue.procrastinate_backend import (
        MAX_STALLED_ATTEMPTS,
        STALLED_WORKER_SECONDS,
    )

    await queue.setup()

    async def handler(**kw):
        pass

    for name in ("jobs.trigger", "jobs.finalize", "jobs.capped", "jobs.live"):
        queue.register_task(handler, name=name, timeout_seconds=None)
    trigger = await queue.enqueue("jobs.trigger", {"items": [{"item_id": "a"}]})
    finalize = await queue.enqueue("jobs.finalize", {"run_id": "r1"})
    capped = await queue.enqueue("jobs.capped", {})
    live = await queue.enqueue("jobs.live", {})
    jobs = f'"{SCHEMA}".procrastinate_jobs'
    workers = f'"{SCHEMA}".procrastinate_workers'
    async with await psycopg.AsyncConnection.connect(
        DATABASE_URL, autocommit=True, options=f"-c search_path={SCHEMA},public"
    ) as conn:
        cur = await conn.execute(
            f"INSERT INTO {workers} (last_heartbeat)"
            " VALUES (now() - make_interval(secs => %s)) RETURNING id",
            (STALLED_WORKER_SECONDS + 1,),
        )
        dead_worker = (await cur.fetchone())[0]
        cur = await conn.execute(f"INSERT INTO {workers} DEFAULT VALUES RETURNING id")
        live_worker = (await cur.fetchone())[0]
        # A SIGKILLed worker keeps its row with a stale heartbeat...
        await conn.execute(
            f"UPDATE {jobs} SET status = 'doing', worker_id = %s WHERE id = ANY(%s)",
            (dead_worker, [int(trigger.job_id), int(capped.job_id)]),
        )
        # ...or the row is already pruned (worker_id NULL).
        await conn.execute(
            f"UPDATE {jobs} SET status = 'doing', worker_id = NULL WHERE id = %s",
            (int(finalize.job_id),),
        )
        await conn.execute(
            f"UPDATE {jobs} SET attempts = %s WHERE id = %s",
            (MAX_STALLED_ATTEMPTS, int(capped.job_id)),
        )
        await conn.execute(
            f"UPDATE {jobs} SET status = 'doing', worker_id = %s WHERE id = %s",
            (live_worker, int(live.job_id)),
        )

    stalled_jobs.register(queue, Settings.from_env(env={}))
    assert await stalled_jobs.recover_stalled_jobs(queue) == 3
    await queue.aclose()

    ids = {
        int(trigger.job_id): "trigger",
        int(finalize.job_id): "finalize",
        int(capped.job_id): "capped",
        int(live.job_id): "live",
    }
    async with await psycopg.AsyncConnection.connect(DATABASE_URL) as conn:
        cur = await conn.execute(
            f"SELECT id, status::text, attempts FROM {jobs} WHERE id = ANY(%s)", (list(ids),)
        )
        rows = {ids[r[0]]: (r[1], r[2]) for r in await cur.fetchall()}
    assert rows == {
        "trigger": ("todo", 1),
        "finalize": ("todo", 1),
        # finish_job on a 'doing' job bumps attempts once more
        "capped": ("failed", MAX_STALLED_ATTEMPTS + 1),
        "live": ("doing", 0),
    }
