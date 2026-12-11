# #329: the pipeline health check fails when its workers are stuck

Issue: #329. Rules: `backend-invariants` (pipeline logging), `project-conventions`.
No migration, no contract fixture (nothing crosses the app/pipeline boundary).
Builds on #224 (job timeouts, merged in #333); its sibling is #328
(statement timeout).

**Goal:** a pipeline whose job slots are stuck is restarted, and the local
stack shows it as unhealthy. A database outage must still not restart the pod.

## Findings that shaped the plan (verified on `main` at 2372116)

- **`/health` today** (`health.py`): 200 when `queue.check_connection()`
  succeeds, else 503. It reports `heartbeat` (count, last run) but never
  acts on it.
- **Why liveness is a TCP check.** The R-6 chart plan
  (`2026-11-03-r6-helm-chart.md`) says: "`/health` 503s when the DB is
  unreachable, so it must not restart the pod." `pipeline.test.ts` pins it
  (`livenessProbe.tcpSocket`, `httpGet` undefined). Restarting during a
  database outage doesn't help and turns the outage into a restart loop.
  **Pointing liveness at `/health` is therefore ruled out.**
- **The probes:** readiness `httpGet /health` every 10 s; liveness
  `tcpSocket` every 20 s. Nothing routes traffic to the pipeline, so failing
  readiness has no effect. `replicas: 1`, `strategy: Recreate`,
  `terminationGracePeriodSeconds: 30`, all pinned by `pipeline.test.ts`.
  Compose has no healthcheck for the pipeline; no service depends on it
  being healthy and nothing runs `compose up --wait`.
- **The heartbeat is in-process.** `jobs/heartbeat.py` updates a
  module-level `STATE` when **this** process runs the every-minute tick, which
  runs on the `default` queue. With one replica, a stale heartbeat means: the
  `default` queue isn't taking jobs, or the periodic deferrer has stopped.
- **The #224 scenario doesn't stop the heartbeat.** All four `bytes` slots
  can hang while the `default` queue keeps ticking. The check has to look at
  the slots themselves.
- **Procrastinate doesn't record when a job started** on the job row
  (`procrastinate_jobs` has no start column); only `procrastinate_events`
  has `started` rows. Reading start times from the database would mean an
  events-table join on every probe, and Procrastinate's tables carry
  **every** pipeline process's jobs, so "this process's slots" would need
  its worker ids, which `run_worker_async` doesn't return.
- **The process already knows.** `instrument_handler` wraps every handler
  and keeps a per-job in-flight gauge. A per-queue record of start times kept
  next to it answers "is every slot of this process busy, and since when"
  without a query.
- **With #224, a slot can't legitimately be held past its job's timeout.**
  The longest is 3000 s on `default` (process runs) and 1500 s on `bytes`
  (transfers). The only job exempt from a timeout, `image_scan_drain`, runs
  on `default` at `IMAGE_SCAN_CONCURRENCY = 1`, so it can't fill the queue's
  8 slots. A queue whose **youngest** running job is older than the longest
  timeout on that queue means cancellation isn't working: a handler
  swallowing `CancelledError`, or code that never yields. That's the backstop
  this check adds. Sync code that blocks the event loop also blocks the
  health server (same loop), which the HTTP probe's 5 s timeout already
  catches.

## Decisions

### D1. A new `/livez` endpoint for liveness; `/health` stays the full report
- **`GET /livez`** returns 503 only for conditions a restart fixes:
  1. **Saturated queue** (D3): in-process, no database call.
  2. **Stale heartbeat** (D2), **but only while the queue database is
     reachable.** If `check_connection()` fails, the stale heartbeat is the
     outage's symptom, so `/livez` answers 200 with `database: unreachable`
     in its body. This keeps the R-6 rule.
- **`GET /health`** keeps its contract and gains both conditions: 503 when
  the database is unreachable **or** either condition fails. The body gets
  `liveness: {heartbeat: {...}, queues: {...}}` next to `heartbeat`.
  `image_policy` and `executor` stay informational.
- **Helm:** `livenessProbe` becomes `httpGet /livez` on `http`,
  `periodSeconds: 20`, `timeoutSeconds: 5`, `failureThreshold: 3`,
  `initialDelaySeconds: 30`. The thresholds below already carry minutes of
  slack, so the probe needs only enough to ride out one slow answer.
  Readiness is unchanged.
- **Compose:** a `healthcheck` on `/health` (bundled Python `urllib`, the
  pattern the catalog service uses; the image has no curl). It shows state
  only; compose restarts nothing on it.
- **Restart is safe:** SIGTERM drains for `SHUTDOWN_GRACEFUL_TIMEOUT_SECONDS`
  (25 s) and aborts in-flight jobs, which Procrastinate requeues per their
  retry strategy. Transfers come back through their stall sweeps (I-202).

**Rejected: alerting instead of restarting.** It needs a new alert kind (a
contract fixture plus both runtimes' tests) and someone to act on it, and the
fix (a restart) is the same either way. A follow-up issue can add it.

### D2. Heartbeat staleness
- New setting `HEALTH_HEARTBEAT_STALE_SECONDS`, default **300** (five missed
  one-minute ticks). It must be ≥ 120, so a single late tick can't trip it.
- **Stale** = `last_run_at` older than the threshold; or no tick yet and the
  process has been up longer than the threshold (start-up grace, measured
  from `HeartbeatState` creation, which is module import, i.e. process start).
- `HeartbeatState` gains `started_monotonic` and `last_run_monotonic`. The
  wall-clock fields stay for display; staleness uses `time.monotonic()`, so
  a clock step can't trip it.
- **Single replica assumed.** With N replicas, the tick runs on whichever
  process picks it up, and the others would look stale. The chart pins
  `replicas: 1` (tested). Write the assumption into the `health.py`
  docstring and as a comment in the chart test, so whoever lifts the pin sees
  it. Raising replicas means moving the heartbeat to Procrastinate's
  per-worker `last_heartbeat`, or dropping this condition.

### D3. Queue saturation, tracked in process
New module `pipeline/queue/slots.py`:

```python
class SlotTracker:
    def configure(self, queue: str, *, capacity: int) -> None
    def note_timeout(self, queue: str, timeout_seconds: float | None) -> None  # keeps the max; None ignored (exempt)
    @asynccontextmanager
    async def hold(self, queue: str)        # records monotonic start, removes on exit
    def saturated(self, now: float) -> dict[str, QueueSlots]  # per queue: capacity, in_flight, youngest_age, window, stuck
```

- **Stuck** = `in_flight >= capacity` **and** the youngest in-flight job
  started longer ago than `window`, i.e. no slot has turned over in the
  window. A busy queue whose jobs keep finishing stays healthy.
- **`window` per queue** = the longest timeout registered on that queue +
  `HEALTH_SLOT_GRACE_SECONDS` (default 300). It's derived, not configured, so
  it can't drift below a timeout (#224's 1500 s → `bytes` window 1800 s;
  3000 s → `default` window 3300 s). A queue with no bounded job has no
  window and is never reported stuck.
- **Wiring:** a module-level `SLOTS = SlotTracker()`, like heartbeat's
  `STATE`.
  - Both backends call `note_timeout` at registration and wrap the handler
    as `instrument_handler(hold(queue, with_timeout(func)))`. Periodics run
    on `QUEUE_DEFAULT` (Procrastinate's default for periodic tasks; assert it
    in the procrastinate backend test).
  - `ProcrastinateQueue.run_worker` calls `configure` with each queue's
    concurrency before starting the workers.
  - `InMemoryQueue` takes a tracker in its constructor (default: a fresh one,
    so tests never share state), and tests call `configure` themselves.
- `create_health_app` takes `slots: SlotTracker = SLOTS` and `settings`
  values (stale threshold), mirroring `heartbeat_state`.

### D4. What `/health` and `/livez` return
```json
"liveness": {
  "heartbeat": {"stale": false, "age_seconds": 41, "threshold_seconds": 300},
  "queues": {
    "default": {"capacity": 8, "in_flight": 3, "youngest_age_seconds": 2, "window_seconds": 3300, "stuck": false},
    "bytes":   {"capacity": 4, "in_flight": 4, "youngest_age_seconds": 1900, "window_seconds": 1800, "stuck": true}
  }
}
```
`/livez` returns the same block plus `database: reachable|unreachable` and
`status: ok|stuck`. When a check fails, log one WARNING per probe with the
numbers in `extra`; the reason has to be visible after the restart.

## Changes

1. `queue/slots.py` (new): `SlotTracker`, `QueueSlots`, `SLOTS`.
2. `queue/procrastinate_backend.py`, `queue/memory.py`: `note_timeout`,
   `hold` wrapping, `configure` in `run_worker`.
3. `jobs/heartbeat.py`: monotonic fields, `stale(now, threshold)`.
4. `config.py`: `HEALTH_HEARTBEAT_STALE_SECONDS` (≥ 120) and
   `HEALTH_SLOT_GRACE_SECONDS` (≥ 60), with docstring entries.
5. `health.py`: the `liveness` block, `/livez`, the 503 rules from D1, the
   WARNING log; docstring states the single-replica assumption.
6. `main.py`: pass the thresholds into `create_health_app`.
7. `infra/helm/stac-higher/templates/pipeline-deployment.yaml`: liveness
   `httpGet /livez` (D1).
8. `docker-compose.yml`: pipeline `healthcheck` on `/health` (`interval:
   30s`, `timeout: 5s`, `retries: 3`, `start_period: 60s`).
9. Docs: `docs/backend.md` (the pipeline row lists its endpoints: add
   `/livez`), `services/pipeline/README.md` (the env table gets the two
   settings), a `FEATURES.md` row.

## Tests

- `tests/test_slots.py` (new): a full queue whose youngest job is older than
  its window is stuck; full but with a young job → not stuck (moving); not
  full with old jobs → not stuck; window = max timeout + grace; an exempt
  (`None`) timeout doesn't widen it; no bounded job → never stuck; `hold`
  removes its entry on success, on exception and on cancellation.
- `tests/test_health.py` (extend; uses `InMemoryQueue`, an injected
  `HeartbeatState` and `SlotTracker` with a fake clock):
  - stale heartbeat → `/health` 503 and `/livez` 503; fresh again → 200;
  - no tick within the grace → 200; no tick past it → 503;
  - **the #224 scenario:** `bytes` full past its window, heartbeat fresh →
    both 503, `queues.bytes.stuck` true;
  - a busy, moving queue → 200;
  - **database unreachable** (`queue.connected = False`) with a stale
    heartbeat → `/health` 503, **`/livez` 200** with `database:
    unreachable` (the R-6 rule);
  - database unreachable with a stuck queue → `/livez` 503 (in-process,
    a restart frees it).
- `tests/test_config.py`: defaults and the two lower bounds.
- `tests/test_procrastinate_backend.py`: registration notes each timeout
  under its queue; periodics land on `default`.
- `app/src/__tests__/helm/pipeline.test.ts`: the probe test becomes "ready on
  /health, alive on /livez" with the values in D1, plus a comment tying the
  `replicas: 1` assertion to D2.

## Gates

`uv run pytest` and `uv run ruff check .` in `services/pipeline`;
`npm run verify` (the Helm render test lives there). Lead-only: bring up the
compose stack and confirm the pipeline reports `healthy`, then that `/livez`
goes 503 when the heartbeat state is forced stale (for example, by pausing
the worker); on kind, that a failing `/livez` restarts the pod.
