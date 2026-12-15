# Item id from path (X-9)

Tracking: #323

## Problem

GROUP names an item after the primary file's stem. HRRR paths carry the date
only in a directory (`hrrr.20261214/conus/hrrr.t12z.wrfsfcf00.grib2`), so the
same cycle on two days gets one id and ITEMIZE replaces the earlier item.

## Design

One opt-in ingest-config setting, `grouping.item_id`: `"stem"` (default, today's
behaviour) or `"path"`. Under `"path"` the id is the ledger `source_path`
(relative to the association's source path) with its directory kept:
directory segments plus the stem, `/` replaced by `_`. A file directly in the
source directory keeps its stem id. A leading `./` or `/` is stripped; the id
is never empty. For `shared_basename` the id is the bucket's directory plus
the owner's stem, so sidecars never change it.

No migration: the ledger already stores `item_id` and re-ingest, FETCH and
delivery read it back rather than recomputing it.

## Steps

1. Pipeline tests (both grouping rules, `.idx` sidecar, stem/absent unchanged,
   edge cases), then `group.py` and the `Grouping` dataclass in `config.py`.
2. Contract: Zod `groupingSchema`, `ingest-config.json` defaults and cases,
   both fixture consumers.
3. Form: "Item id from" select beside Grouping in `IngestFormDialog.tsx`,
   round-tripped, unit test.
4. Docs: `docs/processes.md` (Built-in extractors) and `docs/FEATURES.md`.
5. Gates: `npm run verify`, `uv run --all-extras pytest`, `uv run ruff check .`.
