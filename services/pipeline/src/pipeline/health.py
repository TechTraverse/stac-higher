"""Health endpoints on HEALTH_PORT (default 8083): GET /health and GET /livez.

``/health`` is the full report: 200 when the queue backend (and therefore the
database, for Procrastinate) is reachable **and** the workers are not stuck;
503 otherwise. It is the compose healthcheck and the Kubernetes readiness
probe.

``/livez`` is the Kubernetes liveness probe (#329): 503 only for what a
restart fixes. Two conditions, reported by both endpoints under ``liveness``:

- **A stuck queue** (``queue/slots.py``): every slot of a queue busy and none
  turned over within the queue's longest job timeout plus
  ``HEALTH_SLOT_GRACE_SECONDS``. Read from this process's own state, no
  database call, so it fails ``/livez`` whatever the database does.
- **A stale heartbeat**: no tick of the every-minute heartbeat job for
  ``HEALTH_HEARTBEAT_STALE_SECONDS`` (counted from process start until the
  first tick). It does not count while every ``default`` slot is busy
  (``waiting_for_slot``): the tick runs on that queue, so a full queue of
  long jobs delays it, and the stuck-queue rule covers a queue that never
  frees. It fails ``/livez`` only while the queue database is reachable:
  during an outage the tick cannot run, a restart would not bring
  it back, and restarting would turn the outage into a restart loop. So with
  the database gone ``/livez`` answers 200 with ``database: unreachable``,
  while ``/health`` is 503.

**One replica assumed.** The heartbeat state is in-process and the tick runs
on whichever process picks it up, so with N replicas the others would look
stale and be restarted. The chart pins ``replicas: 1``. Raising it means
moving the staleness check to Procrastinate's per-worker ``last_heartbeat``,
or dropping it.

``image_policy`` (C-2) and ``executor`` (K-5: ``{name, reachable, error}``,
from ``process.factory.ExecutorProbe``) are informational: neither turns the
answer into a 503, because the readiness probe would otherwise pull a
pipeline whose ingest is fine.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response

from pipeline import __version__
from pipeline.config import (
    DEFAULT_HEALTH_HEARTBEAT_STALE_SECONDS,
    DEFAULT_HEALTH_SLOT_GRACE_SECONDS,
)
from pipeline.db.pool import pool_stats
from pipeline.images.policy import ImagePolicyError, image_policy_path, load_image_policy
from pipeline.jobs.heartbeat import STATE, HeartbeatState
from pipeline.metrics import METRICS_CONTENT_TYPE, render_metrics
from pipeline.queue.interface import QUEUE_DEFAULT, QueueBackend, QueueConnectionError
from pipeline.queue.slots import SLOTS, SlotTracker

logger = logging.getLogger(__name__)

#: How long /livez waits for the database before calling it unreachable. Must
#: stay below the liveness probe's timeout (5 s in the chart): an answer that
#: waits on a black-holed database would fail the probe and restart the pod
#: for the outage.
LIVEZ_DATABASE_CHECK_SECONDS = 3.0


def image_policy_status(path: Path | None = None) -> dict[str, Any]:
    """C-2 (spec §7.2): the policy fails closed, so an operator must be able to
    see WHY no image is scanned or launched. Informational: a broken policy
    does not make the pipeline unhealthy (inline processes are unaffected)."""
    where = path or image_policy_path()
    try:
        policy = load_image_policy(where)
    except ImagePolicyError as err:
        return {"file": str(where), "ok": False, "version": None, "error": str(err)}
    return {"file": str(where), "ok": True, "version": policy.version, "error": None}


def create_health_app(
    queue: QueueBackend,
    heartbeat_state: HeartbeatState = STATE,
    *,
    image_policy_file: Path | None = None,
    executor_status: Callable[[], Awaitable[dict[str, Any]]] | None = None,
    slots: SlotTracker = SLOTS,
    heartbeat_stale_seconds: float = DEFAULT_HEALTH_HEARTBEAT_STALE_SECONDS,
    slot_grace_seconds: float = DEFAULT_HEALTH_SLOT_GRACE_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> FastAPI:
    app = FastAPI(title="stac-higher-pipeline", version=__version__, docs_url=None)

    def liveness() -> tuple[dict[str, Any], bool, list[str]]:
        """The ``liveness`` block, whether the heartbeat fails the check, and
        the stuck queues' names (#329)."""
        now = clock()
        stale = heartbeat_state.stale(now, heartbeat_stale_seconds)
        age = heartbeat_state.age_seconds(now)
        queues = slots.saturated(now, grace_seconds=slot_grace_seconds)
        # The tick runs on the default queue. While every default slot is
        # busy it cannot run, and that is a busy pipeline, not a dead one:
        # jobs there may run for most of an hour. The stuck-queue rule owns
        # that case (it fails once no slot has turned over in the window).
        default = queues.get(QUEUE_DEFAULT)
        waiting = (
            stale
            and default is not None
            and default.capacity is not None
            and default.in_flight >= default.capacity
        )
        block = {
            "heartbeat": {
                "stale": stale,
                "waiting_for_slot": waiting,
                "age_seconds": None if age is None else int(age),
                "threshold_seconds": heartbeat_stale_seconds,
            },
            "queues": {name: report.as_dict() for name, report in queues.items()},
        }
        failing = stale and not waiting
        return block, failing, [name for name, report in queues.items() if report.stuck]

    def warn(endpoint: str, block: dict[str, Any], stuck: list[str], reachable: bool) -> None:
        # One line per failing probe: after the restart this is the only
        # record of why.
        logger.warning(
            "liveness check failed",
            extra={
                "endpoint": endpoint,
                "heartbeat_stale": block["heartbeat"]["stale"],
                "heartbeat_waiting_for_slot": block["heartbeat"]["waiting_for_slot"],
                "stuck_queues": stuck,
                "database": "reachable" if reachable else "unreachable",
                "liveness": block,
            },
        )

    @app.get("/health")
    async def health() -> JSONResponse:
        queue_error: str | None = None
        try:
            await queue.check_connection()
        except QueueConnectionError as exc:
            queue_error = str(exc)

        reachable = queue_error is None
        block, stale, stuck = liveness()
        healthy = reachable and not stale and not stuck
        # A stale heartbeat during an outage is the outage's symptom, and
        # `queue.error` already says so.
        if stuck or (stale and reachable):
            warn("/health", block, stuck, reachable)
        executor = await executor_status() if executor_status is not None else None
        return JSONResponse(
            status_code=200 if healthy else 503,
            content={
                "service": "pipeline",
                "version": __version__,
                "status": "ok" if healthy else "degraded",
                "queue": {
                    "backend": queue.name,
                    "reachable": reachable,
                    "error": queue_error,
                },
                "heartbeat": heartbeat_state.as_dict(),
                # #329: the two conditions a restart fixes (module docstring).
                "liveness": block,
                # M3-B: the repo pool is session-scoped and otherwise
                # invisible from outside the process. `{}` means no pool has
                # been opened yet, which is the truthful answer for a process
                # that has not touched Postgres. Cumulative counters
                # (connections_num, requests_num, …) appear only once non-zero.
                "db_pool": pool_stats(),
                # C-2: the image policy's file and whether it parses.
                "image_policy": image_policy_status(image_policy_file),
                # K-5: which process-run executor, and can we reach it.
                "executor": executor,
            },
        )

    @app.get("/livez")
    async def livez() -> JSONResponse:
        block, stale, stuck = liveness()
        try:
            async with asyncio.timeout(LIVEZ_DATABASE_CHECK_SECONDS):
                await queue.check_connection()
            reachable = True
        except (QueueConnectionError, TimeoutError):
            reachable = False
        failed = bool(stuck) or (stale and reachable)
        if failed:
            warn("/livez", block, stuck, reachable)
        return JSONResponse(
            status_code=503 if failed else 200,
            content={
                "status": "stuck" if failed else "ok",
                "database": "reachable" if reachable else "unreachable",
                "liveness": block,
            },
        )

    @app.get("/metrics")
    async def metrics() -> Response:
        # M2-H (spec §8): Prometheus exposition. No scraper in compose —
        # curl-verifiable; see pipeline/metrics.py for the instrument map.
        return Response(content=render_metrics(), media_type=METRICS_CONTENT_TYPE)

    return app
