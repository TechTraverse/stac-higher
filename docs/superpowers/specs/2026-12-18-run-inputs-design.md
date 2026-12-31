# Declared run inputs — history, reference layers, windows, cross-collection joins — design

**Date:** 2026-12-18
**Status:** draft for the lead's review; not approved. §15 lists the decisions
that need the owner.
**Tracking:** #347
**Scope source:** ADR 0018 (process inputs — the contract this extends), ADR
0013 (executor isolation), ADR 0014 (output path), ADR 0011 (byte deletion),
ADR 0016 (provenance stays queryable), ISSUES I-90, I-91, I-106; the
2026-12-18 NOAA products spike (worked examples on branch
`feat/noaa-product-examples`, `services/pipeline/src/pipeline/demo/noaa_products/`).
**Decides:** ADR 0025 (proposed; amends ADR 0018).
**Issues addressed:** I-106 (static reference asset). **Issues touched:** I-90
(the 8-collection limit is re-measured in §10.1), I-91.
**Boundaries:** #348 owns grouping a scan's files into one item at ingest;
#68 owns network egress from a run; #349 owns cube output. §13 says where
each line is.

---

## 1. Why, in one page

A process run is handed the items that triggered it and nothing else (ADR
0018; `docs/processes.md` "What your run receives"). Satellite products need
more: the previous scans (temporal tests, early fire detection), a fixed
reference layer (land/water mask, DEM), a weather-model field valid near the
scan, a time window of items for a scheduled composite, and the counterpart
of an item in another collection (a VIIRS band granule and its geolocation
granule).

The 2026-12-18 spike got extra inputs through a side door: ingest in copy
mode, then list `assets/{collection}/` by filename token from inside the
run, which the run's STS policy happens to allow
(`process/credentials.py::session_policy` grants `s3:ListBucket` on every
source collection prefix). It produced fire detections and 5-minute
lightning grids, and it has five defects that are structural, not polish:

1. It cannot work for reference-mode sources: the bytes are not in the
   platform bucket and the run has no network.
2. It depends on the canonical key layout `assets/{c}/{i}/{f}`, which
   `docs/processes.md` does not promise, and on item ids being filenames.
3. The run cannot see item documents or query the catalog, so "previous" and
   "the window" are derived from key names.
4. The platform does not know what the run read: nothing is in the manifest,
   `derived_from` is hand-written, and retention cannot reason about it.
5. A cron run gets `items: []` (`jobs/process.py::process_cron` passes
   `input_items=[]`), so a scheduled composite has no input at all.

This spec adds a **declared** way to ask for those inputs. The shape in one
sentence: **collections are wired to a process as rows, as today; the
revision says what to select from them; the pipeline selects from the
catalog and stages or grants the bytes before the container exists; the
manifest lists what was selected; finalize cites it in lineage.** Nothing
about the run's sandbox changes: no network, no catalog access, the same
run-scoped credentials.

## 2. Gate (done-when)

- A revision can declare `previous`, `window`, `items` and `match` inputs
  (§4.3); the app's write gate and the pipeline's reader accept and refuse
  the same documents (contract fixtures).
- A run's manifest lists every extra input with a `bucket` and `key` the
  run can read, for copy-mode and reference-mode sources alike.
- A cron run with a `window` input receives the window's items.
- A run whose `match` input is missing waits, bounded by a timeout, and is
  started once.
- Outputs carry `derived_from` links to the extra inputs without the process
  writing them.
- A manifest for a revision that declares nothing is byte-identical to
  today's; `tests/contract-fixtures/process-input-manifest.json` is not
  edited.
- Live: the spike's fire process runs against a **reference-mode** L1b
  collection with a land/water mask as a reference input, and a VIIRS band
  granule is joined with its geolocation granule from another collection.

## 3. What exists today (read 2026-12-18)

| Fact | Where |
|---|---|
| A run row carries `input_items`: refs `{item_id, collection_id, op}`; cron and test runs carry `[]`. | `app/src/lib/db/migrate.ts` (022, `process_runs.input_items`); `jobs/process.py::process_cron` |
| Items for one source that arrive while a run is `queued` are appended to that run (`ON CONFLICT … DO UPDATE SET input_items = … \|\| EXCLUDED.input_items`). | `process/repo.py::enqueue_run_detailed` |
| Planning happens at claim, in `run_one`: parse → network cap → image → hardware → **plan inputs** → **stage** → mint + submit. A staging failure spends an attempt; an `InputPlanError` is dead. | `process/runner.py::run_one` |
| `plan_inputs` is pure. Per asset: canonical href and not in the reference ledger → granted in place (`staged: false`); canonical href of a reference-mode item → fetched from `ingest_files.source_href`; any other absolute href → fetched. | `process/inputs.py::plan_inputs`; `process/repo.py::reference_source_hrefs` |
| Remote bytes are fetched **whole into worker memory** (`fetch_remote(href) -> bytes`), then `put_object`; at most `PROCESS_INPUT_STAGE_CONCURRENCY` (default 4) at once; the manifest is written last. | `process/staging.py::stage_inputs` |
| The fetch goes through the enabled reference-mode association that owns the href (`adapter.get`), else an unauthenticated HTTPS GET capped at 2 GiB (`DEFAULT_MAX_BYTES = 2 * 1024**3`), no redirects, buffered. | `process/staging.py::build_remote_fetcher`; `connections/http_fetch.py::fetch_public_url` |
| Read grants are the canonical prefixes of **every `process_sources` row** of the process, whatever its trigger kind or `enabled` flag; more than 8 refuses to mint. | `process/repo.py::list_source_collections`; `process/inputs.py` (`read_prefixes`); `process/credentials.py` (`MAX_READ_PREFIXES`) |
| Selection, staging and waiting all happen **before** credentials are minted, so they do not consume credential lifetime. | `process/runner.py::run_one` (order); `process/credentials.py::mint_prefix_credentials` |
| An unsubmitted run left `running` for `PROCESS_RUN_STALL_SECONDS` (default 3600) is requeued by the stall sweep. | `process/repo.py::reset_stalled_runs`; `config.py` |
| A run can go back to `queued` with a `next_attempt_at` without spending an attempt; both claim paths honour it. | `process/repo.py::requeue_without_attempt`, `claim_run`, `_QUEUED_DUE` |
| `derived_from` is stamped at finalize from the run row's `input_items`, minus the manifest's `skipped`. A cron run gets no links. | `finalize/process_run.py::_lineage_sources`, `_stamp_derived_from` |
| The pipeline already reads `pgstac.items` by collection and `datetime`. | `gc/repo.py`, `delivery/backfill.py` |
| Attaching a source needs operator on the process's group and `canManageCollection` on the collection (true for an unowned collection); archived collections and cycles are refused. | `app/src/pages/api/processes/[id]/sources/index.ts`; `app/src/lib/associations/access.ts::canManageCollection` |
| Trigger kinds are `item_event` and `cron`. The dispatcher's and the scheduler's SQL each filter on their own kind; the matcher skips any other kind. | `process/config.py` (`TRIGGER_KINDS`); `process/repo.py::list_item_event_sources`, `list_due_cron_sources`; `process/matcher.py` |
| `staging/` objects with no upload-ledger row are deleted by age (`STAGING_TTL_SECONDS`, default 24 h); a successful finalize deletes the run prefix. | `jobs/staging_cleanup.py` (module docstring); ADR 0018 "Publishing consequences" |

## 4. The model

### 4.1 Wiring stays in rows: a third trigger kind, `input`

`process_sources` is already the place where a collection is attached to a
process: it is the edge in the pipeline graph and the cycle check, the row
the RBAC check guards, and the set the STS read grants are computed from
(§3). An input that never triggers is the same relationship without a
trigger, so it is the same row with a new trigger kind:

```json
{ "kind": "input" }
```

An `input` source is attached, read-only, and **never starts a run**. No
schema change: `trigger` is jsonb and `UNIQUE (process_id, collection_id)`
already says a collection is attached once. A collection that both triggers
and is selected from (the previous scan of the triggering collection) keeps
its `item_event` row and needs no second one.

Why rows and not only the revision: a revision is an immutable snapshot
deployed by an operator of the *process's* group; attaching a collection is
a permissioned act on the *collection*. Keeping the attach in the sources
route keeps one RBAC check, one graph, one cycle check and one grant
computation. §14 B records the alternative.

### 4.2 Selection lives in the revision: `runtime.inputs`

The revision says what to take from the attached collections, because the
code and what it expects to receive change together and must be deployed
together.

```json
"inputs": [
  {
    "name": "previous",
    "collection": "goes19-abi-l1b-radc",
    "select": { "kind": "previous", "count": 1, "max_age_seconds": 900 },
    "assets": ["C07"]
  },
  {
    "name": "landmask",
    "collection": "reference-layers",
    "select": { "kind": "items", "ids": ["land-water-2km"] },
    "required": true
  }
]
```

| Field | Rule |
|---|---|
| `name` | `^[a-z][a-z0-9_]{0,31}$`, unique in the revision. The manifest key. |
| `collection` | A collection attached to the process by a source row of any kind. Checked at deploy (422) and again at launch (dead, "unusable inputs"), because rows can change after a deploy. |
| `select` | One of the four kinds in §4.3. |
| `assets` | Optional list of asset keys. Only these are granted or staged; others are left out of the entry's `assets`. Absent means all. This is the main cost control (§7.3). |
| `filter` | Optional CQL2 text, evaluated by the pipeline on each candidate item with the same evaluator and fail-closed rule as a trigger's `item_filter` (`process/matcher.py::_item_filter_passes`). Not validated on write, like `item_filter` (I-41). |
| `required` | Default `false`. When `true`, an input that resolves to nothing is a dead run naming the input, instead of an empty list. |
| `lineage` | Default `true`. `false` keeps this input out of `derived_from` (§9). |

At most **8** declarations per revision. `inputs` is absent or `[]` on every
existing revision, and then nothing in this spec applies to it.

Extractors (`kind: "extractor"`) cannot declare inputs: an extractor run
receives drafts that are not in the catalog yet (`runner.py`, `is_extract`),
so there is no anchor to select from. The deploy gate refuses it.

### 4.3 The four selectors

| `select.kind` | Fields | Anchored on | Scope in the manifest |
|---|---|---|---|
| `previous` | `count` (1–32); `max_age_seconds` (optional) | each triggering item's datetime | per triggering item |
| `window` | `duration_seconds` (1–604800); `align_seconds` (optional) | item-triggered run: each triggering item's datetime. Cron or test run: the time the run is first planned | per triggering item, or run-level on a cron/test run |
| `items` | `ids` (1–32 item ids), or `"all": true` | nothing | run-level |
| `match` | `key` (§6.1); `tolerance_seconds` (default 120); `timeout_seconds` (0–3600, default 300); `on_timeout` (`skip` \| `run` \| `fail`, default `skip`) | each triggering item | per triggering item |

How the owner's four cases map:

- **History** — `previous` ("the previous N items") and `window` ("the items
  in the last T").
- **Reference inputs (I-106)** — `items` on a collection attached as
  `input`.
- **Window inputs for cron runs** — `window` on a cron run.
- **Cross-prefix scenes** — `match`.
- **A weather-model field** — not a fifth kind: ingest the model output as a
  collection (reference mode works) and take `previous` with `count: 1`,
  which is "the latest analysis at or before the scan". Only data that is
  not catalogued waits for network access (§13).

### 4.4 Validation in both runtimes

The shape is a cross-runtime contract (backend-invariants, "Cross-runtime
contracts"): Zod is the strict write gate in
`app/src/lib/processes/schemas.ts`, `process/config.py::parse_process_runtime`
is the lenient reader, and `tests/contract-fixtures/process-runtime.json` and
`process-trigger.json` gain the cases. Both sides refuse: an unknown
`select.kind`, a bound out of range, a duplicate `name`, `ids` together with
`all`, more than 8 declarations, and a `match.key.pattern` that does not
compile or does not have exactly one capture group.

DB-backed checks live in the revisions route beside `checkImageGate`
(`app/src/pages/api/processes/[id]/revisions.ts`): every `collection` is
attached to this process (422 `input_collection_not_attached`), and the
process is not an extractor. The pipeline repeats the first at launch.

## 5. Selection

### 5.1 When and by whom

**The pipeline selects, at planning time, in `run_one`** — after the
revision parses and before anything is staged. Not the run (it has no
catalog access and must not get it), and not the dispatcher at enqueue: the
dispatcher is the hot path, a queued run keeps absorbing items until it is
claimed (§3), and a selection made at enqueue would be stale by the time a
rate-deferred run starts.

Selection reads ids from `pgstac.items` (`collection`, `datetime`, `id`)
and hydrates each selected item with `pgstac.get_item`, the call `run_one`
already uses for triggering items. Two new repo methods:
`ProcessRepo.select_item_ids(collection, *, before | after+until, limit)`
and nothing else; the planner stays pure and receives the documents.

### 5.2 The anchor and the order

- A triggering item's anchor is its `properties.datetime`, else
  `start_datetime`. An item with neither gets empty per-item inputs with
  `complete: false`.
- `previous` selects items with `datetime` **strictly earlier** than the
  anchor, newest first: index 0 is the immediately previous item. Items at
  the same instant are siblings, not history (before #348 lands, the other
  band files of a scan share the anchor's datetime and must not count as
  "previous"). `max_age_seconds` drops candidates older than that.
- `window` selects items with `anchor − duration < datetime ≤ anchor`,
  **oldest first**, ties broken by id. On an item-triggered run the
  triggering item itself is excluded from its own window (it is already
  `items[n]`).
- `align_seconds` floors the anchor to a multiple (86400 is midnight UTC,
  300 a five-minute boundary). It is what makes a cron composite cover a
  fixed day even when the run starts some minutes late, and what gives the
  spike's "act on a 5-minute window" a stable window.
- `items` keeps the declared `ids` order; `all` is ordered by id and capped
  at 32 items, above which the run is dead (a "small collection" is the
  contract; a large one is a `window`).
- `filter`, when present, is applied to candidates after the query. The scan
  is bounded: at most 500 candidates, and `previous` with a `filter` must
  set `max_age_seconds` (write-gate rule), so a filter that matches nothing
  cannot walk a whole collection.

### 5.3 When fewer exist

`previous` at the start of a stream, a `window` with gaps, an `items` id
that was deleted: the entry lists what was found and says
`"complete": false` (§8). Nothing waits and nothing fails, unless the
declaration says `required: true` (then: dead, naming the input and what
was missing). `match` is the only selector that waits (§6).

### 5.4 At-least-once execution: the selection is frozen

A run can execute more than once: a failed attempt retries, the stall sweep
requeues, a crash can duplicate. If each attempt selected again, attempt 2
could see a different "previous scan" than attempt 1, and its outputs would
disagree with outputs attempt 1 already wrote to staging.

So the first successful plan **freezes** the selection on the run row, in a
new column `process_runs.resolved_inputs` (jsonb, null until planned;
migration in slice RI-2), written fenced on the claim stamp like every other
claim-path write. Later attempts of the same run re-read it and only
re-stage bytes. The shape:

```json
{
  "version": 1,
  "resolved_at": "2026-12-18T20:01:44Z",
  "anchor": null,
  "run": { "landmask": [ { "collection_id": "reference-layers", "item_id": "land-water-2km" } ] },
  "items": {
    "goes19-abi-l1b-radc/OR_ABI-L1b-RadC_G19_s20263522001182": {
      "previous": [ { "collection_id": "goes19-abi-l1b-radc", "item_id": "OR_ABI-L1b-RadC_G19_s20263521956182" } ]
    }
  }
}
```

`anchor` is the planning time of a cron or test run (null otherwise). The
column also gives finalize its lineage sources without re-reading S3 (§9),
keeps ADR 0016's "run, source-item and output-item linkage stays queryable
while the run row lives" true for extra inputs, and lets the runs list show
what a run read. It is the only migration in this design.

A frozen item that has since been deleted is listed under `skipped` with
`reason: "not_found"` and its `input` name, exactly as a deleted triggering
item is today.

### 5.5 Late-arriving items

An item whose datetime is earlier than a trigger's but which lands after
that trigger's run was planned is **not** in that run, and the run is not
repeated. This is stated in `docs/processes.md`, not hidden. Two tools
cover the cases that matter:

- `match` waits for a named counterpart (§6).
- `window` on a cron run with `align_seconds` selects at run time, so a
  schedule a few minutes after the boundary sees whatever has landed.

Reprocessing after late data (a backfill verb that re-runs a time range) is
out of scope (§13).

### 5.6 Test runs

"Run once" has no input items (`docs/processes.md` "Test runs"). Run-level
inputs are resolved for it: `items`, and `window` anchored at the planning
time. Per-item inputs have nothing to attach to and are absent. That makes
"does my code open the land mask" testable from the button.

## 6. `match`: joining an item with its counterpart

### 6.1 The key

```json
{
  "name": "geo",
  "collection": "n21-viirs-img-geo-tc",
  "select": {
    "kind": "match",
    "key": { "from": "id", "pattern": "_(d\\d{8}_t\\d{7})_" },
    "tolerance_seconds": 120,
    "timeout_seconds": 600,
    "on_timeout": "skip"
  }
}
```

`key.from` is `"id"` or `"property"` (with `"name"`). `pattern` is a regular
expression with exactly one capture group, at most 200 characters, applied
to the triggering item and to each candidate; they match when the captures
are equal. Candidates are the input collection's items whose datetime is
within `tolerance_seconds` of the trigger's, so the pattern is only ever run
over a handful of short strings. `match` yields at most one item (several
equal keys: the lowest id, and the entry says `"ambiguous": true`).

Regex parity between JavaScript and Python is a known hazard; the write
gate restricts the pattern to the subset both engines read alike (no
lookbehind, no named groups, no backreferences, no inline flags). #348
needs the same validator for its `key`; whichever lands first owns it.

### 6.2 Completeness and timeout

A `match` input is **complete** for a triggering item when its counterpart
exists. At planning:

- Every triggering item is *decided*: complete, or past its deadline.
  The run proceeds.
- Some are undecided. They are moved out of this run into the queued run
  for the same source (the same coalescing insert `enqueue_run_detailed`
  uses), with `next_attempt_at` a recheck interval ahead
  (`PROCESS_INPUT_WAIT_RECHECK_SECONDS`, default 15), in one transaction
  with removing them from this run. The decided ones run now.
- All are undecided. The run goes back to `queued` without spending an
  attempt (`requeue_without_attempt`), `phase_detail` "waiting for input
  geo".

The deadline is the ref's arrival time plus `timeout_seconds`. Refs gain an
`at` timestamp, written by the dispatcher when it builds the batch; a ref
without one uses the run's `created_at`. On timeout:

| `on_timeout` | What the run sees |
|---|---|
| `skip` (default) | The triggering item is listed under `skipped` with `reason: "incomplete"` and `input: "geo"`; it is not in `items`. |
| `run` | The item is delivered; its `geo` entry has `items: []` and `complete: false`. |
| `fail` | The run is dead, naming the item and the input. |

A run in which every triggering item was skipped starts no container: it is
finished `succeeded` with no outputs and a detail saying why (decision 5 in
§15).

Moving undecided refs out, instead of holding the whole run, is what keeps
a broken counterpart stream from starving the process: without it, items
arriving faster than the timeout would keep one queued run undecided
forever.

**Latency.** A waiting run is rechecked by the one-minute run tick, so the
counterpart is noticed up to about 75 seconds late. Slice RI-6b removes the
clock: when an item lands in a collection that is a `match` input of a
process with a waiting run, the dispatcher asks for that run immediately
(the `process_run_now` job the trigger path already enqueues).

**Rate ceiling.** A run row created by moving refs counts in the process's
`max_runs_per_hour` window like any row; it is not evaluated against the
ceiling a second time, since its items were admitted once.

### 6.3 The boundary with #348

- **#348 (ingest grouping)**: files of *one observation* become *one item*
  before any process is triggered. Same association; completeness is
  ingest's `timeout_seconds` / `on_timeout`. After it, a GOES L1b scan is
  one item with assets `C07`, `C14`, `C15`, and this spec has nothing to do
  for scene siblings.
- **`match` (this spec)**: *two items in two collections*, each ingested and
  owned on its own, are handed to one run. The VIIRS geolocation granule is
  the motivating case: one `GITCO` file serves five I-band products and one
  `GMTCO` serves sixteen M-band products, so it is a shared item that
  several band collections join, not a member of any one of them.

If #348 decides that one association may span several source prefixes, the
VIIRS *single-band* case can be solved there too (band and geolocation in
one item). `match` is still needed when the counterpart is shared, comes
from another connection, or is another process's output. Because the
waiting machinery is the most complex part of this design, `match` is the
last slice and should not start until #348 has made that decision.

## 7. Bytes: granting, staging, caching

### 7.1 Both storage modes, one code path

Extra inputs go through the per-asset decision triggering items already use
(`plan_inputs`, §3): the per-document asset loop is extracted into one
function and called for both.

- **Platform-held** (copy-mode ingest, a process output, a manual upload):
  no copy. The collection is attached, so its canonical prefix is already
  in the session policy. `staged: false`.
- **Remote** (reference-mode ingest, an absolute href): staged by the
  pipeline through the owning association's adapter, else the public GET
  (`build_remote_fetcher`). `staged: true`.

So a **reference input held by the platform costs nothing per run**. The
recommended way to add a land mask or a DEM is to upload it once into a
collection (manual upload writes straight to canonical storage, ADR 0005)
and attach that collection as `input`: every run reads the same object in
place, and a 500 MB DEM is never copied.

### 7.2 A per-process input cache for remote inputs (slice RI-5)

Remote inputs that successive runs re-read are staged once into a cache
instead of once per run:

```
staging/process-inputs/{process_id}/{collection}/{item_id}/{version}/{filename}
```

- **What is cached**: assets of `items`, `previous` and `window` inputs, and
  the triggering items' assets of any collection that a `previous` or
  `window` input names (this run's trigger is the next run's "previous").
  `match` inputs and all other triggering items stay in the run's own
  `inputs/` prefix and are deleted with it at finalize.
- **`version`** is a short hash of the source href and the ingest ledger's
  `version` for that file (`ingest_files.version`), so a re-ingested file
  gets a new key instead of serving stale bytes.
- **One grant**: the session policy gains read on
  `staging/process-inputs/{process_id}/`. One prefix per process, however
  many collections; a process only ever sees bytes that were staged for it.
- **Expiry** is the existing staging sweep: every object under `staging/`
  outside a live upload session is deleted by its own age
  (`jobs/staging_cleanup.py`; `storage/platform.py::cleanup_expired`). To keep
  an entry from expiring under a run that is about to read it, a hit older
  than half the TTL is re-copied onto itself, which resets its age.
- **Concurrency**: two runs staging the same key both write the same bytes;
  an S3 PUT is atomic, so neither reads a partial object.

The cache is per process on purpose. A cache shared across processes would
need a grant per collection (doubling the policy's prefixes, §10.1) or a
grant wide enough to leak one group's staged bytes to another.

### 7.3 Cost model

Staging **is a copy**. Reference mode avoids keeping the bytes, not moving
them: each staged byte is read from the source and written to the platform
bucket once per run (or once per TTL with the cache), and is gone after
finalize or the TTL. Network level `inputs` (ADR 0018), which would let a
run read the source directly, is not built.

| Case | Bytes copied per run | Resident in `staging/` |
|---|---|---|
| Land mask or DEM uploaded to the platform, `items` | 0 | 0 |
| 500 MB DEM in a reference-mode collection, no cache | 500 MB | until finalize |
| the same, with the cache | 500 MB once per TTL (24 h) | 500 MB |
| GOES fire, reference-mode L1b after #348 (3 bands ≈ 11 MB per scan, per the tracking issue) + previous C07, no cache | ≈ 15 MB | until finalize |
| the same, with the cache | ≈ 11 MB (the previous C07 is a hit) | ≈ 3 GB at CONUS cadence (288 scans a day) |
| VIIRS band + geolocation by `match` (≈ 100 MB geolocation per 85 s granule, per the tracking issue) | ≈ 100 MB + the band | until finalize |
| Cron composite, `window` of 24 h over platform-held items | 0 | 0 |

The VIIRS row is the expensive one: roughly 100 GB a day per satellite still
passes through the pipeline, transiently. That is the number that argues
for the `inputs` network level later; this spec does not remove it.

Worker cost: staging runs inside the claiming job (`run_one` is awaited by
the job), so a run that stages for minutes holds a worker slot for minutes.
And today each fetch is buffered whole (`fetch_remote(href) -> bytes`), so
four concurrent 500 MB fetches are 2 GB of worker memory. Slice RI-4 makes
staging stream (server-side copy when the platform can read the source
bucket, else a bounded multipart stream — the two paths M3-C built for
copy-mode ingest, ISSUES I-19) before any slice makes large inputs normal.
The public HTTPS fallback keeps its 2 GiB cap and its buffering (I-91); a
reference source larger than that needs its association enabled so its
adapter is used.

### 7.4 Limits

| Limit | Default | When exceeded |
|---|---|---|
| Declarations per revision | 8 | refused at deploy |
| `previous.count` | ≤ 32 | refused at deploy |
| `window.duration_seconds` | ≤ 604800 (7 days) | refused at deploy |
| Items one `window` may resolve to | 256 | run is dead, naming the input and the count (a truncated composite would be silently wrong) |
| Distinct extra items per run, all inputs (`PROCESS_INPUT_MAX_ITEMS`) | 256 | triggering items are planned in order until the next would exceed it; the rest move to the next run (the §6.2 mechanism). A single triggering item that exceeds it alone: dead |
| Bytes staged per run, triggers included (`PROCESS_INPUT_MAX_STAGED_BYTES`) | 8 GiB | dead, naming the total and the cap; checked before fetching when the ledger knows sizes, and while streaming otherwise |
| One object over the public HTTPS fallback | 2 GiB (unchanged) | staging failure, spends an attempt |
| Staging concurrency (`PROCESS_INPUT_STAGE_CONCURRENCY`) | 4 (unchanged) | — |
| Attached collections per process | 8, see §10.1 | refused at mint (unchanged) and, new, at attach |

Limit failures are configuration, so they are dead with a reason and never
retried; a fetch failure is still an attempt, as today. The byte cap also
keeps staging far below the one-hour stall sweep (§3), which would otherwise
requeue a run that is still staging.

## 8. The manifest

Extra inputs appear under **new keys**; no existing key changes meaning.

```json
{
  "version": 1,
  "run_id": "…", "process_id": "…", "batch_id": "…",
  "kind": "transform",
  "items": [
    {
      "collection": "goes19-abi-l1b-radc",
      "op": "insert",
      "item": { "…": "the triggering item" },
      "assets": {
        "C07": { "bucket": "stac-higher", "key": "staging/process-inputs/{process_id}/goes19-abi-l1b-radc/{item_id}/{version}/…C07….nc", "staged": true, "href": "/api/assets/…", "source": "https://noaa-goes19.s3.amazonaws.com/…" },
        "C14": { "…": "…" },
        "C15": { "…": "…" }
      },
      "inputs": {
        "previous": {
          "complete": true,
          "items": [
            {
              "collection": "goes19-abi-l1b-radc",
              "item": { "…": "the previous scan" },
              "assets": { "C07": { "bucket": "stac-higher", "key": "staging/process-inputs/…", "staged": true, "href": "/api/assets/…" } }
            }
          ]
        }
      }
    }
  ],
  "inputs": {
    "landmask": {
      "complete": true,
      "items": [
        {
          "collection": "reference-layers",
          "item": { "…": "the land/water mask item" },
          "assets": { "data": { "bucket": "stac-higher", "key": "assets/reference-layers/land-water-2km/mask.tif", "staged": false, "href": "/api/assets/reference-layers/land-water-2km/mask.tif" } }
        }
      ]
    }
  },
  "skipped": [
    { "item_id": "…", "collection": "…", "reason": "incomplete", "input": "geo" }
  ]
}
```

- `items[n].inputs` holds the per-item inputs of triggering item *n*;
  top-level `inputs` holds the run-level ones. Both are objects keyed by the
  declaration's `name`, each `{ "complete": bool, "items": [...] }`, with
  `"ambiguous": true` only on a `match` that had several candidates.
- An entry in `items` has the triggering entry's shape without `op` and
  without nested `inputs`: `collection`, `item`, `assets`. Asset entries are
  exactly today's (`bucket`, `key`, `staged`, `href`, optional `source`).
- Order is §5.2's: `previous` newest first, `window` oldest first.
- A cron run with a `window` has `items: []` and the window under top-level
  `inputs`.

**Why not a role on each `items` entry.** Every existing process loops over
`manifest["items"]` and treats each entry as work to do
(`docs/processes.md`'s own example does). Putting history or a DEM into that
list would make existing code process them as triggers the day an operator
adds an input. New keys cannot be misread.

**Compatibility.** `version` stays `1`: ADR 0018 makes additive keys
non-breaking ("readers ignore unknown keys"), and #322's `source` was added
the same way without a bump. `inputs` keys are written **only when the
revision declares inputs**, so every existing process's manifest stays
byte-identical and `tests/contract-fixtures/process-input-manifest.json` is
left untouched as the proof. A second producer-golden fixture,
`process-input-manifest-declared.json`, pins the new keys: a per-item
`previous`, a run-level `items`, a reference-mode staged entry, a
`complete: false`, and a `skipped` with `reason: "incomplete"`.

`STAC_HIGHER_INPUT_PREFIX` keeps its meaning (the run's own `inputs/`). A
cached asset's key is outside it; the contract an author relies on is "every
asset has a bucket and key your credentials can read", which holds.

## 9. Lineage

Finalize stamps `derived_from` from the run row's `input_items`
(`finalize/process_run.py::_lineage_sources`). It gains the frozen
selection: `build_process_request` passes `resolved_inputs` in `provenance`,
and `_lineage_sources` appends every item under it — run-level and per-item
— after the triggering items, deduplicated, minus `skipped`, minus inputs
declared `lineage: false`.

- The existing rules stand: batch-level (the platform knows the set of
  inputs and the set of outputs, not which produced which); a document that
  already carries a `derived_from` link is left exactly as written; an
  output is never linked to itself.
- A cron run with a `window` now gets links (today it gets none).
- A reference layer is cited by default. An operator who does not want a
  DEM link on every output sets `lineage: false`.

The process writes nothing. The spike's hand-written links can be deleted.

## 10. Security and invariants

### 10.1 The STS policy and the 8-collection limit (I-90)

Grants are unchanged in kind: read on the canonical prefix of each attached
collection (`input` rows are picked up by `list_source_collections` with no
code change), plus one cache prefix per process (§7.2). ADR 0018's invariant
is amended only by that one prefix.

Measured 2026-12-18 with `session_policy` (bucket name of 27 characters, a
36-character run id), plaintext JSON as `mint_prefix_credentials` sends it:

| Read prefixes | Collection id length | Policy characters |
|---|---|---|
| 8 | 20 | 1445 |
| 8 | 40 | 1765 |
| 9 | 40 | 1912 |
| 12 | 20 | 1873 |
| 8 | 64 | **2149** — over the 2048 limit |

So a count is the wrong guard in both directions: eight long ids already
exceed real STS's limit today, and twelve short ones fit. Proposal (slice
RI-5): keep `MAX_READ_PREFIXES` as a ceiling, raise it to 9 so the cache
prefix does not cost a collection, and add the real check — refuse to mint
when the serialized policy exceeds 2048 characters, naming the length. The
sources route gains the same two checks at attach, so the operator hears it
at the form instead of at the first run. STS's separate packed-size limit
was not measured (§15).

### 10.2 RBAC

- Attaching an `input` source is the existing route with the existing rule:
  operator or admin on the process's group, and `canManageCollection` on the
  collection (an unowned collection is manageable by anyone, ADR 0003).
  Nothing is loosened. A private collection of another group can be attached
  only by someone who can manage it; whether a group should be able to offer
  a collection as a shared reference without sharing management is decision
  2 in §15.
- Declaring `runtime.inputs` is a deploy: operator or admin on the process's
  group. It can only name collections already attached, so it never widens
  access.
- The pipeline does not know identities; at launch the row's existence is
  the authorization, as it is for trigger sources today.

### 10.3 Audit

Attach and deploy are API mutations and are audited as they are today (the
deploy as `deploy` on `process_revision`). Per run, `resolved_inputs` is the
record of what was selected, and the STS session name `stac-run-{run_id}`
already attributes every S3 read to its run row
(`mint_prefix_credentials`).

### 10.4 Retention and GC

- **An input deleted between selection and run** (retention, an operator):
  the frozen ref no longer hydrates and is listed under `skipped`
  (`not_found`), or the run is dead if its declaration is `required`.
- **Bytes**: platform-held bytes are deleted only by `asset_gc` after the
  collection's `gc_grace_days` (default 30, ADR 0011), so a run that planned
  against an item reads its bytes even if the item is deleted meanwhile. A
  collection with a grace of 0 can lose an object under a running run; the
  run sees `NoSuchKey`. Documented, not prevented.
- **Retention shorter than the selection**: a `window` of 5 days over a
  collection that keeps 2 days resolves to 2 days of items, `complete` is
  not affected (a window has no expected count). The deploy form warns when
  a `window`'s duration exceeds the collection's `retention_days`; it does
  not block.
- **Nothing new deletes bytes.** The cache lives under `staging/` and is
  removed by the existing staging sweep; `assets/` is untouched.

### 10.5 Credential lifetime on AWS

Selection, waiting and staging happen before `mint_run_credentials` (§3), so
none of them lengthens the credential a run needs, and
`PROCESS_MAX_CREDENTIAL_SECONDS` and the deploy-time budget
(`app/src/lib/processes/credential-budget.ts`) are unaffected. The one
interaction is a cached object reaching its TTL during a run, which the
refresh rule in §7.2 covers for any run shorter than half the TTL (12 h by
default; a run's timeout ceiling is 24 h, so a deployment that allows runs
longer than half its staging TTL must raise the TTL — a startup check in
RI-5 says so).

### 10.6 What does not change

The run still has no network (`isolated`), no catalog access, no platform
keys (ADR 0013). User code still writes only to its own prefix (ADR 0014).
An `input` source never triggers, so it cannot create a loop on its own; the
cycle check still treats it as an edge (decision 6 in §15 asks whether it
should).

## 11. Deploy gate and UI

- **Sources card** (`app/src/components/processes/ProcessDetailPage.tsx`,
  `SourcesCard`): the trigger select gains a third option, "Input only
  (never triggers)". The list shows it as "input".
- **Deploy form**: an "Inputs" section holding the `runtime.inputs` JSON in
  the existing code editor, validated with the Zod schema as the operator
  types, with a link to `docs/processes.md`. A structured editor (a row per
  input, a collection picker limited to attached collections) is a
  follow-up, not part of the minimum.
- **Refusals** name the field: `inputs[1].collection 'x' is not attached to
  this process`, `inputs[0].select.count must be ≤ 32`.
- **Runs list**: a run that is waiting shows *Waiting for input geo* in the
  place *Waiting for capacity* uses today; a run's detail lists its resolved
  inputs from `resolved_inputs`.
- **Graph**: an `input` source is an edge like any source. No graph code
  changes; a different line style is a follow-up.

Rollout order matters once: the pipeline must be deployed before the app
accepts the new shapes. An older pipeline ignores `runtime.inputs` (lenient
reader) and would launch the run without them; it skips a source whose
trigger kind it does not know (`matcher.py`), which is harmless.

## 12. Code paths that change

| File | Change | Slice |
|---|---|---|
| `app/src/lib/processes/schemas.ts` | `processRunInputsSchema`; `inputs` in the three runtime arms; `{kind: "input"}` in `processTriggerSchema` | RI-1 |
| `services/pipeline/src/pipeline/process/config.py` | `parse_process_runtime` reads `inputs`; `TRIGGER_KINDS` gains `input` | RI-1 |
| `tests/contract-fixtures/process-runtime.json`, `process-trigger.json` | new cases and defaults | RI-1 |
| `app/src/pages/api/processes/[id]/revisions.ts` | attached-collection check, extractor refusal | RI-1 |
| `app/src/pages/api/processes/[id]/sources/index.ts` | accepts `input`; attach-time prefix checks (RI-5) | RI-1, RI-5 |
| `app/src/lib/db/migrate.ts` | `process_runs.resolved_inputs jsonb` (bounded lock wait, as 029) | RI-2 |
| `services/pipeline/src/pipeline/process/inputs.py` | extract the per-document asset loop; `plan_inputs` takes resolved extras and writes `inputs` keys | RI-2 |
| `services/pipeline/src/pipeline/process/runner.py` | `run_one`: resolve or re-read the frozen selection, hydrate, plan; limit failures | RI-2, RI-3 |
| `services/pipeline/src/pipeline/process/repo.py` | `select_item_ids`, `freeze_resolved_inputs`, `split_pending_inputs`; `QueuedRun` carries `resolved_inputs` and `created_at` | RI-2, RI-3, RI-6 |
| `services/pipeline/src/pipeline/finalize/process_run.py`, `jobs/process.py::process_finalize` | lineage from `resolved_inputs` | RI-2 |
| `tests/contract-fixtures/process-input-manifest-declared.json` | new producer-golden fixture | RI-2 |
| `services/pipeline/src/pipeline/process/staging.py` | streaming fetch; byte cap; cache hit / refresh | RI-4, RI-5 |
| `services/pipeline/src/pipeline/process/credentials.py`, `storage/keys.py` | cache prefix grant; policy-length check; `process_input_cache_key` | RI-5 |
| `services/pipeline/src/pipeline/dispatcher/loop.py` | refs carry `at`; RI-6b wake | RI-6 |
| `app/src/components/processes/ProcessDetailPage.tsx`, `runtime-form.ts` | §11 | RI-7 |
| `docs/processes.md`, `docs/ISSUES.md`, `docs/FEATURES.md` | contract, I-106 closed, I-90 updated | with each slice |

## 13. Out of scope

- **Network fetch at run time (#68, ADR 0018 levels above `isolated`).**
  Anything not in the catalog — an arbitrary HTTP API, an ad-hoc download —
  waits for the egress proxy. So does reading reference-mode sources
  directly instead of staging them (level `inputs`). Note that #68 as
  written builds the proxy and the lockdown but does not open the levels in
  the write gate; that step has no issue yet (§15).
- **Same-observation grouping (#348).** One scan's files becoming one item
  is ingest's job. This spec selects among items; it never assembles one.
- **Cube output (#349).** Inputs can be read from collections a cube sink
  also reads; no run is granted a cube repository (ADR 0022).
- **Extractor runs**, **warm runs / more than one batch per run**, and a
  **backfill verb** that re-runs a time range after late data.
- **Spatial selection** ("the DEM tiles that intersect this scene"). A
  fifth selector, `intersects`, fits the model; it is left out until a
  product needs a tiled reference collection (decision 9 in §15).
- **A cache shared across processes**, and **cross-group sharing rules**
  for reference collections.

## 14. Alternatives considered

- **A. Bless the side door: document the key layout and keep listing.**
  Costs nothing and already works. Rejected as the answer: it cannot work
  for reference-mode sources (the bytes are not there), which is the storage
  mode large inputs need; it freezes `assets/{c}/{i}/{f}` and
  filename-as-item-id into the author contract; the run still cannot see
  item metadata; and nothing is recorded, so lineage and retention stay
  blind. It also does nothing for cron runs or reference layers. The
  listing grant itself stays (removing it would break the worked examples
  for no gain), but `docs/processes.md` should say the layout is not a
  contract.
- **B. Everything in the revision, no `input` source rows.** One place to
  declare. Rejected: the deploy route would need its own copy of the
  collection permission check, the archived check and the graph edge, and
  the STS grants would be computed from two sources of truth. Rows already
  do all four.
- **C. Extra inputs as `items` entries with a `role`.** Rejected in §8:
  existing code would process them as triggers.
- **D. Give the run a read-only catalog endpoint.** The run could query for
  itself. Rejected: it opens network to an in-cluster service (ADR 0013), it
  does nothing about bytes in reference mode, and what the run read would
  again be unrecorded.
- **E. Select at enqueue, in the dispatcher.** Rejected in §5.1: hot path,
  and stale by the time a coalesced or deferred run starts.
- **F. Re-select on every attempt, no `resolved_inputs` column.** No
  migration. Rejected: attempts could disagree about their inputs, finalize
  would have to re-read manifests from S3 for lineage, and the selection
  would vanish with the run prefix, against ADR 0016. Decision 4 in §15.
- **G. A shared cache under `assets/{collection}/_staged/`.** No extra
  grant, shared by all processes. Rejected: bytes under `assets/` may only
  be deleted by `asset_gc` (ADR 0011), so a cache there needs either GC
  marks for objects that belong to no item or a second exception like
  `_cube/`; and it would put remote bytes into the canonical tree of a
  collection whose whole point is not to hold them.
- **H. Hold the whole run until every `match` is decided.** Simpler than
  moving undecided refs. Rejected in §6.2: a broken counterpart stream
  starves the process.
- **I. Solve cross-collection joins at ingest only (#348 with multi-prefix
  associations).** Works for a band and its own geolocation. Not sufficient
  when the counterpart is shared by several collections or produced by a
  process. Kept as the preferred answer where it applies (§6.3).

## 15. Decisions to confirm, and what could not be confirmed

### Decisions for the owner

1. **Wiring as `input`-kind source rows, selection in `runtime.inputs`**
   (§4.1, §4.2), instead of I-106's sketch of `runtime.reference_inputs`
   alone.
2. **Cross-group reference collections**: v1 keeps the existing rule (you
   attach what you can manage; unowned collections are open). Is a
   "shareable as a process input" flag on a collection wanted later, or is
   "make the reference collection unowned" the intended answer?
3. **`match` stays in this design and is built last**, gated on #348's decision
   about multi-prefix associations (§6.3). The alternative is to drop
   `match` and require #348 to cover VIIRS.
4. **Freeze the selection on the run row** (one migration, hot table) versus
   re-select per attempt (§5.4, §14 F).
5. **A run whose every item was skipped as incomplete is `succeeded` with no
   container and no log** (§6.2). The alternative is launching it with
   `items: []`, which costs a container to do nothing.
6. **Should an `input` source be exempt from the loop refusal (ADR 0014)?**
   A process that reads its own previous *output* as a non-triggering input
   (a running accumulation, a temporal filter's state) cannot loop, and is
   what NGFS-style persistence tests need. This spec keeps the refusal;
   lifting it is one line in the cycle check plus an ADR 0014 amendment.
7. **The default limits** in §7.4 (256 items, 8 GiB, 32 previous, 7-day
   window).
8. **The cache** (§7.2): up to 24 h of resident copies of remote inputs in
   `staging/`, and `MAX_READ_PREFIXES` 8 → 9 with a policy-length check.
9. **Spatial selection** left out (§13).
10. **Manifest `version` stays 1** (§8).

### Could not be confirmed by reading — verify in the named slice

- How `pgstac.items.datetime` is set for an item with only
  `start_datetime` / `end_datetime`, and that the pipeline's database role
  may run the selection query at the volume a 256-item window implies
  (RI-3). Existing readers (`gc/repo.py`) suggest yes.
- STS's **packed** policy size limit; only the 2048-character plaintext
  limit was measured against (RI-5, on real AWS).
- The streaming helpers M3-C added exist (`ingest/transfer.py`,
  `storage/platform.py::upload_stream`, `StorageAdapter.open()`); their
  bodies were not read, so whether they fit staging as they are is RI-4's
  first question.
- Whether anything app-side enforces the 8-collection limit at attach
  today; none was found in `sources/index.ts` (RI-1). (The attach itself is
  audited by the mutation guard in `app/src/middleware.ts`.)
- How "re-run" of a dead run builds its row (a new row, or the same one),
  which decides whether a re-run re-selects (RI-2).
- The per-granule sizes for VIIRS in §7.3 come from the tracking issue, not from a
  measurement.
- Whether #68 will open the network levels in the write gate or only build
  the proxy (§13).

## 16. Slices

Proposed code `RI`. Each is one issue and one PR. "Lead-only" marks the
steps that need the Docker stack.

| Slice | What | Depends on | Migration | Lead-only step |
|---|---|---|---|---|
| RI-1 | The contract: `runtime.inputs` and trigger kind `input` in both runtimes, fixtures, deploy-gate and attach checks. No behaviour. | — | no | no |
| RI-2 | Run-level `items` inputs end to end: selection, freeze, manifest `inputs`, per-run staging, lineage. Closes I-106. | RI-1; after #351 and #327 (same finalize functions) | **yes** — `process_runs.resolved_inputs` | live check |
| RI-3 | `previous` and `window`, per item and for cron and test runs; item and window limits. | RI-2 | no | live check |
| RI-4 | Streaming staging and the staged-bytes cap. | — (independent of RI-2; improves triggering items too) | no | RSS measurement |
| RI-5 | The per-process cache, its grant, the policy-length check, attach-time prefix checks. Updates I-90. | RI-2, RI-4 | no | live check on real STS if available |
| RI-6 | `match`: refs carry `at`, completeness, moving undecided refs, `on_timeout`. RI-6b: event-driven wake. | RI-3; after #326 (same enqueue path); after #348's multi-prefix decision | no | live check |
| RI-7 | UI: Inputs section on the deploy form, "Input only" source, waiting badge, resolved inputs on a run. | RI-1 (parallel with RI-2…) | no | e2e |
| RI-8 | `docs/processes.md`, worked examples rewritten on declared inputs, the two live acceptance runs. | RI-3, RI-5, RI-6; #348 for the fire example | no | yes, whole slice |

Sequencing with the open bugs: RI-2 edits `finalize/process_run.py` beside
#351 and #327; RI-6 edits the trigger and enqueue path beside #326. RI-1,
RI-4 and RI-7 touch none of those functions and can run in parallel with
them.

### Files in scope and acceptance tests

**RI-1** — `app/src/lib/processes/schemas.ts`, `process/config.py`,
`tests/contract-fixtures/process-runtime.json`, `process-trigger.json`,
`revisions.ts`, `sources/index.ts`, their tests.
- Both suites accept and refuse the same fixture cases: each selector at its
  bounds, a duplicate name, `ids` with `all`, nine declarations, a pattern
  with two capture groups, a `filter` on `previous` without `max_age_seconds`.
- Deploy with an unattached collection → 422 naming it; on an extractor →
  refused.
- An `input` source attaches, appears in the list, and an item landing in
  its collection queues no run (matcher unit test and
  `list_item_event_sources` DB-gated test).
- Every stored revision parses unchanged; its defaults gain `"inputs": []`.

**RI-2** — `migrate.ts`, `process/inputs.py`, `process/runner.py`,
`process/repo.py`, `finalize/process_run.py`, `jobs/process.py`, the new
fixture, `docs/processes.md`, `docs/ISSUES.md`.
- `plan_inputs` produces exactly the new fixture's manifest; the existing
  fixture passes unedited.
- A platform-held reference item is `staged: false` under top-level
  `inputs`, with no fetch planned; a reference-mode one is staged.
- A second attempt of a run reads `resolved_inputs` and performs no
  selection query (repo double asserts zero calls).
- `required: true` and a missing id → dead, naming it; not required →
  `complete: false`, listed under `skipped`.
- An output of a run with a `landmask` input carries a `derived_from` link
  to it; with `lineage: false` it does not; a document with its own link is
  untouched.
- Migration applies in order and under a lock timeout
  (`migrate-ordering.test.ts`).
- Live (lead): the GeoColor demo process with an uploaded mask as `items`
  reads it by `bucket`/`key`.

**RI-3** — `process/runner.py`, `process/repo.py`, `jobs/process.py`, tests.
- `previous` returns strictly earlier items newest first; an item at the
  anchor's datetime is excluded; `max_age_seconds` cuts off; fewer than
  `count` → `complete: false`.
- `window` returns oldest first, excludes the trigger, honours
  `align_seconds` (a run planned at 00:07 with 86400 selects the previous
  UTC day).
- A cron run's manifest has `items: []` and its window under top-level
  `inputs`; its outputs carry `derived_from` links.
- A window over the cap → dead with the count; a coalesced batch over
  `PROCESS_INPUT_MAX_ITEMS` runs the first part and re-queues the rest, and
  no item is in two runs or none.
- Live (lead): a 5-minute lightning window on a cron source replaces the
  spike's listing.

**RI-4** — `process/staging.py`, `storage/platform.py`, tests.
- Staging a large object does not allocate its size (a fetcher double that
  yields chunks; peak buffered bytes asserted).
- A run over `PROCESS_INPUT_MAX_STAGED_BYTES` is dead before the manifest is
  written, and no partial batch looks complete.
- Lead: worker RSS while staging four 500 MB objects stays flat (pipeline
  restarted first, per the backend gotchas).

**RI-5** — `process/staging.py`, `process/credentials.py`, `storage/keys.py`,
`sources/index.ts`, tests, `docs/ISSUES.md` (I-90).
- A second run of the same process stages nothing for an unchanged
  reference input; a re-ingested file (new ledger version) is staged again
  under a new key.
- An entry older than half the TTL is refreshed.
- The session policy grants `staging/process-inputs/{process_id}/` to its
  own process only; a policy over 2048 characters refuses to mint with the
  length in the message; attaching a collection that would exceed either
  bound is refused at the form.

**RI-6** — `dispatcher/loop.py`, `process/runner.py`, `process/repo.py`,
`process/inputs.py`, tests.
- A trigger whose counterpart exists runs at once with it under
  `items[n].inputs`.
- A trigger whose counterpart is missing does not start a container; the run
  is `queued` with a `next_attempt_at` and no attempt spent; when the
  counterpart lands it runs once.
- A batch with one complete and one undecided item runs the first and
  re-queues the second, exactly once each.
- At the deadline: `skip` lists it under `skipped`; `run` delivers
  `complete: false`; `fail` is dead. A batch in which everything was skipped
  starts no container.
- A counterpart stream that never arrives does not hold other items past
  their own deadlines.
- RI-6b: the counterpart's arrival starts the waiting run without the
  minute tick.

**RI-7** — `ProcessDetailPage.tsx`, `runtime-form.ts`, component tests, e2e.
- The form refuses what the gate refuses, with the same message; an "Input
  only" source can be attached and removed; a waiting run shows which input
  it waits for.

**RI-8** — `docs/processes.md`, `docs/FEATURES.md`, the worked examples.
The two live runs that close the tracking issue:
1. **Fire on reference-mode L1b.** `noaa-goes-fire` with its source
   collection ingested in **reference** mode (one item per scan, #348), a
   `previous` input of count 1 on `C07`, and an uploaded land/water mask as
   `items`. Pass: items are published with no S3 listing in the process
   code, the manifest shows the three bands and the previous `C07` as
   `staged: true` and the mask as `staged: false`, outputs carry
   `derived_from` to the scan, the previous scan and the mask, and the score
   against `ABI-L2-FDCC` is no worse than the spike's (297 of 352).
2. **VIIRS band + geolocation.** A band collection (`VIIRS-I4-SDR`) triggers;
   a geolocation collection (`VIIRS-IMG-GEO-TC`) is attached as `input` and
   joined by `match` on `_d<date>_t<time>`, both in reference mode. Pass:
   every run's manifest has the geolocation granule under
   `items[n].inputs.geo`; a band granule whose geolocation is withheld waits
   and is skipped at the timeout; one run per granule, not one per file.

## 17. Risks and issues to open

- **Transient copy volume** for large reference-mode inputs is not removed
  (§7.3); the VIIRS number should be recorded in `docs/ISSUES.md` when RI-6
  lands, pointing at the `inputs` network level.
- **I-90 is already wrong for long ids** (§10.1): 8 collections with
  64-character ids exceed the limit today. Worth an issue of its own if
  RI-5 is not scheduled soon.
- **Late data is not reprocessed** (§5.5); a backfill verb is a separate
  design.
- **Regex parity** between runtimes (§6.1), shared with #348.
- **Staging holds a worker slot** (§7.3); at M3 concurrency this is 1 of 12
  per staging run. If large staging becomes common it should move to its
  own job; not needed for the products in the tracking issue.
