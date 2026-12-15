"""#329: per-queue slot tracking behind the stuck-worker health check."""

import asyncio

import pytest

from pipeline.queue.slots import SlotTracker


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def _fill(tracker: SlotTracker, queue: str, count: int) -> list[asyncio.Task[None]]:
    """``count`` jobs holding a slot of ``queue`` until cancelled."""

    async def job() -> None:
        async with tracker.hold(queue):
            await asyncio.Event().wait()

    tasks = [asyncio.create_task(job()) for _ in range(count)]
    await asyncio.sleep(0)
    return tasks


async def _release(tasks: list[asyncio.Task[None]]) -> None:
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def make(clock: Clock, *, capacity: int = 2, timeout: float | None = 100) -> SlotTracker:
    tracker = SlotTracker(clock=clock)
    tracker.configure("bytes", capacity=capacity)
    tracker.note_timeout("bytes", timeout)
    return tracker


async def test_a_full_queue_whose_youngest_job_is_past_the_window_is_stuck():
    clock = Clock()
    tracker = make(clock)
    tasks = await _fill(tracker, "bytes", 2)
    clock.now += 161
    report = tracker.saturated(clock.now, grace_seconds=60)["bytes"]
    assert report.stuck is True
    assert report.as_dict() == {
        "capacity": 2,
        "in_flight": 2,
        "youngest_age_seconds": 161,
        "window_seconds": 160,
        "stuck": True,
    }
    await _release(tasks)


async def test_a_full_queue_with_a_young_job_is_moving_not_stuck():
    clock = Clock()
    tracker = make(clock)
    old = await _fill(tracker, "bytes", 1)
    clock.now += 500
    young = await _fill(tracker, "bytes", 1)
    clock.now += 5
    report = tracker.saturated(clock.now, grace_seconds=60)["bytes"]
    assert (report.in_flight, report.youngest_age, report.stuck) == (2, 5, False)
    await _release(old + young)


async def test_old_jobs_on_a_queue_with_a_free_slot_are_not_stuck():
    clock = Clock()
    tracker = make(clock, capacity=3)
    tasks = await _fill(tracker, "bytes", 2)
    clock.now += 10_000
    assert tracker.saturated(clock.now, grace_seconds=60)["bytes"].stuck is False
    await _release(tasks)


def test_the_window_is_the_longest_timeout_plus_the_grace():
    tracker = SlotTracker()
    tracker.configure("default", capacity=8)
    for timeout in (600, 3000, 1500):
        tracker.note_timeout("default", timeout)
    assert tracker.saturated(0.0, grace_seconds=300)["default"].window == 3300


def test_an_exempt_timeout_does_not_widen_the_window():
    tracker = SlotTracker()
    tracker.configure("default", capacity=8)
    tracker.note_timeout("default", 600)
    tracker.note_timeout("default", None)
    assert tracker.saturated(0.0, grace_seconds=300)["default"].window == 900


async def test_a_queue_with_no_bounded_job_is_never_stuck():
    clock = Clock()
    tracker = make(clock, timeout=None)
    tasks = await _fill(tracker, "bytes", 2)
    clock.now += 1_000_000
    report = tracker.saturated(clock.now, grace_seconds=60)["bytes"]
    assert (report.window, report.stuck) == (None, False)
    await _release(tasks)


async def test_an_empty_queue_reports_no_youngest_age():
    tracker = make(Clock())
    report = tracker.saturated(0.0, grace_seconds=60)["bytes"]
    assert (report.in_flight, report.youngest_age, report.stuck) == (0, None, False)


async def test_an_unconfigured_queue_is_reported_but_never_stuck():
    """A backend that sizes no pools (the in-memory one) has no capacity."""
    clock = Clock()
    tracker = SlotTracker(clock=clock)
    tracker.note_timeout("default", 10)
    tasks = await _fill(tracker, "default", 3)
    clock.now += 1000
    report = tracker.saturated(clock.now, grace_seconds=0)["default"]
    assert (report.capacity, report.in_flight, report.stuck) == (None, 3, False)
    await _release(tasks)


async def test_hold_frees_its_slot_on_success_on_error_and_on_cancellation():
    tracker = make(Clock())

    def in_flight() -> int:
        return tracker.saturated(0.0, grace_seconds=0)["bytes"].in_flight

    async with tracker.hold("bytes"):
        assert in_flight() == 1
    assert in_flight() == 0

    with pytest.raises(RuntimeError):
        async with tracker.hold("bytes"):
            raise RuntimeError("boom")
    assert in_flight() == 0

    tasks = await _fill(tracker, "bytes", 1)
    assert in_flight() == 1
    await _release(tasks)
    assert in_flight() == 0


async def test_holding_wraps_async_and_sync_handlers():
    tracker = make(Clock())
    seen: list[int] = []

    async def async_handler(*, n: int) -> None:
        seen.append(tracker.saturated(0.0, grace_seconds=0)["bytes"].in_flight + n)

    def sync_handler(*, n: int) -> None:
        seen.append(tracker.saturated(0.0, grace_seconds=0)["bytes"].in_flight + n)

    await tracker.holding(async_handler, "bytes")(n=10)
    await tracker.holding(sync_handler, "bytes")(n=20)
    assert seen == [11, 21]
    assert tracker.holding(async_handler, "bytes").__name__ == "async_handler"
