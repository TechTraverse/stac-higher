"""Periodic drain of the app→pipeline test-run bridge (#55, ADR 0004).

The process page's "Run once" (`POST /api/processes/[id]/test`) inserts a
`pending` row into ``stac_higher.process_checks``. Every minute this job owns
the whole check lifecycle, in four ordered legs:

1. **expire** — a `pending` check older than the max age is failed, never
   started (#55 D5). It runs before the claim, so a backlog — every request
   made before this job existed, or during an executor outage — is answered
   with "expired" instead of being executed on a stale revision.
2. **start** — claim fresh checks and turn each into a flagged test run on the
   check's pinned revision via ``trigger_run`` (the §7 rate ceiling applies),
   then attach the run (D3). Skipped when the executor cannot be built: a run
   created then could never be submitted.
3. **finish** — a sweep over the ledger: every `running` check whose run is
   terminal gets its verdict (D4). A sweep, not a hook, because terminal run
   statuses are written in several places, including the app's cancel. The
   result's ``output_items`` counts the item documents the run left in its
   staging prefix: a test run never reaches finalize, so the run row's own
   ``output_items`` (what finalize published) is always empty for it.
4. **fail lost** — a `running` check with no run, past the max age plus a
   grace, is failed (D6).

Its own job, not a leg of ``process_run_tick`` (D2): a drain fault must not
stall production runs. Each leg is guarded on its own so one cannot block the
next, and inside the start and finish legs each check is guarded on its own,
so one check's fault cannot strand the rest of its batch. A test run never
publishes (D1, ``Reconciler._after_commit``).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from pipeline.config import Settings
from pipeline.process.checks import (
    DELETED_ERROR,
    LOST_ERROR,
    check_status_for_run,
    expired_error,
    run_result,
    start_error,
)
from pipeline.process.repo import PgProcessRepo, ProcessCheckRequest, ProcessRepo
from pipeline.process.trigger import trigger_run
from pipeline.queue.interface import QueueBackend

logger = logging.getLogger(__name__)

JOB_CHECK_DRAIN = "pipeline.process_check_drain"
CRON = "* * * * *"
DEFAULT_BATCH_SIZE = 20
#: Safety cap per leg, so a table that keeps refilling cannot spin a tick.
MAX_BATCHES_PER_TICK = 50


@dataclass
class DrainResult:
    expired: int = 0
    started: int = 0
    refused: int = 0
    start_failed: int = 0
    finished: int = 0
    #: Checks a start or finish leg could not handle this tick (logged; a
    #: pending or finishable check is retried next tick, a claimed one is
    #: failed by the lost leg after the grace).
    check_errors: int = 0
    lost: int = 0
    #: Legs that raised (logged; the next leg still ran).
    failed_legs: list[str] = field(default_factory=list)

    def any(self) -> bool:
        return bool(
            self.expired or self.started or self.refused or self.start_failed
            or self.finished or self.lost or self.check_errors or self.failed_legs
        )


async def _start_one(
    repo: ProcessRepo,
    check: ProcessCheckRequest,
    *,
    now: dt.datetime,
    enqueue_now: Callable[[str], Awaitable[None]],
    out: DrainResult,
) -> None:
    if check.deleted:
        # A disabled process is still tested (testing before enabling is the
        # point); a deleted one is not (D3).
        await repo.finish_check(check.id, status="failed", result={"error": DELETED_ERROR})
        out.refused += 1
        return
    try:
        started = await trigger_run(
            repo,
            process_id=check.process_id,
            revision_id=check.revision_id,
            source_id=None,
            input_items=[],
            now=now,
            is_test=True,
            enqueue_now=enqueue_now,
        )
    except Exception as err:
        logger.warning(
            "process check could not start a run",
            extra={"check_id": check.id, "process_id": check.process_id},
            exc_info=True,
        )
        await repo.finish_check(check.id, status="failed", result={"error": start_error(err)})
        out.start_failed += 1
        return
    if started.run_id is None:  # a test run never coalesces; defensive only
        await repo.finish_check(
            check.id, status="failed", result={"error": "could not start: no run was created"}
        )
        out.start_failed += 1
        return
    # If this raises, the run still executes (and never publishes); the check
    # stays unattached and the lost leg fails it after the grace.
    await repo.attach_check_run(check.id, started.run_id)
    out.started += 1
    logger.info(
        "process check started a test run",
        extra={
            "check_id": check.id,
            "process_id": check.process_id,
            "revision_id": check.revision_id,
            "run_id": started.run_id,
            "deferred": started.deferred,
        },
    )


async def drain_checks_tick(
    repo: ProcessRepo,
    *,
    now: dt.datetime,
    enqueue_now: Callable[[str], Awaitable[None]],
    count_outputs: Callable[[str], Awaitable[int]],
    executor_available: bool,
    max_age: dt.timedelta,
    lost_grace: dt.timedelta,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_batches: int = MAX_BATCHES_PER_TICK,
) -> DrainResult:
    """One tick of the four legs, over the repo seam. Never raises.

    ``count_outputs(run_id)`` returns how many item documents the run left in
    its staging prefix.
    """
    out = DrainResult()
    max_age_seconds = int(max_age.total_seconds())

    async def expire() -> None:
        out.expired = await repo.expire_process_checks(
            requested_before=now - max_age, result={"error": expired_error(max_age_seconds)}
        )

    async def start() -> None:
        for _ in range(max_batches):
            claimed = await repo.claim_process_checks(batch_size, requested_after=now - max_age)
            for check in claimed:
                try:
                    await _start_one(repo, check, now=now, enqueue_now=enqueue_now, out=out)
                except Exception:
                    # The claim already moved it to `running`: if it has no
                    # run, the lost leg fails it after the grace.
                    out.check_errors += 1
                    logger.exception(
                        "process check start failed",
                        extra={"check_id": check.id, "process_id": check.process_id},
                    )
            if len(claimed) < batch_size:
                return
        logger.warning(
            "process check drain hit its start cap; more may remain",
            extra={"max_batches": max_batches, "batch_size": batch_size},
        )

    async def finish() -> None:
        for _ in range(max_batches):
            rows = await repo.list_finishable_checks(batch_size)
            progressed = False
            for row in rows:
                try:
                    output_items = await count_outputs(row.run_id)
                    written = await repo.finish_check(
                        row.check_id,
                        status=check_status_for_run(row.run_status),
                        result=run_result(
                            run_id=row.run_id, run_status=row.run_status,
                            output_items=output_items, error=row.error,
                        ),
                    )
                except Exception:
                    # Left `running`: the next tick lists it again.
                    out.check_errors += 1
                    logger.exception(
                        "process check finish failed",
                        extra={"check_id": row.check_id, "run_id": row.run_id},
                    )
                    continue
                progressed = True
                out.finished += int(written)
            # A full batch of checks that all failed would be listed again
            # unchanged: stop rather than spin to the cap.
            if len(rows) < batch_size or not progressed:
                return

    async def fail_lost() -> None:
        out.lost = await repo.fail_lost_checks(
            requested_before=now - max_age - lost_grace, result={"error": LOST_ERROR}
        )

    legs: list[tuple[str, Callable[[], Awaitable[None]]]] = [("expire", expire)]
    if executor_available:
        legs.append(("start", start))
    legs += [("finish", finish), ("fail_lost", fail_lost)]
    for name, leg in legs:
        try:
            await leg()
        except Exception:
            out.failed_legs.append(name)
            logger.exception("process check drain leg failed", extra={"leg": name})
    return out


def register(queue: QueueBackend, settings: Settings) -> None:
    # Imported here, not at module top: jobs.process wires the whole run path,
    # and this module's pure tick must stay importable without it.
    from pipeline.finalize.process_run import staged_document_keys
    from pipeline.jobs.process import JOB_RUN_NOW
    from pipeline.process.executor import ExecutorUnavailable
    from pipeline.process.factory import build_executor
    from pipeline.storage.keys import run_staging_prefix
    from pipeline.storage.platform import build_platform_client, list_objects

    async def _enqueue_now(run_id: str) -> None:
        await queue.enqueue(JOB_RUN_NOW, {"run_id": run_id})

    def _executor_available() -> bool:
        # Quiet on purpose: process_run_tick already logs this WARNING every
        # minute while the executor is down; a second one here adds nothing.
        try:
            build_executor(settings)
        except ExecutorUnavailable as err:
            logger.debug(
                "process check drain: executor unavailable, start leg skipped",
                extra={"executor": settings.process_executor, "error": str(err)},
            )
            return False
        return True

    async def _count_outputs(run_id: str) -> int:
        prefix = run_staging_prefix(run_id)

        def count() -> int:
            client = build_platform_client(settings)
            keys = [key for key, _ in list_objects(client, settings.staging_bucket, prefix)]
            return len(staged_document_keys(keys, prefix))

        return await asyncio.to_thread(count)

    async def process_check_drain(timestamp: int) -> None:
        result = await drain_checks_tick(
            PgProcessRepo(settings.database_url),
            now=dt.datetime.now(dt.UTC),
            enqueue_now=_enqueue_now,
            count_outputs=_count_outputs,
            executor_available=_executor_available(),
            max_age=dt.timedelta(seconds=settings.process_check_max_age_seconds),
            lost_grace=dt.timedelta(seconds=settings.process_check_lost_grace_seconds),
        )
        if result.any():
            logger.info(
                "process check drain tick done",
                extra={
                    "expired": result.expired,
                    "started": result.started,
                    "refused": result.refused,
                    "start_failed": result.start_failed,
                    "finished": result.finished,
                    "lost": result.lost,
                    "check_errors": result.check_errors,
                    "failed_legs": result.failed_legs,
                    "scheduled_timestamp": timestamp,
                },
            )

    queue.register_periodic(
        process_check_drain,
        name=JOB_CHECK_DRAIN,
        cron=CRON,
        timeout_seconds=settings.job_timeout_seconds,
    )
