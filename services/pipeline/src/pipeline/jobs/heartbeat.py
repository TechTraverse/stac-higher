"""No-op scheduled heartbeat: proves the periodic-job path end to end.

Runs every minute, logs a structured line, and updates in-process state that
the /health endpoint reports (worker and health server share one process in
Phase 0).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from pipeline.config import DEFAULT_JOB_TIMEOUT_SECONDS
from pipeline.queue.interface import QueueBackend

logger = logging.getLogger(__name__)

JOB_NAME = "pipeline.heartbeat"
CRON = "* * * * *"


@dataclass
class HeartbeatState:
    count: int = 0
    last_timestamp: int | None = None
    last_run_at: str | None = None
    #: #329: staleness is measured on the monotonic clock, so a wall-clock
    #: step cannot trip it; the wall-clock fields above are for display.
    #: ``started_monotonic`` is when the state was created: for the
    #: process-wide STATE that is module import, i.e. process start.
    started_monotonic: float = field(default_factory=time.monotonic)
    last_run_monotonic: float | None = None

    def age_seconds(self, now: float) -> float | None:
        """Seconds since the last tick; None before the first one."""
        return None if self.last_run_monotonic is None else now - self.last_run_monotonic

    def stale(self, now: float, threshold_seconds: float) -> bool:
        """No tick for longer than the threshold — counted from process start
        until the first tick (the start-up grace)."""
        last = self.last_run_monotonic
        since = self.started_monotonic if last is None else last
        return now - since > threshold_seconds

    def as_dict(self) -> dict[str, object]:
        return {
            "count": self.count,
            "last_timestamp": self.last_timestamp,
            "last_run_at": self.last_run_at,
        }


#: process-wide state read by the health endpoint
STATE = HeartbeatState()


def register(
    queue: QueueBackend,
    state: HeartbeatState = STATE,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    async def heartbeat(timestamp: int) -> None:
        state.count += 1
        state.last_timestamp = timestamp
        state.last_run_at = datetime.now(tz=UTC).isoformat()
        state.last_run_monotonic = clock()
        logger.info(
            "heartbeat",
            extra={"heartbeat_count": state.count, "scheduled_timestamp": timestamp},
        )

    queue.register_periodic(
        heartbeat,
        name=JOB_NAME,
        cron=CRON,
        timeout_seconds=DEFAULT_JOB_TIMEOUT_SECONDS,
    )
