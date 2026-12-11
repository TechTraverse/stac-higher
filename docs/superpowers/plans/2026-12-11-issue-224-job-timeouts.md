# #224: per-task job timeouts, and SFTP keep-alive and I/O timeouts

Issue: #224. Rules: `backend-invariants` (pipeline logging, egress pinning
stays in force), `project-conventions`. No migration, no contract fixture
(nothing crosses the app/pipeline boundary). Split siblings: #328 (statement
timeout), #329 (health check). #329's thresholds build on the values chosen
here.

**Goal:** a job that never returns gives its worker slot back after a bounded
time, before the ledger sweep that covers its work re-drives that work. An
SFTP connection that a firewall silently drops raises instead of hanging.

## Findings that shaped the plan (verified on `main` at c4d5bbc)

- **Where a timeout can go.** Every handler is registered through
  `QueueBackend.register_task` / `register_periodic`. `ProcrastinateQueue`
  wraps each one in `metrics.instrument_handler` and passes it to
  `app.task`. `InMemoryQueue` stores the raw function. That gives one central
  place for both backends. All 13 `register_task` handlers are `async def`;
  the periodics still need checking (D1).
- **Procrastinate retries any `Exception`.** `RetrySpec` maps to
  `RetryStrategy(max_attempts, wait)` with no `retry_exceptions` filter, so a
  timeout raised as an `Exception` subclass is retried like any other
  failure. Periodics are registered with no retry, and the next tick runs
  them again.
- **Stalled-job recovery can't see a hung `await`.** `retry_stalled` uses
  Procrastinate's *worker* heartbeat (`STALLED_WORKER_SECONDS = 300`). A
  coroutine waiting on a dead socket doesn't block the event loop, so the
  worker keeps sending heartbeats.
- **The ledger sweeps are the real retry for transfers.** FETCH claims each
  member with a `settled → fetching` compare-and-set (`ingest/fetch.py`),
  which stamps `updated_at` when the job runs. `deliver` stamps each row in
  `mark_delivering`. Both catch `except Exception` per member. A cancellation
  arrives as `CancelledError` (a `BaseException`), so it skips that handler
  and leaves the row `fetching` / `delivering`. A Procrastinate retry of the
  same job then loses the compare-and-set and does nothing. The row comes
  back through `sweep_stuck_fetching` / `sweep_stalled_deliveries` once it is
  older than `INGEST_FETCH_STALL_SECONDS` / `DELIVERY_STALL_SECONDS` (both
  1800 s), measured from a timestamp written **after** the job started.
- **So the invariant is simple:** if a job's timeout `T` < the stall window
  `S` covering its rows, the job is dead before any of its rows can be
  re-driven, and no work runs twice. Today `T` is infinite and the duplicate
  risk is real.
- **Stall windows that bound jobs:** ingest FETCH 1800 s and ingest stored
  (ITEMIZE) 1800 s, delivery 1800 s, webhook 900 s
  (`DEFAULT_WEBHOOK_STALL_SECONDS`), process run 3600 s
  (`DEFAULT_PROCESS_RUN_STALL_SECONDS`). All except the last two are env
  settings, so the check has to run when `Settings` is built, not only in a
  test.
- **Jobs that are long by design.** `process_run_tick` / `process_run_now`
  submit and return (K-4), but on the way they stage inputs and may pull an
  image (`pull_timeout_seconds = 900`); one tick handles up to `RUN_BATCH =
  10` runs. `image_scan_drain` waits for a scan up to the policy's
  `scan_timeout_seconds` (up to 86 400 s), which ISSUES I-124 already
  records as holding a slot.
- **SFTP.** `asyncssh.connect` gets `connect_timeout: 15` and nothing else.
  asyncssh 2.24 supports `keepalive_interval` / `keepalive_count_max`; when
  keep-alives go unanswered it closes the connection, and pending SFTP
  requests fail with `asyncssh.Error`. Its SFTP calls take no timeout of
  their own. `get()` reads the whole file with one `fh.read()`, which
  asyncssh pipelines as parallel block requests. `open()` falls back to the
  buffered `get()`, so for SFTP every byte is read in async code and can be
  cancelled.
- **Cancellation can't stop threads.** `asyncio.to_thread` work (the S3
  upload in `_transfer`, GDAL in ITEMIZE) keeps running after its task is
  cancelled. The slot is freed, but the thread and its memory are not. Every
  such thread already has its own I/O timeout (S3 `read_timeout`), so it
  ends eventually.
- **Tests stub asyncssh.** `tests/test_adapters.py` monkeypatches
  `asyncssh.connect`; there is no in-process SSH server fixture.

## Decisions

### D1. Every registration states its timeout
`register_task` and `register_periodic` gain a **required** keyword
`timeout_seconds: float | None`. Required, so a new job can't be added
without someone choosing a value. `None` means exempt, and is allowed only
for the jobs listed in D3, each with a comment explaining why. Both backends
record the value in `self.timeouts: dict[str, float | None]` for the guard
test (D5).

Registration rejects a handler that isn't a coroutine function when a
timeout is set (`asyncio.timeout` can't interrupt sync code). If a periodic
turns out to be sync, make it `async def` in this PR.

### D2. One wrapper, applied by both backends
New `pipeline/queue/timeouts.py`:

```python
class JobTimedOut(Exception):
    """The job ran past its timeout and was cancelled."""

def with_timeout(func, name: str, seconds: float | None) -> JobHandler:
    # None → func unchanged
    # async with asyncio.timeout(seconds) as deadline: await func(...)
    # on TimeoutError: if deadline.expired() → log WARNING "job timed out"
    #   {job, timeout_seconds} and raise JobTimedOut(...) from the error;
    #   otherwise the handler raised TimeoutError itself → re-raise unchanged
```

`deadline.expired()` tells our deadline apart from a `TimeoutError` raised
inside the handler (a socket timeout), which must keep its type.

- `ProcrastinateQueue`: `instrument_handler(with_timeout(func, name, t), name)`.
- `InMemoryQueue`: stores `with_timeout(func, name, t)`, so unit tests
  exercise the real cancellation path without a database.
- `instrument_handler` counts `JobTimedOut` as `outcome="timeout"` (it
  re-raises, as it does for errors). Update the `JOB_RUNS` help text.

### D3. The values
Three settings in `config.py`, each with a `DEFAULT_*` constant and a comment
naming the stall window it must stay under:

| Setting | Default | Applies to | Must be below |
|---|---|---|---|
| `JOB_TIMEOUT_SECONDS` | 600 | every `default`-queue task and periodic not listed below | `WEBHOOK_STALL_SECONDS` (900) for `webhook_notify` |
| `TRANSFER_JOB_TIMEOUT_SECONDS` | 1500 | `fetch`, `itemize`, `deliver` (the `bytes` queue) | min(`INGEST_FETCH_STALL_SECONDS`, `INGEST_STORED_STALL_SECONDS`, `DELIVERY_STALL_SECONDS`) |
| `PROCESS_JOB_TIMEOUT_SECONDS` | 3000 | `process_run_tick`, `process_run_now`, `process_check_drain` | `PROCESS_RUN_STALL_SECONDS` (3600) |

"Below" means at least `JOB_TIMEOUT_MARGIN_SECONDS = 120` below, which
covers the one-minute sweep tick and clock skew. `Settings.from_env`
validates every pair and raises `ValueError` naming both variables, so a
deployment that widens a timeout without widening its stall window fails at
start-up, as `_parse_worker_concurrency` already does.

**Exempt (`None`):** `image_scan_drain` only. It already waits a bounded
time (the policy timeout, failing scans that run past it), and that bound is
an operator setting of up to 24 h that no fixed job timeout can safely sit
above. I-124 already tracks the slot it holds.

**First implementation step:** for every periodic, check
`docs/` load and measurement notes (M3 load harness) for its worst observed
duration. Anything that could plausibly approach 600 s (`asset_collect`,
`history_retention`, `cube_maintain`, `pgstac_queue_drain` are the
candidates) gets an explicit per-job value with a comment, not the default.
List the outcome under Deviations if any job needs a fourth setting.

### D4. SFTP: keep-alive for dead peers, a bound on metadata calls
- `_connect_kwargs` adds `keepalive_interval=15`, `keepalive_count_max=4`.
  A silently dropped connection is closed after about 60 s, and every
  pending SFTP request fails with `asyncssh.Error`. Covers `test()` too.
- New module constant `SFTP_IO_TIMEOUT_SECONDS = 60` and a small `_bounded()`
  helper wrapping the **metadata** calls in `asyncio.timeout`: `stat`,
  `readdir`, `makedirs`, `remove`, `posix_rename`, and the `open` itself. On
  expiry it raises `TimeoutError` with the operation and path. This covers
  a server that answers keep-alives while its SFTP subsystem stalls.
- **The bulk `fh.read()` / `fh.write()` get no fixed total.** A total would
  fail large files on slow links, and a per-chunk gap timeout would mean
  giving up asyncssh's pipelined parallel reads. A dead peer is caught by
  keep-alive; a live but stalled one by the job timeout (D3).
- The connect path is unchanged (`connect_timeout: 15`).

### D5. No catch-and-mark in the handlers
FETCH and `deliver` don't catch `CancelledError` to mark their rows `failed`
straight away. Cancelling leaves the row `fetching`/`delivering`, and the
existing sweep re-drives it (D3 guarantees the job is gone by then). This
keeps cancellation simple and puts the retry in one place. The cost is that
recovery after a timeout takes up to the stall window (30 min) instead of
the queue's 60 s retry wait. Record this in `docs/ISSUES.md` with the
thread-cancellation limit as one entry.

## Changes

1. `queue/timeouts.py` (new): `JobTimedOut`, `with_timeout` (D2).
2. `queue/interface.py`: the required `timeout_seconds` keyword on both
   registration methods, documented in the contract notes.
3. `queue/procrastinate_backend.py`, `queue/memory.py`: wrap, record
   `timeouts`, refuse sync handlers when a timeout is set.
4. `metrics.py`: the `timeout` outcome.
5. `config.py`: the three settings, the margin constant, the start-up
   validation (D3).
6. `jobs/*.py`: every registration passes `timeout_seconds` from `settings`.
   `heartbeat.register(queue)` takes no settings today; give it the
   `JOB_TIMEOUT_SECONDS` default constant rather than threading settings in.
7. `connections/adapters/sftp.py`: keep-alive and `_bounded()` (D4).
8. `docs/ISSUES.md`: one entry covering D5's recovery delay and the threads
   that keep running after cancellation. `docs/FEATURES.md`: a line under
   the pipeline's resilience row naming the three settings.

## Tests

- `tests/test_queue_timeouts.py` (new, `InMemoryQueue`):
  - a handler that awaits forever, registered with `timeout_seconds=0.05`,
    raises `JobTimedOut` and the job ends `failed`;
  - a handler that raises `TimeoutError` on its own before the deadline
    keeps that type (not `JobTimedOut`);
  - `timeout_seconds=None` leaves the handler unwrapped;
  - registering a sync handler with a timeout raises.
- `tests/test_metrics.py`: a timed-out handler counts `outcome="timeout"`.
- `tests/test_main_jobs.py`, the **guard**: build the real queue with
  `build_queue(Settings(...))` and assert that every registered job has a
  timeout, apart from the exempt set in D3, and that each bytes / process /
  webhook job's timeout is at least the margin below its stall window, read
  from the same `Settings`.
- `tests/test_config.py`: defaults validate; each too-large timeout (and
  each too-small stall window) raises, naming both variables.
- `tests/test_adapters.py` (with the existing `asyncssh.connect` stub):
  `_connect_kwargs` carries the keep-alive options; a fake SFTP client whose
  `readdir` / `stat` never returns raises `TimeoutError` within a patched
  `SFTP_IO_TIMEOUT_SECONDS`; a fake whose `read` raises
  `asyncssh.ConnectionLost` (what keep-alive produces) propagates from
  `get()`.
- `tests/test_integration_db.py` (DATABASE_URL-gated): a task registered
  with `timeout_seconds=1` and `RetrySpec(max_attempts=2)` that sleeps
  forever, driven by `run_worker_async(wait=False)`. It ends `failed` with
  two attempts. This is the "cancelled **and retried**" proof against real
  Procrastinate.

## Deviations from the issue

- **The SFTP "silent server" criterion uses a stubbed client,** not a real
  socket: the suite has no SSH server fixture, and a listener that only
  accepts would test the connect timeout, which already exists. The
  keep-alive itself is asyncssh's, and its effect is shown by the
  `ConnectionLost` test.
- **The "retried" criterion has two parts:** queue-level (the integration
  test) and, for transfers, the ledger sweep (D5).

## Gates

`uv run pytest` and `uv run ruff check .` in `services/pipeline`;
`npm run verify`. Lead-only: the DATABASE_URL integration test with the
stack up.
