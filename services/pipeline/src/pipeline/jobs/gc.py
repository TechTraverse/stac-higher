"""Retention & GC job wiring (M2-F, ADR 0011): two five-minute sweeps.

``pipeline.retention_gc`` expires items past their collection's declared
retention (or everything, for archived collections) — marking canonical asset
prefixes in ``asset_gc`` before each catalog delete. ``pipeline.asset_collect``
deletes marked prefixes whose grace has passed from the platform bucket.
Opt-in by construction: collections without ``retention_days``/``archived``
are never touched.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from functools import partial

from pipeline.config import Settings
from pipeline.gc.repo import PgGcRepo
from pipeline.gc.sweep import CollectTickResult, collect_tick, retention_tick
from pipeline.metrics import ASSET_GC_DUE_MARKS
from pipeline.queue.interface import QueueBackend
from pipeline.storage.platform import build_platform_client, delete_key_batch, list_keys

logger = logging.getLogger(__name__)

RETENTION_JOB_NAME = "pipeline.retention_gc"
COLLECT_JOB_NAME = "pipeline.asset_collect"
CRON = "*/5 * * * *"


async def drain_collect_rounds(
    one_round: Callable[[], Awaitable[CollectTickResult]],
    *,
    batch_limit: int,
    budget_seconds: float,
    monotonic: Callable[[], float] = time.monotonic,
) -> CollectTickResult:
    """Run rounds until one comes back short (the backlog is drained), one
    resolves nothing (every claimed mark failed or was left alone -- the next
    round would claim the same oldest marks again), or the tick's time budget
    is spent. Capacity sizes itself to the backlog instead of to a constant,
    which is what S-B found 18x short."""
    started = monotonic()
    seen = collected = deleted = errors = superseded = 0
    while True:
        result = await one_round()
        seen += result.marks_seen
        collected += result.collected_marks
        deleted += result.deleted_objects
        errors += result.errors
        superseded += result.superseded
        if result.marks_seen < batch_limit:
            break
        if result.collected_marks + result.superseded == 0:
            break
        if monotonic() - started >= budget_seconds:
            break
    return CollectTickResult(seen, collected, deleted, errors, superseded)


def register(queue: QueueBackend, settings: Settings) -> None:
    async def retention_gc(timestamp: int) -> None:
        repo = PgGcRepo(settings.database_url)
        result = await retention_tick(repo, batch_limit=settings.gc_batch_items)
        if result.expired_items or result.marks_created or result.failures:
            logger.info(
                "retention sweep expired items",
                extra={
                    "collections": result.collections,
                    "expired_items": result.expired_items,
                    "marks_created": result.marks_created,
                    "failures": result.failures,
                    "scheduled_timestamp": timestamp,
                },
            )
        if result.failures:
            # Every collection was still visited; fail the run so the job
            # metrics / queue show it instead of a green tick (#223).
            raise RuntimeError(f"retention sweep had {result.failures} failure(s)")

    async def asset_collect(timestamp: int) -> None:
        repo = PgGcRepo(settings.database_url)
        due = await repo.count_due_marks()
        ASSET_GC_DUE_MARKS.set(due)
        if not due:  # don't build an S3 client on an idle tick
            return
        client = build_platform_client(settings)
        result = await drain_collect_rounds(
            lambda: collect_tick(
                repo,
                list_keys_under=partial(list_keys, client, settings.staging_bucket),
                delete_keys=partial(delete_key_batch, client, settings.staging_bucket),
                batch_limit=settings.gc_collect_marks,
                list_concurrency=settings.gc_collect_list_concurrency,
            ),
            batch_limit=settings.gc_collect_marks,
            budget_seconds=settings.gc_collect_tick_budget_seconds,
        )
        ASSET_GC_DUE_MARKS.set(await repo.count_due_marks())
        logger.info(
            "asset collect swept due marks",
            extra={
                "marks_seen": result.marks_seen,
                "collected_marks": result.collected_marks,
                "deleted_objects": result.deleted_objects,
                "errors": result.errors,
                "superseded": result.superseded,
                "due_before": due,
                "scheduled_timestamp": timestamp,
            },
        )
        if result.errors:  # superseded marks are expected, not a failure
            raise RuntimeError(f"asset collect had {result.errors} error(s)")

    queue.register_periodic(
        retention_gc,
        name=RETENTION_JOB_NAME,
        cron=CRON,
        timeout_seconds=settings.job_timeout_seconds,
    )
    queue.register_periodic(
        asset_collect,
        name=COLLECT_JOB_NAME,
        cron=CRON,
        timeout_seconds=settings.job_timeout_seconds,
    )
