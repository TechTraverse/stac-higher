# #322: a run's manifest says where each file came from

Tracking: GitHub #322 (queue X, epic #3).

## Problem

A draft's asset hrefs are canonical (`/api/assets/{collection}/{item}/{file}`)
in copy and in reference mode. Five built-in adapters read the file's place at
its source from those hrefs: `noaa_hrrr` (cycle date), `naip` (state),
`noaa_mrms_qpe` (region, silently CONUS), `sentinel1` and `sentinel2` (the
`.SAFE` tree). Confirmed live on 2026-12-14: the HRRR run dies with
`no hrrr.YYYYMMDD/ segment in the draft's hrefs`.

The planner (`pipeline/process/inputs.py`) knows a reference-mode asset's
source URL and drops it. The ledger's `source_path` is relative to the
association's `config.source_path`, so copy mode needs the two joined.

## Design

- Manifest assets gain an optional `source`: where the file sits at its
  source. Reference mode: the ledger's `source_href` (a URL). Copy mode: `/`
  plus the full source path (`source_fetch_path(config.source_path,
  ledger.source_path)`); the leading slash lets one path pattern
  (`/va/2021/`) match both forms. Absent when the ledger has no row for the
  file (manual items, absolute-href assets).
- Additive: `MANIFEST_VERSION` stays 1; a process that ignores the field is
  unaffected. No migration.
- Runtime: the runner hands each adapter a copy of the draft whose asset
  hrefs are replaced by the manifest's `source` where one exists
  (`located_draft`). The merge and the finalize gate keep the real draft, so
  canonical hrefs still reach the catalog. Adapter signatures do not change.

## Tasks

1. **Ledger lookup.** `ProcessRepo.source_locations(collection_id, item_id)
   -> dict[filename, str]` (abstract, Postgres, fake). Latest version per
   filename; `source_href` when set and not removed, else the joined path.
2. **Planner.** `plan_inputs(..., sources=...)`; `InputAsset.source`, left out
   of the manifest when `None`. `runner.py` loads it beside `source_hrefs`.
3. **Fixtures.** `process-extract-manifest.json`: `given.sources`, `source` on
   the expected asset. New golden case for a copy-mode draft in the same
   file. `process-input-manifest.json` only if its expected output changes.
4. **Runtime.** `located_draft` in `stac_higher_stactools/runner.py`, used by
   `process_entry`. Correct the adapter docstrings and the `rebuild_tree`
   error text (it tells the operator to use reference mode, which never
   helped).
5. **Tests.** Adapter tests build canonical drafts plus manifest sources and
   go through `located_draft`; cases for both source forms on HRRR, NAIP and
   MRMS; a planner test for copy mode and for an asset with no ledger row.
6. **Docs.** `docs/processes.md`: the `source` field in the manifest section
   and the built-in extractor notes.

## Gates

`npm run verify`; `uv run --all-extras pytest` and `uv run ruff check .` in
`services/pipeline`.

## Lead-only, after merge

Rebuild the pipeline and stactools runtime images; re-run gate B `noaa-hrrr`
on the public bucket and record it on #9. #323 (ids repeat across days) is
separate.
