# #226: the ingest and delivery record tables answer their every-minute queries from an index

Issue: #226. Rules: `backend-invariants` (schema ownership, migration
locking, pipeline logging), `project-conventions`, `new-test`.
Migration **037** (reserved on the issue; 036 belongs to #252 and lands
first). No contract fixture: no shape crosses the app/pipeline boundary.

**Goal:** every query the pipeline runs each minute against
`stac_higher.ingest_files` and `stac_higher.delivery_log` reads a number of
rows proportional to the work in flight, not to the history kept; and the
discovery step asks the ledger once per batch of listed files instead of once
per file.

**Scope: lead defaults, pending user confirmation.**
- In: (a) partial indexes for the every-minute in-flight queries on both
  tables; (b) one ledger lookup per listing batch in discovery; (c) the
  "latest version per file" reads stop sorting a link's whole history.
- Out, written up as follow-ups (not built here): a "current version" marker
  column; pruning or time-partitioning of finished rows.

## Findings that shaped the plan (verified on `main` at e414f4e)

- **Four ingest sweeps scan the whole ledger every minute.**
  `recovery_sweep` (`jobs/ingest.py:221`, cron `* * * * *`) runs four
  `UPDATE … WHERE status = '<x>' AND updated_at < …` statements. No index
  has `status` or `updated_at`, so each is a sequential scan.
- **Three "latest version" reads sort history.** `list_ledger_by_status`
  (GROUP, once per due link per poll) takes `DISTINCT ON (source_path)` over
  every row of the link, then filters to `settled`. The monitor's
  `list_terminal_ingest_failures` and `list_dead_process_runs` do the same
  over **every link at once** (`DISTINCT ON (association_id, source_path)`
  with no `WHERE`), each minute. The issue names only the first.
- **An index on `(link, source_path, version DESC)` would not fix them.**
  The `UNIQUE (association_id, source_path, version)` index already hands
  Postgres the rows in `(association_id, source_path)` order (the monitor's
  plan today is an index scan plus an incremental sort, no full sort). The
  cost is that the query still visits every row of history to find a handful
  in flight. A second index with `version DESC` would duplicate the unique
  index and leave that cost in place.
- **The app already has the cheaper shape.** `listIngestFiles`
  (`app/src/lib/associations/ingest-files.ts:95`) finds "latest version" rows
  with `status = $2 AND NOT EXISTS (a higher version of the same path)`. That
  starts from the rows in the wanted status and probes the unique index once
  per row. It returns exactly what `DISTINCT ON … version DESC` then
  `WHERE status = …` returns: a row is the latest of its path if and only if
  no higher version exists, and `version` is unique per path.
- **`delivery_log`**: the stall sweep (`status IN ('pending','delivering')`
  by age), the monitor's `has_breaching_delivery` (per link with an
  expectation) and `list_dead_delivery_counts` have no index that fits; all
  three read every row (of the table, or of the link) each minute.
  `list_due_retries` is already served by `delivery_log_next_attempt_idx`.
- **Discovery** (`ingest/discover.py:193`) calls `get_latest_ledger` once
  per listed file. Each call is an index probe (the unique index, scanned
  backward), so the query itself is fine; the cost is one pool checkout and
  one round trip per file, 1,800 a minute per link at the target rate.
- **Statuses are literals in the sweeps and the monitor**, so the planner
  can prove a partial index applies. GROUP passes its status as a parameter;
  psycopg plans the first executions with the value, and a generic plan
  (which cannot use a partial index) costs far more, so Postgres keeps the
  custom plan. Checked with a prepared statement run seven times.

## Every recurring query on the two tables

"Today" is the plan on `main`; "After" is the index the query uses with 037
applied (and, where marked ✎, the rewritten SQL). Plans were checked on a
private throwaway Postgres 18 with one million rows per table; the lead's
measurement (below) is the evidence for the PR.

### `ingest_files`

| # | Query (where) | How often | Predicate | Today | After |
|---|---|---|---|---|---|
| I1 | `sweep_stuck_fetching` (`ingest/repo.py:461`) | every minute | `status = 'fetching' AND updated_at < now() - stall` | seq scan | `ingest_files_stalled_idx` |
| I2 | `sweep_failed_for_retry` (`:473`) | every minute | `status = 'failed' AND retries < max AND updated_at < …` | seq scan | `ingest_files_stalled_idx` (`retries` filtered on the heap) |
| I3 | `sweep_stuck_stored` (`:496`) | every minute | `status = 'stored' AND updated_at < …` | seq scan | `ingest_files_stalled_idx` |
| I4 | `sweep_stuck_extracting` (`:582`) | every minute | `status = 'extracting' AND updated_at < … AND NOT EXISTS (live run)` | seq scan | `ingest_files_stalled_idx` |
| I5 | `list_ledger_by_status` (`:379`), called by GROUP (`ingest/group.py:107`) with `settled` | per due link, every poll (≥ 1 min) | latest version per path of one link, in one status | reads + sorts the link's whole history | ✎ `ingest_files_link_status_idx`, then the unique index per row |
| I6 | `list_terminal_ingest_failures` (`flow/repo.py:277`) | every minute (monitor) | latest version, `failed`, `retries >= max`, enabled live link | reads every row of the table | ✎ `ingest_files_link_status_idx` (or `…_stalled_idx`), then the unique index |
| I7 | `list_dead_process_runs` (`flow/repo.py:341`) | every minute (monitor) | latest version, `failed`, `extract_run_id IS NOT NULL` | reads every row of the table | ✎ same as I6 |
| I8 | `get_latest_ledger` in discovery (`ingest/discover.py:193`) | per listed file, every poll | `association_id = … AND source_path = … ORDER BY version DESC LIMIT 1` | unique index (or its `(association_id, source_path)` prefix index), one round trip per file | ✎ same index probes, one round trip per 1,000 files (`get_latest_ledger_many`) |
| I9 | `get_latest_ledger` in FETCH / ITEMIZE (`fetch.py:83,194`, `itemize.py:316`) | per job | as I8 | unique index | unchanged |
| I10 | `listIngestFiles` (app, `ingest-files.ts:158`) | every 30 s while the failed-files panel is open | one link, one status (`failed` / `abandoned`), latest version, newest first | link index, filter on the heap | `failed`: `ingest_files_link_status_idx`. `abandoned`: unchanged (not in flight; see "Not changed") |
| I11 | item lookups by `item_id` (`delivery/repo.py:333`, `process/repo.py:1408–1460`, app `storage/reference.ts`) | per delivery / per run / per asset request | `item_id = …` | `ingest_files_item_idx` | unchanged |
| I12 | history sweep (`history/sweep.py:154`), delete impact counts, soft-delete marks (app) | hourly / on demand | whole link | link index | unchanged (bulk by design, #219) |

### `delivery_log`

| # | Query (where) | How often | Predicate | Today | After |
|---|---|---|---|---|---|
| D1 | `sweep_stalled_deliveries` (`delivery/repo.py:580`) | every minute | `status IN ('pending','delivering') AND updated_at < … ORDER BY updated_at LIMIT n` | seq scan + sort | `delivery_log_stalled_idx` (in index order, no sort) |
| D2 | `list_due_retries` (`:490`) | every minute | `status = 'failed' AND next_attempt_at <= now() ORDER BY next_attempt_at LIMIT n` | `delivery_log_next_attempt_idx` (011) | unchanged |
| D3 | `has_breaching_delivery` (`flow/repo.py:238`) | every minute, per link with an expectation | `association_id = … AND status IN ('pending','delivering','failed') AND COALESCE(item_created_at, created_at) < …` | reads every row of the link | `delivery_log_outstanding_idx` (one probe) |
| D4 | `list_dead_delivery_counts` (`flow/repo.py:262`) | every minute | `status = 'dead'` per enabled live link | seq scan | `delivery_log_dead_idx` (index-only) |
| D5 | `get_row`, `pre_record`, upserts (`delivery/repo.py`) | per item | `(association_id, item_id)` | unique index | unchanged |
| D6 | `listDeliveries` (app, `deliveries.ts:126`) | every 15 s while a delivery panel is open | `association_id = … ORDER BY updated_at DESC LIMIT 20` | reads every row of the link, top-N sort | **unchanged; follow-up** (see "Not changed") |
| D7 | `_apply_flow_stats` first-time count (`:253`), app count fallback | once per link | `GROUP BY status` | link index | unchanged (runs once) |
| D8 | history sweep (`history/sweep.py:166,184`), delete impact (app) | hourly / on demand | whole link, or terminal rows by age | link index / seq scan | unchanged (pruning follow-up) |

## Decisions

### D1. Five partial indexes, each tied to the queries above

```sql
-- I1–I4: the four recovery sweeps. One index: equality on status, range on age.
CREATE INDEX IF NOT EXISTS ingest_files_stalled_idx
  ON stac_higher.ingest_files (status, updated_at)
  WHERE status IN ('fetching', 'stored', 'extracting', 'failed');

-- I5 (GROUP reads 'settled' per link), I6/I7 (monitor reads 'failed' per
-- link), I10 (the app's failed-files list).
CREATE INDEX IF NOT EXISTS ingest_files_link_status_idx
  ON stac_higher.ingest_files (association_id, status)
  WHERE status IN ('settled', 'failed');

-- D1: the delivery stall sweep, oldest first.
CREATE INDEX IF NOT EXISTS delivery_log_stalled_idx
  ON stac_higher.delivery_log (updated_at)
  WHERE status IN ('pending', 'delivering');

-- D3: "is anything for this link outstanding past its window".
CREATE INDEX IF NOT EXISTS delivery_log_outstanding_idx
  ON stac_higher.delivery_log (association_id, (COALESCE(item_created_at, created_at)))
  WHERE status IN ('pending', 'delivering', 'failed');

-- D4: dead-lettered rows per link.
CREATE INDEX IF NOT EXISTS delivery_log_dead_idx
  ON stac_higher.delivery_log (association_id)
  WHERE status = 'dead';
```

- **Why partial.** `itemized` and `delivered` are where almost every row
  ends up and stays. Leaving them out keeps each index the size of the work
  in flight (plus standing failures), whatever the history.
- **Why two on `ingest_files`, not one.** A row is in at most the indexes
  whose status list holds its status; `settled` is in one, `fetching` /
  `stored` / `extracting` in the other, `failed` in both. So a file's normal
  path costs one index insert per step, the same as one wider index would,
  and each query gets the column order it needs.
- **`seen` is in neither**: nothing queries by it (discovery reaches `seen`
  rows by path).
- **`dead` is not "in flight"** but its query runs every minute, and dead
  rows are few (they clear on redelivery).
- **Status lists are positive (`IN`), not `NOT IN ('itemized', …)`**, so the
  planner's proof is the simple one, and a status added later is a decision
  someone makes rather than an accident. The DB-gated test below fails if a
  query stops being able to use its index.

### D2. The three "latest version" reads start from the status (deviation from lead default (c))

`list_ledger_by_status`, `list_terminal_ingest_failures` and
`list_dead_process_runs` change from "`DISTINCT ON` the history, then filter
by status" to "rows in the status that have no higher version", the shape
`listIngestFiles` already uses. Same rows, same order (`ORDER BY created_at`
kept on I5; the monitor queries aggregate).

- **No new index for (c).** The first step is served by
  `ingest_files_link_status_idx`; the "no higher version" probe by the
  existing unique index. `(association_id, source_path, version DESC)` is
  **not** added: it would duplicate the unique index and the query would
  still walk all of history.
- This is a change of SQL in `# pragma: no cover` Pg code, so it gets a
  DB-gated integration test that seeds superseded versions (below).
- The "current version" marker stays a follow-up. With this rewrite it would
  save the per-row probe of the unique index, which is small.

### D3. Discovery looks files up in batches

- New `IngestRepo.get_latest_ledger_many(association_id, source_paths) ->
  dict[str, LedgerEntry]`: the highest version of each path that has one;
  unknown paths are absent; an empty input returns `{}` without a query;
  duplicates in the input are harmless.
- `PgIngestRepo`: one connection, the paths in chunks of
  `LATEST_LEDGER_BATCH = 1000`, each chunk one statement:
  ```sql
  SELECT l.* FROM unnest(%s::text[]) AS p(source_path)
  CROSS JOIN LATERAL (
    SELECT <ledger columns> FROM stac_higher.ingest_files f
     WHERE f.association_id = %s AND f.source_path = p.source_path
     ORDER BY f.version DESC LIMIT 1) l
  ```
  The `LATERAL … LIMIT 1` form is the per-file query run once per array
  element: the plan is a nested loop of the same backward probes of the
  unique index, so it cannot degrade into a sort of a link's history the way
  `source_path = ANY(…)` + `DISTINCT ON` could with a bad row estimate.
  Chunking bounds the size of one statement's parameter on a very large
  listing (a first poll of a big prefix).
- `discover_stage` filters the listing as today, collecting candidates
  without a ledger row, then makes one `get_latest_ledger_many` call and
  attaches the results. Everything after (the oldest-first sort, the cap,
  `_reconcile`) is untouched. The lookup already ran before any write, so
  reading all rows first changes nothing a per-file read would have seen.
- `get_latest_ledger` stays for FETCH and ITEMIZE (one path each).

### D4. Migration 037: what it locks and what it costs

- Entry `037_record_table_status_indexes`, placed last in `MIGRATIONS`
  (after #252's 036 once that lands; a trivial rebase).
- All pending migrations share one transaction, so `CREATE INDEX
  CONCURRENTLY` is not available. A plain `CREATE INDEX` takes a `SHARE`
  lock: **reads continue, every write to the table waits** until the
  migration transaction commits.
- `SET LOCAL lock_timeout = '10s'` before, `SET LOCAL lock_timeout TO
  DEFAULT` after (the 029 pattern). That bounds the wait to **get** the
  lock; it does not bound how long the lock is then held.
- **Cost on an existing table:** each `CREATE INDEX` reads the whole table
  once (two passes over `ingest_files`, three over `delivery_log`); the
  indexes themselves are small. On the 1M-row scratch table each build took
  30–60 ms. That scales with table size and is far slower when the table is
  not in memory: at tens of millions of rows expect minutes, during which
  ingest and delivery writes queue (jobs wait; nothing is lost, and stall
  sweeps do not fire because nothing is progressing past its window unless
  the build outlasts the 15–30 min stall settings).
- **For a large live database, build them first, by hand:** run the five
  statements above with `CREATE INDEX CONCURRENTLY IF NOT EXISTS` (outside a
  transaction) before deploying. The migration's `IF NOT EXISTS` then finds
  them and does nothing. If a concurrent build fails it leaves an `INVALID`
  index under the same name, which `IF NOT EXISTS` would accept: check
  `pg_index.indisvalid`, and drop and rebuild any invalid one. The entry's
  comment and `docs/backend.md` carry this.
- Idempotent (`IF NOT EXISTS`), so a retry after a lock timeout is safe.

### D5. What the indexes cost on the write path (to be measured, not assumed)

Today no index on `ingest_files` includes `status` or `updated_at`, so a
status change can be a heap-only (HOT) update that touches no index. Once an
index (or its `WHERE`) names `status`, every status change writes a new entry
into **every** index on the table (seven with these two). `delivery_log`
already has `status` in two partial indexes, so it only gains the three
inserts. This is the price of the read fix and the reason to measure:

- the measurement script reports the cost of a batch of status updates with
  and without the 037 indexes (`--baseline`);
- the M3 throughput rehearsal (`pipeline.loadgen`, lead-only) should be
  re-run on this branch and compared with the 2026-09-21 number.

Two existing indexes on `ingest_files` are prefixes of the unique index and
could be dropped to pay for the new ones: `ingest_files_association_idx
(association_id)` and `ingest_files_association_path_idx (association_id,
source_path)`. `delivery_log_association_idx` is likewise a prefix of the
unique `(association_id, item_id)`, and `delivery_log_retry_idx` (008,
"reserved for the retry sweep") is used by no query: the sweep uses
`next_attempt_at`. **Not dropped here** (outside the lead's scope; a drop
wants its own plan evidence). Follow-up text is in the report.

### Not changed, and why

- **D6 `listDeliveries`** reads a link's whole history to show its 20 newest
  rows, every 15 s while a panel is open. It needs a full (not partial)
  index on `(association_id, updated_at DESC)`, one entry per delivery
  forever. That is a different trade from the in-flight indexes and outside
  the lead's scope: follow-up.
- **I10 with `abandoned`**: dismissed files are rare and the list is on
  demand; the link index plus a heap filter stays.
- **I12 / D8** bulk reads and hourly sweeps: pruning follow-up.
- The loadgen sampler's `count(*) … WHERE status = …` probes are harness
  queries, not the product's.

## Changes

1. `app/src/lib/db/migrate.ts`: entry `037_record_table_status_indexes`
   (D1, D4), with the locking/cost comment.
2. `services/pipeline/src/pipeline/ingest/repo.py`:
   `get_latest_ledger_many` on `IngestRepo` (abstract) and `PgIngestRepo`;
   `list_ledger_by_status` rewritten (D2); the SQL of the measured statements
   lifted into module constants so the measurement script runs the real text.
3. `services/pipeline/src/pipeline/ingest/discover.py`: one batched lookup
   (D3).
4. `services/pipeline/src/pipeline/flow/repo.py`: I6, I7 rewritten (D2);
   D3/D4 SQL lifted into constants.
5. `services/pipeline/src/pipeline/delivery/repo.py`: D1/D2 SQL lifted into
   constants (text unchanged).
6. `services/pipeline/tests/_ingest_fake.py`: `get_latest_ledger_many`, plus
   call counters for both lookups.
7. `services/pipeline/src/pipeline/loadgen/index_probe.py` (new): the
   measurement (below). `loadgen/README.md` section.
8. Docs: `docs/FEATURES.md` (M3 table row), `docs/backend.md` (pre-building
   the indexes on a large database), `docs/ISSUES.md` (I-36 amended: what
   the indexes do and do not fix; the marker and pruning stay deferred).

## Tests

- `tests/test_ingest_discover.py` (extend, fakes):
  - a tick over N files makes **one** batched lookup and **no** per-file
    lookups;
  - the tick's outcome for a mixed listing (new, known-unchanged,
    known-changed, a path with several versions, filtered-out paths) is
    identical to what the per-file lookups produce (run both against two
    equal fakes and compare ledgers and counters);
  - an empty listing (and a listing where everything is filtered out) makes
    the batched call with nothing, or not at all, and writes nothing.
- `tests/test_ingest_discover.py` also: the fake's
  `get_latest_ledger_many` equals `{p: get_latest_ledger(p)}` for: empty
  input, unknown paths (absent), several versions (highest wins), another
  link's rows with the same path (ignored), duplicate inputs.
- `tests/test_integration_record_tables.py` (new, DB-gated, skips without
  `DATABASE_URL`): against real Postgres with migrations applied,
  - `PgIngestRepo.get_latest_ledger_many` equals the per-file
    `get_latest_ledger` for the same cases, across a chunk boundary;
  - `list_ledger_by_status` returns only latest versions (a `settled` v1
    under an `itemized` v2 is not returned) in `created_at` order;
  - `list_terminal_ingest_failures` / `list_dead_process_runs` keep their
    #75 semantics (the existing `test_integration_dead_extractor_runs.py`
    covers the second; add the superseded-failure case for the first);
  - each every-minute statement, planned against an empty temporary copy
    of its table that carries only the index it is meant to use (definitions
    read from the migrated database) with `enable_seqscan = off`, uses that
    index. This proves the partial-index predicates match the real SQL
    without depending on table size and without touching a live table.
- `tests/test_loadgen_index_probe.py` (fakes only): the probe's query list
  covers every statement constant; the seed plan's row arithmetic; a plan
  with a sequential scan on either table fails the check.
- `app/src/__tests__/record-table-indexes-migration.test.ts` (new): 037
  exists after 035; the five indexes with their columns and
  predicates; `IF NOT EXISTS` on each; no `CONCURRENTLY`; `lock_timeout` set
  first and reset last; every status named in a predicate is in the
  `ingest-file-status.json` fixture (ingest) or 008's CHECK (delivery).
  `migrate-ordering.test.ts` already covers apply-by-name.

## Measurement (lead-only; not run by the implementer)

`uv run python -m pipeline.loadgen.index_probe --label <id> run` from
`services/pipeline`, against a **scratch database** that has the app's
migrations (a database with no pipeline attached: the seeded in-flight rows
would otherwise be swept and alerted on). It:
1. seeds `--rows` (default 3,000,000) rows per table over `--links` (4)
   labelled links: mostly `itemized` / `delivered`, about 2 % of paths with a
   superseded version, a recent in-flight tail, a few rows past each stall
   window, standing failures and dead letters; then `VACUUM ANALYZE`;
2. runs `EXPLAIN (ANALYZE, BUFFERS)` on each every-minute statement (the
   repos' own SQL constants; the `UPDATE`s inside a transaction that is
   rolled back), prints each plan and a summary table, and exits non-zero if
   any touches either table with a sequential scan;
3. `--baseline` repeats step 2 inside a transaction that first drops the
   five indexes and is rolled back, for the before/after pair (takes an
   exclusive lock for the duration: scratch database only);
4. deletes its rows (`teardown`, also run on failure; `--keep` skips it).

## Gates

`npm install` (root); `uv run pytest` and `uv run ruff check .` in
`services/pipeline`; `npm run verify` (root). Lead-only: the measurement
above on the Docker database server, the DB-gated tests with
`DATABASE_URL`, and a loadgen throughput re-run (D5).
