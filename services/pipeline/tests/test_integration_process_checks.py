"""The #55 `process_checks` repo SQL — auto-skips unless DATABASE_URL is set.

    DATABASE_URL=postgresql://username:password@localhost:5433/postgis \
        uv run pytest tests/test_integration_process_checks.py

The drain's behaviour is unit-tested against `FakeProcessRepo`; this file
proves the Postgres statements behind the seam do what the fake models:
expiry, the claim (with its `deleted` join), the finishable sweep, the lost
sweep, the `finish_check` guard, and the history sweep's retention delete.

Safe against a shared database: the process is soft-deleted, so a live drain
that claimed one of these checks would refuse it and start no run. The
expire/lost sweeps are global UPDATEs, so their cutoffs sit in 1991 and the
rows they target in 1990 — nothing real is that old. The claim targets rows
dated 2100 with a 2099 floor for the same reason. The retention delete uses a
~82-year window against rows finished in 1920.
"""

import datetime as dt
import json
import os
import uuid

import psycopg
import pytest

DATABASE_URL = os.environ.get("DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="DATABASE_URL not set")

OLD = dt.datetime(1990, 1, 1, tzinfo=dt.UTC)
OLD_CUTOFF = dt.datetime(1991, 1, 1, tzinfo=dt.UTC)
FUTURE = dt.datetime(2100, 1, 1, tzinfo=dt.UTC)
FUTURE_FLOOR = dt.datetime(2099, 1, 1, tzinfo=dt.UTC)


@pytest.fixture
async def proc():
    """A soft-deleted, disabled process + revision; every check and run is removed after."""
    process_id, revision_id = str(uuid.uuid4()), str(uuid.uuid4())
    async with await psycopg.AsyncConnection.connect(DATABASE_URL, autocommit=True) as conn:
        await conn.execute(
            "INSERT INTO stac_higher.processes"
            " (id, name, group_id, created_by, enabled, deleted_at)"
            " VALUES (%s, %s, 'itest', 'itest', false, now())",
            (process_id, f"itest-checks-{process_id[:8]}"),
        )
        await conn.execute(
            "INSERT INTO stac_higher.process_revisions (id, process_id, created_by)"
            " VALUES (%s, %s, 'itest')",
            (revision_id, process_id),
        )
    try:
        yield {"process_id": process_id, "revision_id": revision_id}
    finally:
        async with await psycopg.AsyncConnection.connect(DATABASE_URL, autocommit=True) as conn:
            await conn.execute(
                "DELETE FROM stac_higher.process_checks WHERE process_id = %s", (process_id,)
            )
            await conn.execute(
                "DELETE FROM stac_higher.process_runs WHERE process_id = %s", (process_id,)
            )
            await conn.execute(
                "DELETE FROM stac_higher.process_revisions WHERE id = %s", (revision_id,)
            )
            await conn.execute("DELETE FROM stac_higher.processes WHERE id = %s", (process_id,))


async def _check(
    proc, *, requested_at, status="pending", run_id=None, finished_at=None
) -> str:
    async with await psycopg.AsyncConnection.connect(DATABASE_URL, autocommit=True) as conn:
        cur = await conn.execute(
            "INSERT INTO stac_higher.process_checks"
            " (process_id, revision_id, requested_by, requested_at, status, run_id,"
            "  finished_at)"
            " VALUES (%s, %s, 'itest', %s, %s, %s, %s) RETURNING id",
            (proc["process_id"], proc["revision_id"], requested_at, status, run_id,
             finished_at),
        )
        return str((await cur.fetchone())[0])


async def _run(proc, *, status, outputs=(), error=None) -> str:
    async with await psycopg.AsyncConnection.connect(DATABASE_URL, autocommit=True) as conn:
        cur = await conn.execute(
            "INSERT INTO stac_higher.process_runs"
            " (process_id, revision_id, status, is_test, output_items, error,"
            "  rate_deferred_until)"
            " VALUES (%s, %s, %s, true, %s::jsonb, %s, %s) RETURNING id",
            (proc["process_id"], proc["revision_id"], status,
             json.dumps(list(outputs)), error, FUTURE),
        )
        return str((await cur.fetchone())[0])


async def _state(check_id):
    async with await psycopg.AsyncConnection.connect(DATABASE_URL, autocommit=True) as conn:
        cur = await conn.execute(
            "SELECT status, result, finished_at IS NOT NULL, run_id::text"
            "  FROM stac_higher.process_checks WHERE id = %s",
            (check_id,),
        )
        return await cur.fetchone()


def _repo():
    from pipeline.process.repo import PgProcessRepo

    return PgProcessRepo(DATABASE_URL)


async def test_expire_fails_only_pending_checks_before_the_cutoff(proc):
    stale = await _check(proc, requested_at=OLD)
    fresh = await _check(proc, requested_at=FUTURE)
    running = await _check(proc, requested_at=OLD, status="running")

    n = await _repo().expire_process_checks(
        requested_before=OLD_CUTOFF, result={"error": "expired"}
    )

    assert n == 1
    assert await _state(stale) == ("failed", {"error": "expired"}, True, None)
    assert (await _state(fresh))[0] == "pending"
    assert (await _state(running))[0] == "running"


async def test_claim_takes_fresh_pending_checks_and_reports_deleted(proc):
    old = await _check(proc, requested_at=OLD)
    fresh = await _check(proc, requested_at=FUTURE)

    claimed = await _repo().claim_process_checks(10, requested_after=FUTURE_FLOOR)

    assert [(c.id, c.revision_id, c.deleted) for c in claimed] == [
        (fresh, proc["revision_id"], True)
    ]
    assert (await _state(fresh))[0] == "running"
    assert (await _state(old))[0] == "pending"


async def test_attach_then_finishable_lists_only_terminal_runs(proc):
    done_run = await _run(proc, status="succeeded", outputs=[{"id": "a"}, {"id": "b"}])
    live_run = await _run(proc, status="running")
    retry_run = await _run(proc, status="failed", error="boom")
    finished = await _check(proc, requested_at=OLD, status="running")
    live = await _check(proc, requested_at=OLD, status="running")
    retrying = await _check(proc, requested_at=OLD, status="running")
    repo = _repo()
    await repo.attach_check_run(finished, done_run)
    await repo.attach_check_run(live, live_run)
    await repo.attach_check_run(retrying, retry_run)

    rows = [c for c in await repo.list_finishable_checks(1000)
            if c.check_id in {finished, live, retrying}]

    assert [(c.check_id, c.run_id, c.run_status, c.error, c.output_count) for c in rows] == [
        (finished, done_run, "succeeded", None, 2)
    ]


async def test_fail_lost_fails_only_unattached_running_checks(proc):
    run_id = await _run(proc, status="running")
    lost = await _check(proc, requested_at=OLD, status="running")
    attached = await _check(proc, requested_at=OLD, status="running", run_id=run_id)
    pending = await _check(proc, requested_at=OLD)

    n = await _repo().fail_lost_checks(requested_before=OLD_CUTOFF, result={"error": "lost"})

    assert n == 1
    assert await _state(lost) == ("failed", {"error": "lost"}, True, None)
    assert (await _state(attached))[0] == "running"
    assert (await _state(pending))[0] == "pending"


async def test_finish_check_never_overwrites_a_final_verdict(proc):
    check = await _check(proc, requested_at=OLD, status="running")
    repo = _repo()

    assert await repo.finish_check(check, status="done", result={"run_status": "succeeded"})
    assert not await repo.finish_check(check, status="failed", result={"error": "late"})

    assert await _state(check) == ("done", {"run_status": "succeeded"}, True, None)


async def test_history_retention_deletes_only_old_finished_checks(proc):
    from pipeline.history.sweep import PgHistoryRepo

    ancient = dt.datetime(1920, 1, 1, tzinfo=dt.UTC)
    done = await _check(proc, requested_at=ancient, status="done", finished_at=ancient)
    failed = await _check(proc, requested_at=ancient, status="failed", finished_at=ancient)
    running = await _check(proc, requested_at=ancient, status="running")
    pending = await _check(proc, requested_at=ancient)
    recent = await _check(proc, requested_at=OLD, status="done", finished_at=OLD)

    n = await PgHistoryRepo(DATABASE_URL).delete_old_process_checks(30_000)

    assert n == 2
    assert await _state(done) is None and await _state(failed) is None
    assert (await _state(running))[0] == "running"
    assert (await _state(pending))[0] == "pending"
    assert (await _state(recent))[0] == "done"
