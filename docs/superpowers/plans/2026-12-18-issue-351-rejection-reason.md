# #351 · A process run whose output items are rejected records why — Implementation Plan

**Tracking:** GitHub #351. Rules: `backend-invariants` (pipeline logging: data in `extra`, never user strings in the log), `new-test`. No migration, no contract fixture, no API route, no app change expected.

**Goal:** when finalize rejects an item a process wrote, the run row's `error` says which item, the reason code and the detail, for both the all-rejected (`dead`) and the partial (`succeeded`) case:

```
all 1 output items were rejected: invalid_item: G19_GLM_5min: 1 validation error for Item Value error, bbox is required if geometry is not null [...]
```

## Findings (verified on `main` at 8876461)

- **F1 · Where the detail is lost.** `ProcessRunRecorder.record()` (`services/pipeline/src/pipeline/finalize/process_run.py`) builds `rejected = [{collection_id, item_id, reason, detail}]`, then writes only a count into `error` and logs only the reason codes. Its comment says the details "stay in the ledger"; no column receives them.
- **F2 · The detail is already there.** `run_finalize` (`finalize/steps.py`) hands the recorder `outcome.result.rejected`, each a `RejectedItem(item_ref, reason, detail)`, for both resolver rejections (unreadable JSON, wrong collection, missing asset) and step rejections (`validate_item`, archived collection, GC mark, bytes). Nothing upstream needs to change.
- **F3 · What a detail looks like.** A validation detail is `str(pydantic.ValidationError)`: several lines, with a clipped `input_value=` and a documentation URL (about 250 characters for the issue's `bbox` case). Other details are one short sentence. Details and item ids are user-authored.
- **F4 · What push does.** `PushRecorder` joins the details with `"; "` into `staged_uploads.error`, unbounded (a push has exactly one item).
- **F5 · How the page shows it.** `RunRow` in `app/src/components/processes/ProcessDetailPage.tsx` renders `<p className="text-sm text-destructive break-words">{run.error}</p>`: the whole text, wrapped, no truncation. A newline would collapse to a space there, so the message is built as one line.
- **F6 · Nothing parses the text.** No code, fixture or alert matches on `output items were rejected`; two tests assert `status` and `"1 of 2" in error`. The count sentence is kept as the prefix, so they hold unchanged.

## Decisions

- **D1 · `error` text, no migration** (the triage note). `error = "<count sentence>: <entry>; <entry>; …"`, one line.
- **D2 · One entry** is `reason: item_id: detail`. A part that is empty is left out (an unreadable document has no id; its detail names the key). Whitespace runs in id and detail collapse to one space (F3, F5).
- **D3 · The bound.** At most `MAX_REJECTIONS_LISTED = 5` entries, each at most `MAX_REJECTION_ENTRY_CHARS = 360` characters (a longer one is cut and ends in `…`); further rejections are counted as a trailing `(+N more)`. The whole text is therefore under `MAX_RUN_ERROR_CHARS = 2000` whatever the run wrote, and a final cut to that constant is kept as a guard. The count sentence always carries the true totals.
- **D4 · Logging.** Unchanged: reason codes only. The comment is corrected to say the details go to the run row's `error` and nowhere else.
- **D5 · Not changed.** `validate_item`'s message (shared by polled ingest, push and process runs; tidying the pydantic text is a separate change), the extractor recorder (`finalize/extract_run.py`, whose per-file reasons already land on the ingest rows), `finish_run`, the app.

## Tasks

- [x] **1 · Tests first** (`services/pipeline/tests/test_process_finalize.py`):
  - through `run_finalize` with the real hooks: one item with a `geometry` and no `bbox` → run `dead`, `error` starts with `all 1 output items were rejected: invalid_item: i1:` and contains `bbox is required if geometry is not null`, on one line;
  - partial: one upserted, one rejected with a detail → `succeeded`, `error == "1 of 2 output items were rejected: missing_asset: i2: <detail>"`;
  - an entry without an id, and one without a detail;
  - the bound: 500 rejections with 10,000-character details → 5 entries, each ≤ 360 and ending `…`, `(+495 more)`, total ≤ 2000;
  - the log record carries no detail text.
- [x] **2 · `record()`**: a module-level `rejection_summary(rejected)` helper plus the three constants; append it to both count sentences; fix the comment and the class docstring.
- [x] **3 · App check**: confirm F5 holds for a 2,000-character one-line message (read the component; no change unless it truncates).
- [x] **4 · Docs**: `docs/processes.md` "A rejected item is simply not published" says the run's error line on the process page lists each rejected item with its reason, and gives the bound. `docs/FEATURES.md` M5-D row gains the same fact in a clause.
- [x] **5 · Gates**: `uv run pytest`, `uv run ruff check .` (from `services/pipeline`), `npm run verify` (repo root). Commit; no push.

## Lead-only

A live check on the stack: run a process that writes an item with `geometry` and no `bbox`, and read the run row on the process page.
