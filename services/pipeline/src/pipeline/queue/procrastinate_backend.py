"""Procrastinate (PostgreSQL LISTEN/NOTIFY) queue backend.

Only this module imports procrastinate. Constructing the backend opens no
connections; ``setup()`` / ``run_worker()`` / ``check_connection()`` do.

All Procrastinate objects live in a dedicated PostgreSQL schema (default
``procrastinate``) via a per-connection ``search_path`` — the pipeline never
touches ``stac_higher`` (see docs/decisions/0001-migration-ownership.md).
"""

from __future__ import annotations

import asyncio
import logging
import signal
from collections.abc import Sequence

import procrastinate
import psycopg
from procrastinate.exceptions import AlreadyEnqueued, ConnectorException, UniqueViolation
from procrastinate.jobs import Job, Status
from procrastinate.manager import QUEUEING_LOCK_CONSTRAINT, JobManager

from pipeline.config import DEFAULT_WORKER_CONCURRENCY
from pipeline.metrics import instrument_handler
from pipeline.queue.interface import (
    QUEUE_BYTES,
    QUEUE_DEFAULT,
    Enqueued,
    JobHandler,
    JobPayload,
    QueueBackend,
    QueueConnectionError,
    RetrySpec,
)
from pipeline.queue.slots import SLOTS, SlotTracker
from pipeline.queue.timeouts import with_timeout

logger = logging.getLogger(__name__)

#: How long a stop waits for in-flight jobs before aborting them — Procrastinate
#: re-queues a job aborted by a shutdown per its retry strategy, so the abort
#: is a retry, not a loss. Must stay BELOW the container's `stop_grace_period`
#: (docker-compose.yml: 30 s), or Docker's SIGKILL wins and the abort, the
#: worker unregistration and `main.run()`'s pool cleanup never run.
SHUTDOWN_GRACEFUL_TIMEOUT_SECONDS = 25.0

#: A worker whose heartbeat (every 10 s) is older than this is taken for dead,
#: and its running jobs for stalled. The one horizon for both checks: every
#: worker passes it as ``stalled_worker_timeout`` (at start-up it deletes the
#: worker rows silent this long, which orphans their 'doing' jobs) and
#: ``retry_stalled`` as ``seconds_since_heartbeat`` — so a live worker is
#: never pruned, nor its jobs requeued, before 300 s of silence. Generous on
#: purpose: a job that blocks the event loop also stops its worker's
#: heartbeat, and requeueing a job that is in fact still running would run it
#: twice under one lock.
STALLED_WORKER_SECONDS = 300

#: Recoveries before ``retry_stalled`` gives up on a job (finishes it failed):
#: each retry_job bumps Procrastinate's ``attempts``. This bounds requeues of
#: ONE job, not a crash loop: a caller that re-enqueues the same work (cube_kick
#: for a sink whose ledger rows are still pending) starts a fresh job at
#: attempts 0. Crash-loop protection for that work belongs on its own ledger
#: (Z-4: ``cube_appends.attempts``).
MAX_STALLED_ATTEMPTS = 3


class ProcrastinateQueue(QueueBackend):
    name = "procrastinate"

    def __init__(
        self,
        database_url: str,
        *,
        schema: str = "procrastinate",
        # Fix round 1 (Important #3): unsized, psycopg_pool defaults to
        # max_size=4 — 12 job slots' fetch/finish/heartbeat round trips would
        # share 4 connections and PoolTimeout under load. The default tracks
        # DEFAULT_WORKER_CONCURRENCY + 4 (the DB_POOL_MAX rule applied to this
        # second pool); build_queue overrides max_size from the real settings.
        pool_min_size: int = 2,
        pool_max_size: int = DEFAULT_WORKER_CONCURRENCY + 4,
        # M3-G: a ``procrastinate.jobs.DeleteJobCondition`` name — "never" |
        # "successful" | "always". Failed jobs are kept by default.
        delete_jobs: str = "successful",
        # #329: where running jobs are recorded for the health check.
        slots: SlotTracker = SLOTS,
    ) -> None:
        if not schema.isidentifier():
            raise ValueError(f"invalid schema name: {schema!r}")
        self.database_url = database_url
        self.schema = schema
        self.delete_jobs = delete_jobs
        self.slots = slots
        self._opened = False
        #: #224: each registered job's timeout (None = exempt), for the
        #: start-up guard test and for #329's health thresholds.
        self.timeouts: dict[str, float | None] = {}
        self.app = procrastinate.App(
            connector=procrastinate.PsycopgConnector(
                conninfo=database_url,
                min_size=pool_min_size,
                max_size=pool_max_size,
                # applied to every pooled connection: keep Procrastinate's
                # objects out of public / stac_higher
                kwargs={"options": f"-c search_path={schema},public"},
            )
        )

    def register_task(
        self,
        func: JobHandler,
        *,
        name: str,
        timeout_seconds: float | None,
        retry: RetrySpec | None = None,
        queue: str = QUEUE_DEFAULT,
    ) -> None:
        # Procrastinate's default (retry=False) fails a job permanently on the
        # first handler exception — a RetrySpec maps to its RetryStrategy.
        strategy: procrastinate.RetryStrategy | bool = (
            procrastinate.RetryStrategy(
                max_attempts=retry.max_attempts, wait=retry.wait_seconds
            )
            if retry is not None
            else False
        )
        # M2-H: run/duration/outcome metrics for every task, centrally. The
        # timeout (#224) sits inside them, so a timeout is counted as one;
        # the slot (#329) is held around the timeout, for the whole attempt.
        handler = instrument_handler(
            self.slots.holding(with_timeout(func, name, timeout_seconds), queue), name
        )
        self.timeouts[name] = timeout_seconds
        self.slots.note_timeout(queue, timeout_seconds)
        self.app.task(handler, name=name, retry=strategy, queue=queue)

    def register_periodic(
        self, func: JobHandler, *, name: str, cron: str, timeout_seconds: float | None
    ) -> None:
        # queueing_lock: if a previous tick is still waiting, skip instead of
        # piling up (procrastinate's periodic deferrer handles the skip).
        # No queue named: Procrastinate runs it on QUEUE_DEFAULT (#329).
        handler = instrument_handler(
            self.slots.holding(with_timeout(func, name, timeout_seconds), QUEUE_DEFAULT), name
        )
        self.timeouts[name] = timeout_seconds
        self.slots.note_timeout(QUEUE_DEFAULT, timeout_seconds)
        task = self.app.task(handler, name=name, queueing_lock=name)
        self.app.periodic(cron=cron)(task)

    async def _ensure_open(self) -> None:
        # deferring/working needs the app's connection pool; open it once for
        # the process lifetime (aclose releases it)
        if not self._opened:
            await self.app.open_async()
            self._opened = True

    async def enqueue(
        self,
        job_name: str,
        payload: JobPayload | None = None,
        *,
        lock: str | None = None,
        queueing_lock: str | None = None,
    ) -> Enqueued:
        await self._ensure_open()
        task = self.app.tasks[job_name]
        # Only the options given: configure(queueing_lock=None) could clear a
        # task-level default.
        options = {
            key: value
            for key, value in (("lock", lock), ("queueing_lock", queueing_lock))
            if value is not None
        }
        deferrer = task.configure(**options) if options else task
        try:
            job_id = await deferrer.defer_async(**dict(payload or {}))
        except AlreadyEnqueued:
            # Spec §14.2: coalescing is success. A job holding this
            # queueing_lock is already waiting and will see the new work.
            logger.debug(
                "enqueue coalesced",
                extra={"job_name": job_name, "queueing_lock": queueing_lock},
            )
            return Enqueued(job_id=None, coalesced=True)
        return Enqueued(job_id=str(job_id))

    async def enqueue_batch(self, job_name: str, payloads: Sequence[JobPayload]) -> list[str]:
        if not payloads:
            return []
        await self._ensure_open()
        job_ids = await self.app.tasks[job_name].batch_defer_async(*[dict(p) for p in payloads])
        return [str(job_id) for job_id in job_ids]

    async def delete_old_jobs(self, *, nb_hours: int, include_failed: bool) -> None:
        await self._ensure_open()
        await self.app.job_manager.delete_old_jobs(
            nb_hours=nb_hours,
            queue=None,
            include_failed=include_failed,
            include_cancelled=True,
            include_aborted=True,
        )

    async def count_jobs_by_status(self) -> dict[str, int]:
        await self._ensure_open()
        # schema is validated as an identifier in __init__, so the f-string is safe.
        rows = await self.app.job_manager.connector.execute_query_all_async(
            f"SELECT status::text AS status, count(*) AS n "  # type: ignore[arg-type]
            f"FROM {self.schema}.procrastinate_jobs GROUP BY status"
        )
        return {str(r["status"]): int(r["n"]) for r in rows}

    async def retry_stalled(self, job_name: str | None = None) -> int:
        await self._ensure_open()
        manager = self.app.job_manager
        # Heartbeat-based: 'doing' jobs whose worker row is gone (pruned —
        # also after STALLED_WORKER_SECONDS, see run_worker) or silent for
        # STALLED_WORKER_SECONDS. Returns the jobs requeued or closed failed;
        # a skipped job (ConnectorException) does not count. task_name=None
        # means every task (#227).
        stalled = list(
            await manager.get_stalled_jobs(
                task_name=job_name, seconds_since_heartbeat=STALLED_WORKER_SECONDS
            )
        )
        handled = 0
        for job in stalled:
            try:
                outcome = await _recover_stalled_job(manager, job)
                handled += 1
            except UniqueViolation:
                # Only a violation of some OTHER constraint escapes the helper
                # (it handles the queueing-lock one) — unexpected, so loud.
                raise
            except ConnectorException:
                # e.g. the job left 'doing' between the select and the retry
                # ("Job was not found or has an invalid status to retry"):
                # nothing to recover, and the remaining jobs still need it.
                # Its own message + traceback: a DB outage mid-loop must not
                # read as N "recovered" warnings.
                logger.warning(
                    "stalled job not recovered; skipped",
                    exc_info=True,
                    extra={
                        "job_name": job.task_name,
                        "job_id": job.id,
                        "lock": job.lock,
                        "attempts": job.attempts,
                        "outcome": "skipped",
                    },
                )
                continue
            logger.warning(
                "stalled job recovered",
                extra={
                    "job_name": job.task_name,
                    "job_id": job.id,
                    "lock": job.lock,
                    "attempts": job.attempts,
                    "outcome": outcome,
                },
            )
        return handled

    async def setup(self) -> None:
        """Create the schema and apply Procrastinate's DDL, idempotently.

        ``procrastinate schema --apply`` is not re-runnable (objects already
        exist), so we gate it on the presence of ``procrastinate_jobs``.
        """
        try:
            async with await psycopg.AsyncConnection.connect(
                self.database_url, autocommit=True
            ) as conn:
                await conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
                cursor = await conn.execute(
                    "SELECT 1 FROM information_schema.tables"
                    " WHERE table_schema = %s AND table_name = 'procrastinate_jobs'",
                    (self.schema,),
                )
                already_applied = await cursor.fetchone() is not None
        except psycopg.Error as exc:
            raise QueueConnectionError(f"cannot reach queue database: {exc}") from exc

        if already_applied:
            logger.info("procrastinate schema already applied", extra={"schema": self.schema})
            return

        await self._ensure_open()
        await self.app.schema_manager.apply_schema_async()
        logger.info("procrastinate schema applied", extra={"schema": self.schema})

    async def run_worker(self, *, concurrency: int, bytes_concurrency: int) -> None:
        """Two Procrastinate workers in this process, one per queue (M3-D).

        A single worker with one semaphore cannot bound the byte-holding jobs
        without also capping the cheap ones — a slot claimed by a FETCH waiting
        on an in-process semaphore is still a slot. Two workers each claim only
        their own queue's jobs, so ``bytes`` never holds more than its share.
        Both run a periodic deferrer; the second defer of every tick hits the
        UNIQUE (task_name, periodic_id, defer_timestamp) row and is logged by
        Procrastinate as already deferred — one execution per tick, as before.

        Each worker's own signal handling is disabled
        (``install_signal_handlers=False``): asyncio's ``add_signal_handler``
        REPLACES the previous handler rather than layering, so the second
        worker to install one would silently steal SIGTERM/SIGINT from the
        first — that worker would then never see a stop request and this
        method's wait would hang until SIGKILL (Fix round 1, Important #1).
        This method owns a single handler for both instead: on SIGINT/SIGTERM
        it cancels both run tasks, which is Procrastinate's documented
        graceful-stop path for a worker started via ``run_worker_async`` —
        ``Worker.run`` catches the cancellation, calls its own ``stop()``,
        waits out ``shutdown_graceful_timeout`` for in-flight jobs, then
        re-raises ``CancelledError``.

        Both drains are always waited out, whichever finishes first (Fix
        round 2, Important #1): a plain ``asyncio.gather`` with the default
        ``return_exceptions=False`` returns as soon as the FIRST task ends,
        leaving the sibling's ``shutdown_graceful_timeout`` drain unobserved
        — this method instead waits for one to finish, and if that happened
        without a stop request (i.e. a worker crashed), cancels the other
        too before waiting for it, so a failure always tears down both
        workers instead of abandoning one mid-run.

        The previous SIGINT/SIGTERM handlers (e.g. uvicorn's own) are saved
        before installing ours and restored in ``finally`` (Fix round 2,
        Minor #2) — ``loop.remove_signal_handler`` alone resets the signal to
        ``SIG_DFL``, which would make a second SIGTERM hard-kill the process
        and skip ``main.run``'s cleanup.

        An outer cancellation — ``main.run``'s gather propagating a sibling's
        failure, or ``asyncio.run``'s teardown — lands in the ``asyncio.wait``
        below, which does NOT cancel its futures. The ``finally`` therefore
        cancels and waits out whichever worker is still running before the
        handlers go back (fix round 3), so the pools are never closed under
        an in-flight job. The stop callback is idempotent for the same
        reason: a second SIGTERM mid-drain must not re-cancel a worker whose
        ``Worker.run`` is already awaiting its drain — that cancel aborts the
        drain and orphans the loop task.
        """
        if concurrency - bytes_concurrency < 1:
            raise ValueError(
                "WORKER_BYTES_CONCURRENCY must leave at least one slot for the"
                f" default queue (concurrency={concurrency},"
                f" bytes_concurrency={bytes_concurrency})"
            )
        await self._ensure_open()
        # #329: the health check compares running jobs against these.
        self.slots.configure(QUEUE_DEFAULT, capacity=concurrency - bytes_concurrency)
        self.slots.configure(QUEUE_BYTES, capacity=bytes_concurrency)
        loop = asyncio.get_running_loop()
        stop_requested = asyncio.Event()
        previous_handlers = {
            sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)
        }
        default_task: asyncio.Task[None] | None = None
        bytes_task: asyncio.Task[None] | None = None

        def _stop() -> None:
            # asyncio signal callbacks receive no arguments.
            if stop_requested.is_set():
                return  # a repeat signal must not abort the drain in progress
            stop_requested.set()
            if default_task is not None:
                default_task.cancel()
            if bytes_task is not None:
                bytes_task.cancel()

        try:
            # Install before creating the tasks: a failure here must not
            # leave either task running unobserved (Fix round 2, Minor #2).
            for sig in previous_handlers:
                loop.add_signal_handler(sig, _stop)

            default_task = asyncio.create_task(
                self.app.run_worker_async(
                    queues=[QUEUE_DEFAULT],
                    concurrency=concurrency - bytes_concurrency,
                    name=QUEUE_DEFAULT,
                    install_signal_handlers=False,
                    shutdown_graceful_timeout=SHUTDOWN_GRACEFUL_TIMEOUT_SECONDS,
                    stalled_worker_timeout=STALLED_WORKER_SECONDS,
                    delete_jobs=self.delete_jobs,
                )
            )
            bytes_task = asyncio.create_task(
                self.app.run_worker_async(
                    queues=[QUEUE_BYTES],
                    concurrency=bytes_concurrency,
                    name=QUEUE_BYTES,
                    install_signal_handlers=False,
                    shutdown_graceful_timeout=SHUTDOWN_GRACEFUL_TIMEOUT_SECONDS,
                    stalled_worker_timeout=STALLED_WORKER_SECONDS,
                    delete_jobs=self.delete_jobs,
                )
            )

            _done, pending = await asyncio.wait(
                {default_task, bytes_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if pending and not stop_requested.is_set():
                # One worker ended on its own — both run with Procrastinate's
                # default wait=True, so only a crash ends a worker without a
                # stop request. Stop the other too, so its own
                # shutdown_graceful_timeout drain still happens instead of
                # leaving it running unattended.
                for task in pending:
                    task.cancel()
            if pending:
                await asyncio.wait(pending)

            failures = [
                exc
                for task in (default_task, bytes_task)
                if not task.cancelled() and (exc := task.exception()) is not None
            ]
            if failures:
                # Both may have crashed; the first is raised, the rest are
                # logged here so they are never "never retrieved".
                for extra in failures[1:]:
                    logger.error("second worker also failed", exc_info=extra)
                raise failures[0]
        finally:
            live = {
                task for task in (default_task, bytes_task) if task is not None and not task.done()
            }
            for task in live:
                # A task `_stop` or the crash path already cancelled is
                # mid-drain: a second cancel would land in `Worker.run`'s
                # `await loop_task` and abort that drain (fix round 4).
                if task.cancelling() == 0:
                    task.cancel()
            if live:
                await asyncio.wait(live)
                for task in live:
                    if not task.cancelled() and task.exception() is not None:
                        logger.error("worker failed during shutdown", exc_info=task.exception())
            for sig, previous in previous_handlers.items():
                loop.remove_signal_handler(sig)
                if previous is not None:  # None: a handler not installed from Python
                    signal.signal(sig, previous)

    async def aclose(self) -> None:
        if self._opened:
            self._opened = False
            await self.app.close_async()

    async def check_connection(self) -> None:
        try:
            async with await psycopg.AsyncConnection.connect(self.database_url) as conn:
                cursor = await conn.execute(
                    "SELECT 1 FROM information_schema.tables"
                    " WHERE table_schema = %s AND table_name = 'procrastinate_jobs'",
                    (self.schema,),
                )
                if await cursor.fetchone() is None:
                    raise QueueConnectionError(
                        f"procrastinate schema not applied in {self.schema!r}"
                    )
        except psycopg.Error as exc:
            raise QueueConnectionError(f"cannot reach queue database: {exc}") from exc


async def _recover_stalled_job(manager: JobManager, job: Job) -> str:
    """Requeue one stalled job, or close it failed; returns the outcome.

    Raises ``ConnectorException`` when the job cannot be touched (it left
    'doing' meanwhile), and ``UniqueViolation`` for any constraint other than
    the queueing lock.
    """
    if job.attempts >= MAX_STALLED_ATTEMPTS:
        # Recovered MAX_STALLED_ATTEMPTS times already (retry_job bumps
        # attempts; the worker's fetch does not) and stalled again: it most
        # likely kills its worker. Stop requeueing THIS job; a fresh job for
        # the same work is the caller's (and its ledger's) decision.
        await manager.finish_job(job, status=Status.FAILED, delete_job=False)
        return "gave_up"
    try:
        await manager.retry_job(job)
    except UniqueViolation as exc:
        if exc.constraint_name != QUEUEING_LOCK_CONSTRAINT:
            raise
        # A job holding the same queueing_lock is already waiting and does
        # the same work; requeueing this one would collide with it.
        await manager.finish_job(job, status=Status.FAILED, delete_job=False)
        return "failed"
    return "requeued"
