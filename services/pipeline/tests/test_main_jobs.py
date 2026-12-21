"""build_queue wires the heartbeat, both connection bridge jobs, and cleanup."""

import asyncio

import pytest

from pipeline.config import JOB_TIMEOUT_MARGIN_SECONDS, Settings
from pipeline.jobs.cubes import JOB_CUBE_APPEND, JOB_CUBE_KICK
from pipeline.jobs.dispatch import JOB_DELIVER, JOB_DISPATCH_POLL
from pipeline.jobs.drain import JOB_NAME as DRAIN_JOB
from pipeline.jobs.finalize import JOB_FINALIZE as PUSH_FINALIZE_JOB
from pipeline.jobs.gc import COLLECT_JOB_NAME, RETENTION_JOB_NAME
from pipeline.jobs.health_sweep import JOB_NAME as SWEEP_JOB
from pipeline.jobs.heartbeat import JOB_NAME as HEARTBEAT_JOB
from pipeline.jobs.history import JOB_NAME as HISTORY_JOB
from pipeline.jobs.image_scans import JOB_NAME as IMAGE_SCAN_JOB
from pipeline.jobs.image_scans import RESCAN_JOB_NAME as IMAGE_RESCAN_JOB
from pipeline.jobs.ingest import JOB_DISCOVER, JOB_FETCH, JOB_GROUP, JOB_ITEMIZE, JOB_POLL
from pipeline.jobs.monitor import JOB_NAME as MONITOR_JOB
from pipeline.jobs.notify import SWEEP_JOB_NAME as NOTIFY_SWEEP_JOB
from pipeline.jobs.pgstac_drain import JOB_NAME as PGSTAC_DRAIN_JOB
from pipeline.jobs.process import (
    JOB_CRON,
    JOB_REAP,
    JOB_RUN_NOW,
    JOB_RUN_TICK,
    JOB_SWEEP,
)
from pipeline.jobs.process import JOB_FINALIZE as PROCESS_FINALIZE_JOB
from pipeline.jobs.process_checks import JOB_CHECK_DRAIN
from pipeline.jobs.staging_cleanup import JOB_NAME as CLEANUP_JOB
from pipeline.jobs.stalled_jobs import JOB_NAME as STALLED_JOB
from pipeline.main import build_queue
from pipeline.notify.fanout import WEBHOOK_JOB_NAME


def test_build_queue_registers_all_periodic_jobs():
    # constructing the Procrastinate app opens no DB connections.
    queue = build_queue(Settings.from_env(env={}))
    registered = set(queue.app.tasks)
    assert {HEARTBEAT_JOB, DRAIN_JOB, SWEEP_JOB, CLEANUP_JOB} <= registered
    assert {JOB_POLL, JOB_DISCOVER, JOB_GROUP, JOB_FETCH, JOB_ITEMIZE} <= registered
    assert JOB_DISPATCH_POLL in registered
    assert {MONITOR_JOB, NOTIFY_SWEEP_JOB, WEBHOOK_JOB_NAME} <= registered
    assert {RETENTION_JOB_NAME, COLLECT_JOB_NAME, HISTORY_JOB} <= registered
    # The reaper is its own leg, not folded into the DB sweep (M3-W-1).
    assert {JOB_RUN_TICK, JOB_CRON, JOB_SWEEP, JOB_REAP} <= registered
    # G-3: the immediate-run job, so a trigger does not wait for the tick.
    assert JOB_RUN_NOW in registered
    # #55: the UI test-run drain, its own job beside the run tick.
    assert JOB_CHECK_DRAIN in registered
    # M3-A: the pgstac query-queue drain (a sampler when pg_cron owns the drain).
    assert PGSTAC_DRAIN_JOB in registered
    # C-2: the image scan drain (the scanner as a platform run, ADR 0021).
    assert IMAGE_SCAN_JOB in registered
    # C-4: the hourly rescan tick (exception expiry + rescan requests).
    assert IMAGE_RESCAN_JOB in registered
    # Z-3: the cube append job (a stub until Z-4) and its 5-minute backstop.
    assert {JOB_CUBE_APPEND, JOB_CUBE_KICK} <= registered
    assert queue.app.tasks[JOB_CUBE_APPEND].queue == "default"
    # #227: crash recovery for every job type, not only the cube jobs.
    assert STALLED_JOB in registered



# --- #224: every job states a timeout, and none outlives its stall sweep ----

#: The only job allowed to run unbounded, with the reason at its call site
#: (jobs/image_scans.py): it waits on a thread no cancellation can stop.
EXEMPT_FROM_TIMEOUT = {IMAGE_SCAN_JOB}

#: Jobs whose rows a ledger sweep re-drives, and the Settings attribute of that
#: sweep's window. The job must be dead before the sweep can re-drive them.
STALL_WINDOW_OF = {
    JOB_FETCH: "ingest_fetch_stall_seconds",
    JOB_ITEMIZE: "ingest_stored_stall_seconds",
    JOB_DELIVER: "delivery_stall_seconds",
    PUSH_FINALIZE_JOB: "finalize_stale_seconds",
    PROCESS_FINALIZE_JOB: "finalize_stale_seconds",
    JOB_RUN_TICK: "process_run_stall_seconds",
    JOB_RUN_NOW: "process_run_stall_seconds",
    WEBHOOK_JOB_NAME: "webhook_stall_seconds",
}


def _assert_timeouts_bounded(settings: Settings) -> dict[str, float | None]:
    queue = build_queue(settings)
    timeouts = queue.timeouts
    # recorded for every task we registered (Procrastinate's own builtin tasks
    # are not ours): nothing slipped past the wrapper
    ours = {name for name in queue.app.tasks if "procrastinate.builtin_tasks" not in name}
    assert set(timeouts) == ours
    assert {name for name, t in timeouts.items() if t is None} == EXEMPT_FROM_TIMEOUT
    for job, window in STALL_WINDOW_OF.items():
        timeout = timeouts[job]
        stall = getattr(settings, window)
        assert timeout is not None
        assert timeout <= stall - JOB_TIMEOUT_MARGIN_SECONDS, (job, timeout, window, stall)
    return timeouts


def test_every_job_has_a_timeout_below_its_stall_window():
    settings = Settings.from_env(env={})
    timeouts = _assert_timeouts_bounded(settings)
    assert timeouts[JOB_FETCH] == settings.transfer_job_timeout_seconds
    assert timeouts[JOB_RUN_TICK] == settings.process_job_timeout_seconds
    assert timeouts[HEARTBEAT_JOB] == settings.job_timeout_seconds


def test_registered_timeouts_follow_the_settings():
    """A deployment that widens a window and its timeout together gets both:
    the values reach registration, not just the start-up check."""
    settings = Settings.from_env(
        env={
            "INGEST_FETCH_STALL_SECONDS": "7200",
            "INGEST_STORED_STALL_SECONDS": "7200",
            "DELIVERY_STALL_SECONDS": "7200",
            "FINALIZE_STALE_SECONDS": "7200",
            "TRANSFER_JOB_TIMEOUT_SECONDS": "6000",
            "JOB_TIMEOUT_SECONDS": "300",
        }
    )
    timeouts = _assert_timeouts_bounded(settings)
    assert timeouts[JOB_DELIVER] == 6000
    assert timeouts[PUSH_FINALIZE_JOB] == 6000
    assert timeouts[JOB_POLL] == 300

async def test_run_closes_both_pools_before_the_queue(monkeypatch):
    """M3-B: pools are process-wide, so `run()` owns their shutdown.

    Both of them close BEFORE `queue.aclose()`, because Procrastinate's own
    pool is the last thing released and nothing after that point may still
    want a connection. M3-A's SYNC writer pool and M3-B's ASYNC repo pool are
    separate objects and both must be released — this asserts the order rather
    than just the calls, because "closed, eventually" is not the contract.
    """
    import pipeline.main as main_module

    order: list[str] = []

    class ExplodingQueue:
        name = "stub"

        async def setup(self) -> None:
            raise RuntimeError("stop here")

        async def aclose(self) -> None:
            order.append("queue")

    async def fake_close_pools() -> None:
        order.append("async-pools")

    def fake_close_writer_pools() -> None:
        order.append("writer-pools")

    monkeypatch.setattr(main_module, "build_queue", lambda settings: ExplodingQueue())
    monkeypatch.setattr(main_module, "close_pools", fake_close_pools)
    monkeypatch.setattr(main_module, "close_writer_pools", fake_close_writer_pools)

    with pytest.raises(RuntimeError, match="stop here"):
        await main_module.run(Settings.from_env(env={}))

    assert order == ["async-pools", "writer-pools", "queue"]


async def test_run_isolates_a_failing_close_so_the_rest_still_run(monkeypatch):
    """A raising cleanup step must not skip the remaining closes, and must
    not shadow the original exception from the `try` above (fix round 1:
    the bare `finally` had no exception isolation)."""
    import pipeline.main as main_module

    order: list[str] = []

    class ExplodingQueue:
        name = "stub"

        async def setup(self) -> None:
            raise RuntimeError("stop here")

        async def aclose(self) -> None:
            order.append("queue")

    async def fake_close_pools() -> None:
        order.append("async-pools")
        raise ValueError("boom")

    def fake_close_writer_pools() -> None:
        order.append("writer-pools")

    monkeypatch.setattr(main_module, "build_queue", lambda settings: ExplodingQueue())
    monkeypatch.setattr(main_module, "close_pools", fake_close_pools)
    monkeypatch.setattr(main_module, "close_writer_pools", fake_close_writer_pools)

    with pytest.raises(RuntimeError, match="stop here"):
        await main_module.run(Settings.from_env(env={}))

    assert "writer-pools" in order
    assert "queue" in order


def test_build_queue_puts_only_the_byte_holding_jobs_on_the_bytes_queue():
    from pipeline.jobs.dispatch import JOB_DELIVER
    from pipeline.queue.interface import QUEUE_BYTES, QUEUE_DEFAULT

    queue = build_queue(Settings.from_env(env={}))
    on_bytes = {name for name, task in queue.app.tasks.items() if task.queue == QUEUE_BYTES}
    assert on_bytes == {JOB_FETCH, JOB_ITEMIZE, JOB_DELIVER}
    assert queue.app.tasks[HEARTBEAT_JOB].queue == QUEUE_DEFAULT
    assert queue.app.tasks[JOB_RUN_NOW].queue == QUEUE_DEFAULT


def test_blocking_executor_is_sized_to_the_concurrency():
    """Every blocking call is `asyncio.to_thread`; the loop's default executor
    (min(32, cpus + 4) threads) would be a hidden ceiling below 12 on a small
    container, so main sizes it to the slots plus the overlapping ticks."""
    import os

    from pipeline.main import blocking_executor

    stdlib_default = min(32, (os.cpu_count() or 1) + 4)
    executor = blocking_executor(Settings.from_env(env={"WORKER_CONCURRENCY": "12"}))
    try:
        # Fix round 3: never BELOW the stdlib default — on a >= 13-CPU host the
        # stdlib number is the larger one and would otherwise be lowered.
        assert executor._max_workers == max(16, stdlib_default)
    finally:
        executor.shutdown(wait=False)
    executor = blocking_executor(Settings.from_env(env={"WORKER_CONCURRENCY": "40"}))
    try:
        assert executor._max_workers == 44
    finally:
        executor.shutdown(wait=False)
class _FakeServer:
    """uvicorn.Server's shape as `run_until_first_exit` uses it: `serve()`
    runs until `should_exit` is set."""

    def __init__(self, fail: Exception | None = None) -> None:
        self.should_exit = False
        self.fail = fail

    async def serve(self) -> None:
        if self.fail is not None:
            raise self.fail
        while not self.should_exit:
            await asyncio.sleep(0.005)


def _blocking_until_cancelled(flag: asyncio.Event):
    async def coro() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            flag.set()
            raise

    return coro()


async def test_run_until_first_exit_stops_everything_when_the_worker_returns():
    """A stop signal reaches the worker only (its asyncio handler displaces
    uvicorn's); the worker's clean return must take the server and the
    listener down instead of leaving the gather waiting for a SIGKILL."""
    from pipeline.main import run_until_first_exit

    server = _FakeServer()
    listener_cancelled = asyncio.Event()

    async def worker() -> None:
        await asyncio.sleep(0.01)

    await asyncio.wait_for(
        run_until_first_exit(server, worker(), _blocking_until_cancelled(listener_cancelled)),
        timeout=1,
    )
    assert server.should_exit
    assert listener_cancelled.is_set()


async def test_run_until_first_exit_reraises_a_crash_after_stopping_the_rest():
    from pipeline.main import run_until_first_exit

    server = _FakeServer()
    listener_cancelled = asyncio.Event()

    async def worker() -> None:
        raise RuntimeError("worker boom")

    with pytest.raises(RuntimeError, match="worker boom"):
        await asyncio.wait_for(
            run_until_first_exit(
                server, worker(), _blocking_until_cancelled(listener_cancelled)
            ),
            timeout=1,
        )
    assert server.should_exit
    assert listener_cancelled.is_set()


async def test_run_until_first_exit_stops_the_workers_when_the_server_dies():
    from pipeline.main import run_until_first_exit

    server = _FakeServer(fail=RuntimeError("port in use"))
    worker_cancelled = asyncio.Event()
    listener_cancelled = asyncio.Event()

    with pytest.raises(RuntimeError, match="port in use"):
        await asyncio.wait_for(
            run_until_first_exit(
                server,
                _blocking_until_cancelled(worker_cancelled),
                _blocking_until_cancelled(listener_cancelled),
            ),
            timeout=1,
        )
    assert worker_cancelled.is_set()
    assert listener_cancelled.is_set()


async def test_run_passes_the_watcher_and_the_cancel_listener(monkeypatch):
    """K-4: the run watcher and the cancel listener run beside the worker and
    the dispatch listener, stopped with them by run_until_first_exit."""
    import pipeline.main as main_module
    from pipeline.jobs import dispatch as dispatch_jobs
    from pipeline.jobs import process as process_jobs
    from pipeline.queue.memory import InMemoryQueue

    async def watcher():
        return None

    async def cancel_listener():
        return None

    async def notify_listener():
        return None

    captured: list[str] = []

    async def fake_run_until_first_exit(server, *coroutines):
        for coro in coroutines:
            captured.append(coro.__qualname__)
            coro.close()

    async def no_close() -> None:
        return None

    monkeypatch.setattr(main_module, "build_queue", lambda settings: InMemoryQueue())
    monkeypatch.setattr(main_module, "run_until_first_exit", fake_run_until_first_exit)
    monkeypatch.setattr(main_module, "close_pools", no_close)
    monkeypatch.setattr(main_module, "close_writer_pools", lambda: None)
    monkeypatch.setattr(main_module.FLOW_BATCHER, "flush", lambda repo: no_close())
    monkeypatch.setattr(dispatch_jobs, "build_notify_listener", lambda q, s: notify_listener())
    monkeypatch.setattr(process_jobs, "build_run_watcher", lambda q, s: watcher())
    monkeypatch.setattr(process_jobs, "build_cancel_listener", lambda q, s: cancel_listener())

    await main_module.run(Settings.from_env(env={}))

    assert "test_run_passes_the_watcher_and_the_cancel_listener.<locals>.watcher" in captured
    assert (
        "test_run_passes_the_watcher_and_the_cancel_listener.<locals>.cancel_listener"
        in captured
    )


async def test_health_gets_an_executor_probe(monkeypatch):
    """K-5: /health's `executor` key is wired to an ExecutorProbe."""
    import pipeline.main as main_module
    from pipeline.jobs import dispatch as dispatch_jobs
    from pipeline.jobs import process as process_jobs
    from pipeline.process.factory import ExecutorProbe
    from pipeline.queue.memory import InMemoryQueue

    async def idle():
        return None

    async def fake_run_until_first_exit(server, *coroutines):
        for coro in coroutines:
            coro.close()

    async def no_close() -> None:
        return None

    captured: dict = {}
    real_create = main_module.create_health_app

    def create_health_app(queue, **kwargs):
        captured.update(kwargs)
        return real_create(queue, **kwargs)

    monkeypatch.setattr(main_module, "create_health_app", create_health_app)
    monkeypatch.setattr(main_module, "build_queue", lambda settings: InMemoryQueue())
    monkeypatch.setattr(main_module, "run_until_first_exit", fake_run_until_first_exit)
    monkeypatch.setattr(main_module, "close_pools", no_close)
    monkeypatch.setattr(main_module, "close_writer_pools", lambda: None)
    monkeypatch.setattr(main_module.FLOW_BATCHER, "flush", lambda repo: no_close())
    monkeypatch.setattr(dispatch_jobs, "build_notify_listener", lambda q, s: idle())
    monkeypatch.setattr(process_jobs, "build_run_watcher", lambda q, s: idle())
    monkeypatch.setattr(process_jobs, "build_cancel_listener", lambda q, s: idle())

    await main_module.run(
        Settings.from_env(
            env={"HEALTH_HEARTBEAT_STALE_SECONDS": "240", "HEALTH_SLOT_GRACE_SECONDS": "90"}
        )
    )
    assert isinstance(captured["executor_status"], ExecutorProbe)
    # #329: the stuck-worker thresholds come from settings.
    assert captured["heartbeat_stale_seconds"] == 240
    assert captured["slot_grace_seconds"] == 90


def test_build_queue_passes_the_delete_policy_from_settings():
    queue = build_queue(Settings.from_env(env={"QUEUE_DELETE_JOBS": "never"}))
    assert queue.delete_jobs == "never"
