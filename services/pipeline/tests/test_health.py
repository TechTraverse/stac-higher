"""Health endpoint with the queue check stubbed via the in-memory backend."""

import asyncio
import logging

from fastapi.testclient import TestClient

from pipeline.health import create_health_app
from pipeline.jobs import heartbeat
from pipeline.jobs.heartbeat import HeartbeatState
from pipeline.queue.interface import QUEUE_BYTES, QUEUE_DEFAULT
from pipeline.queue.memory import InMemoryQueue
from pipeline.queue.slots import SlotTracker


def make_client(queue: InMemoryQueue, state: HeartbeatState) -> TestClient:
    return TestClient(create_health_app(queue, heartbeat_state=state, slots=queue.slots))


def test_health_ok():
    client = make_client(InMemoryQueue(), HeartbeatState())
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["service"] == "pipeline"
    assert body["status"] == "ok"
    assert body["queue"] == {"backend": "memory", "reachable": True, "error": None}
    assert body["heartbeat"]["count"] == 0


def test_health_degraded_when_queue_unreachable():
    queue = InMemoryQueue(connected=False)
    client = make_client(queue, HeartbeatState())
    response = client.get("/health")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    assert body["queue"]["reachable"] is False
    assert "disconnected" in body["queue"]["error"]


def test_health_reports_heartbeat_state():
    state = HeartbeatState(count=7, last_timestamp=1_700_000_000, last_run_at="t")
    client = make_client(InMemoryQueue(), state)
    body = client.get("/health").json()
    assert body["heartbeat"] == {
        "count": 7,
        "last_timestamp": 1_700_000_000,
        "last_run_at": "t",
    }


async def test_heartbeat_updates_state_and_health():
    queue = InMemoryQueue()
    state = HeartbeatState()
    heartbeat.register(queue, state=state)
    await queue.run_periodic(heartbeat.JOB_NAME, timestamp=1_700_000_000)

    body = make_client(queue, state).get("/health").json()
    assert body["heartbeat"]["count"] == 1
    assert body["heartbeat"]["last_timestamp"] == 1_700_000_000
    assert body["heartbeat"]["last_run_at"] is not None


def test_health_reports_no_pools_before_any_are_opened(monkeypatch):
    """M3-B: the block is always present, and empty is a truthful answer —
    a process that has not touched Postgres has opened no pool."""
    from pipeline.db import pool as dbpool

    monkeypatch.setattr(dbpool, "_pools", {})
    body = make_client(InMemoryQueue(), HeartbeatState()).get("/health").json()
    assert body["db_pool"] == {}


def test_health_reports_db_pool_stats(monkeypatch):
    """The pool is session-scoped and otherwise invisible from outside the
    process; this block is the operator-visible evidence it is in use
    (spec §5: observability is the mitigation, not garnish)."""
    from pipeline.db import pool as dbpool

    class StubPool:
        name = "database:5432/postgis"

        def get_stats(self):
            return {
                "pool_min": 2,
                "pool_max": 16,
                "pool_size": 4,
                "pool_available": 3,
                "requests_waiting": 0,
                "connections_num": 4,
            }

    monkeypatch.setattr(
        dbpool, "_pools", {"postgresql://username:password@database:5432/postgis": StubPool()}
    )

    body = make_client(InMemoryQueue(), HeartbeatState()).get("/health").json()
    assert body["db_pool"] == {
        "database:5432/postgis": {
            "pool_min": 2,
            "pool_max": 16,
            "pool_size": 4,
            "pool_available": 3,
            "requests_waiting": 0,
            "connections_num": 4,
        }
    }
    # The DSN's password must never reach an unauthenticated endpoint.
    assert "password" not in str(body["db_pool"])


def test_health_names_the_image_policy_file():
    body = make_client(InMemoryQueue(), HeartbeatState()).get("/health").json()
    policy = body["image_policy"]
    assert policy["ok"] is True and policy["version"] == 1 and policy["error"] is None
    assert policy["file"].endswith("default.json")


def test_a_broken_image_policy_is_reported_but_not_a_503(tmp_path):
    from fastapi.testclient import TestClient

    missing = tmp_path / "policy.json"
    app = create_health_app(
        InMemoryQueue(), heartbeat_state=HeartbeatState(), image_policy_file=missing
    )
    response = TestClient(app).get("/health")
    assert response.status_code == 200
    policy = response.json()["image_policy"]
    assert policy == {"file": str(missing), "ok": False, "version": None, "error": policy["error"]}
    assert "policy.json" in policy["error"]


def test_health_reports_the_executor():
    """K-5 (K5-R17): informational, like image_policy -- never a 503."""
    report = {"name": "kubernetes", "reachable": False, "error": "no API"}

    async def executor_status():
        return report

    client = TestClient(
        create_health_app(
            InMemoryQueue(), heartbeat_state=HeartbeatState(), executor_status=executor_status
        )
    )
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["executor"] == report
    assert make_client(InMemoryQueue(), HeartbeatState()).get("/health").json()["executor"] is None


# --- #329: stuck workers ------------------------------------------------------


class Clock:
    """A settable ``time.monotonic``."""

    def __init__(self, now: float = 10_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def make_stack(*, connected: bool = True):
    """Queue (8 default / 4 bytes slots, #224's timeouts), a heartbeat state
    born at the clock's start, and a client reading both through the clock."""
    clock = Clock()
    queue = InMemoryQueue(connected=connected, slots=SlotTracker(clock=clock))
    queue.slots.configure(QUEUE_DEFAULT, capacity=8)
    queue.slots.configure(QUEUE_BYTES, capacity=4)
    state = HeartbeatState(started_monotonic=clock.now)
    heartbeat.register(queue, state=state, clock=clock)
    client = TestClient(
        create_health_app(
            queue,
            heartbeat_state=state,
            slots=queue.slots,
            heartbeat_stale_seconds=300,
            slot_grace_seconds=300,
            clock=clock,
        )
    )
    return clock, queue, state, client


async def hang(queue: InMemoryQueue, count: int) -> list[asyncio.Task[int]]:
    """``count`` transfers on the bytes queue that never return."""
    if "jobs.transfer" not in queue.tasks:

        async def transfer() -> None:
            await asyncio.Event().wait()

        queue.register_task(
            transfer, name="jobs.transfer", queue=QUEUE_BYTES, timeout_seconds=1500
        )
    tasks = []
    for _ in range(count):
        await queue.enqueue("jobs.transfer")
        tasks.append(asyncio.create_task(queue.run_pending()))
        await asyncio.sleep(0)
    return tasks


async def release(tasks: list[asyncio.Task[int]]) -> None:
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def statuses(client: TestClient) -> tuple[int, int]:
    return client.get("/health").status_code, client.get("/livez").status_code


async def test_a_stale_heartbeat_fails_both_checks_until_it_ticks_again():
    clock, queue, _state, client = make_stack()
    await queue.run_periodic(heartbeat.JOB_NAME, timestamp=1)
    clock.now += 41
    assert statuses(client) == (200, 200)
    assert client.get("/health").json()["liveness"]["heartbeat"] == {
        "stale": False,
        "waiting_for_slot": False,
        "age_seconds": 41,
        "threshold_seconds": 300,
    }

    clock.now += 260  # 301 s since the tick
    assert statuses(client) == (503, 503)
    health = client.get("/health").json()
    assert health["status"] == "degraded"
    assert health["queue"]["reachable"] is True
    assert health["liveness"]["heartbeat"]["stale"] is True
    livez = client.get("/livez").json()
    assert (livez["status"], livez["database"]) == ("stuck", "reachable")
    assert livez["liveness"] == health["liveness"]

    await queue.run_periodic(heartbeat.JOB_NAME, timestamp=2)
    assert statuses(client) == (200, 200)
    assert client.get("/livez").json()["status"] == "ok"


def test_no_tick_yet_is_healthy_within_the_start_up_grace_and_not_after():
    clock, _queue, _state, client = make_stack()
    clock.now += 300
    assert statuses(client) == (200, 200)
    assert client.get("/livez").json()["liveness"]["heartbeat"] == {
        "stale": False,
        "waiting_for_slot": False,
        "age_seconds": None,
        "threshold_seconds": 300,
    }
    clock.now += 1
    assert statuses(client) == (503, 503)


async def test_a_heartbeat_waiting_behind_a_full_default_queue_is_busy_not_dead():
    """Eight long process runs fill the default queue, so the tick cannot run.
    That is healthy until the queue's own window says nothing is turning over."""
    clock, queue, _state, client = make_stack()

    async def process_run() -> None:
        await asyncio.Event().wait()

    queue.register_task(process_run, name="jobs.process_run", timeout_seconds=3000)
    tasks = []
    for _ in range(8):
        await queue.enqueue("jobs.process_run")
        tasks.append(asyncio.create_task(queue.run_pending()))
        await asyncio.sleep(0)

    clock.now += 400  # past the heartbeat threshold, no tick
    assert statuses(client) == (200, 200)
    beat = client.get("/livez").json()["liveness"]["heartbeat"]
    assert (beat["stale"], beat["waiting_for_slot"]) == (True, True)

    clock.now += 2901  # 3301 s: past default's window (3000 s + 300 s)
    assert statuses(client) == (503, 503)
    assert client.get("/livez").json()["liveness"]["queues"][QUEUE_DEFAULT]["stuck"] is True

    await release(tasks)
    # A slot is free and still no tick: now the stale heartbeat counts.
    assert statuses(client) == (503, 503)
    beat = client.get("/livez").json()["liveness"]["heartbeat"]
    assert (beat["stale"], beat["waiting_for_slot"]) == (True, False)


async def test_every_bytes_slot_stuck_fails_both_checks_while_the_heartbeat_ticks():
    """The #224 scenario: the transfers hang, the default queue keeps going."""
    clock, queue, _state, client = make_stack()
    tasks = await hang(queue, 4)
    clock.now += 1801  # past bytes' window: 1500 s timeout + 300 s grace
    await queue.run_periodic(heartbeat.JOB_NAME, timestamp=1)

    assert statuses(client) == (503, 503)
    liveness = client.get("/health").json()["liveness"]
    assert liveness["heartbeat"]["stale"] is False
    assert liveness["queues"][QUEUE_BYTES] == {
        "capacity": 4,
        "in_flight": 4,
        "youngest_age_seconds": 1801,
        "window_seconds": 1800,
        "stuck": True,
    }
    assert liveness["queues"][QUEUE_DEFAULT]["stuck"] is False
    assert client.get("/livez").json()["status"] == "stuck"

    await release(tasks)
    assert statuses(client) == (200, 200)


async def test_a_full_queue_inside_its_window_is_healthy():
    clock, queue, _state, client = make_stack()
    tasks = await hang(queue, 4)
    clock.now += 1800  # the window itself: a job may still time out and free it
    await queue.run_periodic(heartbeat.JOB_NAME, timestamp=1)
    assert statuses(client) == (200, 200)
    await release(tasks)


async def test_a_busy_queue_whose_jobs_keep_finishing_stays_healthy():
    clock, queue, _state, client = make_stack()
    old = await hang(queue, 3)
    clock.now += 5000
    young = await hang(queue, 1)  # a slot turned over: the queue is moving
    clock.now += 2
    await queue.run_periodic(heartbeat.JOB_NAME, timestamp=1)

    assert statuses(client) == (200, 200)
    slots = client.get("/health").json()["liveness"]["queues"][QUEUE_BYTES]
    assert (slots["in_flight"], slots["youngest_age_seconds"], slots["stuck"]) == (4, 2, False)
    await release(old + young)


def test_a_database_outage_does_not_fail_liveness_on_a_stale_heartbeat():
    """The R-6 rule: with the database gone the tick cannot run, and a restart
    would not bring it back."""
    clock, _queue, _state, client = make_stack(connected=False)
    clock.now += 10_000
    health = client.get("/health")
    assert health.status_code == 503
    assert health.json()["liveness"]["heartbeat"]["stale"] is True
    livez = client.get("/livez")
    assert livez.status_code == 200
    body = livez.json()
    assert (body["status"], body["database"]) == ("ok", "unreachable")
    assert body["liveness"]["heartbeat"]["stale"] is True


async def test_a_stuck_queue_fails_liveness_even_during_a_database_outage():
    """In-process state: a restart frees the slots whatever the database does."""
    clock, queue, _state, client = make_stack(connected=False)
    tasks = await hang(queue, 4)
    clock.now += 1801
    livez = client.get("/livez")
    assert livez.status_code == 503
    assert (livez.json()["status"], livez.json()["database"]) == ("stuck", "unreachable")
    await release(tasks)


def test_a_database_check_that_hangs_reads_as_unreachable(monkeypatch):
    """The probe gives up after 5 s; an answer that waits on a black-holed
    database would restart the pod for the outage."""
    from pipeline import health as health_module

    monkeypatch.setattr(health_module, "LIVEZ_DATABASE_CHECK_SECONDS", 0.05)
    clock, queue, _state, client = make_stack()

    async def never() -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(queue, "check_connection", never)
    clock.now += 10_000
    livez = client.get("/livez")
    assert livez.status_code == 200
    assert livez.json()["database"] == "unreachable"


async def test_a_failing_check_logs_one_warning_with_the_numbers(caplog):
    clock, queue, _state, client = make_stack()
    tasks = await hang(queue, 4)
    clock.now += 1801
    with caplog.at_level(logging.WARNING, logger="pipeline.health"):
        client.get("/livez")
    (record,) = caplog.records
    assert record.getMessage() == "liveness check failed"
    assert record.endpoint == "/livez"
    assert record.stuck_queues == [QUEUE_BYTES]
    assert record.heartbeat_stale is True
    assert record.liveness["queues"][QUEUE_BYTES]["youngest_age_seconds"] == 1801
    assert record.database == "reachable"

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="pipeline.health"):
        client.get("/health")
    assert [r.endpoint for r in caplog.records] == ["/health"]
    await release(tasks)

    caplog.clear()
    await queue.run_periodic(heartbeat.JOB_NAME, timestamp=1)
    with caplog.at_level(logging.WARNING, logger="pipeline.health"):
        assert statuses(client) == (200, 200)
    assert caplog.records == []


def test_health_reports_liveness_for_a_fresh_process():
    body = make_client(InMemoryQueue(), HeartbeatState()).get("/health").json()
    assert body["liveness"]["heartbeat"]["stale"] is False
    assert body["liveness"]["queues"] == {}
