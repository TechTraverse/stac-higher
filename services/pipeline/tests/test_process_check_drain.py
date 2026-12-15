"""#55: the `process_checks` drain (`jobs/process_checks.drain_checks_tick`)
against the fake ledger. The Postgres statements behind the seam are pinned in
tests/test_integration_process_checks.py."""

from __future__ import annotations

import datetime as dt

import pytest

from _process_fake import FakeProcessRepo
from pipeline.finalize.process_run import staged_document_keys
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
        #: Item documents each run left in staging (`count_outputs`).
        self.staged: dict[str, int] = {}
        #: Runs whose staging listing raises.
        self.unlistable: set[str] = set()
        #: When set, the immediate dispatch raises.
        self.enqueue_error: Exception | None = None

    async def tick(self, *, executor_available: bool = True, batch_size: int = 20):
        async def enqueue_now(run_id: str) -> None:
            if self.enqueue_error is not None:
                raise self.enqueue_error
            self.run_now.append(run_id)

        async def count_outputs(run_id: str) -> int:
            if run_id in self.unlistable:
                raise RuntimeError("storage unreachable")
            return self.staged.get(run_id, 0)

        return await drain_checks_tick(
            self.repo, now=NOW, enqueue_now=enqueue_now, count_outputs=count_outputs,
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


async def test_a_failed_immediate_dispatch_still_attaches_the_created_run():
    """The run row exists and the run tick will claim it: the check must
    follow that run, not report it as never started."""
    h = Harness()
    h.enqueue_error = RuntimeError("queue table unavailable")
    h.repo.add_check("c1", requested_at=ago(seconds=5))

    result = await h.tick()

    assert result.started == 1 and result.start_failed == 0
    check = h.check("c1")
    assert check["status"] == "running" and check["run_id"] == h.runs()[0]["run_id"]


async def test_one_check_whose_bookkeeping_raises_does_not_strand_its_batch(monkeypatch):
    h = Harness()
    for i in range(3):
        h.repo.add_check(f"c{i}", requested_at=ago(seconds=10 - i))
    real_attach = h.repo.attach_check_run

    async def attach(check_id, run_id):
        if check_id == "c0":
            raise RuntimeError("connection reset")
        await real_attach(check_id, run_id)

    monkeypatch.setattr(h.repo, "attach_check_run", attach)

    result = await h.tick()

    assert result.failed_legs == [] and result.check_errors == 1
    assert result.started == 2
    assert h.check("c1")["run_id"] is not None and h.check("c2")["run_id"] is not None
    # c0 was claimed but never attached: the lost leg fails it after the grace.
    assert h.check("c0")["status"] == "running" and h.check("c0")["run_id"] is None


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
    """`output_items` counts what the run staged: a test run never reaches
    finalize, so its run row's own `output_items` stays empty."""
    h = Harness()
    run = await _started(h)
    run.update(status="succeeded", output_items=[], error=None)
    h.staged[run["run_id"]] = 2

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


async def test_a_check_whose_outputs_cannot_be_counted_waits_without_blocking_others():
    h = Harness()
    first = await _started(h, "c1")
    second = await _started(h, "c2")
    first.update(status="succeeded", error=None)
    second.update(status="succeeded", error=None)
    h.unlistable.add(first["run_id"])

    result = await h.tick(batch_size=1)

    assert result.failed_legs == [] and result.check_errors == 1
    # Batch of one: c1 failed, so the leg stopped instead of relisting it.
    assert result.finished == 0
    assert h.check("c1")["status"] == "running"

    h.unlistable.clear()
    result = await h.tick()

    assert result.finished == 2
    assert h.check("c1")["status"] == "done" and h.check("c2")["status"] == "done"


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


def test_staged_documents_are_the_json_outside_inputs():
    """The count a check reports is the set finalize would resolve."""
    prefix = "staging/runs/r1/"
    keys = [
        f"{prefix}a.json", f"{prefix}b.json", f"{prefix}a.tif",
        f"{prefix}inputs/batch-1/manifest.json", f"{prefix}inputs/batch-1/x.json",
    ]
    assert staged_document_keys(keys, prefix) == [f"{prefix}a.json", f"{prefix}b.json"]


async def test_the_registered_drain_skips_the_start_quietly_when_the_executor_is_down(
    monkeypatch, caplog
):
    """process_run_tick already WARNs every minute while the executor is
    down; the drain must not add a second WARNING for the same outage."""
    import logging

    import pipeline.jobs.process_checks as drain_module
    import pipeline.process.factory as factory
    from pipeline.config import Settings
    from pipeline.process.executor import ExecutorUnavailable

    def unavailable(settings):
        raise ExecutorUnavailable("docker socket missing")

    seen: dict = {}

    async def fake_tick(repo, **kwargs):
        seen.update(kwargs)
        return drain_module.DrainResult()

    monkeypatch.setattr(factory, "build_executor", unavailable)
    monkeypatch.setattr(drain_module, "drain_checks_tick", fake_tick)

    class Queue:
        def register_periodic(self, fn, *, name, cron, timeout_seconds):
            self.job = fn

    queue = Queue()
    drain_module.register(queue, Settings.from_env(env={}))
    with caplog.at_level(logging.DEBUG):
        await queue.job(0)

    assert seen["executor_available"] is False
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
