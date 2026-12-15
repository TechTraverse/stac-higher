# #252: a stored record of catalog changes the pipeline gives up on, with replay and an alert

Issue: #252 (follow-up to #220, PR #253, and #262). Rules: `backend-invariants`
(schema ownership, contract fixtures, app → pipeline rows, RBAC + audit,
pipeline logging), `project-conventions`, `new-test`. Migration **036** is
reserved on the issue.

**Goal:** when the dispatcher gives up on a catalog change (an `item_events`
row), the change is written to a table before it leaves the outbox, an alert
fires while such rows are open, and an operator can replay or dismiss them.
A database outage shorter than about an hour loses nothing and stores nothing.

The five design decisions below (D1–D5) are **lead defaults, pending user
confirmation**. Where the code made a default a poor fit, the deviation is
called out under the decision.

## Findings that shaped the plan (verified on `main` at e414f4e)

- **Where a change is given up today** (`dispatcher/loop.py`, `dispatch_once`).
  Every one of these ends in `mark_processed` with only a log line:
  1. bad data (`BAD_DATA_ERRORS`, today only `InvalidKeySegment` from a
     malformed `staging://` href): drained at once;
  2. any other error while loading the item, at the retry cap;
  3. one or more *parts* (process runs, deliveries, cube appends) still
     failing at the cap: the failed parts are dropped, the parts that
     computed still dispatch (#253);
  4. a delete event whose GC mark still fails at the cap;
  5. the post-loop cube step (`record_appends` / the sink wake) still failing
     at the cap for the events that fed a cube (#262);
  6. a cube part skipped at once for a "lossy" schema error (SQLSTATE 42703,
     42704, 42501). The log line and the `DISPATCH_DROPPED_PARTS` help text
     both say "not captured durably (#252)".
  A seventh drain is *not* a give-up: an insert/update event whose item never
  became visible (I-38). The item does not exist, so there is nothing to
  dispatch and nothing a replay could do.
- **The cap** is `MAX_VISIBILITY_ATTEMPTS = 5` retries with a fixed
  `VISIBILITY_RETRY_SECONDS = 15` cool-off, shared by the visibility race and
  every error path. Retries are driven by the next wake (NOTIFY or the minute
  poll), so the budget is 75 s to about 5 min.
- **A change has no body.** `item_events` holds `(id, collection_id, item_id,
  op, occurred_at)`; the dispatcher reads the item from pgstac at handling
  time. The "original change payload" is those five values.
- **`item_events` is monthly-partitioned** (migration 018, ADR 0012); a new
  column must be added to the parent with care, and `dispatch_attempts` is the
  only per-event retry state. There is no "first failed at" stamp.
- **The app → pipeline bridge** (ADR 0004) is a row the pipeline drains. The
  closest existing shape is #75's failed ingest files: a list route plus
  `retry` / `dismiss` verbs on `/api/collections/[id]/connections/[assocId]/ingest-files`,
  body `{ file_ids } | { all: true }`, gated as sub-action routes in
  `permissions.ts`, group rule in-route.
- **Alert kinds** are a pinned enum (`tests/contract-fixtures/alert-kinds.json`)
  partitioned by writer. A kind observed from state belongs to the flow
  monitor (`MONITOR_KINDS`), which is what makes it auto-resolve. The two
  existing collection-anchored kinds (`push_rejected`, `asset_gc_backlog`) are
  `job_failure` alerts whose group comes from `collection_settings.group_id`
  (unowned collection → admin-only, no channel).
- **`dispatch_once` only talks to `DispatchRepo`** (claim, mark processed,
  release for retry, lookups). A second implementation of that interface whose
  claim returns flagged stored rows runs a replay through the same handling
  code with no second copy of it.
- **`_broken_cube_item`** in `test_dispatch_cubes.py` (properties that are a
  list) raises `AttributeError` in the cube part and today defers five times.
  It is the case D5 changes.

## Decisions

### D1. Table `stac_higher.dispatch_dead_letters`, migration `036_dispatch_dead_letters` (lead default)
One row per given-up change, keyed by the original event:

| Column | Meaning |
|---|---|
| `id uuid` PK | the row's API id |
| `event_id bigint UNIQUE` | the `item_events.id` it came from (no FK: the outbox partitions are dropped by retention) |
| `collection_id`, `item_id`, `op`, `occurred_at` | the change itself |
| `parts text[]` | which parts were **not** dispatched: a subset of `process_runs`, `deliveries`, `cube_appends`; `NULL` = the whole change |
| `reason text` | `bad_data` \| `retry_cap` \| `schema_error` (CHECK) |
| `error text` | the exception class (plus SQLSTATE when it has one); the message too for bad data only. Never a traceback, never raw database text (#74) — the traceback is in the log under `event_id` |
| `attempts int` | handlings so far, replays included |
| `first_failed_at`, `last_failed_at` | when it was first stored / last failed |
| `replay_requested_at`, `replay_requested_by`, `replay_claimed_at` | the app's replay flag and the pipeline's claim |
| `resolved_at`, `resolution` | `replayed` \| `dismissed` \| `dispatched`; both NULL while open (CHECK) |

Indexes: open rows by collection (the alert count and the list), and flagged
open rows (the replay claim).

- **No `payload jsonb` column.** The default said "storing the original
  change payload"; the payload is the four columns above, so a JSON copy
  would only duplicate them.
- **`parts` is an addition** the default did not name. #253 made the parts
  that computed still dispatch at the final handling. Replaying the whole
  change would enqueue those deliveries and process runs a second time, so the
  row records what is still owed and a replay handles only that.
- **Written before the drain, idempotently.** `record_dead_letters` is an
  upsert on `event_id` and runs before any enqueue of the claim. If the write
  fails (the database is the usual reason a change got here, or migration 036
  is not applied yet):
  - a change given up on **whole** (`parts` NULL) is not drained: it is
    released for retry with the longest cool-off and comes back to the same
    point, so it leaves the outbox only once its row exists;
  - a change given up on **in part** is not held back *(amended in review)*.
    Deferring it would stall its deliveries and process runs for as long as
    the table is unavailable, undoing #253/#262. Its computed parts dispatch,
    it drains, and the unrecorded parts are logged at WARNING;
  - a replayed row is held whole either way: its row already lists what is
    owed and it keeps its claim, so nothing is sent twice.
- **A row never outlives a change that dispatched** *(amended in review)*.
  The row is written before the enqueues. If an enqueue raises or the worker
  dies, the claim is redone after `STALE_CLAIM_SECONDS` and may dispatch in
  full. Every event that completes without a give-up therefore closes any
  open row of its `event_id` (`close_dead_letters`, resolution `dispatched`,
  one guarded UPDATE per claim just before `mark_processed`). The upsert
  reopens a row resolved as `replayed` or `dispatched`; never a `dismissed`
  one.
- **What is stored:** give-ups 1–6 above. **Not stored:** the I-38 "never
  became visible" drain (no item, nothing to replay), and the quiet
  "cube tables absent" case (no sink can exist, nothing lost).
- The reason / part / resolution vocabularies cross the runtime boundary, so
  they get a pinned-enum fixture `tests/contract-fixtures/dispatch-dead-letters.json`,
  pinned by vitest (the app's constants and the migration's CHECK lists) and
  pytest (the pipeline's constants).

### D2. Replay (lead default), plus dismiss
- **App:** three routes under the collection, the #75 shape:
  - `GET /api/collections/[id]/dispatch-dead-letters` — member+ under the
    collection group rule; `?state=open|resolved` (default `open`), `?limit`
    1..200 (50); returns `{ dead_letters, total }`.
  - `POST .../dispatch-dead-letters/replay` — operator+, audited `replay`
    against the collection. Body `{ ids: [uuid, ...] }` or `{ all: true }`.
    Sets `replay_requested_at` / `replay_requested_by` on the selected open,
    not-yet-flagged rows; returns `{ requested: n }`.
  - `POST .../dispatch-dead-letters/dismiss` — operator+, audited `dismiss`.
    Same body; marks open rows `resolved` with resolution `dismissed`;
    returns `{ dismissed: n }`.
  Both verbs are `SUB_ACTION_ROUTES` entries (one `audit_log` row each, by the
  guard); `replay` joins `GatedAction`. Group rule in-route
  (`canManageCollection`; outside the caller's groups is a 404).
- **Dismiss is an addition.** A change that is bad data fails every replay,
  and the alert is a condition observed from open rows, so without a way to
  close a row the alert could never clear.
- **Pipeline:** `ReplayDispatchRepo` (new `dispatcher/replay.py`) wraps the
  real `DispatchRepo`: its claim returns flagged open rows as `ItemEvent`s
  marked `final` (never deferred) with `only_parts` from the row; its
  `mark_processed` marks them `replayed`. `jobs/dispatch.py` runs
  `dispatch_until_empty` over it after the normal drain, on the minute poll
  only (a replay is operator-paced; the NOTIFY path stays as it is).
  - Success → `resolved_at`, resolution `replayed`.
  - Fails again → the same upsert updates `reason`, `error`, `parts`,
    `attempts`, `last_failed_at` and clears the replay flag. The row stays
    open and the alert stays up.
  - The item no longer exists → nothing is owed; resolved as `replayed`.
  - A crashed replay keeps its claim, which is reclaimable after the outbox's
    `STALE_CLAIM_SECONDS` (600 s).
  - *(Amended in review.)* `mark_replayed` takes `(event_id,
    replay_claimed_at)` pairs and matches the stamp, and `ReplayDispatchRepo`
    leaves out every id it handed to `record_dead_letters`. Without both, a
    row re-flagged and re-claimed between a failed replay's upsert and its
    `mark_replayed` was resolved with nothing delivered.
- **UI:** none in this slice. The alert shows in the existing alerts card
  with its label; a panel on the collection page (list, replay, dismiss — the
  `IngestFailuresPanel` shape) is a follow-up issue.

### D3. Alert kind `dispatch_dead` (lead default)
- `job_failure`, collection-anchored, monitor-owned: one alert per collection
  with open rows, message `N catalog change(s) the pipeline gave up on are
  waiting for replay or dismissal`. Rows with a replay requested still count
  until they resolve. Auto-resolves when the collection has no open row.
- Follows `asset_gc_backlog` end to end: `MONITOR_KINDS`,
  `FlowMonitorRepo.count_open_dead_letters_by_collection`, the fixture's
  `kinds` + `monitor_kinds`, the UI label in `monitoring/shared.ts`, vitest +
  pytest. Routing is the existing collection leg (group from
  `collection_settings.group_id`; unowned → admin-only), no notify change.
- No threshold setting: one given-up change is already a loss an operator
  must look at.

### D4. Retry budget by time spent retrying (lead default, measured differently)
- Backoff per error deferral: `min(15 · 2^attempts, 300)` s — 15, 30, 60, 120,
  240, then 300.
- Give up when the cool-offs already served add up to
  `DISPATCH_GIVE_UP_SECONDS` (new setting, default **3600**, must be ≥ 60).
  With the default that is 16 retries, 17 handlings, a little over an hour
  (each retry also waits for the next wake).
- **Deviation in how the hour is measured.** The default said "age-based".
  Age from `occurred_at` gives up at once on a change that merely waited in
  the outbox while the pipeline was down, and a "first failed at" stamp needs
  a new column on the partitioned `item_events`. Summing the backoff from
  `dispatch_attempts` measures time spent failing, needs no DDL, and downtime
  only lengthens it.
- **The I-38 visibility race keeps its own short bound**
  (`MAX_VISIBILITY_ATTEMPTS = 5`, fixed 15 s). An item that is not there is
  usually an insert followed by a delete; retrying that for an hour and then
  alerting on it would be noise.

### D5. Data-shape errors are bad data (lead default)
`BAD_DATA_ERRORS` becomes `InvalidKeySegment`, `TypeError`, `AttributeError`,
`KeyError`, `IndexError`. A change whose errors are all of these is stored at
once (`bad_data`), not retried. When they come from one part, the other parts
still dispatch on the same handling and only the failed part is stored. A mix
of a bad-data part and a temporary part defers the whole change as before.
Accepted cost: a code bug raising one of these is stored after one attempt
instead of seventeen; it alerts, and a replay after the fix recovers it.

## Changes

Pipeline (`services/pipeline/src/pipeline/`):
1. `dispatcher/repo.py`: `ItemEvent.only_parts` / `.final`; `DeadLetter`;
   the vocab constants; `DispatchRepo.record_dead_letters`, `claim_replays`,
   `mark_replayed` (+ Pg SQL).
2. `dispatcher/loop.py`: `retry_delay_seconds`, `retries_exhausted`,
   `give_up_seconds` parameter; per-event delays; the give-up sites record a
   `DeadLetter`; the guarded store step before the merge; `only_parts`
   gating; `DispatchResult.dead_letters`; widened `BAD_DATA_ERRORS`.
3. `dispatcher/replay.py` (new): `ReplayDispatchRepo`.
4. `jobs/dispatch.py`: pass `give_up_seconds`; run the replay drain on the poll.
5. `config.py`: `DISPATCH_GIVE_UP_SECONDS`.
6. `flow/repo.py`, `flow/monitor.py`: the count query and the `dispatch_dead`
   condition.
7. `metrics.py`: the `DISPATCH_DROPPED_PARTS` help text no longer says
   "not captured durably".

App (`app/src/`):
8. `lib/db/migrate.ts`: `036_dispatch_dead_letters`.
9. `lib/dispatch/dead-letters.ts` (new): vocab, selection schema, list /
   request-replay / dismiss queries. `lib/dispatch/dead-letter-route.ts`
   (new): the shared verb body.
10. `pages/api/collections/[id]/dispatch-dead-letters.ts`, `.../replay.ts`,
    `.../dismiss.ts` (new).
11. `lib/authz/permissions.ts`: the two sub-action routes, `replay` verb.
12. `components/monitoring/shared.ts`: the kind's label.

Shared: `tests/contract-fixtures/alert-kinds.json` (+ `dispatch_dead`),
`tests/contract-fixtures/dispatch-dead-letters.json` (new),
`docker-compose.yml` (the env line).

Docs: `docs/monitoring.md` (alert row + a "Given-up catalog changes"
section), `docs/FEATURES.md`, `docs/backend.md` (three route rows),
`services/pipeline/README.md` (env row), `docs/ISSUES.md` (accepted
limitations: no UI panel yet; resolved rows are never pruned).

## Tests

Pipeline:
- `test_dispatch_loop.py`: backoff schedule and `retries_exhausted`; a
  temporary error defers with the backoff delay; **the acceptance test — a
  change drained at the cap lands in the table and can be replayed** (store →
  flag → replay drain dispatches it once → row `replayed`); bad data lands
  with `bad_data`; a part failure at the cap stores only that part and a
  replay enqueues only that part; a failed store keeps a wholly given-up
  change in the outbox, lets a partial one dispatch its other parts, and
  holds a replayed one; a row stored before a failed enqueue closes as
  `dispatched` when the change later completes; a failed close never stalls
  the outbox; storing again reopens `replayed` but not `dismissed`; a failed
  replay re-claimed by an overlapping poll is not resolved; the gc-mark
  give-up is stored; the
  visibility drain is not; a replay that fails again stays open with updated
  reason and attempts and no flag; a replay of a vanished item resolves;
  `TypeError` / `AttributeError` drain at once.
- `test_dispatch_cubes.py`: the two cap tests move to the new budget and
  assert the stored row; the deterministic cube error is stored at once with
  the delivery still going out; a lossy schema error is stored as
  `schema_error`.
- `test_flow_monitor.py`: `dispatch_dead` fires per collection, and
  auto-resolves.
- `test_config.py`: default, override, lower bound.
- `test_contract_fixtures.py`: both fixtures.
- `test_dispatch_jobs` (existing job-wiring test file, if one covers
  `build_dispatch_drain`; else in `test_dispatch_loop.py`): the poll runs the
  replay drain.

App:
- `dispatch-dead-letters-migration.test.ts`: table, unique `event_id`, CHECK
  lists equal the fixture, the two indexes, after 035.
- `authz-dispatch-dead-letters-gate.test.ts`: both verbs gated and audited
  against the collection; the GET is not.
- `api-dispatch-dead-letters.test.ts`: 401 / 403 / out-of-group 404; list
  validation; body validation; counts returned; a 500 never carries database
  text.
- `dispatch-dead-letters-storage.test.ts`: the three statements' guards
  (open only, collection-scoped, not re-flagging, dismiss clears the flag).
- `contract-fixtures.test.ts`: alert-kind test for `dispatch_dead`; the new
  fixture against the app's constants.

## Gates

`npm install` (root); `uv run pytest` and `uv run ruff check .` in
`services/pipeline`; `npm run verify` (root). Lead-only, still owed after
this branch: apply migration 036 on the shared stack and rebuild the pipeline
image; with the stack up, force a give-up (for example `DISPATCH_GIVE_UP_SECONDS=60`
and a revoked SELECT on `collection_connections`), confirm the row, the
`dispatch_dead` alert and its auto-resolve after `replay`; confirm the Pg SQL
of the six new statements (they are `# pragma: no cover`, like every Pg repo).
