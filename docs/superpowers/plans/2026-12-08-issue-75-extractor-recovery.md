# #75: recover terminally failed ingest files and dead extractor runs

Issue: #75. Specs: Phase 9 processes §6 (dead-run Re-run, the `redeliver`
analog) and the GOES spec §6.2 (an extractor run's failure fails its batch's
ledger rows; the ingest sweep retries them). Rules: `backend-invariants`
(migration reserved on the issue, contract fixture for a shared status, ADR
0004 bridge, RBAC + audit), `project-conventions`.

**Goal:** `ingest_failed` and `process_failed` can always clear without
editing the database by hand. An operator can retry an association's failed
files, or dismiss the ones that will never succeed.

## Findings that shaped the plan (verified on `main` at daca485)

- **Terminal ingest failures have no exit.** `sweep_failed_for_retry`
  (`ingest/repo.py`) re-settles `failed` rows only while `retries <
  INGEST_MAX_RETRIES` (default 3). Its docstring says capped rows wait for
  "the Phase 8 operator backfill", but backfill exists only for deliver
  associations (`backfill.ts` refuses `direction !== "deliver"`). Discover
  (`ingest/discover.py`) retries a `failed` file only when its bytes change.
- **`ingest_failed`** (`flow/monitor.py`, `flow/repo.py
  list_terminal_ingest_failures`) counts latest-version rows with `status =
  'failed' AND retries >= max` on enabled, live associations.
- **`process_failed`** (`list_dead_process_runs`) counts every `dead` run of
  a live process. The rerun route refuses extractors by design
  (`rerun.ts`: re-queuing would collide with the newer queued run for the
  association, or re-execute rows the run no longer owns), so a dead
  extractor run is dead forever.
- **Each failed file names the extractor run that failed it.** ITEMIZE stamps
  `ingest_files.extract_run_id` on the batch (`set_extract_run`), and
  `fail_extracting_rows` fails only rows the run still owns. A retried file
  that reaches extraction again is stamped with the NEW run.
- **The bridge precedent is a direct row flip.** `redeliver`
  (`associations/deliveries.ts redeliverDeadRow`) and `rerun` both flip a
  row in the app; a pipeline sweep picks it up. No request table.
- **Audit actions are not constrained in the database**; `GatedAction` in
  `authz/permissions.ts` is the list.
- **Ingest `flow_stats.counts.failed` is a running total of failure events**
  (`apply_ingest_activity` only adds), so neither action adjusts it (unlike
  `redeliverDeadRow`, whose `dead` count is a state).
- The `ingest_files` status CHECK was last widened by migration 027. No
  contract fixture pins the ledger statuses today; the app has no list of
  them.
- Migration **034** is free: #252 needs a number but has not reserved one.

## Decisions (ruled by the lead, 2026-12-08)

1. **Both actions: retry and dismiss** (issue options 1 and 2).
2. **Dead extractor runs resolve by derivation, not a new run status.** A
   dead extractor run counts toward `process_failed` only while one of its
   files is still failed under it. No `superseded` status, no run-status
   migration, no writer to keep in step.

## Design

### D1. Retry failed files
`POST /api/collections/[id]/connections/[assocId]/ingest-files/retry`,
body `{ "file_ids": [uuid, …] }` or `{ "all": true }` (exactly one).
Operator+, group-owned (404 outside the caller's groups), audited `retry`.

- Ingest associations only (400 otherwise); the association must be enabled
  (409, as `redeliver` does).
- One statement over **latest-version** rows of the association with
  `status = 'failed'` (and `id = ANY(file_ids)` when given): `status =
  'settled', retries = 0, reason = NULL, updated_at = now()`. The normal
  GROUP → FETCH → ITEMIZE (→ extractor) chain re-drives them on the next
  poll, exactly where `sweep_failed_for_retry` puts a row. Rows with budget
  left are included: a full budget is harmless and simpler to explain.
- Response `200 { "retried": n }`. `n = 0` is not an error (nothing was
  failed); the UI says so.
- Concurrency: only the pipeline's sweep also moves `failed` rows, and it
  moves them to the same place, so a race is a no-op.

### D2. Dismiss failed files
`POST …/ingest-files/dismiss`, same body and checks, audited `dismiss`.

- Same row set, moved to a new terminal status **`abandoned`**. `reason` is
  kept: why it failed is still the useful text. Who dismissed it is in
  `audit_log`.
- `{ "all": true }` exists because "the source bucket was emptied" is a real
  case (53 files); the UI confirms with the count first.
- Response `200 { "dismissed": n }`.

### D3. `abandoned` in the ledger (migration 034, reserved on #75)
- Widen `ingest_files_status_check` to add `'abandoned'`: drop it and re-add
  it `NOT VALID` under `SET LOCAL lock_timeout = '10s'`, reset before the
  entry ends (the 029 pattern). `ingest_files` is hot (every poll writes it),
  so the lock is held only for the catalog swap.
- **No `VALIDATE CONSTRAINT`.** All pending migrations share one transaction,
  so the ACCESS EXCLUSIVE lock from the swap would still be held while
  VALIDATE scanned the ledger, blocking the pipeline. It is also unneeded:
  every existing row passed the old, narrower CHECK, so it passes the wider
  one; new writes are checked either way.
- **Pipeline:** `STATUS_ABANDONED = "abandoned"`. Discover treats it like
  `failed`: ignored, unless the source bytes change, in which case a new
  version starts at `seen` (a changed file deserves a fresh try). Every sweep
  already filters on explicit statuses, so none of them touches it.
  `ingest_failed` counts `'failed'` only, so dismissed files stop counting
  with no monitor change.

### D4. Derived dead-run rule (`process_failed`)
`list_dead_process_runs` counts a dead run when the process is a
**transform**, or when it is an **extractor** and

```sql
EXISTS (SELECT 1 FROM stac_higher.ingest_files f
         JOIN stac_higher.collection_connections cc ON cc.id = f.association_id
        WHERE f.extract_run_id = r.id AND f.status = 'failed'
          AND cc.enabled AND cc.deleted_at IS NULL
          AND NOT EXISTS (SELECT 1 FROM stac_higher.ingest_files n
                           WHERE n.association_id = f.association_id
                             AND n.source_path = f.source_path
                             AND n.version > f.version))
```

- **Latest version only:** a failed old version superseded by a newer one is
  history (the same rule `ingest_failed` uses), or the run would count
  forever.
- **Enabled, live association only:** mirrors `ingest_failed`.
- Retry, dismiss, a later successful run, or new source bytes all clear it.
  The existing backlog (231 dead `goes-abi-metadata` runs) clears on the
  first tick wherever its files have since recovered.
- Trade-off, accepted: a dead extractor run whose rows were failed by the
  stall sweep before it stamped them (`extract_run_id` NULL) never counts.
  Its files still raise `ingest_failed`, which is the alert an operator can
  act on.
- **No new index.** A plain `CREATE INDEX` would block pipeline writes for
  the build, and `CONCURRENTLY` cannot run inside the shared migration
  transaction (no migration in the repo uses it). Instead the query starts
  from the latest-version `failed` rows, the same set `ingest_failed`
  already scans every tick, and joins them to dead extractor runs, so the
  tick's cost stays about where it is. Status indexes are #226.

### D5. Listing failed and dismissed files
`GET …/ingest-files?status=failed|abandoned&limit=&cursor=`: latest-version
rows of the association in that status, newest first, keyset-paginated (the
#230 lesson): `id, source_path, version, retries, reason, updated_at,
extract_run_id`. Visibility as for the association GET. Ungated read.

### D6. Contract fixture
`tests/contract-fixtures/ingest-file-status.json` (style: vocabulary, like
`process-run-status.json`): every status, the alert-counted set
(`["failed"]`), and the two operator moves (`retry: failed → settled`,
`dismiss: failed → abandoned`). vitest checks the app's new
`INGEST_FILE_STATUSES` and migration 034's CHECK text; pytest checks the
`STATUS_*` constants and the retry sweep / monitor filters.

### D7. UI (Data flow tab, ingest association card)
In `IngestSection.tsx`: when the association has failed files, a
"N files failed" row opens a panel listing them (path, attempts, reason,
last change) with checkboxes, **Retry** (selected or all) and **Dismiss…**
(selected or all, confirm dialog with the count). A "N dismissed" link lists
`abandoned` files read-only. Hooks in `associations/queries.ts`, keys under
`associationKeys.ingestFiles(...)`, mutations invalidate the association's
keys. shadcn primitives only.

## Tasks

- [ ] **T1 fixture + vocabulary (D6).** The fixture and its README entry;
  `app/src/lib/associations/ingest-status.ts` (`INGEST_FILE_STATUSES`,
  client-safe); pipeline `STATUS_ABANDONED`. vitest + pytest fixture tests.
- [ ] **T2 migration 034 (D3).** CHECK widened `NOT VALID`, no VALIDATE,
  bounded lock wait, no index. Tests in the
  existing migration-text style: the CHECK lists exactly the fixture's
  statuses; `lock_timeout` set and reset; entry name `034_ingest_abandoned`.
  Reserve 034 on #75 (`migration` label + comment) before this lands.
- [ ] **T3 pipeline discover (D3).** `abandoned` behaves like `failed`.
  Tests: unchanged bytes → no new version; changed bytes → new `seen`
  version. pytest + ruff.
- [ ] **T4 storage + routes (D1, D2, D5).** `retryFailedFiles`,
  `dismissFailedFiles`, `listIngestFiles` in a new
  `app/src/lib/associations/ingest-files.ts`; three routes; `retry` and
  `dismiss` in `GatedAction` and the gated-route table. Tests: 400 deliver
  association, 409 disabled, 404 other group, body validation (exactly one
  of `file_ids` / `all`), latest-version-only WHERE, SQL shape, audit
  registration, list pagination.
- [ ] **T5 derived dead-run rule (D4).** New `list_dead_process_runs` SQL;
  the fake repo mirrors it. Tests: transform dead run counts; extractor dead
  run counts only while a latest-version file is failed under it; cleared by
  retry (row settled), dismiss (abandoned), a newer version, a disabled or
  deleted association. DB-gated integration test for the SQL.
- [ ] **T6 UI (D7).** Panel, hooks, keys. Component tests: list renders,
  retry all, dismiss selected with confirm, empty states.
- [ ] **T7 docs.** `docs/backend.md` route table (three routes, two audit
  actions); the ledger statuses wherever ingest documents them; the
  stale "Phase 8 operator backfill" docstrings in `ingest/repo.py`;
  `docs/FEATURES.md`; `docs/processes.md` (a dead extractor run clears once
  its files recover).

## Gates

`npm run verify`; `uv run pytest` and `uv run ruff check .` in
`services/pipeline` (DB-gated tests run in CI).

## Lead-only checks (for the PR body)

On the compose stack, with an ingest association that has terminal failures
and a dead extractor run whose files are failed:
1. `ingest_failed` and `process_failed` are raised.
2. **Retry all** → files go `settled` and re-drive; once none is failed,
   both alerts resolve on the next monitor tick.
3. Fail them again, **Dismiss** two → they show as dismissed; the alerts
   count only the rest.
4. Change a dismissed file's bytes at the source → it is ingested as a new
   version.
5. Migration 034 applies on a database with existing ledger rows.

## Out of scope

- A "files recovered" hint on dead extractor runs in the runs list (derived
  the same way; a possible follow-up).
- Why staging times out (#76) and the missing-key skips (#221): they feed
  this pile but are their own issues.
- Undismissing a file (a dismissed file comes back only if its bytes
  change).
