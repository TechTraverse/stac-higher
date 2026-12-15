"""Which job slots of THIS process are busy, and since when (#329).

The health check has to tell a busy queue from a stuck one. Procrastinate's
job rows carry no start time, and its tables hold every process's jobs, so
the worker keeps the answer itself: both backends run each handler inside
:meth:`SlotTracker.hold`, which records a monotonic start per running job.

A queue is **stuck** when every slot is taken and the *youngest* running job
started longer ago than the queue's window, i.e. no slot has turned over in
that time. The window is the longest job timeout registered on the queue
(#224) plus a grace: a slot cannot legitimately be held past its timeout, so
a full queue older than that means cancellation is not working (a handler
swallowing ``CancelledError``, code that never yields). A queue with no
bounded job has no window and is never reported stuck.
"""

from __future__ import annotations

import inspect
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import wraps
from typing import Any

from pipeline.queue.interface import JobHandler


@dataclass(frozen=True)
class QueueSlots:
    """One queue's slots at one instant."""

    #: slots this process runs for the queue; None until ``configure``
    capacity: int | None
    in_flight: int
    #: seconds since the most recently started running job began
    youngest_age: float | None
    #: longest registered timeout + grace; None when no job is bounded
    window: float | None
    stuck: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "capacity": self.capacity,
            "in_flight": self.in_flight,
            "youngest_age_seconds": _whole(self.youngest_age),
            "window_seconds": _whole(self.window),
            "stuck": self.stuck,
        }


def _whole(seconds: float | None) -> int | None:
    return None if seconds is None else int(seconds)


class SlotTracker:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._capacity: dict[str, int] = {}
        self._max_timeout: dict[str, float] = {}
        #: per queue: one monotonic start per running job, keyed by a token
        self._running: dict[str, dict[object, float]] = {}

    def configure(self, queue: str, *, capacity: int) -> None:
        """How many slots this process runs for ``queue``."""
        self._capacity[queue] = capacity
        self._running.setdefault(queue, {})

    def note_timeout(self, queue: str, timeout_seconds: float | None) -> None:
        """Record a job's timeout on ``queue``; the longest one is kept.
        ``None`` (an exempt job) is ignored."""
        self._running.setdefault(queue, {})
        if timeout_seconds is None:
            return
        self._max_timeout[queue] = max(timeout_seconds, self._max_timeout.get(queue, 0.0))

    @asynccontextmanager
    async def hold(self, queue: str) -> AsyncIterator[None]:
        """One running job on ``queue``, from entry to exit (however it ends)."""
        running = self._running.setdefault(queue, {})
        token = object()
        running[token] = self._clock()
        try:
            yield
        finally:
            del running[token]

    def holding(self, func: JobHandler, queue: str) -> JobHandler:
        """``func`` run inside :meth:`hold`. Async either way, like
        ``instrument_handler``, which wraps it."""

        @wraps(func)
        async def held(*args: Any, **kwargs: Any) -> None:
            async with self.hold(queue):
                result = func(*args, **kwargs)
                if inspect.isawaitable(result):
                    await result

        return held

    def saturated(self, now: float, *, grace_seconds: float) -> dict[str, QueueSlots]:
        """Every known queue's slots at ``now`` (a ``time.monotonic`` value)."""
        report: dict[str, QueueSlots] = {}
        for queue, running in self._running.items():
            capacity = self._capacity.get(queue)
            longest = self._max_timeout.get(queue)
            window = None if longest is None else longest + grace_seconds
            youngest_age = (now - max(running.values())) if running else None
            stuck = (
                capacity is not None
                and window is not None
                and youngest_age is not None
                and len(running) >= capacity
                and youngest_age > window
            )
            report[queue] = QueueSlots(
                capacity=capacity,
                in_flight=len(running),
                youngest_age=youngest_age,
                window=window,
                stuck=stuck,
            )
        return report


#: process-wide tracker read by the health endpoint (like heartbeat's STATE)
SLOTS = SlotTracker()
