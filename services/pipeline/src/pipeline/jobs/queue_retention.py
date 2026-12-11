"""Queue-table retention (M3-G, spec §3, S-F).

Procrastinate retains every finished job and its events forever unless told
otherwise — ~7 GB/day at the M3 budget, on the catalog's own instance, and a
claim path working against a table that is 99.9 % dead rows. The worker
already deletes SUCCEEDED jobs as they finish (``QUEUE_DELETE_JOBS``); this
hourly tick prunes the stragglers and, after a long window, failed jobs —
an operator's debugging history, kept for ``QUEUE_FAILED_RETENTION_HOURS``,
not forever. The rows gauge is the slice's backlog assertion.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from pipeline.config import Settings
from pipeline.metrics import QUEUE_JOBS_PRUNED, QUEUE_JOBS_ROWS
from pipeline.queue.interface import QueueBackend

logger = logging.getLogger(__name__)

JOB_NAME = "pipeline.queue_retention"
CRON = "41 * * * *"  # hourly, offset from history_retention's :17


@dataclass(frozen=True)
class RetentionResult:
    before: dict[str, int]
    after: dict[str, int]


async def retention_tick(
    queue: QueueBackend, *, retention_hours: int, failed_retention_hours: int
) -> RetentionResult:
    before = await queue.count_jobs_by_status()
    await queue.delete_old_jobs(nb_hours=retention_hours, include_failed=False)
    if failed_retention_hours > 0:
        await queue.delete_old_jobs(nb_hours=failed_retention_hours, include_failed=True)
    after = await queue.count_jobs_by_status()
    # A status that emptied entirely is absent from `after`: zero it, or the
    # gauge would keep its stale last value.
    for status in before.keys() | after.keys():
        QUEUE_JOBS_ROWS.labels(status=status).set(after.get(status, 0))
    for status, n in before.items():
        removed = n - after.get(status, 0)
        if removed > 0:
            QUEUE_JOBS_PRUNED.labels(status=status).inc(removed)
    return RetentionResult(before=before, after=after)


def register(queue: QueueBackend, settings: Settings) -> None:
    async def queue_retention(timestamp: int) -> None:
        result = await retention_tick(
            queue,
            retention_hours=settings.queue_retention_hours,
            failed_retention_hours=settings.queue_failed_retention_hours,
        )
        logger.info(
            "queue retention pruned finished jobs",
            extra={
                "before": result.before,
                "after": result.after,
                "scheduled_timestamp": timestamp,
            },
        )

    queue.register_periodic(
        queue_retention,
        name=JOB_NAME,
        cron=CRON,
        timeout_seconds=settings.job_timeout_seconds,
    )
