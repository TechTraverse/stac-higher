"""Per-task job timeouts (#224).

Procrastinate has no job timeout of its own, and its stalled-job recovery
(``retry_stalled``) only sees jobs whose *worker* stopped sending heartbeats.
A handler awaiting a dead socket does not block the event loop, so its worker
keeps beating and the job holds its slot for good. Both backends therefore
wrap every handler in :func:`with_timeout`.

A timeout cancels the handler's task and raises :class:`JobTimedOut`, an
ordinary ``Exception``: the backend's retry strategy treats it like any other
failure. Work handed to a thread (``asyncio.to_thread``) is not stopped by the
cancellation — the slot is freed, the thread runs on until its own I/O
timeouts end it (docs/ISSUES.md).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from functools import wraps
from typing import Any

from pipeline.queue.interface import JobHandler, QueueError

logger = logging.getLogger(__name__)


class JobTimedOut(Exception):
    """The job ran past its timeout and was cancelled."""

    def __init__(self, name: str, timeout_seconds: float) -> None:
        super().__init__(f"job {name} ran past its {timeout_seconds:g} s timeout")
        self.name = name
        self.timeout_seconds = timeout_seconds


def with_timeout(func: JobHandler, name: str, timeout_seconds: float | None) -> JobHandler:
    """``func`` bounded to ``timeout_seconds``; ``None`` returns it unchanged.

    Only an async handler can be bounded: ``asyncio.timeout`` cancels at an
    ``await``, and sync code never reaches one. A sync handler with a timeout
    is refused at registration rather than silently left unbounded.
    """
    if timeout_seconds is None:
        return func
    if timeout_seconds <= 0:
        raise QueueError(f"timeout for {name} must be > 0, got {timeout_seconds}")
    if not inspect.iscoroutinefunction(func):
        raise QueueError(f"cannot bound sync handler {name}: make it async def")

    @wraps(func)
    async def bounded(*args: Any, **kwargs: Any) -> None:
        try:
            async with asyncio.timeout(timeout_seconds) as deadline:
                await func(*args, **kwargs)
        except TimeoutError as exc:
            if not deadline.expired():
                # The handler's own TimeoutError (a socket timeout, say):
                # keep its type so retry/except clauses see what happened.
                raise
            logger.warning(
                "job timed out",
                extra={"job_name": name, "timeout_seconds": timeout_seconds},
            )
            raise JobTimedOut(name, timeout_seconds) from exc

    return bounded
