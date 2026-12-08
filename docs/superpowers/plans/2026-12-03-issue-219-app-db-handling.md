# #219: app database handling — pool errors, timeouts, required DATABASE_URL, items-table lock

Issue: #219 (found in the 2026-11-29 whole-repo review). Rules: `backend-invariants` skill (hot-table DDL bounds its lock wait, 029), ADR 0007 (outbox trigger on `pgstac.items`), ADR 0012 (reconciles run on every `runMigrations()`).

**Goal:** a database restart or failover no longer kills the app process; requests and sessions have bounded waits; production refuses to run against the dev default URL; `runMigrations()` takes no lock on `pgstac.items` when the outbox trigger already exists. No migration (nothing numbered changes), no pipeline change.

## Findings that shaped the plan (verified on `main` at 3bf7868)

- `app/src/lib/db/connection.ts` builds `new pg.Pool(poolConfigFromEnv())` with no listeners.
- pg-pool 3.13 (`app/node_modules/pg-pool/index.js:344`) **removes** its idle `error` listener when a client is checked out. A client held through `getClient()` (`images/storage.ts`, `processes/storage.ts`, `associations/storage.ts`, `connections/deletion.ts`, `db/migrate.ts`) that loses its connection between queries emits an `error` with no listener, which also crashes the process. A pool-level listener alone does not fix this.
- pg 8.20 accepts `statement_timeout`, `lock_timeout`, `idle_in_transaction_session_timeout` in the config and `connectionTimeoutMillis` in the pool options. A `DATABASE_URL` query string would override them (see the existing note (a) in `connection.ts`), same as TLS.
- `runMigrations()` runs in **every app pod on its first API request** (middleware) and in the Helm `app-migrate` pre-upgrade hook (`node app/dist/server/migrate.mjs`, `NODE_ENV=production` from `app/Dockerfile`). So during a rolling deploy each new pod re-runs `RECONCILE_OUTBOX_TRIGGER_SQL`, which `DROP`s the trigger (ACCESS EXCLUSIVE on `pgstac.items` and every partition) and holds it until the whole migration transaction commits, while also holding the advisory lock that other pods' first requests wait on.
- `isProdRuntime()` already exists (`app/src/lib/auth/config.ts`; only imports `./types`), and works in the esbuild-bundled CLI (its `import.meta.env` access is wrapped in `try`).

## Decisions

1. **Error listeners.** `getPool()` attaches `pool.on("error", …)` (idle clients) and `pool.on("connect", (c) => c.on("error", …))` (a permanent per-client listener, so a checked-out client is covered too). Both log one `console.error` line: `[db] connection error: <message>`, never the config or the URL. The in-flight query still rejects to its caller as today; the pool discards the broken client itself. Pool construction moves to an exported `createPool(config)` so tests can exercise it without a database.
2. **Timeouts from the environment, with defaults.** `poolConfigFromEnv` adds:

   | Variable | Default | pg setting |
   |---|---|---|
   | `DATABASE_CONNECT_TIMEOUT_MS` | `10000` | `connectionTimeoutMillis` (waiting for a pooled or new connection) |
   | `DATABASE_STATEMENT_TIMEOUT_MS` | `30000` | `statement_timeout` |
   | `DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS` | `60000` | `idle_in_transaction_session_timeout` |

   A non-integer or negative value throws, naming the variable (same "fail loudly" style as `PGSSLROOTCERT`). `0` means no limit (Postgres semantics), so an operator can turn one off. Existing tests that assert the exact config object are updated to include the defaults.
3. **Migrations are exempt from the statement timeout.** Right after `BEGIN` in `runMigrations()`: `SET LOCAL statement_timeout = 0`. Migrations such as 018 (partition conversion) can legitimately exceed 30 s; the hot-table entries already bound their *lock* wait separately. The idle-in-transaction timeout stays: the runner never idles mid-transaction.
   **Revised 2026-12-04 — connection soft delete gets a bounded exemption.** `softDeleteConnection` (`connections/deletion.ts`) runs one `UPDATE stac_higher.ingest_files` over every file ingested through the connection, which on a large one may exceed 30 s. Lifting the limit (`0`) was rejected: `statement_timeout` also bounds lock waits, and the UPDATE holds row locks that pipeline ingest jobs wait on with no timeout of their own, so an unbounded run could hold their worker slots (`WORKER_CONCURRENCY`) indefinitely. Instead, after `BEGIN`: `SET LOCAL statement_timeout = '10min'` and `SET LOCAL lock_timeout = '10s'`. Whether 10 min is ever needed, and batching or moving the work to the pipeline if so, is the follow-up issue #283.
   **Review fix (PR #284):** the exemption covered only the connection's write transaction. Association delete runs the same `ingest_files` UPDATE and got none, and the reference `SELECT DISTINCT` and the impact counts that precede both deletes ran under the 30 s default. All of them now go through `lib/db/bulk.ts`: `bulkRead` (read-only transaction, `statement_timeout = '10min'`) and `withBulkWrite` (both limits). A lock wait past 10 s (`55P03`) now answers `409 { retryable: true }` instead of a 500; the soft delete was rolled back, and reference items removed before it stay removed, which a retry completes.
4. **`DATABASE_URL` required in production.** `poolConfigFromEnv(env, readFile, isProd = isProdRuntime())`: when `isProd` and `DATABASE_URL` is unset or blank, throw `DATABASE_URL is not set; refusing to use the development default in production`. Because the pool is lazy this surfaces on the first database use (first migrating API request, or the migrate CLI exiting 1), not at process boot. That matches how `PGSSLROOTCERT` errors already surface and keeps module import side-effect free. The migrate CLI's unset-URL log line now reads "(DATABASE_URL unset — the dev default, refused in production)" (revised 2026-12-04: it used to say "using the dev default" right before the refusal). Helm (app pods and the app-migrate job) and CI already set the variable; compose does not run the app.
5. **Outbox trigger: create only when missing, with a bounded lock wait, never fatal.**
   - The `DO` block checks `pg_trigger` (`tgrelid = 'pgstac.items'::regclass AND tgname = 'item_events_capture_trg'`) and does **nothing** when it exists. No more `DROP TRIGGER`.
   - When it is missing: `PERFORM set_config('lock_timeout', '10s', true)`, `CREATE TRIGGER …` (SHARE ROW EXCLUSIVE: blocks writes, not reads), then reset `lock_timeout` to its prior value before the block ends (the 029 pattern).
   - `runMigrations()` wraps the reconcile in `SAVEPOINT reconcile_outbox_trigger` / `RELEASE`. On `lock_not_available` (SQLSTATE `55P03`) it rolls back to the savepoint, logs a warning, and carries on, so the pending migrations and the partition reconcile still commit and the request still succeeds. The next process start retries. Any other error still fails the run as today.
   - A future change to the trigger's *definition* is a numbered migration that drops and recreates it explicitly. The reconcile only guarantees existence. The comment above `RECONCILE_OUTBOX_TRIGGER_SQL` says so.

   **Revised 2026-12-04 (T5):**
   - **No latch while the trigger is missing.** `runMigrations()` latches `migrated = true` for the life of the process. Latching after a skipped trigger would leave item changes uncaptured by the outbox until a restart. Instead it sets `triggerRetryAt = now + OUTBOX_TRIGGER_RETRY_MS` (60 s): calls inside that window return at once, and the first call after it runs again (nothing left to apply, so only the reconciles), and latches once the trigger is in place. The window stops every request from waiting up to 10 s on a contended lock.
   - **`to_regclass('pgstac.items')`, not `'pgstac.items'::regclass`.** The IF's three conditions are one SQL expression, and a literal regclass cast can be resolved at plan time, raising "relation does not exist" on databases without pgstac even though the first condition already ruled it out.
   - **Checked on a real Postgres** (throwaway `postgis/postgis:16-3.4-alpine` container, bundled migrate CLI): no pgstac → clean run; partitioned `pgstac.items` added → trigger created on the parent and cloned to both partitions; trigger present with a 20 s reader on items → migrate took 0.3 s, while the old `DROP TRIGGER` timed out behind the same reader; trigger missing with an open writer → warning after exactly 10 s, exit 0, a pending migration still committed; writer gone → next run created it.

## Tasks

- [x] **T1 pool listeners (D1).** `createPool(config)` + listeners in `connection.ts`; `getPool()` uses it. Tests (`db-connection-config.test.ts` or a new `db-connection-errors.test.ts`, node env, no DB): `pool.emit("error", new Error("terminating connection due to administrator command"))` does not throw and logs once; emitting `connect` with a fake `EventEmitter` client, then `client.emit("error", …)`, does not throw. **This is the acceptance-criterion test: "an error on an idle pooled connection does not crash the process".**
- [x] **T2 timeouts (D2).** Parse the three variables in `poolConfigFromEnv`. Tests: defaults present; overrides honoured; `0` passes through; `"abc"` / `"-1"` throw naming the variable; existing equality assertions updated.
- [x] **T3 migrations exempt (D3).** `SET LOCAL statement_timeout = 0` after `BEGIN`. Test in `migrate-ordering.test.ts` (it already records executed SQL): the statement is issued after `BEGIN` and before the first migration. Plus the soft-delete bounds (D3 revision), asserted in `connections-deletion.test.ts`.
- [x] **T4 required URL (D4).** `isProd` parameter, defaulting to `isProdRuntime()`. Tests: prod + unset/blank → throws; prod + set → ok; non-prod + unset → dev default (today's behaviour).
- [x] **T5 trigger reconcile (D5).** Rewrite `RECONCILE_OUTBOX_TRIGGER_SQL`; savepoint + `55P03` handling in `runMigrations()`. Tests (SQL-text style, like `processes-migration.test.ts:212`): no `DROP TRIGGER` in the reconcile; `pg_trigger` existence guard precedes `CREATE TRIGGER`; `lock_timeout` set before and reset after. Runner tests with the mocked client: a `55P03` error from the reconcile → `ROLLBACK TO SAVEPOINT`, warning logged, `COMMIT` still issued, `runMigrations()` resolves; any other error → `ROLLBACK`, rejects. **This covers the acceptance criterion "start-up performs no schema change on the items table when the trigger already exists"** at SQL level. A real-DB check is in the lead-only list below.
- [x] **T6 docs.** `docs/backend.md` app-environment table: the three timeout variables, and `DATABASE_URL` "required in production; the dev default applies only outside production". Comments in `connection.ts` (the URL-overrides-config note now covers the timeouts too) and above the reconcile SQL. `docs/ISSUES.md`: nothing new unless T5 shows a remaining limitation.

## Gates

`npm run verify` (repo root). No pipeline change, so no pytest/ruff.

## Lead-only checks (for the PR body)

- Stack up, then `docker compose restart database` while the app is serving: the app logs `[db] connection error` and keeps running; the next request succeeds.
- With the trigger present, run migrations once more and confirm there is no `AccessExclusiveLock` / `ShareRowExclusiveLock` on `pgstac.items` (`pg_locks` while holding the migration transaction, or `log_lock_waits`). Then drop the trigger by hand, restart the app, and confirm it is recreated.
- No e2e needed: no UI flow changes.

## Out of scope

- A boot-time `DATABASE_URL` check (would need an Astro server-start hook; the lazy failure is consistent with `PGSSLROOTCERT`).
- Mapping `connectionTimeoutMillis` errors to `503` in API routes. Today they surface as `500` like any other DB error; file a follow-up if wanted.
