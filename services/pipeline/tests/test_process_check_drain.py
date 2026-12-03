"""#55: the `process_checks` drain (`jobs/process_checks.drain_checks_tick`)
against the fake ledger. The Postgres statements behind the seam are pinned in
tests/test_integration_process_checks.py."""

from __future__ import annotations

import datetime as dt

import pytest

from _process_fake import FakeProcessRepo
from pipeline.jobs.process_checks import drain_checks_tick
from pipeline.process.checks import LOST_ERROR, RESULT_KEYS
from pipeline.process.repo import RateWindow

NOW = dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.UTC)
MAX_AGE = dt.timedelta(seconds=900)
GRACE = dt.timedelta(seconds=600)


def ago(**kw) -> dt.datetime:
    return NOW - dt.timedelta(**kw)


class Harness:
    def __init__(self, repo: FakeProcessRepo | None = None):
        self.repo = repo or FakeProcessRepo()
        self.run_now: list[str] = []

    async def tick(self, *, executor_available: bool = True, batch_size: int = 20):
        async def enqueue_now(run_id: str) -> None:
            self.run_now.append(run_id)

        return await drain_checks_tick(
            self.repo, now=NOW, enqueue_now=enqueue_now,
            executor_available=executor_available, max_age=MAX_AGE, lost_grace=GRACE,
            batch_size=batch_size,
        )

    def check(self, check_id: str) -> dict:
        return self.repo.checks[check_id]

    def run(self, check_id: str) -> dict:
        return self.repo._row(self.check(check_id)["run_id"])

    def runs(self) -> list[dict]:
        return self.repo.enqueued


# -- start ----------------------------------------------------------------------


async def test_a_fresh_check_starts_a_test_run_on_its_own_revision():
    h = Harness()
    h.repo.add_check("c1", requested_at=ago(seconds=5), process_id="p1", revision_id="rev-7")

    result = await h.tick()

    assert result.started == 1
    check = h.check("c1")
    assert check["status"] == "running" and check["run_id"] is not None
    run = h.run("c1")
    # The check's pinned revision, not whatever is deployed now (rev-1).
    assert run["revision_id"] == "rev-7" and h.repo.deployed_revision == "rev-1"
    assert run["is_test"] is True and run["source_id"] is None
    assert run["association_id"] is None and run["input_items"] == []
    assert h.run_now == [check["run_id"]]


async def test_a_disabled_process_is_still_tested():
    h = Harness()
    h.repo.disabled_processes.add("p1")
    h.repo.add_check("c1", requested_at=ago(seconds=5))

    await h.tick()

    assert h.check("c1")["status"] == "running" and len(h.runs()) == 1


async def test_a_deleted_process_is_refused_without_a_run():
    h = Harness()
    h.repo.deleted_processes.add("p1")
    h.repo.add_check("c1", requested_at=ago(seconds=5))

    result = await h.tick()

    assert result.refused == 1
    assert h.check("c1")["status"] == "failed"
    assert h.check("c1")["result"] == {"error": "process was deleted"}
    assert h.runs() == [] and h.run_now == []


async def test_a_rate_deferred_test_run_is_attached_but_not_run_now():
    h = Harness()
    h.repo.windows["p1"] = RateWindow(
        recent_runs=60, oldest_in_window=ago(minutes=10), max_runs_per_hour=60
    )
    h.repo.add_check("c1", requested_at=ago(seconds=5))

    await h.tick()

    check = h.check("c1")
    assert check["status"] == "running" and check["run_id"] is not None
    assert h.run("c1")["deferred_until"] is not None
    assert h.run_now == []


async def test_every_fresh_check_starts_past_one_batch():
    h = Harness()
    for i in range(5):
        h.repo.add_check(f"c{i}", requested_at=ago(seconds=10 - i))

    result = await h.tick(batch_size=2)

    assert result.started == 5
    assert all(c["status"] == "running" for c in h.repo.checks.values())


async def test_one_check_that_cannot_start_does_not_block_the_next(monkeypatch):
    h = Harness()
    h.repo.add_check("bad", requested_at=ago(seconds=10), process_id="p-bad")
    h.repo.add_check("good", requested_at=ago(seconds=5), process_id="p1")
    real_window = h.repo.rate_window

    async def rate_window(process_id, since):
        if process_id == "p-bad":
            raise RuntimeError("connection to db-internal.example:5432 refused")
        return await real_window(process_id, since)

    monkeypatch.setattr(h.repo, "rate_window", rate_window)

    result = await h.tick()

    assert result.start_failed == 1 and result.started == 1
    # Only the exception's type reaches the UI, never its message.
    assert h.check("bad")["status"] == "failed"
    assert h.check("bad")["result"] == {"error": "could not start: RuntimeError"}
    assert h.check("good")["status"] == "running"


# -- expire ---------------------------------------------------------------------


async def test_a_stale_pending_check_expires_without_a_run():
    """The backlog case (D5): a request older than the max age never executes."""
    h = Harness()
    h.repo.add_check("old", requested_at=ago(hours=6))
    h.repo.add_check("edge", requested_at=NOW - MAX_AGE - dt.timedelta(seconds=1))

    result = await h.tick()

    assert result.expired == 2 and result.started == 0
    for check_id in ("old", "edge"):
        assert h.check(check_id)["status"] == "failed"
        assert h.check(check_id)["result"] == {
            "error": "expired: not started within 15 minutes"
        }
        assert h.check(check_id)["finished_at"] is not None
    assert h.runs() == []


async def test_an_unavailable_executor_starts_nothing_and_still_expires():
    h = Harness()
    h.repo.add_check("fresh", requested_at=ago(seconds=5))
    h.repo.add_check("old", requested_at=ago(hours=1))

    result = await h.tick(executor_available=False)

    assert result.started == 0 and result.expired == 1
    assert h.check("fresh")["status"] == "pending"
    assert h.check("old")["status"] == "failed"
    assert h.runs() == []


# -- finish ---------------------------------------------------------------------


async def _started(h: Harness, check_id: str = "c1") -> dict:
    h.repo.add_check(check_id, requested_at=ago(seconds=5))
    await h.tick()
    return h.run(check_id)


async def test_a_succeeded_run_finishes_the_check_done():
    h = Harness()
    run = await _started(h)
    run.update(status="succeeded", output_items=[{"id": "a"}, {"id": "b"}], error=None)

    result = await h.tick()

    assert result.finished == 1
    check = h.check("c1")
    assert check["status"] == "done" and check["finished_at"] is not None
    assert check["result"] == {
        "run_id": run["run_id"], "run_status": "succeeded", "output_items": 2, "error": None,
    }
    assert tuple(check["result"]) == RESULT_KEYS


@pytest.mark.parametrize("run_status", ["dead", "cancelled"])
async def test_a_dead_or_cancelled_run_fails_the_check_with_its_error(run_status):
    h = Harness()
    run = await _started(h)
    run.update(status=run_status, error="run exited 1")

    await h.tick()

    check = h.check("c1")
    assert check["status"] == "failed"
    assert check["result"] == {
        "run_id": run["run_id"], "run_status": run_status, "output_items": 0,
        "error": "run exited 1",
    }


@pytest.mark.parametrize("run_status", ["queued", "running", "failed"])
async def test_an_unfinished_run_keeps_the_check_running(run_status):
    """`failed` is retry-pending, not terminal (D4)."""
    h = Harness()
    run = await _started(h)
    run.update(status=run_status, error="run exited 2")

    result = await h.tick()

    assert result.finished == 0
    assert h.check("c1")["status"] == "running" and h.check("c1")["result"] is None


async def test_a_finished_check_is_never_reopened():
    """A run the app re-queues later does not rewrite the check's verdict."""
    h = Harness()
    run = await _started(h)
    run.update(status="succeeded", error=None)
    await h.tick()
    verdict = dict(h.check("c1"))

    run.update(status="queued")
    await h.tick()
    run.update(status="dead", error="later")
    await h.tick()

    assert h.check("c1") == verdict


# -- lost -----------------------------------------------------------------------


async def test_a_check_that_never_got_a_run_fails_as_lost_after_the_grace():
    h = Harness()
    h.repo.add_check("lost", requested_at=NOW - MAX_AGE - GRACE - dt.timedelta(seconds=1),
                     status="running")
    h.repo.add_check("young", requested_at=NOW - MAX_AGE - GRACE + dt.timedelta(seconds=30),
                     status="running")

    result = await h.tick()

    assert result.lost == 1
    assert h.check("lost")["status"] == "failed"
    assert h.check("lost")["result"] == {"error": LOST_ERROR}
    assert h.check("young")["status"] == "running"


async def test_a_check_whose_run_row_is_gone_fails_as_lost():
    """`run_id` is ON DELETE SET NULL: a deleted run leaves an unattached check."""
    h = Harness()
    h.repo.add_check("c1", requested_at=ago(hours=1), status="running", run_id="run-gone")

    await h.tick()

    assert h.check("c1")["status"] == "failed"
    assert h.check("c1")["result"] == {"error": LOST_ERROR}


# -- leg isolation --------------------------------------------------------------


async def test_a_start_leg_that_raises_does_not_stop_finish_or_lost(monkeypatch):
    h = Harness()
    run = await _started(h)
    run.update(status="succeeded", error=None)
    h.repo.add_check("lost", requested_at=ago(hours=1), status="running")
    h.repo.add_check("fresh", requested_at=ago(seconds=1))

    async def boom(limit, *, requested_after):
        raise RuntimeError("claim failed")

    monkeypatch.setattr(h.repo, "claim_process_checks", boom)

    result = await h.tick()

    assert result.failed_legs == ["start"]
    assert h.check("c1")["status"] == "done"
    assert h.check("lost")["status"] == "failed"
    assert h.check("fresh")["status"] == "pending"


async def test_an_expire_leg_that_raises_does_not_stop_the_start(monkeypatch):
    h = Harness()
    h.repo.add_check("c1", requested_at=ago(seconds=5))

    async def boom(*, requested_before, result):
        raise RuntimeError("expire failed")

    monkeypatch.setattr(h.repo, "expire_process_checks", boom)

    result = await h.tick()

    assert result.failed_legs == ["expire"] and result.started == 1


async def test_an_idle_tick_reports_nothing():
    result = await Harness().tick()
    assert not result.any()
