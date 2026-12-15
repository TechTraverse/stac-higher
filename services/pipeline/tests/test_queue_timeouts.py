"""Per-task job timeouts (#224): a handler that never returns gives its slot back.

Driven through ``InMemoryQueue``, which applies the same ``with_timeout``
wrapper as the Procrastinate backend; the queue-level retry against real
Procrastinate is ``test_integration_db.py``.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from pipeline.queue.interface import QueueError
from pipeline.queue.memory import InMemoryQueue
from pipeline.queue.timeouts import JobTimedOut, with_timeout


async def _forever(**_kwargs) -> None:
    await asyncio.Event().wait()  # a read on a socket a firewall dropped


async def test_a_handler_that_never_returns_is_cancelled_and_fails():
    queue = InMemoryQueue()
    queue.register_task(_forever, name="jobs.hang", timeout_seconds=0.05)
    await queue.enqueue("jobs.hang", {"n": 1})

    with pytest.raises(JobTimedOut) as raised:
        await asyncio.wait_for(queue.run_pending(), timeout=5)

    assert raised.value.name == "jobs.hang"
    assert raised.value.timeout_seconds == 0.05
    # failed, not stuck running: its lock and slot are free again
    assert [job.status for job in queue.jobs] == ["failed"]


async def test_a_periodic_tick_is_bounded_too():
    queue = InMemoryQueue()
    queue.register_periodic(_forever, name="jobs.tick", cron="* * * * *", timeout_seconds=0.05)

    with pytest.raises(JobTimedOut):
        await asyncio.wait_for(queue.run_periodic("jobs.tick", timestamp=0), timeout=5)


async def test_the_timeout_is_logged_with_structured_fields(caplog):
    bounded = with_timeout(_forever, "jobs.hang", 0.05)
    with (
        caplog.at_level(logging.WARNING, logger="pipeline.queue.timeouts"),
        pytest.raises(JobTimedOut),
    ):
        await bounded()
    record = next(r for r in caplog.records if r.message == "job timed out")
    assert record.job_name == "jobs.hang"
    assert record.timeout_seconds == 0.05


async def test_the_handlers_own_timeout_error_keeps_its_type():
    """A socket timeout inside the handler is not our deadline: it must reach
    the retry strategy (and any except clause) as itself."""

    async def handler() -> None:
        raise TimeoutError("read timed out")

    with pytest.raises(TimeoutError, match="read timed out") as raised:
        await with_timeout(handler, "jobs.io", 30)()
    assert not isinstance(raised.value, JobTimedOut)


async def test_a_handler_that_finishes_in_time_is_untouched():
    seen = []

    async def handler(n: int) -> None:
        seen.append(n)

    queue = InMemoryQueue()
    queue.register_task(handler, name="jobs.ok", timeout_seconds=30)
    await queue.enqueue("jobs.ok", {"n": 7})
    await queue.run_pending()
    assert seen == [7]
    assert queue.timeouts == {"jobs.ok": 30}


def test_none_exempts_the_handler_unwrapped():
    async def handler() -> None:
        return None

    assert with_timeout(handler, "jobs.exempt", None) is handler


def test_a_sync_handler_cannot_be_bounded():
    with pytest.raises(QueueError, match=r"cannot bound sync handler jobs\.sync"):
        InMemoryQueue().register_task(lambda **kw: None, name="jobs.sync", timeout_seconds=10)


def test_a_sync_handler_may_still_be_exempt():
    queue = InMemoryQueue()
    queue.register_task(lambda **kw: None, name="jobs.sync", timeout_seconds=None)
    assert queue.timeouts == {"jobs.sync": None}


@pytest.mark.parametrize("bad", [0, -1])
def test_a_non_positive_timeout_is_refused(bad):
    async def handler() -> None:
        return None

    with pytest.raises(QueueError, match=r"must be > 0"):
        with_timeout(handler, "jobs.bad", bad)
