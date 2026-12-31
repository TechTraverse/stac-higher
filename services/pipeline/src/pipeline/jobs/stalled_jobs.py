"""Crash recovery for in-flight jobs of every type (#227).

A worker killed mid-job (SIGKILL, OOM, a lost node) raises nothing, so no
RetrySpec fires and Procrastinate leaves the job ``doing`` forever. Every
minute this hands every such job back to the queue through
``QueueBackend.retry_stalled`` -- the call ``cube_kick`` makes for the
sink-locked jobs -- with its rules unchanged: stalled means the worker's
heartbeat is ``STALLED_WORKER_SECONDS`` (300 s) old or its row is gone; one
job is requeued at most ``MAX_STALLED_ATTEMPTS`` (3) times, counted in the
``attempts`` that RetrySpec retries also spend; a job past the cap, or one a
waiting job's ``queueing_lock`` covers, is closed ``failed``.

Ledger sweeps still own work that has a durable row. This recovers work
that exists only in a job's arguments (a process trigger's item batch, a
push finalize before its claim, a deliver before ``pre_record``) and closes
the ``doing`` rows nothing else would ever finish.
"""

from __future__ import annotations

import logging

from pipeline.config import Settings
from pipeline.queue.interface import QueueBackend

logger = logging.getLogger(__name__)

JOB_NAME = "pipeline.stalled_job_recovery"
#: Detection waits out the 300 s heartbeat horizon; the cron adds <= 60 s.
CRON = "* * * * *"


async def recover_stalled_jobs(queue: QueueBackend) -> int:
    """Requeue (or close) every stalled job; returns how many were handled."""
    return await queue.retry_stalled()


def register(queue: QueueBackend, settings: Settings) -> None:
    async def stalled_job_recovery(timestamp: int) -> None:
        handled = await recover_stalled_jobs(queue)
        if handled:
            logger.warning(
                "stalled jobs handed back to the queue",
                extra={"jobs": handled, "scheduled_timestamp": timestamp},
            )

    queue.register_periodic(
        stalled_job_recovery,
        name=JOB_NAME,
        cron=CRON,
        timeout_seconds=settings.job_timeout_seconds,
    )
