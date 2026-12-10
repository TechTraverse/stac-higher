# Issue 218: keep monthly partitions created for the life of the process

Tracking: #218

## Confirmed
`runMigrations()` in `app/src/lib/db/migrate.ts` returns at once once
`migrated` is true. The partition reconcile (`RECONCILE_PARTITIONS_SQL`, for
`item_events` and `audit_log`) runs only inside `applyMigrationsAndReconcile`,
which is only reached through that guard. So it runs once per process (more
only while the outbox trigger is being retried).

## How far ahead, and when the old behaviour runs out
The reconcile creates months +1 and +2 from `now()`. A process whose last
reconcile ran in month M has partitions through the end of month M+2, so the
first insert that fails is on the 1st of month M+3: at best 2 months + 1 day
after start (started on the last day of M), at most about 3 months (started on
the 1st). The failing insert is the item_events trigger on pgstac.items
(aborts item writes) and audit inserts (swallowed).

## Design (app only; the pipeline never runs DDL, ADR 0001)
- `MIGRATIONS` stay once-only. Partition reconcile becomes its own step that
  re-runs on a time gate checked in `runMigrations()` after `migrated` is set:
  due when the UTC calendar month differs from the last success, or 12 h have
  passed. Pure in-memory comparison; no DB round trip unless due.
- Lookahead raised from 2 to 3 months (`PARTITION_MONTHS_AHEAD`). An idle
  process that last reconciled in month M is safe without any request until
  month M+3; the first request after that awaits the reconcile before
  returning, so partitions exist before that request's writes.
- Single-flight: one shared promise. Own short transaction with
  `pg_try_advisory_xact_lock` (steps aside if another pod migrates or
  reconciles) and `lock_timeout` 5 s. SQL checks `to_regclass` first so the
  usual case takes no lock.
- Failure: never fails the caller (reads are unaffected; a write that needs a
  missing partition fails with its own error). Warn, retry after 5 min
  (not 12 h). The gate is not advanced on failure.
- Clock: `Date.now()`, driven in tests with fake timers.
- Catch-all DEFAULT partition: recommended against; recorded in ISSUES.md.
- Alert for a missing next-month partition: left out (new alert kind is a
  cross-runtime contract change); follow-up.
- ADR 0012 amended.

## Tests (outbox-trigger-reconcile.test.ts style, mocked DB)
New `partition-reconcile.test.ts`: first run reconciles; same-gate call does
nothing; 12 h or month change triggers only the partition SQL (no migrations
re-read, no trigger SQL); concurrent calls issue one; failure is swallowed,
retried after the backoff; busy lock steps aside; lookahead in the SQL.
