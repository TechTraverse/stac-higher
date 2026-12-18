# ADR 0025 — Declared run inputs: history, reference layers, windows, joins

- **Status:** proposed (2026-12-18; drafted with the run-inputs design spec,
  `docs/superpowers/specs/2026-12-18-run-inputs-design.md`). Not accepted:
  it establishes no invariants until it is, and it is not in the index.
- **Amends:** ADR 0018 — "the manifest describes the items that triggered
  the run" becomes "the triggering items **and the inputs the revision
  declares**"; "a run's read access outside its own prefix is limited to the
  canonical prefixes of its source collections" gains one prefix, the
  process's own input cache. Everything else in ADR 0018 stands: the
  per-asset staging decision, the ordering before mint, the network profile.
- **Related:** ADR 0013 (executor isolation), ADR 0014 (output path and the
  loop refusal), ADR 0011 (byte deletion), ADR 0016 (provenance stays
  queryable), ISSUES I-90, I-91, I-106.
- **Tracking:** #347

## Context

ADR 0018 gave a run the items that triggered it. Satellite products need
inputs that did not trigger the run: the previous scans, a fixed reference
layer (I-106), a time window for a scheduled composite, and an item's
counterpart in another collection. A cron run receives an empty manifest.

A spike reached extra inputs by listing a copy-mode source collection's
canonical prefix from inside the run, which the session policy allows. That
cannot work for reference-mode sources, depends on a key layout the author
contract does not promise, gives the run no item metadata, and leaves the
platform unaware of what was read: nothing in the manifest, in lineage or
in retention reasoning.

The interface chosen here is one user code will depend on, and it changes a
pinned contract (the manifest) and an invariant (the run's read grants), so
it is recorded as a decision.

## Decision

### Where it is declared

- **Wiring is a `process_sources` row.** A third trigger kind,
  `{ "kind": "input" }`, attaches a collection read-only; it never starts a
  run. The row is what RBAC guards, what the graph and the cycle check see,
  and what the read grants are computed from, exactly as for triggering
  sources.
- **Selection is in the revision.** `runtime.inputs` is a list of at most 8
  named declarations, each naming an attached collection and one selector:

  | Selector | Meaning | Scope |
  |---|---|---|
  | `previous` | the `count` items strictly earlier than the triggering item, newest first | per triggering item |
  | `window` | the items in the `duration_seconds` up to the anchor, oldest first | per triggering item; run-level on a cron or test run |
  | `items` | named item ids, or a whole small collection | run-level |
  | `match` | the item of another collection whose key equals the triggering item's, with a timeout | per triggering item |

  A declaration may restrict `assets`, add a CQL2 `filter`, be `required`,
  and opt out of `lineage`. Extractors cannot declare inputs.

Both shapes are cross-runtime contracts with golden fixtures; the app's
write gate and the pipeline's launch path each check that every declared
collection is attached.

### Who selects, and when

The **pipeline** selects, from the catalog, at planning time in `run_one` —
before staging, before credentials, before a container exists. The run
never queries the catalog and gains no network.

The first successful plan **freezes** the selection on the run row
(`process_runs.resolved_inputs`). Every later attempt of that run re-reads
it. Items that arrive after a run was planned are not added to it and do
not cause a re-run.

### Completeness

Only `match` waits. A triggering item whose counterpart is missing is
undecided until `timeout_seconds` after it arrived; then `on_timeout`
applies (`skip`, `run` or `fail`). A run starts with its decided items;
undecided ones are moved to the next queued run for the same source, so a
counterpart stream that never arrives cannot hold other items back. Waiting
spends no attempt. Every other selector delivers what exists and says
`complete: false`.

Files of one observation becoming one item is ingest grouping's job (#348),
not this mechanism's: `match` joins two items that are each ingested and
owned on their own.

### Bytes

Extra inputs take ADR 0018's per-asset decision unchanged: platform-held
bytes are read in place under the attached collection's grant; remote bytes
are staged by the pipeline through the owning association's adapter.

Remote inputs that successive runs re-read (`items`, `previous`, `window`)
are staged once into a per-process cache,
`staging/process-inputs/{process_id}/…`, keyed by the source's version, and
expire by the existing staging TTL. The session policy grants the process
read on that one prefix.

Limits are enforced by the pipeline and fail as configuration (dead, with
the reason): items per window, distinct extra items per run, bytes staged
per run. The session policy is refused when its serialized length exceeds
STS's 2048 characters, not only by a count of prefixes.

### The manifest (amends the ADR 0018 contract)

Extra inputs appear under new keys, never in `items`:

```json
{
  "version": 1,
  "items": [
    {
      "collection": "…", "op": "insert", "item": { }, "assets": { },
      "inputs": { "previous": { "complete": true, "items": [ { "collection": "…", "item": { }, "assets": { } } ] } }
    }
  ],
  "inputs": { "landmask": { "complete": true, "items": [ { "collection": "…", "item": { }, "assets": { } } ] } },
  "skipped": [ { "item_id": "…", "collection": "…", "reason": "incomplete", "input": "geo" } ]
}
```

The keys are written only for a revision that declares inputs. `version`
stays 1 (additive, per ADR 0018). The existing fixture is not edited; a
second producer-golden fixture pins the new keys.

### Lineage

Finalize stamps `derived_from` for the frozen selection as well as the
triggering batch, under the existing rules (batch-level; an author's own
link wins; never self). A cron run with a window gets links.

## Consequences

- Reference layers (I-106), history, cron windows and cross-collection
  joins work for copy-mode and reference-mode sources, with the run still
  `isolated`.
- A reference layer held by the platform costs no copy per run. A remote one
  costs one copy per cache TTL.
- Staging is still a copy: a large reference-mode input (a 100 MB VIIRS
  geolocation granule per trigger) passes through the pipeline once per
  run. Only the `inputs` network level removes that; it is not built.
- One migration (`process_runs.resolved_inputs`), on the hottest process
  table, and one more column the pipeline updates.
- A queued run can now be split: the items it was queued with are not
  necessarily the items it runs with. Nothing is lost or duplicated, but
  "one trigger batch, one run" no longer holds for processes that declare
  `match`.
- The run's read grants grow by one prefix; ISSUES I-90's bound is
  re-measured and becomes a length check.
- Late-arriving history is not reprocessed. A backfill verb is a separate
  decision.
- The S3-listing side door still works for copy-mode sources. It is not
  removed and not promised: `docs/processes.md` says the key layout is not
  a contract.

## Alternatives rejected

- **Document the key layout and keep listing** — cannot serve
  reference-mode sources, gives no item metadata, records nothing, and does
  nothing for cron runs or reference layers.
- **Everything in the revision, no source rows** — duplicates the
  collection permission check, the graph edge and the grant computation in
  the deploy path.
- **Extra inputs as `items` entries with a role** — existing code iterates
  `items` as work to do and would process a DEM as a trigger.
- **A read-only catalog endpoint for the run** — network to an in-cluster
  service (ADR 0013), no answer for remote bytes, nothing recorded.
- **Selecting at enqueue in the dispatcher** — the hot path, and stale by
  the time a coalesced or rate-deferred run starts.
- **Re-selecting on every attempt** — attempts of one run could disagree
  about their inputs, and the selection would disappear with the run
  prefix, against ADR 0016.
- **A shared cache under `assets/{collection}/`** — bytes there may only be
  deleted by `asset_gc` (ADR 0011); a cache would need a second exception.
- **Holding a whole run until every join is decided** — a broken
  counterpart stream starves the process.

## Draft invariants (take effect on acceptance)

- A run receives inputs beyond its triggering batch only through
  declarations in its revision, selected by the pipeline before the run
  starts and listed in its manifest; a run never queries the catalog.
- Every collection a revision selects from is attached to the process by a
  `process_sources` row; an `input` source never starts a run. The app
  checks this at deploy and the pipeline again at launch.
- A run's read access outside its own prefix is the canonical prefixes of
  its attached collections plus its process's input cache prefix — granted
  in the STS session policy, never by platform keys.
- The selection is frozen on the run row at first plan and is what every
  attempt, the manifest and lineage use.
- Extra inputs never appear in the manifest's `items`.
