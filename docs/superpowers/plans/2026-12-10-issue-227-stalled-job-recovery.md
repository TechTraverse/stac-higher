# #227: requeue stalled jobs of every type; every status has a way out

Issue: #227 (related: #42, #55, #75, #76; tracker #243 §3). Rules:
`backend-invariants` (pipeline logging in `extra={}`; the pipeline writes no
DDL), `project-conventions`. **No migration. No contract fixture** (no shape
crosses the app/pipeline boundary; the new test only *reads* the app's
migrations).

**Goal:** a job abandoned by a dead worker, of any type, is picked up again
within about six minutes, under the existing attempts cap; and one test
proves that every status of every record table has a code path that moves
rows out of it, failing when a new status or table appears without one.

**Lands after #317 (M3-G) and #224 (job timeouts).** Both are on `main` now
(cab9d0f, 2372116). See "Deviations after #224" at the end for what that
changed; where it contradicts the text above, the deviations win.

## Findings that shaped the plan (verified on `main` at c4d5bbc; #317 at d7fb1ef)

### How a stalled job looks today

- A worker killed mid-job raises nothing, so no `RetrySpec` fires; the job
  stays `doing` forever. Its worker row keeps a stale heartbeat (SIGKILL
  skips unregistering).
- `ProcrastinateQueue.retry_stalled(job_name)` (`queue/procrastinate_backend.py:168-217`)
  asks Procrastinate's `get_stalled_jobs(task_name=…, seconds_since_heartbeat=STALLED_WORKER_SECONDS)`
  for `doing` jobs whose worker row is gone or silent for 300 s
  (`STALLED_WORKER_SECONDS`, `:55`; the same horizon the workers' start-up
  prune uses, `:334`, `:344`). It requeues each (`retry_job`, which bumps
  `attempts`), closes it `failed` when a waiting job already holds its
  `queueing_lock`, and closes it `failed` ("gave_up") once `attempts >=
  MAX_STALLED_ATTEMPTS` (3, `:63`, `:421-427`).
- Its only caller is `cube_kick` (`jobs/cubes.py:172-179`), for
  `cube_append` and `cube_maintain_sink` (`LOCKED_JOBS`, `:75`). Nothing
  recovers any other job type. **The issue's claim is confirmed.**
- Procrastinate 3.9's `get_stalled_jobs` takes `task_name=None` to mean
  every task (its SQL: `%(task_name)s::varchar IS NULL OR …`).
- **One `attempts` counter.** `retry_job` (stall requeue and `RetrySpec`
  retry alike) and `finish_job` on a `doing` job each add 1. So
  `MAX_STALLED_ATTEMPTS` and every `RetrySpec.max_attempts` draw on the same
  budget: a `RetrySpec(4)` job that already failed 3 times by exception is
  closed, not requeued, if it then dies. This is "the existing attempts cap";
  the plan keeps it.
- A `doing` job holds its `lock` but not its `queueing_lock`
  (`queue/interface.py:121-126`), so later periodic ticks keep running; a
  stalled periodic row just stays `doing` forever. #317's retention prunes
  only finished jobs, so those rows never leave either.

### Inventory: every registered job, and a mid-job kill today

`build_queue` (`main.py:55-110`; #317 adds `queue_retention`) registers 13
tasks and 26 periodics on `main` (checked by building the queue: the
periodic registry holds 26 names). "Durable" = a database row a sweep
re-reads, rather than the job's arguments.

| Job (registration) | Retry | Kill mid-job today | Verdict |
|---|---|---|---|
| `ingest_discover` (`jobs/ingest.py:84`, `:252`) | `STAGE_RETRY` 4 (`:46`) | The source is the record; the next due `ingest_poll` enqueues discover again. | Delayed one poll interval |
| `ingest_group` (`:117`, `:253`) | 4 | Group never changes a row's status (`ingest/group.py:15`); the next chain re-groups `settled` rows. | Delayed |
| `ingest_fetch` (`:137`, `:254`) | 4 | Rows were CAS-claimed `settled → fetching` (`ingest/fetch.py:86-93`); `sweep_stuck_fetching` returns them to `settled` after `INGEST_FETCH_STALL_SECONDS` (1800 s; `jobs/ingest.py:227`). | Delayed 30 min |
| `ingest_itemize` (`:171`, `:255`) | 4 | Rows stay `stored`; `sweep_stuck_stored` (1800 s, `:231`) re-settles them and **spends a ledger retry** (dead-ends at the budget). A crash between `extracting` and the run insert (`ingest/itemize.py:267-268`) is failed by `sweep_stuck_extracting`. | Delayed 30 min, costs a retry |
| `deliver` (`jobs/dispatch.py:171`, `:380`) | `DELIVER_RETRY` 4 | The outbox event was stamped processed right after the enqueue (`dispatcher/loop.py:673-674`). Killed **before `pre_record`** (`dispatch.py:180`): no `delivery_log` row, nothing re-drives it. **Lost** (#42's window, crash variant). Killed after: `sweep_stalled_deliveries` (1800 s, `:343`). | **Lost** before `pre_record`; else delayed 30 min |
| `finalize` (push, `jobs/finalize.py:96`, `:140`) | `FINALIZE_RETRY` 4 | Killed **before the ledger claim**: `staged_uploads` stays `pending` until the TTL sweep marks it `expired` (`FINALIZE_RETRY` comment, `:50-53`). The staged item is never finalized. Killed after: `requeue_stale` (1800 s). | **Lost (expires)** before the claim; else delayed 30 min |
| `process_trigger` (`jobs/process.py:273`, `:523`) | `TRIGGER_RETRY` 4 | The dispatcher enqueues it (`loop.py:671`) and then marks the events processed (`:674`). The item batch lives only in the job's arguments until `enqueue_run_detailed` commits (`process/repo.py:774-825`). | **Lost**: the issue's "batch of items waiting to trigger a process run", confirmed |
| `process_run_now` (`:394`, `:528`) | `RUN_NOW_RETRY` 3 | Before its claim: the run is `queued`, and `process_run_tick` claims it within a minute. After: `running` and unsubmitted, so `reset_stalled_runs` requeues it after `PROCESS_RUN_STALL_SECONDS` (3600 s, `process/repo.py:1439-1476`). | Delayed (up to 1 h) |
| `process_finalize` (`:423`, `:524`) | 4 | Enqueued by the Reconciler after the verdict commits (`process/reconcile.py:430-432`). Killed mid-publish: the run stays `succeeded` and nothing enqueues a finalize again. (The extractor branch is recovered: its rows stay `extracting` and `sweep_stuck_extracting` fails them for retry.) | **Lost** (transform publish) |
| `webhook_notify` (`jobs/notify.py:52`, `:69`) | none | Before the claim: the row is `pending`, and `notify_sweep` enqueues it every minute. After: `delivering`, and `revive_stalled_deliveries` (900 s). | Delayed |
| `cube_append` (`jobs/cubes.py:252`, `:299`) | 3 | `cube_kick` requeues it (300 s heartbeat + ≤ 5 min). | Recovered |
| `cube_maintain_sink` (`:282`, `:302`) | none | Same as `cube_append`. | Recovered |
| `cube_measure_sink` (`:290`, `:303`) | none | No lock, so nothing waits on it; the row stays `doing` forever and the next hour's maintenance enqueues a fresh readout. | Harmless leak |
| 26 periodics (`heartbeat` … `cube_maintain`; +`queue_retention` from #317) | none | The row stays `doing` forever; the next tick runs normally. Rows the tick had claimed are left to their table's sweep. The exception is `connection_check_drain`, below. | Leaks a `doing` row |

Not jobs (they die with the process and resume on restart): the dispatch
NOTIFY listener (its outbox claim is re-claimable after the stale window,
`dispatcher/repo.py:109-114`), the run watcher, the cancel listener and the
flow-stats batcher.

**What a crash loses today:** a `process_trigger`'s item batch; a `deliver`
killed before `pre_record`; a push `finalize` killed before its claim (it
expires); a production `process_finalize` killed mid-publish. Everything else
recovers through a ledger sweep, 5 to 60 minutes later.

### Which jobs are safe to requeue blindly

- **Idempotent** (a re-run has the same effect): `ingest_discover`,
  `ingest_group`, `ingest_fetch` (the CAS claim means a requeued copy finds
  its rows `fetching` and does nothing; the sweep still recovers them),
  `ingest_itemize` (acts only on `stored` members; the pgstac upsert is
  idempotent), push `finalize` (ledger claim; "at-least-once is safe",
  `jobs/finalize.py:5-7`), `process_finalize` (§6.4: staged originals are
  deleted only after the upsert, `finalize/steps.py:17-27`),
  `process_run_now` (atomic claim by id; a `running` row is not claimable),
  `cube_*` (lock plus ledger), and every periodic (the `timestamp` contract,
  `queue/interface.py:12-13`, `:103-108`).
- **At-least-once** (a re-run may repeat an outside effect, never loses):
  `deliver` re-sends the item and counts another attempt (same destination
  key); `webhook_notify` may POST twice, as `revive` already can.
- **Not idempotent: `process_trigger`.** If the worker dies after
  `enqueue_run_detailed` commits but before the job finishes (only
  `enqueue_now` and a log line are left), a re-run either appends the same
  items to the still-queued run again (`input_items || EXCLUDED.input_items`,
  `process/repo.py:809-810`) or, if that run was claimed meanwhile, queues a
  second run over the same items. The duplication window is a few
  milliseconds; the loss window (the rate-window read plus the insert) is
  wider. The codebase already prefers a duplicate run to a lost one
  (`process/sweep.py:5-8`). **Requeue it** (D4).
- **The one real hazard is shared by every type:** a worker that is alive
  but blocks its event loop for more than 300 s stops heartbeating, and its
  job is requeued while still running, so it runs twice at once. This was
  accepted for cube appends (I-144); this change extends it to every task.
  Recorded as a limitation (Task 5).

### Statuses and their exits (the test's inventory)

The app's migrations declare 13 status or state columns, each with a CHECK
(`app/src/lib/db/migrate.ts`; the last CHECK per table wins: 034 for
`ingest_files`, 031 for `process_runs`). The implicit lifecycles add
`asset_gc` (open = `collected_at IS NULL`) and Procrastinate's own `doing`.
Every non-terminal status was traced to a **periodic** job that re-reads the
table (31 selectors; each one's SQL was checked for the table and the
status). All have one except the following:

- **FINDING: `connection_checks.running` has no stall exit.** The drain
  claims `pending → running` (`connections/repo.py:119-145`) and only the
  same pass's `record_check` finishes the row. If the worker is killed (or
  the probe hangs, #224) mid-probe, the row stays `running` and the UI's
  "Test connection" spins. Only two paths move it:
  - `fail_stranded_checks`, for a soft-deleted connection only
    (`history/sweep.py:133-143`);
  - the 30-day retention delete (`:126-130`).

  Requeueing the drain does not help: it claims only `pending`. This needs
  a follow-up (F1); the test carries a waiver naming it.
- Minor, conditional exits (no work lost; documented in the registry, not
  waived):
  - `ingest_files.seen` leaves only when discover sees the file again; a file
    deleted at the source while `seen` stays `seen`;
  - `cube_appends.pending` on a disabled sink waits for re-enable
    (`sinks_with_stale_pending` filters `s.enabled`);
  - `ingest_files.settled` on a disabled association waits the same way;
  - `delivery_log.failed` with no `next_attempt_at` (#225 skips) is terminal
    by design.
- `process_runs.phase` is a sub-state of `queued`/`running`, so it's out of
  scope. `connections.status` and the `container_images` verdicts are
  resting states, not owed work, so the registry calls them terminal.

### Where requeueing alone cannot recover the work (follow-ups, not folded in)

1. **F1:** `connection_checks.running` stranded by a crash or hang
   (above).
2. **F2: an item batch lost when its job runs out of attempts** before the
   durable record exists. Requeueing fixes the crash case, but a job that
   exhausts its `RetrySpec` (or the stall cap, in a crash loop) before the
   record is written still loses the work. This is #42's shape in two more
   places:
   - `process_trigger` before the run row;
   - push `finalize` before its claim.

   The structural fix is to write the row (or stamp the outbox processed)
   only once the durable record exists. #42 tracks this for `deliver`.
3. **F3: I-172 has no GitHub issue.** A crash between the Reconciler's
   verdict commit and the `process_finalize` enqueue loses the publish. There
   is no job yet, so nothing to requeue. Fix candidates are in I-172.

## Decisions

### D1. One recovery for every type, through `retry_stalled`
`QueueBackend.retry_stalled(job_name: str | None = None)`: `None` means every
task. Same detection, same cap, same queueing-lock rule, same logging (the
per-job warning now names `job.task_name`, since the argument may be `None`).
No second mechanism, no new SQL. The in-memory backend's filter does the
same.

### D2. A new periodic, `pipeline.stalled_job_recovery`, every minute
`jobs/stalled_jobs.py` (shaped like the other periodics: `register(queue, settings)`, with `timeout_seconds=settings.job_timeout_seconds` since #224).
It is a one-line call to `retry_stalled()` that logs a WARNING with the count
when it handled any.

Cadence is every minute because detection is bounded by the 300 s heartbeat
horizon, not the cron: a dead worker's job is back in the queue 5 to 6
minutes after the kill. The query is a `doing`-only scan joined to the
workers table (Procrastinate's partial index on `doing` jobs with a worker),
so it's negligible each minute.

No environment variable: nothing suggests an operator needs to tune it (the
#76 precedent).

### D3. "Stalled" and the cap are unchanged
- Detection: `STALLED_WORKER_SECONDS` (300 s) of heartbeat silence, or a
  missing worker row.
- Cap: `MAX_STALLED_ATTEMPTS` (3) on Procrastinate's single `attempts`
  counter, shared with `RetrySpec` retries.
- A job past the cap is closed `failed` and logged with `outcome=gave_up`.
  #317 keeps failed jobs for `QUEUE_FAILED_RETENTION_HOURS` (30 days), so
  they stay inspectable.

### D4. Periodics and `process_trigger` are requeued like everything else
- **Periodics:** a requeued tick re-runs with its old `timestamp`, which
  the interface promises is safe. For the hourly and daily jobs
  (`history_retention`, `flow_stats_daily`, `cube_maintain`,
  `image_rescan_tick`, `staging_cleanup`, `queue_retention`) it brings the
  missed tick back within minutes instead of an hour or a day. It also stops
  `doing` rows from leaking. If the next tick is already waiting, the
  existing queueing-lock rule closes the stale one `failed`. One rule means
  no per-type list to maintain. (The alternative, closing stalled periodics
  `failed`, is open question Q1.)
- **`process_trigger`:** requeued, for the reason in "Not idempotent" above.

### D5. `cube_kick` keeps its own call
It orders "recover the lock holder, then kick stale sinks" within one tick,
and its tests pin that. The two callers overlap harmlessly: a job one of
them requeued is no longer `doing`, so the other's `retry_job` raises
`ConnectorException`, which `retry_stalled` logs as "skipped" and moves past
(`procrastinate_backend.py:189-206`). Removing it is open question Q2.

### D6. The "every status has an exit" test: vocabularies discovered, exits registered and checked
`tests/test_every_status_has_an_exit.py`, which always runs (no database):

- **Status vocabularies are parsed from `app/src/lib/db/migrate.ts`**, the
  schema's own truth. The last `CHECK (status|state IN (…))` per table wins.
  A guard counts the `status`/`state text` column declarations and fails if
  any lacks a CHECK the parser understood. A new status, or a new table with
  a status column, fails the test until it is classified.
- **Every status is classified** as `TERMINAL`, as a list of `Exit`s, or as
  a `Waiver("#<issue>", why)`. The registry and the schema must match in
  both directions, so a status the schema dropped fails too.
- **Each `Exit` is checked against the code, not just listed:**
  - its `job` must be a **periodic** registered by `build_queue`. Periodic
    means crash-independent: it re-reads the table instead of trusting a
    job's arguments;
  - its `selects` callables (with any module or class string constants they
    name) must contain `stac_higher.<table>` and the `matches` text that
    targets the status.

  A renamed method breaks the import. A sweep that stops selecting the
  status breaks the text check. Its job dropping out of `build_queue`
  breaks the job check.
- **Terminal sets are cross-checked** against the pinned ones:
  `ledger.TERMINAL_STATUSES`, and the `terminal` lists in
  `process-check.json`, `push-upload-status.json` and
  `cube-append-status.json`.
- **Waivers must name an issue** (`#\d+`). Today there is exactly one:
  `connection_checks.running` → F1.
- **Implicit lifecycles** (`asset_gc` open marks, `procrastinate_jobs.doing`)
  go through the same `Exit` check. The latter's exit is the new periodic.

What is still hand-maintained, and why that is acceptable: the pairing
"this periodic reaches this selector". A wrong pairing still has to name a
real periodic and a real selector over the right table and status, and
reviewers see it as one line.

### D7. No migration
Procrastinate's `attempts` and its stalled-jobs query already exist, and no
ledger changes. (F1's eventual fix would not need one either:
`requested_at` is enough.)

### Rejected
- **A per-type list of jobs to recover** (`for name in RECOVERABLE: …`): goes
  stale exactly the way the issue describes; `None` covers new tasks.
- **Raising the stall horizon per type, or adding a second timeout
  mechanism**: #224 owns hung handlers. This plan only handles dead workers.
- **Discovering exits by scanning SQL for `SET status`**: parametrized
  statuses (`SET status = %s`), `CASE` expressions and re-drive-by-enqueue
  sweeps (`list_due_retries`, `list_dispatchable_deliveries`) make it either
  brittle or blind.

## Overlap with #317 (M3-G)

The implementer starts from a `main` that has #317. There are no semantic
conflicts; the shared files:

| File | #317 | This plan |
|---|---|---|
| `queue/interface.py` | adds `delete_old_jobs`, `count_jobs_by_status` after `run_worker` | edits `retry_stalled`'s signature and docstring (`:133-153`) |
| `queue/procrastinate_backend.py` | `delete_jobs` constructor arg; two methods inserted **just before** `retry_stalled`; `delete_jobs=` in both `run_worker_async` calls | edits `retry_stalled` itself (signature, `job.task_name` in the two log extras); line numbers shift |
| `main.py` | imports `queue_retention`; registers it after `history` | imports `stalled_jobs` (after `staging_cleanup`); registers it right after `heartbeat.register(queue)`, away from #317's hunk |
| `tests/test_main_jobs.py` | asserts nothing new on main's list (adds its own lines) | adds one assertion |
| `tests/test_procrastinate_backend.py` | adds retention tests | adds tests at the end, extends `_stalled_job` with a `task_name` param |
| `services/pipeline/README.md`, `docs/FEATURES.md` | env + retention rows | a crash-recovery paragraph + one row |

Interaction: with #317's default `QUEUE_DELETE_JOBS=successful`, a requeued
job that then succeeds is deleted; the live check sets `never` to observe it.

## Tasks

- [ ] **T0 (lead, before T4's waiver).** File the follow-ups F1, F2 and F3
  (Slice template, queue M3, labels `bug` + `ready`) and tell the implementer
  F1's number.

- [ ] **T1. `retry_stalled(None)` means every task.** Write the tests first;
  they fail with `TypeError: retry_stalled() missing 1 required positional
  argument`.

  `services/pipeline/tests/test_queue_interface.py`, appended:

  ```python
  async def test_retry_stalled_without_a_name_recovers_every_task(queue: InMemoryQueue):
      """#227: the minute recovery asks for every task, not one name."""
      ran: list[str] = []
      queue.register_task(
          lambda: ran.append("trigger"), name="jobs.trigger", timeout_seconds=None
      )
      queue.register_task(
          lambda: ran.append("finalize"), name="jobs.finalize", timeout_seconds=None
      )
      trigger = await queue.enqueue("jobs.trigger", {})
      finalize = await queue.enqueue("jobs.finalize", {})
      queue.strand(trigger.job_id)
      queue.strand(finalize.job_id)
      assert await queue.retry_stalled() == 2
      await queue.run_pending()
      assert sorted(ran) == ["finalize", "trigger"]
  ```

  `services/pipeline/tests/test_procrastinate_backend.py`: give the helper a
  task name (existing call sites keep the default), then append:

  ```python
  def _stalled_job(job_id: int, attempts: int = 0, task_name: str = "pipeline.cube_append"):
      from procrastinate.jobs import Job

      locked = task_name == "pipeline.cube_append"
      return Job(
          id=job_id,
          queue="default",
          lock="cube:s" if locked else None,
          queueing_lock="cube:s" if locked else None,
          task_name=task_name,
          attempts=attempts,
      )


  async def test_retry_stalled_without_a_name_asks_for_every_task(queue, monkeypatch, caplog):
      """#227: ``None`` reaches Procrastinate as task_name=None (its query's
      "any task"), and each recovery is logged under the job's own name."""
      import logging

      from pipeline.queue.procrastinate_backend import STALLED_WORKER_SECONDS

      manager = _FakeJobManager(
          [_stalled_job(1), _stalled_job(2, task_name="pipeline.process_trigger")]
      )
      _wire_manager(queue, monkeypatch, manager)
      with caplog.at_level(logging.WARNING, logger="pipeline.queue.procrastinate_backend"):
          assert await queue.retry_stalled() == 2
      assert manager.calls[0] == (
          "get",
          {"task_name": None, "seconds_since_heartbeat": STALLED_WORKER_SECONDS},
      )
      names = {
          r.job_id: r.job_name
          for r in caplog.records
          if r.getMessage() == "stalled job recovered"
      }
      assert names == {1: "pipeline.cube_append", 2: "pipeline.process_trigger"}
  ```

  Implementation:
  - `queue/interface.py`: `async def retry_stalled(self, job_name: str | None = None) -> int`.
    First docstring line: "Hand jobs that a dead worker left running back to
    the queue — every task's when ``job_name`` is None, else that task's
    only." Keep the rest; add one sentence on the shared `attempts` budget
    (D3).
  - `queue/procrastinate_backend.py`: the same signature. `get_stalled_jobs`
    already gets `task_name=job_name`. In both log calls change `"job_name":
    job_name` to `"job_name": job.task_name`, and update the comment above
    the query.
  - `queue/memory.py`: the same signature; skip when `not job.stalled or
    (job_name is not None and job.name != job_name)`.

- [ ] **T2. The minute recovery job.** Write the tests first; they fail with
  `ModuleNotFoundError: pipeline.jobs.stalled_jobs`.

  New `services/pipeline/tests/test_stalled_jobs.py`:

  ```python
  """#227: a job abandoned by a dead worker, of any type, runs again."""

  import logging

  from pipeline.config import Settings
  from pipeline.jobs import stalled_jobs
  from pipeline.jobs.process import JOB_TRIGGER
  from pipeline.queue.memory import InMemoryQueue

  SETTINGS = Settings.from_env(env={})


  async def test_a_job_abandoned_mid_run_is_picked_up_again():
      """The issue's case: a process trigger's item batch exists only in the
      job's arguments, so nothing but the queue can bring it back."""
      queue = InMemoryQueue()
      stalled_jobs.register(queue, SETTINGS)
      ran: list[tuple[str, list[str]]] = []

      async def process_trigger(source_id, process_id, items):
          ran.append((process_id, [i["item_id"] for i in items]))

      queue.register_task(process_trigger, name=JOB_TRIGGER, timeout_seconds=None)
      job = await queue.enqueue(
          JOB_TRIGGER,
          {"source_id": "s1", "process_id": "p1", "items": [{"item_id": "a"}, {"item_id": "b"}]},
      )
      queue.strand(job.job_id)  # SIGKILL mid-job: running, on a dead worker
      await queue.run_pending()
      assert ran == []  # nothing runs a stranded job by itself

      await queue.run_periodic(stalled_jobs.JOB_NAME, timestamp=0)
      await queue.run_pending()
      assert ran == [("p1", ["a", "b"])]


  async def test_a_stranded_job_a_waiting_one_covers_is_closed_not_rerun():
      queue = InMemoryQueue()
      stalled_jobs.register(queue, SETTINGS)
      ran: list[int] = []
      queue.register_task(lambda n: ran.append(n), name="jobs.tick", timeout_seconds=None)
      first = await queue.enqueue("jobs.tick", {"n": 1}, queueing_lock="tick")
      queue.strand(first.job_id)
      await queue.enqueue("jobs.tick", {"n": 2}, queueing_lock="tick")
      await queue.run_periodic(stalled_jobs.JOB_NAME, timestamp=0)
      await queue.run_pending()
      assert ran == [2]
      assert [j.status for j in queue.jobs] == ["failed", "done"]


  async def test_live_jobs_are_left_alone():
      queue = InMemoryQueue()
      stalled_jobs.register(queue, SETTINGS)
      queue.register_task(lambda: None, name="jobs.live", timeout_seconds=None)
      job = await queue.enqueue("jobs.live", {})
      queue.jobs[0].status = "running"  # running on a LIVE worker (not stranded)
      assert await stalled_jobs.recover_stalled_jobs(queue) == 0
      assert queue.jobs[0].status == "running" and job.job_id == queue.jobs[0].id


  async def test_the_tick_logs_what_it_handled(caplog):
      queue = InMemoryQueue()
      stalled_jobs.register(queue, SETTINGS)
      queue.register_task(lambda: None, name="jobs.any", timeout_seconds=None)
      job = await queue.enqueue("jobs.any", {})
      queue.strand(job.job_id)
      with caplog.at_level(logging.WARNING, logger="pipeline.jobs.stalled_jobs"):
          await queue.run_periodic(stalled_jobs.JOB_NAME, timestamp=1700000000)
      [record] = [r for r in caplog.records if r.name == "pipeline.jobs.stalled_jobs"]
      assert (record.jobs, record.scheduled_timestamp) == (1, 1700000000)


  def test_it_runs_every_minute():
      queue = InMemoryQueue()
      stalled_jobs.register(queue, SETTINGS)
      assert queue.periodic[stalled_jobs.JOB_NAME].cron == "* * * * *"
  ```

  `services/pipeline/tests/test_main_jobs.py`: import
  `from pipeline.jobs.stalled_jobs import JOB_NAME as STALLED_JOB` and add to
  `test_build_queue_registers_all_periodic_jobs`:

  ```python
      # #227: crash recovery for every job type, not only the cube jobs.
      assert STALLED_JOB in registered
  ```

  Implementation, new `services/pipeline/src/pipeline/jobs/stalled_jobs.py`:

  ```python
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
  ```

  `main.py`: add `stalled_jobs` to the `pipeline.jobs` import (after
  `staging_cleanup`); in `build_queue`, right after `heartbeat.register(queue)`:

  ```python
      # #227: requeue jobs of every type that a dead worker left running
      # (the stall cap applies); ledger sweeps still own their durable rows.
      stalled_jobs.register(queue, settings)
  ```

  A failure inside the tick is not caught: the job fails and the next
  minute retries. `retry_stalled` already isolates per-job faults.

- [ ] **T3. Against real Procrastinate (DB-gated; CI runs it with pgstac).**
  Append to `services/pipeline/tests/test_integration_db.py`:

  ```python
  async def test_stalled_job_recovery_requeues_every_task_type(queue):
      """#227 against real Procrastinate: 'doing' jobs of ANY task on a dead
      worker (row gone, or heartbeat older than the horizon) go back to
      'todo'; one at the stall cap is closed 'failed'; a live worker's job is
      left alone."""
      import psycopg

      from pipeline.jobs import stalled_jobs
      from pipeline.queue.procrastinate_backend import (
          MAX_STALLED_ATTEMPTS,
          STALLED_WORKER_SECONDS,
      )

      await queue.setup()

      async def handler(**kw):
          pass

      for name in ("jobs.trigger", "jobs.finalize", "jobs.capped", "jobs.live"):
          queue.register_task(handler, name=name, timeout_seconds=None)
      trigger = await queue.enqueue("jobs.trigger", {"items": [{"item_id": "a"}]})
      finalize = await queue.enqueue("jobs.finalize", {"run_id": "r1"})
      capped = await queue.enqueue("jobs.capped", {})
      live = await queue.enqueue("jobs.live", {})
      jobs = f'"{SCHEMA}".procrastinate_jobs'
      workers = f'"{SCHEMA}".procrastinate_workers'
      async with await psycopg.AsyncConnection.connect(
          DATABASE_URL, autocommit=True, options=f"-c search_path={SCHEMA},public"
      ) as conn:
          cur = await conn.execute(
              f"INSERT INTO {workers} (last_heartbeat)"
              " VALUES (now() - make_interval(secs => %s)) RETURNING id",
              (STALLED_WORKER_SECONDS + 1,),
          )
          dead_worker = (await cur.fetchone())[0]
          cur = await conn.execute(f"INSERT INTO {workers} DEFAULT VALUES RETURNING id")
          live_worker = (await cur.fetchone())[0]
          # A SIGKILLed worker keeps its row with a stale heartbeat...
          await conn.execute(
              f"UPDATE {jobs} SET status = 'doing', worker_id = %s WHERE id = ANY(%s)",
              (dead_worker, [int(trigger.job_id), int(capped.job_id)]),
          )
          # ...or the row is already pruned (worker_id NULL).
          await conn.execute(
              f"UPDATE {jobs} SET status = 'doing', worker_id = NULL WHERE id = %s",
              (int(finalize.job_id),),
          )
          await conn.execute(
              f"UPDATE {jobs} SET attempts = %s WHERE id = %s",
              (MAX_STALLED_ATTEMPTS, int(capped.job_id)),
          )
          await conn.execute(
              f"UPDATE {jobs} SET status = 'doing', worker_id = %s WHERE id = %s",
              (live_worker, int(live.job_id)),
          )

      assert await stalled_jobs.recover_stalled_jobs(queue) == 3
      await queue.aclose()

      ids = {
          int(trigger.job_id): "trigger",
          int(finalize.job_id): "finalize",
          int(capped.job_id): "capped",
          int(live.job_id): "live",
      }
      async with await psycopg.AsyncConnection.connect(DATABASE_URL) as conn:
          cur = await conn.execute(
              f"SELECT id, status::text, attempts FROM {jobs} WHERE id = ANY(%s)", (list(ids),)
          )
          rows = {ids[r[0]]: (r[1], r[2]) for r in await cur.fetchall()}
      assert rows == {
          "trigger": ("todo", 1),
          "finalize": ("todo", 1),
          # finish_job on a 'doing' job bumps attempts once more
          "capped": ("failed", MAX_STALLED_ATTEMPTS + 1),
          "live": ("doing", 0),
      }
  ```

  It fails before T1 (`retry_stalled()` needs a name) and passes after T2.
  Run it locally only if the lead has the compose database up
  (`DATABASE_URL=… uv run --all-extras pytest tests/test_integration_db.py -q`);
  otherwise CI runs it.

- [ ] **T4. The "every status has an exit" test.** New
  `services/pipeline/tests/test_every_status_has_an_exit.py`. Red step: write
  it with the `connection_checks` table left out of `LIFECYCLE`, run it, and
  see `test_every_status_is_classified` fail naming the table; then add the
  entry with F1's issue number in place of `#NNN`.

  ```python
  """#227: every non-terminal status of every record table has a way out.

  The vocabularies come from the app's migrations (each status/state column's
  CHECK is the schema's own truth), so a new status -- or a new table with a
  status column -- fails here until it is classified. A non-terminal status
  needs an Exit: a PERIODIC job (crash-independent: it re-reads the table,
  never trusting a job's arguments) and the code that selects rows in that
  status. Each Exit is checked against the code: the job must be a periodic
  build_queue registers, and the selector's source (with the string constants
  it names) must name the table and the status. A status with no such exit
  is a Waiver naming the GitHub issue that tracks the gap.
  """

  from __future__ import annotations

  import inspect
  import json
  import re
  from collections.abc import Callable
  from dataclasses import dataclass
  from pathlib import Path

  import pytest

  from pipeline.config import Settings
  from pipeline.connections.repo import PgConnectionsRepo
  from pipeline.cubes.repo import PgCubeRepo
  from pipeline.delivery.backfill import PgBackfillRepo
  from pipeline.delivery.repo import PgDeliveryRepo
  from pipeline.finalize.repo import PgFinalizeRepo
  from pipeline.flow.repo import PgFlowMonitorRepo
  from pipeline.gc.repo import PgGcRepo
  from pipeline.images.repo import PgImagesRepo
  from pipeline.ingest import discover, group
  from pipeline.ingest.repo import PgIngestRepo
  from pipeline.jobs import backfill as backfill_jobs
  from pipeline.jobs import cubes as cube_jobs
  from pipeline.jobs import dispatch as dispatch_jobs
  from pipeline.jobs import drain as drain_jobs
  from pipeline.jobs import finalize as finalize_jobs
  from pipeline.jobs import gc as gc_jobs
  from pipeline.jobs import image_scans as image_jobs
  from pipeline.jobs import ingest as ingest_jobs
  from pipeline.jobs import monitor as monitor_jobs
  from pipeline.jobs import notify as notify_jobs
  from pipeline.jobs import process as process_jobs
  from pipeline.jobs import process_checks as check_jobs
  from pipeline.jobs import stalled_jobs
  from pipeline.main import build_queue
  from pipeline.notify.repo import PgNotifyRepo
  from pipeline.process import ledger
  from pipeline.process.repo import PgProcessRepo
  from pipeline.queue.procrastinate_backend import ProcrastinateQueue

  REPO = Path(__file__).resolve().parents[3]
  MIGRATE_TS = REPO / "app" / "src" / "lib" / "db" / "migrate.ts"
  FIXTURES = REPO / "tests" / "contract-fixtures"

  _TABLE = re.compile(r"(?:CREATE TABLE(?: IF NOT EXISTS)?|ALTER TABLE)\s+stac_higher\.(\w+)")
  _CHECK = re.compile(r"CHECK\s*\(\s*(status|state)\s+IN\s*\(([^)]*)\)\s*\)")
  _STATUS_COLUMN = re.compile(r"^\s*(?:status|state)\s+text\b", re.MULTILINE)
  _CONSTANT = re.compile(r"\b_?[A-Z][A-Z0-9_]+\b")


  def schema_vocabularies() -> dict[str, tuple[str, ...]]:
      """table -> its status (or state) values, from the LAST CHECK naming
      them: migrations apply in array order and a later CHECK replaces the
      earlier one (034 for ingest_files, 031 for process_runs)."""
      text = MIGRATE_TS.read_text()
      found: dict[str, tuple[str, ...]] = {}
      for match in _CHECK.finditer(text):
          table = _TABLE.findall(text, 0, match.start())[-1]
          found[table] = tuple(v.strip().strip("'") for v in match.group(2).split(","))
      return found


  TERMINAL = "terminal"


  @dataclass(frozen=True)
  class Exit:
      """One crash-independent way out of a status."""

      job: str  # a periodic build_queue registers
      selects: tuple[Callable, ...]  # the code that picks the rows (+ its SQL, if separate)
      matches: str  # text in that code that targets this status
      goes: str  # where the rows go, in words
      table_text: str | None = None  # default f"stac_higher.{table}"


  @dataclass(frozen=True)
  class Waiver:
      issue: str  # "#<n>"
      why: str


  def ex(job, selects, matches, goes, **kw) -> list[Exit]:
      return [Exit(job, selects, matches, goes, **kw)]


  LIFECYCLE: dict[str, dict[str, object]] = {
      # Health verdicts, re-evaluated by the health sweep; never owed work.
      "connections": {"unverified": TERMINAL, "ok": TERMINAL, "error": TERMINAL},
      "connection_checks": {
          "pending": ex(drain_jobs.JOB_NAME, (PgConnectionsRepo.claim_pending,),
                        "status = 'pending'", "running"),
          "running": Waiver(
              "#NNN",  # F1 -- the lead files it (T0)
              "only the same drain pass's record_check finishes it; a crash or hang"
              " mid-probe leaves it until the 30-day retention delete"
              " (fail_stranded_checks covers soft-deleted connections only)",
          ),
          "done": TERMINAL,
          "failed": TERMINAL,
      },
      "ingest_files": {
          # Conditional: a file deleted at the source while 'seen' stays 'seen'.
          "seen": ex(ingest_jobs.JOB_POLL, (discover._reconcile, PgIngestRepo.set_ledger_fields),
                     "STATUS_SEEN", "settled (unchanged across two polls)"),
          "settled": ex(ingest_jobs.JOB_POLL, (group.group_stage, PgIngestRepo.list_ledger_by_status),
                        "STATUS_SETTLED", "a FETCH job per ready group"),
          "fetching": ex(ingest_jobs.JOB_RECOVERY_SWEEP, (PgIngestRepo.sweep_stuck_fetching,),
                         "status = 'fetching'", "settled"),
          "stored": ex(ingest_jobs.JOB_RECOVERY_SWEEP, (PgIngestRepo.sweep_stuck_stored,),
                       "status = 'stored'", "settled, or failed at the retry budget"),
          "extracting": ex(ingest_jobs.JOB_RECOVERY_SWEEP, (PgIngestRepo.sweep_stuck_extracting,),
                           "status = 'extracting'", "failed (its run vanished or closed)"),
          # At the retry budget only the operator's Retry/Dismiss (#75) moves it.
          "failed": ex(ingest_jobs.JOB_RECOVERY_SWEEP, (PgIngestRepo.sweep_failed_for_retry,),
                       "status = 'failed'", "settled, under the retry budget"),
          "itemized": TERMINAL,
          "abandoned": TERMINAL,
      },
      "delivery_log": {
          "pending": ex(dispatch_jobs.JOB_RETRY_SWEEP, (PgDeliveryRepo.sweep_stalled_deliveries,),
                        "'pending', 'delivering'", "failed and due"),
          "delivering": ex(dispatch_jobs.JOB_RETRY_SWEEP,
                           (PgDeliveryRepo.sweep_stalled_deliveries,),
                           "'pending', 'delivering'", "failed and due"),
          # A #225 skip (next_attempt_at NULL) is terminal by design.
          "failed": ex(dispatch_jobs.JOB_RETRY_SWEEP, (PgDeliveryRepo.list_due_retries,),
                       "status = 'failed'", "pending + a deliver job"),
          "delivered": TERMINAL,
          "dead": TERMINAL,
      },
      "delivery_backfills": {
          "queued": ex(backfill_jobs.JOB_NAME, (PgBackfillRepo.claim_open_backfills,),
                       "status = 'queued'", "running"),
          "running": ex(backfill_jobs.JOB_NAME, (PgBackfillRepo.claim_open_backfills,),
                        "status = 'running'", "reclaimed after the stale window"),
          "completed": TERMINAL,
          "failed": TERMINAL,
      },
      "alerts": {
          "firing": ex(monitor_jobs.JOB_NAME, (PgFlowMonitorRepo.sync_alerts,),
                       "state <> 'resolved'", "resolved when its condition clears"),
          "acknowledged": ex(monitor_jobs.JOB_NAME, (PgFlowMonitorRepo.sync_alerts,),
                             "state <> 'resolved'", "resolved when its condition clears"),
          "resolved": TERMINAL,
      },
      "notification_deliveries": {
          "pending": ex(notify_jobs.SWEEP_JOB_NAME, (PgNotifyRepo.list_dispatchable_deliveries,),
                        "status = 'pending'", "a webhook_notify job"),
          "delivering": ex(notify_jobs.SWEEP_JOB_NAME, (PgNotifyRepo.revive_stalled_deliveries,),
                           "status = 'delivering'", "failed, or dead at the cap"),
          "failed": ex(notify_jobs.SWEEP_JOB_NAME, (PgNotifyRepo.list_dispatchable_deliveries,),
                       "status = 'failed'", "a webhook_notify job after the cool-off"),
          "delivered": TERMINAL,
          "dead": TERMINAL,
      },
      "staged_uploads": {
          "pending": ex(finalize_jobs.JOB_SWEEP, (PgFinalizeRepo.expire_pending,),
                        "STATUS_PENDING", "expired past the TTL"),
          "finalizing": ex(finalize_jobs.JOB_SWEEP, (PgFinalizeRepo.list_stale_finalizing,),
                           "STATUS_FINALIZING", "a finalize job again"),
          "finalized": TERMINAL,
          "rejected": TERMINAL,
          "expired": TERMINAL,
      },
      "process_runs": {
          "queued": ex(process_jobs.JOB_RUN_TICK,
                       (PgProcessRepo.claim_due_runs, PgProcessRepo._admit_and_claim),
                       "_QUEUED_DUE", "running"),
          "running": [
              Exit(process_jobs.JOB_SWEEP, (PgProcessRepo.reset_stalled_runs,),
                   "status = 'running'", "queued (unsubmitted, stalled)"),
              Exit(process_jobs.JOB_RUN_TICK, (PgProcessRepo.list_submitted_runs,),
                   "r.status = 'running'", "the Reconciler's verdict (submitted runs)"),
          ],
          "failed": ex(process_jobs.JOB_RUN_TICK,
                       (PgProcessRepo.claim_due_runs, PgProcessRepo._admit_and_claim),
                       "_FAILED_DUE", "running (retry due)"),
          "succeeded": TERMINAL,
          "dead": TERMINAL,
          "cancelled": TERMINAL,
      },
      "process_checks": {
          "pending": [
              Exit(check_jobs.JOB_CHECK_DRAIN, (PgProcessRepo.expire_process_checks,),
                   "status = 'pending'", "failed (expired)"),
              Exit(check_jobs.JOB_CHECK_DRAIN, (PgProcessRepo.claim_process_checks,),
                   "status = 'pending'", "running"),
          ],
          "running": [
              Exit(check_jobs.JOB_CHECK_DRAIN, (PgProcessRepo.list_finishable_checks,),
                   "c.status = 'running'", "done/failed from its run"),
              Exit(check_jobs.JOB_CHECK_DRAIN, (PgProcessRepo.fail_lost_checks,),
                   "status = 'running' AND run_id IS NULL", "failed (lost)"),
          ],
          "done": TERMINAL,
          "failed": TERMINAL,
      },
      # Verdicts (approved .. scan_failed) are re-evaluated by rescans and
      # admin actions; only pending/scanning are owed work.
      "container_images": {
          "pending": ex(image_jobs.JOB_NAME, (PgImagesRepo.claim_pending_scan,),
                        "status IN ('pending', 'scan_failed')", "scanning"),
          "scanning": ex(image_jobs.JOB_NAME, (PgImagesRepo.fail_stalled_scans,),
                         "'pending', 'scanning'", "scan_failed (stalled)"),
          "approved": TERMINAL,
          "rejected": TERMINAL,
          "flagged": TERMINAL,
          "revoked": TERMINAL,
          "scan_failed": TERMINAL,
      },
      "image_scans": {
          "pending": ex(image_jobs.JOB_NAME, (PgImagesRepo.claim_pending_scan,),
                        "status = 'pending'", "running"),
          "running": ex(image_jobs.JOB_NAME, (PgImagesRepo.fail_stalled_scans,),
                        "s.status = 'running'", "failed (stalled)"),
          "done": TERMINAL,
          "failed": TERMINAL,
      },
      "cube_appends": {
          # Conditional: rows of a disabled sink wait for re-enable.
          "pending": ex(cube_jobs.JOB_CUBE_KICK, (PgCubeRepo.sinks_with_stale_pending,),
                        "a.status = 'pending'", "a cube_append job"),
          "appended": TERMINAL,
          "skipped": TERMINAL,
          "failed": TERMINAL,
      },
  }

  #: Lifecycles without a status column.
  IMPLICIT: dict[str, dict[str, list[Exit]]] = {
      "asset_gc": {
          "open (collected_at IS NULL)": ex(
              gc_jobs.COLLECT_JOB_NAME, (PgGcRepo.list_due_marks,), "collected_at IS NULL",
              "collected, or kept open with its error and retried next tick",
          ),
      },
      "procrastinate_jobs": {
          "doing": ex(
              stalled_jobs.JOB_NAME, (ProcrastinateQueue.retry_stalled,), "get_stalled_jobs",
              "todo (requeued), or failed at the cap / when covered",
              table_text="get_stalled_jobs",
          ),
      },
  }


  def _code(fn: Callable) -> str:
      """fn's source plus the module/class string constants it names (SQL
      often lives in a constant: _CLAIM_SQL, _SUBMITTED_SELECT, ...)."""
      fn = inspect.unwrap(fn)
      source = inspect.getsource(fn)
      module = inspect.getmodule(fn)
      owner: object = module
      for part in fn.__qualname__.split(".")[:-1]:
          owner = getattr(owner, part, None)
      parts = [source]
      for name in set(_CONSTANT.findall(source)):
          for scope in (owner, module):
              value = getattr(scope, name, None)
              if isinstance(value, str):
                  parts.append(value)
      return "\n".join(parts)


  EXITS = [
      (table, status, way_out)
      for table, statuses in {**LIFECYCLE, **IMPLICIT}.items()
      for status, how in statuses.items()
      if isinstance(how, list)
      for way_out in how
  ]


  @pytest.fixture(scope="module")
  def periodic_jobs() -> set[str]:
      queue = build_queue(Settings.from_env(env={}))  # opens no connection
      return {name for name, _ in queue.app.periodic_registry.periodic_tasks}


  def test_the_parser_finds_a_check_for_every_status_column():
      vocab = schema_vocabularies()
      declared = len(_STATUS_COLUMN.findall(MIGRATE_TS.read_text()))
      assert len(vocab) == declared, (
          "a status/state column without a CHECK (status IN (...)) this parser"
          " understands: give it one, or teach the parser its shape"
      )
      assert vocab["ingest_files"][-1] == "abandoned"  # 034 replaced 027's CHECK
      assert "cancelled" in vocab["process_runs"]  # 031 replaced 020's


  def test_every_status_is_classified():
      vocab = schema_vocabularies()
      assert set(LIFECYCLE) == set(vocab), "classify every table with a status column"
      for table, statuses in vocab.items():
          assert set(LIFECYCLE[table]) == set(statuses), (
              f"{table}: every status needs TERMINAL, its exits, or a Waiver"
          )
          for status, how in LIFECYCLE[table].items():
              assert how == TERMINAL or isinstance(how, Waiver) or how, f"{table}.{status}"


  @pytest.mark.parametrize(
      ("table", "status", "way_out"),
      EXITS,
      ids=[f"{t}.{s}.{i}" for i, (t, s, _) in enumerate(EXITS)],
  )
  def test_each_exit_is_a_periodic_whose_code_targets_the_status(
      periodic_jobs, table, status, way_out
  ):
      assert way_out.job in periodic_jobs, (
          f"{table}.{status}: {way_out.job} is not a periodic build_queue registers"
      )
      code = "\n".join(_code(fn) for fn in way_out.selects)
      assert (way_out.table_text or f"stac_higher.{table}") in code
      assert way_out.matches in code, f"{table}.{status}: the selector no longer targets it"


  def test_waivers_name_their_issue():
      for table, statuses in LIFECYCLE.items():
          for status, how in statuses.items():
              if isinstance(how, Waiver):
                  assert re.fullmatch(r"#\d+", how.issue), f"{table}.{status}"


  def _fixture(name: str) -> dict:
      return json.loads((FIXTURES / name).read_text())


  @pytest.mark.parametrize(
      ("table", "pinned"),
      [
          ("process_runs", set(ledger.TERMINAL_STATUSES)),
          ("process_checks", set(_fixture("process-check.json")["terminal"])),
          ("staged_uploads", set(_fixture("push-upload-status.json")["terminal"])),
          ("cube_appends", set(_fixture("cube-append-status.json")["terminal"])),
      ],
  )
  def test_terminal_statuses_match_the_pinned_ones(table, pinned):
      assert {s for s, how in LIFECYCLE[table].items() if how == TERMINAL} == pinned
  ```

  Every selector, `matches` string and table name above was checked against
  `main` at c4d5bbc (31 of 31 pass; 27 periodic names on main after #317 (28 with this change) from
  `build_queue`). If `ruff` objects to the registry's line lengths, reflow;
  don't shorten the `matches` strings.

- [ ] **T5. Docs.**
  - `services/pipeline/README.md`, under "Queue interface": a "Crash
    recovery (#227)" paragraph covering:
    - the minute `pipeline.stalled_job_recovery`;
    - the 300 s horizon and the cap of 3, shared with `RetrySpec`;
    - periodics are requeued too, and a covered job is closed `failed`;
    - ledger sweeps still own durable rows;
    - the test that keeps every status's exit honest.

    In the cube-sinks paragraph (`:268-282`), say the minute recovery also
    covers cube jobs.
  - `docs/FEATURES.md`: one row (#227).
  - `docs/ISSUES.md`:
    - add an entry: "A job whose worker blocks its event loop for more than
      300 s is run twice". Accepted; it generalizes I-144's cause to every
      task; related #224; Tracked in: `jobs/stalled_jobs.py`;
    - in the maintenance crash-loop entry (`:2398-2425`), "the next 5-minute
      `cube_kick` requeues it" becomes "the minute stalled-job recovery (or
      `cube_kick`)", and the timing moves to about 6 minutes;
    - in I-172, note that a crash *during* `process_finalize` is now
      recovered, and only the window before the enqueue remains (F3).

- [ ] **T6. Gates** (from `services/pipeline/`):
  `uv run --all-extras pytest -q` and `uv run --all-extras ruff check .`.
  Also `npm run verify` from the repo root (AGENTS.md; no app change
  expected).

- [ ] **T7. Lead-only live check (compose stack; Docker is a singleton).**
  1. `QUEUE_DELETE_JOBS=never` for the pipeline service (so succeeded jobs
     stay visible), then `docker compose up -d --build pipeline`.
  2. Make steady non-cube work:
     ```
     uv run python -m pipeline.loadgen --label crash-227 setup --deliver
     uv run python -m pipeline.loadgen --label crash-227 feed --rate 5 --count 600 --asset-bytes 4000000
     ```
  3. While it runs, list in-flight jobs:
     ```
     docker compose exec database psql -U username -d postgis -c "SELECT id, task_name, attempts FROM procrastinate.procrastinate_jobs WHERE status = 'doing'"
     ```
     Note several ids, at least one `pipeline.deliver` or
     `pipeline.ingest_fetch`.
  4. `docker compose kill -s SIGKILL pipeline`, then
     `docker compose up -d pipeline`.
  5. Wait about 6 minutes. Re-query those ids: each is `todo` or
     `succeeded` with `attempts = 1`. The pipeline log shows `stalled job
     recovered` with `outcome: requeued` and a non-cube `job_name`, and one
     `stalled jobs handed back to the queue`.
  6. Check no `doing` row older than 10 minutes remains. Then run
     `loadgen --label crash-227 teardown`, and drop the `QUEUE_DELETE_JOBS`
     override.

  Record the ids, the timings and the log lines in the PR body.

## Gates

`uv run --all-extras pytest -q` and `uv run --all-extras ruff check .` in
`services/pipeline/` (CI also runs the DB-gated T3 with `DATABASE_URL`);
`npm run verify` at the repo root.

## Follow-ups to file (T0)

- **F1 (#325):** a connection check stranded `running` by a worker crash or hang
  never finishes (only the 30-day delete removes it). Fix: the drain (or the
  history sweep) fails `running` checks older than N minutes by
  `requested_at`. No migration. Removes T4's waiver.
- **F2 (#326):** a process trigger's item batch is lost when the job exhausts its
  attempts before the run row exists. Same for a push finalize before its
  claim. This is #42's shape outside delivery: the dispatcher marks the
  outbox processed when the work exists only in job arguments. Includes the
  duplicate-items-on-rerun nit (D4).
- **F3 (#327):** I-172 as an issue: the crash between the Reconciler verdict and
  the `process_finalize` enqueue.

## Open questions for the lead

- **Q1.** Stalled periodics: requeue them (the plan: one rule, and the
  hourly and daily ticks come back quickly) or close them `failed` as
  superseded by the next tick?
- **Q2.** Keep `cube_kick`'s own `retry_stalled` calls (the plan, no cube
  behaviour change) or drop them now that the minute recovery covers cubes?
- **Q3.** Fold F1 into this PR instead (about 10 lines, no migration), so
  the test ships with no waiver?
- **Q4.** Should a job closed at the stall cap (`outcome=gave_up`) raise an
  alert? For arguments-only work (`process_trigger`, push `finalize` before
  its claim, `deliver` before `pre_record`) that is silent loss after a crash
  loop. Today it is only a WARNING log line.

## Deviations after #224

#224 (2372116, PR #333) merged after this plan was written. Re-read against
`main` at e414f4e. Nothing contradicts the design; these are the changes.

1. **Registration signature.** `register_task` and `register_periodic` now
   require `timeout_seconds` (keyword; `None` only for the image-scan
   exemption). Every snippet above that registers a handler is corrected:
   test handlers pass `timeout_seconds=None` (a sync `lambda` with a number
   is refused by `queue/timeouts.py`), and the new periodic registers with
   `settings.job_timeout_seconds` (600 s). So `stalled_jobs.register` takes
   `(queue, settings)` like the other periodics, not `(queue)`.
2. **Timeout guard in `test_main_jobs.py`.** `_assert_timeouts_bounded`
   requires every registered name to have a recorded timeout and only
   `image_scan_drain` to be `None`. The new periodic satisfies it without a
   change to that test. The registry holds 27 periodics on `main` (40 tasks
   in all) and 28 with this change.
3. **Timed-out jobs are not stalled jobs; the two do not overlap.** A
   timeout fires on a *live* worker (the handler awaits a dead socket and the
   worker keeps heartbeating): the attempt is cancelled, `JobTimedOut` is
   raised and the `RetrySpec` retries it, so the job leaves `doing`. Stall
   recovery handles a *dead* worker. Both spend the single `attempts` budget,
   so repeated timeouts also use up the stall cap; that is the existing cap,
   unchanged (D3).
4. **The residual hazard narrows, it does not disappear.** A timeout cancels
   only at an `await`, so a handler blocked in sync code, or work in a thread
   (I-202), is not cancelled; a worker whose loop is blocked for more than
   300 s still stops heartbeating and its job can be requeued while still
   running. An awaiting hang is now bounded (600/1500/3000 s). The ISSUES
   entry (T5) names the sync-block case and links I-202 and #224.
5. **F1 stands.** A probe that hangs is now bounded (SFTP calls 60 s, drain
   job 600 s), but the timeout fails the drain *job* after the claim, so the
   `connection_checks` row still stays `running`.
6. **Stall windows vs. recovery cadence.** #224 pins each timeout 120 s below
   its ledger sweep's window; `retry_stalled`'s 300 s heartbeat horizon is
   independent of those and untouched.
7. **No file moved.** `retry_stalled` is now at `queue/interface.py:148`,
   `memory.py:137`, `procrastinate_backend.py:203`; `cube_kick`'s call is at
   `jobs/cubes.py:174`.
