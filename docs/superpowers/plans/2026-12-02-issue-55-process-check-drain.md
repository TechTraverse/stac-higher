# #55 · Drain `process_checks` so a UI test run actually runs — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Tracking:** GitHub #55 (`docs/ISSUES.md` I-122).

**Goal:** A test run requested from the process page (`POST /api/processes/[id]/test`) becomes a real, flagged run on the check's pinned revision, and the check reaches `done` or `failed` with a result the UI can show. Today nothing drains `stac_higher.process_checks`, so every check stays `pending` forever and the card polls forever.

**Architecture:** A new periodic job, `pipeline.process_check_drain` (`jobs/process_checks.py`, every minute), owns the whole check lifecycle in four ordered legs: **expire** stale `pending` checks, **start** fresh ones (claim → `trigger_run(is_test=True)` → attach the run), **finish** checks whose run reached a terminal status, and **fail lost** checks (claimed but never attached, or run row gone). Finishing is a sweep over the ledger, not a hook, because terminal run statuses are written in at least four places (reconciler, runner pre-submit `dead`, requeue/cancel in `repo.py`, and the app's cancel of a queued run in `storage.ts:889`). A sweep catches all of them. Separately, the reconciler stops publishing test runs (D1).

**Tech Stack:** Python 3.12, psycopg, Procrastinate via `QueueBackend`, pytest (fake repo seam), vitest (contract fixture only).

**Spec:** `docs/superpowers/specs/2026-08-29-phase9-processes-design.md` §4 ("Test runs: the UI writes a `process_checks` row; the pipeline drains it into a normal (flagged) run"); ADR 0004 (request-table bridge); ADR 0014 (finalize seam); `ROADMAP.md` §6.7. Pattern references: `jobs/drain.py` (`connection_checks`), `jobs/image_scans.py` (stall-then-claim ordering).

## Decisions

### D1 · Test runs do not publish — **RULED 2026-12-03: no publish (recommended option)**

`Reconciler._after_commit` (`process/reconcile.py:402`) enqueues `process_finalize` for **every** `succeeded` run, with no `is_test` check. Once the drain exists, "Run once" would write the run's outputs into the process's output collection: live, searchable catalog items, emitted to the outbox and delivered downstream. No spec says test runs publish. The card copy ("Runs the current revision once, in the same isolated container a triggered run uses") promises execution, not publication.

- **Adopted (ruled 2026-12-03):** gate it: `if written == "succeeded" and not run.is_test`. A test run's outputs stay under `staging/runs/{run_id}/`, where `staging_cleanup` already sweeps run prefixes by object mtime (no ledger row, the "future Phase 9 run prefixes" rule), so no new byte-deletion path is needed (ADR 0011). The check result reports what the run produced (`output_items` count) without publishing it.
- **Rejected alternative:** keep publishing (code as written).

`reconcile.py:404` is the only `enqueue_finalize` call site, so one gate covers Docker and Kubernetes. Extractor test runs (no association) become harmless no-ops for the same reason: `finalize_extract_run` is never reached, and `on_dead` is already skipped when `association_id is None`.

### D2 · Separate periodic job, not a leg of the run tick

The issue says "a leg on the run tick". `process_run_tick` claims and submits every production run and runs the reconcile sweep. A drain fault there would stall production. A separate job (`JOB_CHECK_DRAIN = "pipeline.process_check_drain"`, `CRON = "* * * * *"`) isolates it, and each leg has its own `try/except` + `logger.exception` so one bad row cannot block the others. Registered from `main.py` next to `process.register`.

### D3 · Start a check by calling `trigger_run` directly

`process_trigger` (`jobs/process.py:275`) returns `None` and logs the run id. There's nothing to attach. The drain calls `process.trigger.trigger_run(repo, process_id=…, revision_id=check.revision_id, source_id=None, input_items=[], now=…, is_test=True, enqueue_now=…)` and attaches `result.run_id`. `enqueue_now` enqueues `JOB_RUN_NOW` exactly as `jobs/process.py:_enqueue_now` does (import the constant). The rate ceiling still applies (deliberate, `trigger.py` docstring); a deferred run is attached and the check stays `running` until it finishes (accepted, see D8).

Claim-time refusals (check → `failed`, no run created):
- process soft-deleted → `{"error": "process was deleted"}`.
- A **disabled** process is still tested: testing before enabling is the main use. `process_trigger` doesn't check `enabled` either. **Ruled 2026-12-03: disabled processes are not refused** (this departs from the pre-plan risk review's guard #8, which suggested refusing both disabled and deleted; only deleted is refused). Pinned by `test_a_disabled_process_is_still_tested`.

`claim_process_checks` gains a join to `processes` to return `deleted` (`deleted_at IS NOT NULL`). The revision can't be gone (`ON DELETE RESTRICT`).

### D4 · Finish by sweep, keyed on `ledger.TERMINAL_STATUSES`

Terminal is `succeeded | dead | cancelled` (`process/ledger.py:26`, pinned by `process-run-status.json`). `failed` is **retry-pending, not terminal**: the check stays `running` through retries. Mapping: `succeeded → done`; `dead`, `cancelled → failed`. A run re-queued later by the app's audited re-run does not reopen its check (the check answered the request it was made for).

### D5 · Expire stale requests (covers the backlog and executor outages)

Every `pending` check older than `PROCESS_CHECK_MAX_AGE_SECONDS` (default `900`) → `failed`, `{"error": "expired: not started within 15 minutes"}`. This runs **before** the claim, so on the first deploy every request accumulated since M5-A is expired, not executed on a stale revision. If the executor is unavailable (`_executor_or_none` returns `None`), the start leg is skipped (runs it creates could never be submitted). Expiry then fails those checks with a clear reason instead of spinning.

### D6 · Fail lost checks

`running` + `run_id IS NULL` + `requested_at` older than max age + `PROCESS_CHECK_LOST_GRACE_SECONDS` (default `600`) → `failed`, `{"error": "lost: the run was never attached or no longer exists"}`. Covers a worker dying between claim and attach, and `run_id` nulled by run deletion (`ON DELETE SET NULL`). There's no `claimed_at` column, and adding one would need a migration (D9). `requested_at` + max age is a sound lower bound because a check is only claimed while younger than max age.

### D7 · Result shape, pinned by a contract fixture

`result` = `{"run_id", "run_status", "output_items": <int>, "error": <str|null>}`. On expiry, refusal or lost: `{"error": …}` only, plus `run_id` when known. `error` is the run row's `error`, which the runs API already returns to the same readers, so this is not new exposure (verified: the check poll route and `GET /api/processes/[id]/runs` both gate on `loadVisibleProcess`). **Ruled 2026-12-03: accepted, no redaction** (risk-review item 9a). A start failure still reports only the exception type. The check status vocabulary (`pending|running|done|failed`, migration CHECK + `ApiProcessCheck` + pipeline strings) and the result keys get `tests/contract-fixtures/process-check.json` (`backend-invariants`: shared status strings ⇒ fixture), read by `contract-fixtures.test.ts` and `test_contract_fixtures.py`. No UI change: `TestRunCard` already stops at `done|failed` and renders `result` as JSON.

### D8 · Accepted behaviour (documented, not changed)

- A rate-deferred test run keeps its check `running` until the window opens (up to an hour). The run row in the ledger shows the deferral.
- Test runs take executor capacity and count toward the hourly ceiling like any run (`priority: interactive` on Kubernetes may preempt a triggered run, `docs/processes.md`).
- Finish latency is up to one tick (≤ 1 min), within ADR 0004's accepted bound.

### D9 · No migration

The expire leg uses `process_checks_pending_idx`. The finish and lost legs filter `status = 'running'` without an index. Running checks are few and the table is bounded by retention (Task 6). If profiling ever shows a cost, a partial index `WHERE status = 'running'` is a follow-up (needs a reserved migration number).

## Global Constraints

- Pipeline reads/writes rows only, no DDL (ADR 0001). Repo methods on `PgProcessRepo` are `# pragma: no cover`; behaviour is tested through `FakeProcessRepo` (`tests/_process_fake.py`).
- Structured logging: data in `extra={…}` only.
- Commits `#55: <what>` with trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Gates: `uv run pytest` + `uv run ruff check .` (`services/pipeline/`), `npm run verify` (repo root).
- Lead-only, left for the PR body: a live check on the compose stack (click *Run once*, see `done`; confirm no item lands in the output collection under D1).

## Tasks

### Task 1 · Repo seam

**Files:** `services/pipeline/src/pipeline/process/repo.py`, `services/pipeline/tests/_process_fake.py`, `services/pipeline/tests/test_integration_process_checks.py` (new)

- [x] `ProcessCheckRequest` gains `deleted: bool = False`; `claim_process_checks` SQL joins `stac_higher.processes` and returns it (claim still `ORDER BY requested_at … FOR UPDATE SKIP LOCKED`, and now also `AND requested_at >= now() - max_age`, passed in).
- [x] New abstract + Pg methods:
  - `expire_process_checks(older_than: dt.datetime) -> int`: `pending` → `failed` + expiry result, `finished_at = now()`.
  - `list_finishable_checks(limit: int) -> list[FinishableCheck]`: `running` checks joined to `process_runs` with `r.status = ANY(TERMINAL_STATUSES)`; returns `check_id, run_id, run_status, error`. *Review fix:* the planned `output_count` (`jsonb_array_length(output_items)`) was always 0, because only finalize writes a run's `output_items` and D1 keeps test runs out of finalize. The finish leg instead counts the item documents in the run's staging prefix (`finalize.process_run.staged_document_keys`, the set finalize would resolve) through an injected `count_outputs`.
  - `fail_lost_checks(older_than: dt.datetime) -> int`: per D6.
- [x] `finish_check` / `attach_check_run` unchanged. Guard `finish_check` with `AND status <> 'done' AND status <> 'failed'` so a late writer can't overwrite a final verdict.
- [x] Fake: keep checks in a dict with status/run_id/requested_at/result, so tests assert transitions; `attach_check_run` and `finish_check` record instead of returning `None`.
- [x] Added beyond the plan: a DB-gated integration test (`test_integration_process_checks.py`, skips without `DATABASE_URL`) that runs every new statement against Postgres, because the Pg methods are `# pragma: no cover`. The expire and lost sweeps take a `result` argument, so the error wording lives in the drain job.

### Task 2 · Test runs don't publish (D1)

**Files:** `services/pipeline/src/pipeline/process/reconcile.py`, `services/pipeline/tests/test_process_reconcile.py`

- [x] Failing test: a `succeeded` verdict on a `SubmittedRun(is_test=True)` enqueues no finalize; `is_test=False` still does.
- [x] Gate at `reconcile.py:402`, comment citing D1/ADR 0014.
- [x] Test: an extractor test run (`association_id=None`, `is_test=True`) that dies does not call `on_dead` (already true; pin it).
- [x] Two existing tests (`test_the_watcher_and_the_tick_racing_collect_once`, `test_publish_happens_before_the_reap`) asserted a publish on a run the harness flags as a test run (no source, no association); they now use `source_id="s1"`, since both are about production runs.

### Task 3 · The drain job

**Files:** `services/pipeline/src/pipeline/jobs/process_checks.py` (new), `services/pipeline/src/pipeline/main.py`, `services/pipeline/src/pipeline/config.py`

- [x] `config.py`: `process_check_max_age_seconds` (`PROCESS_CHECK_MAX_AGE_SECONDS`, 900), `process_check_lost_grace_seconds` (`PROCESS_CHECK_LOST_GRACE_SECONDS`, 600), `process_checks_retention_days` (`PROCESS_CHECKS_RETENTION_DAYS`, 30).
- [x] `drain_checks_tick(repo, *, now, enqueue_now, executor_available, max_age, lost_grace, batch_size=20, max_batches=50) -> DrainResult`, a pure function over the seam (like `drain.drain_tick`), legs in order: expire → start (skipped when `not executor_available`) → finish → fail lost. Each leg wrapped so a raise is logged and the next leg still runs. Per-check start failures (`trigger_run` raises) → that check `failed` with `{"error": "could not start: <type>"}`, logged with `exc_info`, loop continues.
- [x] `register(queue, settings)`: builds `PgProcessRepo`, `executor_available = _executor_or_none(settings, JOB_CHECK_DRAIN) is not None`, `enqueue_now` → `queue.enqueue(JOB_RUN_NOW, {"run_id": …})`; `queue.register_periodic(..., cron="* * * * *")`. One `logger.info` per tick with counts, only when non-zero.
- [x] `main.py`: `process_checks.register(queue, settings)` after `process.register`.
- [x] Also done here: the check vocabulary (`CHECK_STATUSES`, `CHECK_TERMINAL`, `RESULT_KEYS`, error strings, result builder) lives in a new `process/checks.py`, which Task 5's fixture will pin. The settings reject zero (`_parse_positive_int`) and are listed in `.env.example`. `test_main_jobs.py` asserts the job is registered.

### Task 4 · Drain tests

**File:** `services/pipeline/tests/test_process_check_drain.py` (new)

- [x] claim → `trigger_run` creates an `is_test` run on the **check's** revision (not current) → check attached, still `running`.
- [x] run `succeeded` → check `done`, result has `run_id`, `run_status`, `output_items`.
- [x] run `dead` / `cancelled` → check `failed` with the run's error; run `failed` (retry-pending) → check stays `running`.
- [x] pending older than max age → `failed` (expired) and **no run created** (the backlog case).
- [x] executor unavailable → nothing claimed, fresh checks stay `pending`, old ones expire.
- [x] deleted process → `failed`, no run; disabled process → run created.
- [x] `trigger_run` raises for one check → that check `failed`, the next check in the batch still starts.
- [x] start leg raises outright → finish leg still runs.
- [x] lost: `running`, no `run_id`, past max age + grace → `failed`.
- [x] rate-deferred run → attached, check `running`, no `run_now` enqueued (`trigger_run`'s existing rule).
- [x] Also covered: batching past one batch, the exception message never reaching the UI, a finished check never reopened, a check whose run row is gone, an expire-leg failure not blocking the start, an idle tick. Mutation-checked: removing the deleted-process refusal, the per-leg guard, or the expire leg each fails tests.

### Task 5 · Contract fixture

**Files:** `tests/contract-fixtures/process-check.json` (new), `tests/contract-fixtures/README.md`, `app/src/__tests__/contract-fixtures.test.ts`, `services/pipeline/tests/test_contract_fixtures.py`, `services/pipeline/src/pipeline/process/` (constants)

- [x] `pinned-enum` style: `statuses`, `terminal: ["done","failed"]`, `result_keys`. The app side asserts against the `CHECK` in `migrate.ts` and `TERMINAL_CHECK` in `ProcessDetailPage.tsx` (export it if needed); the pipeline side asserts against new constants `CHECK_STATUSES` / `CHECK_TERMINAL` the drain uses.
- [x] As built: the app constants live in a new client-safe `app/src/lib/processes/check-status.ts` (the `run-status.ts` pattern) rather than an export from `ProcessDetailPage.tsx`; `storage.ts` and the card use it. The app test also pins `ProcessCheckResult`'s keys and checks migration 022's CHECK against the fixture. Mutation-checked: adding a status to the fixture fails both suites.

### Task 6 · Retention

**Files:** `services/pipeline/src/pipeline/history/sweep.py`, `services/pipeline/src/pipeline/jobs/history.py`, history tests

- [x] `delete_old_process_checks(days)`: deletes `done`/`failed` rows past the window (never `pending`/`running`); reported in the hourly log line. Test against the history fake.
- [x] As built: the window is `PROCESS_CHECKS_RETENTION_DAYS` (its own setting, not the connection-checks one), measured from `finished_at` (falling back to `requested_at`). `history_tick` takes a new `process_checks_days` argument; the hourly log line reports `process_checks_deleted`. The DB-gated `test_integration_process_checks.py` pins the DELETE.

### Task 7 · Docs

- [x] `docs/ISSUES.md` I-122 → resolved (keep the entry, mark ✅, one line on the fix, `Tracked in: GitHub #55` stays).
- [x] `docs/processes.md`: what a test run does, that it does not publish (D1), counts toward the ceiling, expires after 15 min if not started.
- [x] `docs/FEATURES.md` Phase 9 row: test-run drain entry point.
- [x] `services/pipeline/README.md` env table + `docs/backend.md`: the three new settings.
- [x] Also: `pipeline.process_check_drain` added to the pipeline README's jobs table, and the `/api/processes/[id]/test` route row in `docs/backend.md` now names the drain and says a test run never publishes.

### Task 8 · Gates

- [x] `uv run ruff check .` and `uv run pytest` in `services/pipeline/` (2805 passed). DB-gated `test_integration_process_checks.py` 6/6 against the compose database. `test_integration_process_reconcile.py::test_wake_capacity_waiters_clears_the_oldest_on_the_profile` is intermittent with and without this branch (5 of 6 runs failed on main's code); not touched here.
- [x] `npm run verify` at the repo root: typecheck 0 errors, build green, 2499 tests pass; `ingest-form-extractor.test.tsx` times out at 5000 ms under full-suite load, identically on main's app code (passes alone).
- [x] PR: `#55: drain process_checks so UI test runs run (and don't publish)`, body `Closes #55`, gates run, lead-only live check, D1 ruling recorded, deviation from the issue: separate job instead of a run-tick leg (D2), `trigger_run` instead of `process_trigger` (D3).

## Review Focus

1. **No catalog writes from a test run** (D1): `test_process_reconcile.py::test_a_succeeded_test_run_does_not_finalize`.
2. **The backlog never executes** (D5): `test_process_check_drain.py::test_a_stale_pending_check_expires_without_a_run`.
3. **Production runs are isolated from the drain** (D2): separate job; `test_a_start_leg_that_raises_does_not_stop_finish_or_lost`.
4. **Every terminal path closes the check, including app-side cancel** (D4): finish is a ledger sweep; `test_a_dead_or_cancelled_run_fails_the_check_with_its_error`, `test_an_unfinished_run_keeps_the_check_running` (`failed` is retry-pending).
5. **No check can stay `running` forever** (D6): `test_a_check_that_never_got_a_run_fails_as_lost_after_the_grace`, `test_a_check_whose_run_row_is_gone_fails_as_lost`.
