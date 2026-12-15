# M3 load harness (`pipeline.loadgen`)

The synthetic feed + per-stage measurement behind **M3-S-A**, and the driver the
M3 gate rehearsal reuses. Findings live in
`docs/superpowers/specs/2026-08-31-m3-scoping-notes.md`.

Runs from the **host**, against the compose stack's published ports. Nothing
here executes inside the pipeline container, so a load run never perturbs the
process it is measuring beyond the work it offers it.

## Preconditions

1. The stack is up: `docker compose up -d --wait` (repo root).
2. `CREDENTIALS_MASTER_KEY` is exported — the harness seals the synthetic
   connection's credentials with the same envelope the app uses. Sourcing the
   repo-root `.env` is enough:
   `set -a; . .env; set +a`
3. The `stac_higher` schema exists. The **app** owns that DDL (ADR 0001) and
   creates it on its first API request, so the harness cannot make it: run the
   app once against this database if the tables are missing.

## Use

```sh
cd services/pipeline

# one association, copy mode, no GDAL in the path
uv run python -m pipeline.loadgen --label run1 setup --mode copy --metadata defaults_only

# saturation probe: offer everything at once, watch where the backlog forms
uv run python -m pipeline.loadgen --label run1 feed --rate 0 --count 2000 --asset-bytes 65536

# sustained probe: hold a target rate
uv run python -m pipeline.loadgen --label run1 feed --rate 30 --count 1800

sleep 60   # DISCOVER polls every 60s; since G-3 an s3 source settles on
           # FIRST sight (settle: auto), so one poll is enough
uv run python -m pipeline.loadgen --label run1 watch --seconds 300 --interval 20

uv run python -m pipeline.loadgen --label run1 teardown
```

`--label` namespaces one run's rows and objects, so runs can be compared
without a `docker compose down -v` between them. One feed per label: `feed`
writes `g{index}` keys from 0, so a second `feed` under the same label
rewrites the same objects with the same content and DISCOVER — settle by
fingerprint — ingests nothing. A saturation probe and a sustained probe
therefore need two labels (M3-D's Task 6 learned this the slow way). Every subcommand is
re-runnable: `setup` reuses what exists, `teardown` tolerates what is gone.
Since M3-B0 teardown is queue-aware: it resolves the probe collection's
partition name, deletes that partition's rows from `pgstac.query_queue` and
`query_queue_history`, and only then calls `pgstac.delete_collection`, so a
drain tick after a teardown never errors on a dropped partition (the JSON
output reports `queue_rows_cleared`).

## The two feed profiles

They measure different ceilings and **must be paired correctly** — the
association's metadata strategy and the feed's profile have to match:

| `setup --metadata` | `feed --profile` | measures |
|---|---|---|
| `defaults_only` | `opaque` | the plumbing ceiling: discover → fetch → itemize → outbox, no GDAL |
| `raster_auto` | `raster` | the real cost, including rio-stac EXTRACT over a genuine GeoTIFF |

Mismatch them and every item fails at EXTRACT, and the run measures the failure
path at full speed. (The first S-A run did exactly this: 30 of 30 failed.)

## Extractor profile (G-6)

`setup --metadata extractor --deliver` (pairs with `feed --profile opaque`)
installs a third profile: a fixed-id `processes` row plus one deployed
revision — a pass-through extractor that copies each staged draft item back
out with a `datetime` and a point geometry filled in when missing, changing
nothing finalize forbids changing (id, collection, asset hrefs). Ingest routes
every item through this process instead of the inline EXTRACT path, so the
run measures the G-6 process-per-batch handoff rather than rio-stac.

This profile needs the process-run container image to actually exist (the
Docker executor, ADR 0013) — `setup` only writes rows, it does not build or
pull an image. The number to read while a run is going is
`ingest_files_extracting` staying bounded while `itemized` (and `catalog
items`) keep climbing: a persistently growing `ingest_files_extracting` means
runs are queueing faster than the executor drains them, not that ingest itself
is slow. `teardown` removes the installed process (runs → revisions → the
process row) alongside the usual association and connection cleanup.


## Concurrency (M3-D)

The worker runs 12 slots (8 `default`, 4 `bytes`); `pipeline_jobs_in_flight`
on `:8083/metrics` shows the split in use. G-3's concurrency check
(`setup --metadata extractor --deliver`, then `feed`) is run at this
concurrency: `process_runs.attempts` stays 1 for succeeded runs,
`procrastinate_jobs` holds one `pipeline.process_run_now` per run id, and a
burst of N items for one source yields ≤ N runs. The duplicate-work check for
the FETCH claim: `flow_stats->>'items'` for the loadgen association equals the
pgstac item count for its collection (a double FETCH would over-count).

## Reading the pgstac queue (M3-A)

With `use_queue` on, `catalog items` climbs at the write rate while `BACKLOG
pgstac queue` stays flat and small — it is bounded by the number of partitions
written since the last drain, not by items. Two things to record per run: the
drain tick's mean seconds (`pipeline.pgstac_queue_drain` in the per-job table)
against `pgstac_partitions` in the end-of-window counts, because that cost
scales with partition count and is what sets the drain cadence; and that the
queue returns to 0 within a tick of the feed ending. A queue that only grows
means the drainer is not running — check `PGSTAC_QUEUE_DRAINER` and the
`pipeline_pgstac_query_queue_oldest_seconds` gauge on `/metrics`.

## Isolating stages

`seed-outbox` inserts `item_events` rows directly, so the dispatcher can be
measured without ingest competing for the same worker. The seeded events name
items that do not exist in pgstac, so this measures **dispatcher drain only** —
delivery needs real items, i.e. a `setup --deliver` plus a `feed`.

## Reading the report

- **per-second** is over the whole window; **per-interval trend** is the last
  twelve sample-to-sample rates, which is where a decaying stage shows itself.
- `reset` means a counter went backwards (the pipeline restarted mid-window).
  Deliberately not rendered as a negative rate.
- `BACKLOG *` rows are absolute counts rated per second: a persistently
  positive value is a queue growing, and that is the bottleneck.
- Per-job means are **windowed**, not lifetime. The histogram is cumulative
  since process start, so a lifetime mean hides exactly the improvement a load
  run is trying to see.

## Record-table index probe (#226)

`pipeline.loadgen.index_probe` answers one question: with a few million rows
in `ingest_files` and `delivery_log`, does each statement the pipeline runs
every minute still find its rows through an index? It needs no object store
and no running pipeline, only a database.

**Use a scratch database**, not the stack's. The seeded rows look like live
work, and a pipeline attached to the same database would sweep the stalled
ones and alert on the failed ones within a minute. `seed` refuses a database
that holds other enabled associations (`--force` overrides). A scratch
database on the compose Postgres server:

```sh
# repo root: create it and give it the app's schema (ADR 0001)
psql postgresql://username:password@localhost:5433/postgis -c 'CREATE DATABASE idxprobe'
DATABASE_URL=postgresql://username:password@localhost:5433/idxprobe npm run db:migrate

cd services/pipeline
export DATABASE_URL=postgresql://username:password@localhost:5433/idxprobe

# seed 3,000,000 rows per table, EXPLAIN (ANALYZE, BUFFERS) every statement
# with and without migration 037's indexes, then delete the rows
uv run python -m pipeline.loadgen.index_probe --label p1 run --baseline | tee idxprobe.txt

# afterwards, from the repo root
psql postgresql://username:password@localhost:5433/postgis -c 'DROP DATABASE idxprobe'
```

`seed`, `explain` and `teardown` are also separate subcommands (`run --keep`
leaves the rows for another `explain`). `--rows` and `--links` size the seed;
`--summary-only` drops the plans and prints just the table. Keep `--rows` at
a million or more: on a small table a sequential scan is the right plan for
some of these statements (at 100,000 rows the delivery stall sweep's join
back to the table is one), and the probe reports it as a failure.

What it seeds, per table: rows spaced as if they arrived at 30 a second,
almost all finished (`itemized` / `delivered`); the newest few thousand in
flight; a few old rows stuck in each in-flight status; standing failures and
dead letters; and, in the ledger, 2 % of paths with a superseded version 1.

What it prints: each plan, then one line per statement with its execution
time, the pages it touched, the indexes it used and `ok` or `FAIL`. It exits
1 if a statement reads either table with a sequential scan or misses the
index it is meant to use. The statements are the repos' own SQL constants
(`ingest/repo.py`, `delivery/repo.py`, `flow/repo.py`), so the probe cannot
drift from what runs; the `UPDATE`s run for real inside a savepoint that is
rolled back.

`--baseline` first repeats the run inside a transaction that drops the five
indexes and is rolled back. That holds an exclusive lock on both tables for
the whole baseline: one more reason for a scratch database.

`W1` / `W2` time a batch of status changes by primary key, to show what the
extra indexes cost a writer. Read them loosely: a freshly seeded table has
full pages, so neither run gets heap-only updates, which is where the real
difference is. The pipeline's own throughput (`feed` + `watch`, above) on a
branch with and without 037 is the measure of that.

## What the harness does NOT do

- It does not create the `stac_higher` schema (the app owns that DDL).
- It does not drive a **process** (Phase 9) leg. The M3 gate wants a synthetic
  process at ~50% source share; that is a gate-rehearsal addition, not a
  measurement the S-A findings needed.
- It does not run against the auth-enforced overlay. S-A measured the plain
  stack; the gate is specified against the enforced one.
