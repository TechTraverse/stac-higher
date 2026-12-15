"""Process job wiring (Phase 9 §6, M5-C).

Five registrations:

- ``pipeline.process_trigger`` — one job per dispatched process-source batch.
  It does NOT execute; it applies the §7 rate ceiling and writes a queued (or
  deferred, coalesced) run row. Enqueue and execution are split so the
  ceiling's decision is durable in the ledger rather than living in a worker's
  memory.
- ``pipeline.process_run_tick`` — claims and submits due runs, then reconciles
  every submitted run (K-4: the backstop behind the watcher).
- ``pipeline.process_cron`` — the minute tick that enqueues due cron sources.
- ``pipeline.process_sweep`` — stall recovery.
- ``pipeline.process_reap`` — orphaned-container reconciliation (M3-W-1).
  Separate from the sweep on purpose: the sweep is a pure DB job, and giving
  it an executor would couple the ledger's failure domain to Docker's.

All go through the queue backend, so ``instrument_handler`` wraps them
centrally (M2-H) and the per-job run/duration/outcome metrics come for free.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

from pipeline.config import Settings
from pipeline.connections.build import build_adapter
from pipeline.connections.envelope import decrypt, load_master_key
from pipeline.dispatcher.listener import run_dispatch_listener
from pipeline.finalize.extract_run import finalize_extract_run
from pipeline.finalize.process_run import build_process_request
from pipeline.finalize.repo import PgFinalizeRepo
from pipeline.finalize.steps import run_finalize
from pipeline.finalize.store import PlatformObjectStore
from pipeline.images.repo import PgImagesRepo
from pipeline.ingest.repo import IngestRepo, PgIngestRepo
from pipeline.jobs._common import load_key_or_skip
from pipeline.jobs.finalize import build_hooks
from pipeline.process.cron import is_due
from pipeline.process.executor import Executor, ExecutorUnavailable
from pipeline.process.factory import build_executor
from pipeline.process.hardware import (
    HardwareProfileError,
    HardwareProfileSet,
    load_hardware_profiles,
)
from pipeline.process.ledger import CANCEL_CHANNEL
from pipeline.process.reaper import process_reap_tick, reap_max_age_seconds
from pipeline.process.reconcile import RECONCILE_BATCH, Reconciler, RunBatch
from pipeline.process.repo import PgProcessRepo, QueuedRun
from pipeline.process.runner import run_one
from pipeline.process.staging import build_remote_fetcher
from pipeline.process.sweep import process_sweep_tick
from pipeline.process.trigger import trigger_run
from pipeline.process.watcher import run_watcher
from pipeline.queue.interface import QueueBackend, RetrySpec
from pipeline.stac.pgstac_writer import PgPgstacWriter
from pipeline.storage.platform import build_platform_client

logger = logging.getLogger(__name__)


def _executor_or_none(settings: Settings, job: str) -> Executor | None:
    """``build_executor`` for a tick: None (and a WARNING) when the executor
    cannot be built -- the tick then does nothing rather than claim runs it
    cannot submit (K-5 addendum A17). The worker never dies of it (K5-R18)."""
    try:
        return build_executor(settings)
    except ExecutorUnavailable as err:
        logger.warning(
            "process job skipped: the executor is unavailable",
            extra={"job": job, "executor": settings.process_executor, "error": str(err)},
        )
        return None


def _claim_admission(executor: Executor, profiles: HardwareProfileSet | None) -> dict[str, Any]:
    """The claim's admission arguments for this executor (K-5 A4/A5): the
    backend it stamps (``record_submission`` matches on it), and the
    per-profile capacities the executor names (K-10 plan D2:
    ``claim_capacities``; None where Kueue owns admission)."""
    return {
        "capacities": executor.claim_capacities(profiles) if profiles is not None else None,
        "backend": executor.name,
    }


def build_reconciler(
    queue: QueueBackend, settings: Settings, *, executor: Executor | None = None
) -> Reconciler:
    """A Reconciler wired to the deployment (K-4): the Pg ledger, the platform
    store for logs, finalize/run-now through the queue, and the extractor
    dead-batch hook."""
    ingest_repo = PgIngestRepo(settings.database_url)

    async def _finalize(run_id: str, process_id: str) -> None:
        await queue.enqueue(JOB_FINALIZE, {"run_id": run_id, "process_id": process_id})

    async def _run_now(run_id: str) -> None:
        await queue.enqueue(JOB_RUN_NOW, {"run_id": run_id})

    async def _on_dead(run: RunBatch, error: str) -> None:
        await fail_extract_batch(ingest_repo, run, error)

    return Reconciler(
        repo=PgProcessRepo(settings.database_url),
        executor=executor or build_executor(settings),
        settings=settings,
        # Built on the first log it stores, not here (review P5).
        storage_client=lambda: build_platform_client(settings),
        enqueue_finalize=_finalize,
        enqueue_run_now=_run_now,
        on_dead=_on_dead,
    )


def build_run_watcher(queue: QueueBackend, settings: Settings) -> Coroutine[Any, Any, None]:
    """K-4: the run watcher main.py runs beside the worker — the executor's
    event stream wakes one long-lived Reconciler. A backend without a
    ``watch()`` gets a coroutine that idles until cancelled: the run tick is
    then the only path; so does an executor that cannot be built (the run
    tick logs it every minute)."""
    executor = _executor_or_none(settings, "run_watcher")
    if executor is None:
        return asyncio.Event().wait()
    reconciler = build_reconciler(queue, settings, executor=executor)
    if executor.supports_watch:
        return run_watcher(executor.watch, reconciler.on_event)
    return asyncio.Event().wait()


def build_cancel_listener(
    queue: QueueBackend, settings: Settings
) -> Coroutine[Any, Any, None]:
    """K-4 (R12): ``LISTEN process_run_cancel`` — the app's cancel statement
    NOTIFYs in the same transaction, and each wake stops every running run
    whose cancel was requested. The connect wake drains cancels requested
    while the worker was down. The Reconciler is built per wake, so an
    executor that cannot be built at worker start does not end the listener
    (K5-R18)."""

    async def _on_wake() -> None:
        executor = _executor_or_none(settings, "cancel_listener")
        if executor is None:
            return
        reconciler = build_reconciler(queue, settings, executor=executor)
        await reconciler.sweep(limit=RECONCILE_BATCH, cancel_requested_only=True)

    return run_dispatch_listener(settings.database_url, _on_wake, channel=CANCEL_CHANNEL)


async def fail_extract_batch(
    ingest_repo: IngestRepo, run: RunBatch, error: str
) -> int:
    """G-6: a dead extractor run's ingest rows must not sit in `extracting`
    forever — they carry the run's error instead.

    Only the rows this run STILL OWNS are touched. `sweep_failed_for_retry`
    re-settles the same row ids, so a row can already have been re-driven
    through a new extractor run (or landed `itemized`) by the time a stale run
    reaches `dead`; failing by id alone would clobber that work back to
    `failed` with a null item id.
    """
    ids = [str(lid) for ref in run.input_items for lid in ref.get("ledger_ids", [])]
    if not ids:
        return 0
    count = await ingest_repo.fail_extracting_rows(
        ids, run_id=run.id, reason=f"extractor run {run.id}: {error}"[:500]
    )
    logger.warning(
        "extractor run died; its ingest batch is failed",
        extra={"run_id": run.id, "rows": count, "batch": len(ids)},
    )
    return count

JOB_TRIGGER = "pipeline.process_trigger"
JOB_RUN_TICK = "pipeline.process_run_tick"
JOB_RUN_NOW = "pipeline.process_run_now"
JOB_FINALIZE = "pipeline.process_finalize"
JOB_CRON = "pipeline.process_cron"
JOB_SWEEP = "pipeline.process_sweep"
JOB_REAP = "pipeline.process_reap"

#: Since G-3 the run tick is the RECOVERY sweep, not the normal path: an
#: undeferred trigger enqueues `process_run_now` for its own row, so a run
#: starts in seconds. The tick still runs every minute to pick up deferred
#: runs whose window elapsed, `failed` rows due for retry, and anything whose
#: immediate job was lost.
RUN_TICK_CRON = "* * * * *"
CRON_TICK_CRON = "* * * * *"
SWEEP_CRON = "*/5 * * * *"
#: Orphans are rare and never urgent — a leaked container costs disk, not
#: correctness — and every tick is a daemon round trip, so this is the
#: slowest cadence that still bounds the leak to an hour's worth.
REAP_CRON = "*/15 * * * *"

#: Runs claimed per tick. Bounded so one tick cannot monopolise a worker.
RUN_BATCH = 10
SWEEP_BATCH = 200

#: Queue-level retry for the TRIGGER job only (the I-55 idiom): a transient DB
#: fault before the run row is written would otherwise lose the trigger — the
#: outbox event is already drained. The run tick needs none: its work is
#: already durable in the ledger and the next tick picks it up.
TRIGGER_RETRY = RetrySpec(max_attempts=4, wait_seconds=30)
#: The immediate-run job (G-3). Short and few: the periodic tick is already the
#: backstop, so a job that keeps failing to claim should give up quietly rather
#: than pile up behind a tick that will pick the row up anyway.
RUN_NOW_RETRY = RetrySpec(max_attempts=3, wait_seconds=15)


def load_run_profiles(settings: Settings) -> HardwareProfileSet | None:
    """The deployment's hardware profiles for one claim + run batch (K-3):
    the claim admits against their docker capacities and `run_one` reuses the
    same set. None when the file is unusable — the claim then admits without
    a capacity check and `run_one` requeues each run as infrastructure."""
    try:
        if settings.process_hardware_profiles_file:
            return load_hardware_profiles(Path(settings.process_hardware_profiles_file))
        return load_hardware_profiles()
    except HardwareProfileError:
        return None


def build_secret_resolver(settings: Settings):
    """Resolve a `secret_ref` to plaintext, in the WORKER only (ROADMAP §5.2).

    Injected into the launch path rather than imported there, so the module
    that assembles a run's environment never imports the master key at all.

    NOTE (M5-0 follow-up, still open): a `secret_ref` names a key inside a
    CONNECTION's credentials envelope, and those are closed per-protocol
    shapes — so today a ref can only reach one of ~8 endpoint-credential
    fields. The unresolvable case raises, and the runner turns that into a
    dead run rather than silently handing user code an empty variable.
    """

    async def _resolve(ref) -> str:  # pragma: no cover - needs a DB + key
        import json

        from pipeline.db.pool import get_async_pool

        # Raises loudly when the key is unset or malformed — a run must never
        # start with a secret it could not resolve.
        key = load_master_key({"CREDENTIALS_MASTER_KEY": settings.credentials_master_key or ""})
        pool = await get_async_pool(settings.database_url)
        async with pool.connection() as conn:
            cur = await conn.execute(
                "SELECT credentials FROM stac_higher.connections"
                " WHERE id = %s AND deleted_at IS NULL",
                (ref.connection_id,),
            )
            row = await cur.fetchone()
        if not row or row[0] is None:
            raise RuntimeError(f"connection {ref.connection_id} has no credentials")
        payload = json.loads(decrypt(bytes(row[0]), key))
        if ref.key not in payload:
            raise RuntimeError(f"credential key {ref.key!r} is not set on the connection")
        return str(payload[ref.key])

    return _resolve


def register(queue: QueueBackend, settings: Settings) -> None:
    def _repo() -> PgProcessRepo:
        return PgProcessRepo(settings.database_url)

    async def process_trigger(
        source_id: str | None,
        process_id: str,
        items: list[dict[str, Any]] | None = None,
        revision_id: str | None = None,
        is_test: bool = False,
    ) -> None:
        repo = _repo()
        now = dt.datetime.now(dt.UTC)
        if revision_id is None:
            # The dispatcher matched on the source; the revision to pin is
            # whatever is CURRENT at trigger time, resolved here so a deploy
            # racing a dispatch pins the deployed one, not a stale read.
            #
            # M5-G caught this reading through list_due_cron_sources, which
            # filters to `cron` triggers — so an item_event trigger never
            # resolved a revision and every run was silently dropped as
            # "nothing deployed". A single-row read cannot make that mistake.
            revision_id = await repo.current_revision(process_id)
        if not revision_id:
            logger.warning(
                "process trigger skipped: nothing deployed",
                extra={"process_id": process_id, "source_id": source_id},
            )
            return
        result = await trigger_run(
            repo,
            process_id=process_id,
            revision_id=revision_id,
            source_id=source_id,
            input_items=items or [],
            now=now,
            is_test=is_test,
            enqueue_now=_enqueue_now,
        )
        logger.info(
            "process run queued",
            extra={
                "process_id": process_id,
                "source_id": source_id,
                "run_id": result.run_id,
                "deferred": result.deferred,
                "items": len(items or []),
            },
        )

    async def _execute_claimed(
        runs: list[QueuedRun],
        repo: PgProcessRepo,
        now: dt.datetime,
        profiles: HardwareProfileSet | None,
        executor: Executor,
    ) -> None:
        """Submit an already-claimed batch (K-4: each run returns once it is
        submitted). Shared by the periodic tick and the immediate job so the
        two cannot drift in what starting a run means. Every submitted run is
        reconciled once right away (addendum A6): an event that fired before
        its handle was recorded — a run that exits in under a second, or a
        cancel requested before submission — is caught here instead of at the
        next tick."""
        reconciler = build_reconciler(queue, settings, executor=executor)
        storage_client = build_platform_client(settings)
        resolver = build_secret_resolver(settings)
        # GOES spec §3.2: remote inputs are staged through a matching
        # reference-mode association's adapter, else a public GET. A missing
        # master key must NOT skip the work — only private reference sources
        # lose their adapter path (the fetcher falls back to public-only).
        master_key = load_key_or_skip(settings, JOB_RUN_TICK)
        fetch_remote = build_remote_fetcher(settings, master_key)
        ingest_repo = PgIngestRepo(settings.database_url)
        images_repo = PgImagesRepo(settings.database_url)

        async def _fail_extract_batch(run: RunBatch, error: str) -> None:
            await fail_extract_batch(ingest_repo, run, error)

        for run in runs:
            # Per-run isolation: one run's failure must never abandon the rest
            # of the claimed batch in `running`, where only the stall sweep
            # would recover them.
            try:
                result = await run_one(
                    run,
                    repo=repo,
                    executor=executor,
                    settings=settings,
                    storage_client=storage_client,
                    resolve_secret=resolver,
                    now=now,
                    fetch_remote=fetch_remote,
                    on_dead=_fail_extract_batch,
                    images_repo=images_repo,
                    master_key=master_key,
                    profiles=profiles,
                )
                if result.status == "running":
                    await reconciler.reconcile_id(run.id)
            except Exception:
                logger.exception(
                    "process run raised outside the ledger path",
                    extra={"run_id": run.id, "process_id": run.process_id},
                )

    async def process_run_tick(timestamp: int) -> None:
        executor = _executor_or_none(settings, JOB_RUN_TICK)
        if executor is None:
            return
        repo = _repo()
        now = dt.datetime.now(dt.UTC)
        profiles = load_run_profiles(settings)
        runs = await repo.claim_due_runs(
            now, RUN_BATCH, **_claim_admission(executor, profiles),
            extract_capacity=settings.process_extract_max_running,
        )
        if runs:
            await _execute_claimed(runs, repo, now, profiles, executor)
        # K-4: the backstop for every submitted run — a missed event, a
        # restarted worker, a Docker run past its timeout (R10).
        await build_reconciler(queue, settings, executor=executor).sweep(
            limit=RECONCILE_BATCH
        )

    async def process_run_now(run_id: str) -> None:
        """Execute one just-queued run without waiting for the tick (G-3).

        Claiming by id is the same atomic UPDATE the tick uses, so whichever
        path claims first wins and the other finds nothing — never a double
        execution. Nothing to claim is the normal outcome of a race, not an
        error.
        """
        executor = _executor_or_none(settings, JOB_RUN_NOW)
        if executor is None:
            return  # the run stays queued; the tick retries it
        repo = _repo()
        now = dt.datetime.now(dt.UTC)
        profiles = load_run_profiles(settings)
        run = await repo.claim_run(
            run_id, now, **_claim_admission(executor, profiles),
            extract_capacity=settings.process_extract_max_running,
        )
        if run is None:
            logger.debug(
                "process_run_now: run was not claimable",
                extra={"run_id": run_id},
            )
            return
        await _execute_claimed([run], repo, now, profiles, executor)

    async def _enqueue_now(run_id: str) -> None:
        await queue.enqueue(JOB_RUN_NOW, {"run_id": run_id})

    async def process_finalize(run_id: str, process_id: str) -> None:
        """Publish one successful run's outputs through the ADR 0014 seam."""
        process_repo = _repo()
        # G-6: an extractor's outputs go back to INGEST, not to the catalog.
        # Branch before the output-collection guard — an extractor has none.
        if await process_repo.process_kind(process_id) == "extractor":
            master_key = load_key_or_skip(settings, JOB_FINALIZE)
            if master_key is None:
                return  # rows stay `extracting`; the stall sweep fails them
            ingest_repo = PgIngestRepo(settings.database_url)
            store = PlatformObjectStore(
                client=build_platform_client(settings), bucket=settings.staging_bucket
            )
            await finalize_extract_run(
                run_id,
                process_repo=process_repo,
                ingest_repo=ingest_repo,
                writer=PgPgstacWriter(settings.database_url),
                store=store,
                adapter_for=lambda assoc: build_adapter(
                    assoc.connection, master_key, settings.egress_allow_hosts
                ),
            )
            return
        outputs = await process_repo.list_output_collections(process_id)
        if not outputs:
            logger.warning(
                "process run produced outputs but the process has no output"
                " collection; nothing published",
                extra={"run_id": run_id, "process_id": process_id},
            )
            return
        finalize_repo = PgFinalizeRepo(settings.database_url)
        writer = PgPgstacWriter(settings.database_url)
        store = PlatformObjectStore(
            client=build_platform_client(settings), bucket=settings.staging_bucket
        )
        # D-1: the run row's triggering batch is what the outputs derive from.
        run = await process_repo.get_run(run_id)
        await run_finalize(
            build_process_request(run_id, outputs, run.input_items if run else ()),
            hooks=build_hooks(
                finalize_repo,
                writer,
                store,
                process_repo,
                catalog_href_base=settings.catalog_href_base,
            ),
            preflight=finalize_repo,
            store=store,
            writer=writer,
            asset_href_base=settings.asset_href_base,
        )

    async def process_cron(timestamp: int) -> None:
        repo = _repo()
        now = dt.datetime.now(dt.UTC)
        for source in await repo.list_due_cron_sources(now):
            if not is_due(source.trigger, now, source.last_run_at):
                continue
            if not source.current_revision:
                continue
            await trigger_run(
                repo,
                process_id=source.process_id,
                revision_id=source.current_revision,
                source_id=source.id,
                # A cron run has no trigger items by definition (§6).
                input_items=[],
                now=now,
                enqueue_now=_enqueue_now,
            )

    async def process_sweep(timestamp: int) -> None:
        await process_sweep_tick(
            _repo(),
            stall_seconds=settings.process_run_stall_seconds,
            batch_limit=SWEEP_BATCH,
        )

    async def process_reap(timestamp: int) -> None:
        executor = _executor_or_none(settings, JOB_REAP)
        if executor is None:
            return
        profiles = load_run_profiles(settings)
        if profiles is None:
            logger.warning(
                "orphan reaper: the hardware profiles are unreadable; using the default "
                "age ceiling",
                extra={"job": JOB_REAP},
            )
        await process_reap_tick(
            executor=executor,
            repo=_repo(),
            # C-2: scan containers are judged against image_scans.
            scan_statuses=PgImagesRepo(settings.database_url).scan_statuses,
            # K-5 (K5-R22, I-176): a run may sit in its backend's queue first.
            max_age_seconds=reap_max_age_seconds(profiles),
        )

    queue.register_task(
        process_trigger,
        name=JOB_TRIGGER,
        retry=TRIGGER_RETRY,
        timeout_seconds=settings.job_timeout_seconds,
    )
    queue.register_task(
        process_finalize,
        name=JOB_FINALIZE,
        retry=TRIGGER_RETRY,
        # Publishes the run's outputs staging → canonical: a transfer (#224).
        timeout_seconds=settings.transfer_job_timeout_seconds,
    )
    # Infrastructure faults (executor down) come back as ExecutorUnavailable
    # inside run_one, which requeues the ROW without spending an attempt; the
    # job-level retry here covers the narrower window before the claim.
    queue.register_task(
        process_run_now,
        name=JOB_RUN_NOW,
        retry=RUN_NOW_RETRY,
        timeout_seconds=settings.process_job_timeout_seconds,
    )
    queue.register_periodic(
        process_run_tick,
        name=JOB_RUN_TICK,
        cron=RUN_TICK_CRON,
        timeout_seconds=settings.process_job_timeout_seconds,
    )
    queue.register_periodic(
        process_cron,
        name=JOB_CRON,
        cron=CRON_TICK_CRON,
        timeout_seconds=settings.job_timeout_seconds,
    )
    queue.register_periodic(
        process_sweep,
        name=JOB_SWEEP,
        cron=SWEEP_CRON,
        timeout_seconds=settings.job_timeout_seconds,
    )
    queue.register_periodic(
        process_reap,
        name=JOB_REAP,
        cron=REAP_CRON,
        timeout_seconds=settings.job_timeout_seconds,
    )
