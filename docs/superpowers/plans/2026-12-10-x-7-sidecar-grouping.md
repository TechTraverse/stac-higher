# X-7 · Sidecar-aware `shared_basename` grouping — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

Issue: #45.

**Goal:** Under `grouping.rule: shared_basename`, a file whose name is a
settled sibling's **full** filename plus a known sidecar suffix
(`x.grib2` + `x.grib2.idx`, `x.tif` + `x.tif.aux.xml`, `x.grib2` +
`x.grib2.sha256`) joins that sibling's product, and the product's item id
stays the primary's stem (`x`). The built-in `stactools-noaa-hrrr`
extractor then receives the GRIB2 and its `.idx` in one draft.

**Architecture:** One change in `pipeline/ingest/group.py`. A module
constant `SIDECAR_SUFFIXES = (".idx", ".aux.xml", ".sha256", ".md5")`; a
helper `_owner(name, siblings)` that, while `name` ends in a listed suffix
(case-insensitive) **and** the name without it is a settled file in the
same directory, walks to that file (so `x.grib2.idx.sha256` →
`x.grib2.idx` → `x.grib2`). `_group_shared_basename` keys each file by
`(directory, _stem(owner))` instead of `(directory, _stem(name))`, and
emits each group with its non-sidecar members first (settled order kept)
and appended sidecars after them. The `none` rule, `_stem`, the timeout
window, `on_timeout`, the item-id sanitiser and every other stage are
untouched. No enum value, no config shape, no app change, no contract
fixture.

**Tech Stack:** Python 3.12 stdlib (`posixpath`), pytest (`asyncio_mode =
"auto"`), the in-memory `FakeIngestRepo` in `tests/_ingest_fake.py`.

**Spec:** `docs/superpowers/specs/2026-09-04-stactools-extractor-library-design.md`
§10 (live gate B), §14 (`noaa-hrrr` is `supports: grouped`). Gate B record:
the 2026-09-22 comment on #9.

## Global Constraints

- **Worktree:** `.claude/worktrees/issue-45-sidecar-grouping`, branch
  `fix/issue-45-sidecar-grouping`, cut from `origin/main` at `c4d5bbc`.
  Pipeline-only; no `npm install` needed.
- **Scope:** `services/pipeline/src/pipeline/ingest/group.py`,
  `services/pipeline/tests/test_ingest_group.py`, `docs/processes.md`,
  and the one GROUP bullet in `services/pipeline/README.md` (it describes
  the rule this plan changes). Nothing under `app/`, `packages/` or
  `tests/contract-fixtures/` changes, so `npm run verify` is **not** a gate
  for this slice. If an implementer finds a reason to touch any of those,
  STOP and report: it means the enum decision below is wrong.
- **Gates:** `uv run pytest -q` and `uv run ruff check .` from
  `services/pipeline/`. Teammates never run e2e, the dev server, or
  Docker, and never push.
- **Settled values:** `SIDECAR_SUFFIXES = (".idx", ".aux.xml", ".sha256",
  ".md5")` — lowercase, matched case-insensitively, no entry a suffix of
  another. `.done` is deliberately **not** in it (see D3). Pairing is
  same-directory only, exactly like the existing key.
- **Structured logging:** no new log lines are needed. If one is added,
  data goes in `extra={...}`, the message stays constant.
- Commit messages end with:
  ```
  Co-Authored-By: Claude <MODEL> <noreply@anthropic.com>
  ```

## Decisions settled by this plan (verified on `main` at `c4d5bbc`)

**D1 · Make `shared_basename` sidecar-aware; no new enum value.** The
grouping enum lives in `app/src/lib/associations/schemas.ts`
(`z.enum(["none", "shared_basename"])`) and
`services/pipeline/src/pipeline/ingest/config.py` (`GROUPING_RULES`), with
`tests/contract-fixtures/ingest-config.json` exercising it. A new value
would need both sides, a fixture case, the Ingest form's `<Select>`, and
`builtinSupportsGrouping` (which maps `grouped` ⇔ `shared_basename`,
ISSUES I-111). It is only warranted if sidecar-awareness regrouped
files that an existing association relies on keeping apart. It does not:
the only files that move are `A` + `A<sidecar suffix>` in one directory, both
settled. Before this change such a sidecar became its own item: a
GRIB index, a GDAL PAM file or a checksum with the wrong id. Nobody can rely on
that as a separate product. Every in-repo association (GOES seed,
cube seed, loadgen, the e2e `goes-loop` spec) uses `rule: none`, which this
plan does not touch.

**D2 · Sibling-aware, not blind suffix stripping.** The issue's sketch
("strip a known sidecar suffix, then `splitext`") breaks three cases that
work today or should keep their id:
1. Delivery writes `{item_id}.done` and `{item_id}.json`
   (`delivery/payload.py`). With a dotted item id such as
   `hrrr.t04z.wrfsfcf00`, `hrrr.t04z.wrfsfcf00.done` already shares the
   GRIB2's stem `hrrr.t04z.wrfsfcf00`. Blind stripping of `.done` gives
   `hrrr.t04z.wrfsfcf00` → `splitext` → `hrrr.t04z`, so the product would split.
2. A primary that really is named `run.v2.idx` would become stem `run` and
   be pulled into `run.tif`'s product.
3. An orphan `y.grib2.idx` would take id `y` (see D4 for why that is
   harmful).

The sibling-aware rule treats `A<suffix>` as a sidecar **only if `A` itself
is a settled file in the same directory**. Otherwise the file keeps
exactly the key it has today. So grouping changes only when the real primary
is present, which is the bug.

**D3 · The suffix list matches what delivery writes, minus `.done`.**
Delivery writes `{filename}.{md5|sha256}` beside each asset
(`checksum_payload`, `CHECKSUMS = ("md5", "sha256")` in
`delivery/config.py`). That is the same "append to the full filename" shape, so
both are listed, and a test pins `{".md5", ".sha256"} ⊆ SIDECAR_SUFFIXES`
against `CHECKSUMS` so a new checksum algorithm cannot drift silently.
`{item_id}.done` and `{item_id}.json` are **item-id** named, not
filename named. They already group by stem today, and listing `.done` would
only invite case 1 of D2. `.idx` (GRIB2 index) and `.aux.xml` (GDAL PAM)
come from the issue. `.ovr`/`.msk` (GDAL external overviews/masks) are the
same shape but out of scope here (open question Q3).

**D4 · An orphan sidecar keeps today's id.** `y.grib2.idx` with no
`y.grib2` beside it stays a group of one with id `y.grib2` (its own
`_stem`, unchanged from before X-7). Reasons:
- **No id change.** A sidecar that arrives alone, before or after this change,
  gets the same id. A file re-ingested alone (new bytes,
  `discover.py` re-ingest branch) therefore lands on the same item as
  before.
- **No overwrite of the real product.** ITEMIZE upserts
  (`itemize.py`: `writer.upsert_items`, a full replace). If the orphan took
  `y`, a sidecar that settles after `y.grib2`'s group was already emitted,
  or an `.idx` re-ingested on its own, would replace the complete item `y`
  with an index-only item and drop its data asset. A separate stray item is
  the smaller harm, and it is what happens today.

**D5 · Primary first in emitted groups, only when a sidecar joined.**
`extract._primary()` picks the first raster-extension member, else
`members[0]`. `.grib2` is not in `RASTER_EXTS`, and `list_ledger_by_status`
orders by `created_at`, so an `.idx` that settled first would become the
draft's `data` asset. GROUP's member order flows unchanged through the
FETCH job's `source_paths` into ITEMIZE (`itemize.py` re-reads
`source_paths` in order). The plan therefore emits non-sidecar members first,
keeping their relative order, then appended sidecars. A group with no
appended sidecar keeps its exact current order
(`test_groups_without_appended_sidecars_keep_their_member_order`), so the
ISSUES I-30 behaviour of `x.nc` + `x.xml` is untouched.

**D6 · What changes for existing data.**
- `rule: none`: nothing.
- `rule: shared_basename`, no file named `<settled sibling><listed
  suffix>`: same key, same id, same member order.
- `rule: shared_basename` with `A` and `A<suffix>` settled together: the
  sidecar now joins `stem(A)` instead of forming item `stem(A<suffix>)`.
  GROUP recomputes ids on every pass, and FETCH writes GROUP's id to the
  ledger over the id DISCOVER carried. Already-catalogued items
  therefore change only if both files are re-ingested (new bytes) together.
  Then the new item `stem(A)` gains the sidecar asset, and the old stray item
  `stem(A<suffix>)` stays in the catalog, because nothing deletes it. No
  in-repo or seeded association is affected (all `rule: none`). The
  2026-09-22 HRRR gate association failed and was removed, so it left no
  items. No item id that existed before can change to a different id
  for the same file arriving alone.

**Pre-existing limitation, unchanged:** a member that settles after its
group was emitted becomes a product of its own (for a plain `scene.xml` that
means the `scene` id and an upsert over the full item; for an appended sidecar, per
D4, a stray item). `timeout_seconds` is the operator's lever.
`docs/processes.md` says so (Task 3).

---

### Task 0: Precondition

- [ ] In the worktree: `grep -n "return posixpath.splitext(posixpath.basename(relpath))\[0\]" services/pipeline/src/pipeline/ingest/group.py`
  matches, and `grep -n "key = (posixpath.dirname(entry.source_path), _stem(entry.source_path))" services/pipeline/src/pipeline/ingest/group.py`
  matches. If either does not, `group.py` moved since `c4d5bbc`: STOP and
  report.

### Task 1: Failing tests

**Files:**
- Modify: `services/pipeline/tests/test_ingest_group.py` (imports + append)

- [ ] **Step 1: Imports.** Replace the module's import block with:

```python
from __future__ import annotations

import datetime as dt

from _ingest_fake import EPOCH, FakeIngestRepo
from pipeline.delivery.config import CHECKSUMS
from pipeline.ingest.config import parse_ingest_config
from pipeline.ingest.group import SIDECAR_SUFFIXES, group_stage
```

- [ ] **Step 2: Append helpers and tests** (after
  `test_reference_mode_forms_groups_like_copy`):

```python
# --- X-7 (#45): sidecars that append to the primary's full filename ---------

LATE = EPOCH + dt.timedelta(seconds=600)


def _shared(timeout_seconds: int = 60, on_timeout: str = "ingest_partial"):
    return parse_ingest_config(
        {
            "source_path": "in",
            "grouping": {
                "rule": "shared_basename",
                "timeout_seconds": timeout_seconds,
                "on_timeout": on_timeout,
            },
        }
    )


def _groups(result) -> dict[str, list[str]]:
    """item id -> member source paths, in the order GROUP emitted them."""
    return {g.item_id: [m.source_path for m in g.members] for g in result.ready}


async def test_shared_basename_pairs_a_file_with_its_appended_sidecar():
    repo = FakeIngestRepo()
    for path in ("x.grib2", "x.grib2.idx", "y.grib2.idx"):
        await _settle(repo, path)
    result = await group_stage(repo, "assoc1", _shared(), LATE)
    assert _groups(result) == {
        "x": ["x.grib2", "x.grib2.idx"],
        # an orphan sidecar keeps the id it had before sidecars were known
        "y.grib2": ["y.grib2.idx"],
    }


async def test_shared_basename_groups_the_hrrr_pair_under_the_grib2_stem():
    repo = FakeIngestRepo()
    prefix = "hrrr.20260922/conus/"
    await _settle(repo, prefix + "hrrr.t04z.wrfsfcf00.grib2.idx", settled_at=EPOCH)
    await _settle(
        repo, prefix + "hrrr.t04z.wrfsfcf00.grib2", settled_at=EPOCH + dt.timedelta(seconds=5)
    )
    result = await group_stage(repo, "assoc1", _shared(), LATE)
    assert _groups(result) == {
        "hrrr.t04z.wrfsfcf00": [
            prefix + "hrrr.t04z.wrfsfcf00.grib2",  # primary first, though it settled second
            prefix + "hrrr.t04z.wrfsfcf00.grib2.idx",
        ]
    }


async def test_a_sidecar_and_its_late_primary_share_one_collection_window():
    repo = FakeIngestRepo()
    await _settle(repo, "x.grib2.idx", settled_at=EPOCH)
    await _settle(repo, "x.grib2", settled_at=EPOCH + dt.timedelta(seconds=50))
    cfg = _shared(timeout_seconds=120)
    pending = await group_stage(repo, "assoc1", cfg, EPOCH + dt.timedelta(seconds=100))
    assert (pending.ready, pending.waiting) == ([], 1)  # one product waiting, not two
    # the window runs from the earliest member (the sidecar, at EPOCH)
    result = await group_stage(repo, "assoc1", cfg, EPOCH + dt.timedelta(seconds=130))
    assert _groups(result) == {"x": ["x.grib2", "x.grib2.idx"]}


async def test_gdal_aux_xml_joins_its_raster_beside_a_plain_sidecar():
    repo = FakeIngestRepo()
    for path in ("scene.tif", "scene.tif.aux.xml", "scene.xml"):
        await _settle(repo, path)
    result = await group_stage(repo, "assoc1", _shared(), LATE)
    # non-sidecar members keep their settled order; appended sidecars follow
    assert _groups(result) == {"scene": ["scene.tif", "scene.xml", "scene.tif.aux.xml"]}


async def test_sidecar_suffixes_match_case_insensitively():
    repo = FakeIngestRepo()
    await _settle(repo, "SCENE.TIF")
    await _settle(repo, "SCENE.TIF.AUX.XML")
    result = await group_stage(repo, "assoc1", _shared(), LATE)
    assert _groups(result) == {"SCENE": ["SCENE.TIF", "SCENE.TIF.AUX.XML"]}


async def test_a_primary_whose_own_name_ends_in_a_sidecar_suffix():
    repo = FakeIngestRepo()
    await _settle(repo, "catalog.idx")  # a primary: no file named `catalog` beside it
    await _settle(repo, "catalog.idx.sha256")  # ...with its own checksum sidecar
    await _settle(repo, "run.v2.idx")  # blind stripping would make this stem `run`
    await _settle(repo, "run.tif")
    result = await group_stage(repo, "assoc1", _shared(), LATE)
    assert _groups(result) == {
        "catalog": ["catalog.idx", "catalog.idx.sha256"],
        "run.v2": ["run.v2.idx"],  # not pulled into `run`: there is no file named `run.v2`
        "run": ["run.tif"],
    }


async def test_a_delivered_product_with_a_dotted_item_id_stays_one_group():
    """What delivery writes beside an item (delivery/payload.py): a checksum
    per asset file (`{filename}.sha256`), `{item_id}.json`, `{item_id}.done`."""
    repo = FakeIngestRepo()
    stem = "out/hrrr.t04z.wrfsfcf00"
    names = [
        f"{stem}.grib2",
        f"{stem}.grib2.idx",
        f"{stem}.grib2.sha256",
        f"{stem}.grib2.idx.sha256",
        f"{stem}.json",
        f"{stem}.done",
    ]
    for path in names:
        await _settle(repo, path)
    result = await group_stage(repo, "assoc1", _shared(), LATE)
    assert len(result.ready) == 1
    group = result.ready[0]
    assert group.item_id == "hrrr.t04z.wrfsfcf00"
    assert sorted(m.source_path for m in group.members) == sorted(names)


async def test_a_sidecar_pairs_only_within_its_own_directory():
    repo = FakeIngestRepo()
    await _settle(repo, "a/x.grib2")
    await _settle(repo, "b/x.grib2.idx")
    result = await group_stage(repo, "assoc1", _shared(), LATE)
    assert _groups(result) == {"x": ["a/x.grib2"], "x.grib2": ["b/x.grib2.idx"]}


async def test_groups_without_appended_sidecars_keep_their_member_order():
    repo = FakeIngestRepo()
    await _settle(repo, "x.xml", settled_at=EPOCH)
    await _settle(repo, "x.nc", settled_at=EPOCH + dt.timedelta(seconds=5))
    result = await group_stage(repo, "assoc1", _shared(), LATE)
    assert _groups(result) == {"x": ["x.xml", "x.nc"]}  # same grouping, id and order as before


async def test_none_rule_is_not_sidecar_aware():
    repo = FakeIngestRepo()
    await _settle(repo, "x.grib2")
    await _settle(repo, "x.grib2.idx")
    cfg = parse_ingest_config({"source_path": "in", "grouping": {"rule": "none"}})
    result = await group_stage(repo, "assoc1", cfg, EPOCH)
    assert _groups(result) == {"x": ["x.grib2"], "x.grib2": ["x.grib2.idx"]}


async def test_discard_drops_a_paired_product_as_one_group():
    repo = FakeIngestRepo()
    grib = await _settle(repo, "x.grib2")
    idx = await _settle(repo, "x.grib2.idx")
    result = await group_stage(repo, "assoc1", _shared(on_timeout="discard"), LATE)
    assert (result.ready, result.discarded) == ([], 1)
    assert repo.rows[grib].status == repo.rows[idx].status == "failed"


def test_sidecar_suffixes_cover_delivery_checksums_and_are_unambiguous():
    assert {f".{algo}" for algo in CHECKSUMS} <= set(SIDECAR_SUFFIXES)
    assert ".done" not in SIDECAR_SUFFIXES  # `{item_id}.done` already shares the item stem
    for suffix in SIDECAR_SUFFIXES:
        assert suffix.startswith(".") and suffix == suffix.lower()
        assert not any(other != suffix and suffix.endswith(other) for other in SIDECAR_SUFFIXES)
```

- [ ] **Step 3: Run to verify they fail.** From `services/pipeline/`:
  `uv run pytest -q tests/test_ingest_group.py`. Expected: collection
  error, `ImportError: cannot import name 'SIDECAR_SUFFIXES'`. To see the
  behavioural failures too, temporarily drop `SIDECAR_SUFFIXES` from the
  import and comment out the last test. The pair, HRRR, window, aux.xml,
  case, primary-suffix, delivered-product and discard tests then fail. The
  directory, member-order and `none` tests already pass: they are
  regression guards for D2/D5/D6. Restore the import before Task 2.

### Task 2: Implement

**Files:**
- Modify: `services/pipeline/src/pipeline/ingest/group.py`

- [ ] **Step 1: Module docstring.** Replace the `shared_basename` bullet with:

```python
* ``rule = "shared_basename"`` — files sharing a basename stem in the same
  directory form one product (e.g. ``scene.tif`` + ``scene.xml`` sidecar). A
  file whose name is a settled sibling's FULL name plus a known sidecar
  suffix joins that sibling's product too (``x.grib2`` + ``x.grib2.idx``,
  ``x.tif`` + ``x.tif.aux.xml``, delivery's ``x.tif.sha256``); the item id
  stays the primary's stem. There
  is no manifest telling us a group is "complete", so a group waits
  ``timeout_seconds`` from when its earliest member settled — giving late
  siblings time to arrive — then is emitted (``on_timeout: ingest_partial``) or
  dropped (``on_timeout: discard`` → members marked ``failed``).
```

- [ ] **Step 2: Constant and helpers.** Insert directly after `_stem`:

```python
#: Suffixes a sidecar APPENDS to its primary's full filename: the GRIB2 index
#: (``x.grib2.idx``), GDAL PAM (``x.tif.aux.xml``) and the checksum files
#: delivery writes beside each asset (``{filename}.sha256`` / ``.md5``,
#: ``delivery/payload.py``). Lowercase, matched case-insensitively; no entry
#: is a suffix of another, so at most one matches a name. ``.done`` is not
#: here on purpose: delivery names it ``{item_id}.done``, which already
#: shares the item's stem.
SIDECAR_SUFFIXES: tuple[str, ...] = (".idx", ".aux.xml", ".sha256", ".md5")


def _strip_sidecar_suffix(name: str) -> str | None:
    lowered = name.lower()
    for suffix in SIDECAR_SUFFIXES:
        if lowered.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)]
    return None


def _owner(name: str, siblings: set[str]) -> str:
    """The basename whose stem keys ``name``'s group: ``name`` itself, unless
    it is a settled sibling's full name plus a sidecar suffix — then that
    sibling's owner (``x.grib2.idx.sha256`` → ``x.grib2.idx`` → ``x.grib2``).

    Sibling-aware on purpose: a lone ``y.grib2.idx``, or a primary that is
    really named ``run.v2.idx``, keeps exactly the key (and item id) it had
    before sidecars were known."""
    while (base := _strip_sidecar_suffix(name)) is not None and base in siblings:
        name = base
    return name
```

- [ ] **Step 3: `_group_shared_basename`.** Replace the bucket-building loop
  and the final `result.ready.append(...)` line; everything between them
  (the age check, the `discard` branch and its log line) is unchanged:

```python
async def _group_shared_basename(
    repo: IngestRepo,
    association_id: str,
    config: IngestConfig,
    settled: list[LedgerEntry],
    now: dt.datetime,
) -> GroupResult:
    siblings: dict[str, set[str]] = {}
    for entry in settled:
        directory, name = posixpath.split(entry.source_path)
        siblings.setdefault(directory, set()).add(name)

    buckets: dict[tuple[str, str], list[LedgerEntry]] = {}
    appended: set[str] = set()  # source paths that joined another file's group
    for entry in settled:
        directory, name = posixpath.split(entry.source_path)
        owner = _owner(name, siblings[directory])
        if owner != name:
            appended.add(entry.source_path)
        buckets.setdefault((directory, _stem(owner)), []).append(entry)

    result = GroupResult()
    timeout = config.grouping.timeout_seconds
    for (_, stem), members in buckets.items():
        earliest = min(
            (m.updated_at for m in members if m.updated_at is not None),
            default=now,
        )
        age = (now - earliest).total_seconds()
        if age < timeout:
            # still within the collection window — let more siblings settle.
            result.waiting += 1
            continue
        if config.grouping.on_timeout == "discard":
            for member in members:
                await repo.set_ledger_fields(member.id, status=STATUS_FAILED)
            result.discarded += 1
            logger.info(
                "ingest group: discarded incomplete group at timeout",
                extra={"association_id": association_id, "stem": stem},
            )
            continue
        # Appended sidecars go last: `extract._primary()` falls back to the
        # first member when none is a raster (a GRIB2, a NetCDF), and an
        # index or checksum must never be that. Groups without one keep
        # their settled order exactly.
        ordered = [m for m in members if m.source_path not in appended] + [
            m for m in members if m.source_path in appended
        ]
        result.ready.append(ReadyGroup(item_id=_safe_item_id(stem), members=ordered))
    return result
```

  (`posixpath.split(p)` is `(dirname(p), basename(p))`, so the directory
  half of the key is the same string the old code produced.)

- [ ] **Step 4: Run the tests.** `uv run pytest -q tests/test_ingest_group.py`:
  all pass, the five pre-existing tests included. Then `uv run pytest -q`
  (full suite) and `uv run ruff check .`. Both must be clean.

- [ ] **Step 5: Commit.** `git add services/pipeline/src/pipeline/ingest/group.py services/pipeline/tests/test_ingest_group.py`
  then commit `#45: shared_basename pairs a file with the sidecar appended to its full name`.

### Task 3: Docs

**Files:**
- Modify: `docs/processes.md` ("Built-in extractors", after the paragraph
  ending "…(still a 409 while an association names it).")
- Modify: `services/pipeline/README.md` (the **GROUP** bullet)

- [ ] **Step 1: `docs/processes.md`.** Insert this paragraph after the one
  ending `(still a 409 while an association names it).` and before
  `A minimal extractor:`:

```markdown
**Grouped packages and their sidecars.** A `grouped` package receives
every file of one product in one draft, so its association needs
`shared_basename` and an include glob that matches all of them. HRRR
(`stactools-noaa-hrrr`) needs the GRIB2 and its index: include
`**/hrrr.t04z.wrfsfcf00.grib2*` (or a wider `**/hrrr.*.wrfsfcf*.grib2*`),
grouping `shared_basename`. `shared_basename` groups files that share a
stem (`scene.tif` + `scene.xml`) and, since X-7, a file whose name is
another settled file's full name plus `.idx`, `.aux.xml`, `.sha256` or
`.md5` (`x.grib2.idx`, `x.tif.aux.xml`, and the checksum files delivery
writes). The item id is the primary's stem: `hrrr.t04z.wrfsfcf00` for the
pair above. A sidecar with no primary beside it stays an item of its own,
named as before (`y.grib2.idx` → `y.grib2`). A file that settles after its
product was emitted also becomes an item of its own, so set
`timeout_seconds` above the gap between the files' arrival (gate B used
60 s for HRRR).
```

- [ ] **Step 2: `services/pipeline/README.md`.** Replace the GROUP bullet with:

```markdown
- **GROUP** (`ingest/group.py`) — `grouping.rule: none` itemizes each settled
  file immediately as its own item; `shared_basename` waits for sibling files
  sharing a basename, plus sidecars named `<sibling's full name>.idx|.aux.xml|.sha256|.md5`
  (`SIDECAR_SUFFIXES`), up to `timeout_seconds`, then applies `on_timeout`
  (`ingest_partial` | `discard`). Appended sidecars are listed after the
  primary.
```

- [ ] **Step 3: Commit.** `git add docs/processes.md services/pipeline/README.md`,
  commit `#45: document sidecar grouping and which grouping HRRR needs`.

### Task 4: Gates

- [ ] From `services/pipeline/`: `uv run pytest -q` and
  `uv run ruff check .`. Both are clean. Paste the pass counts into the PR
  body.
- [ ] `git diff --stat origin/main...HEAD` lists only `group.py`,
  `test_ingest_group.py`, `docs/processes.md`,
  `services/pipeline/README.md` and this plan. Nothing under `app/`,
  `packages/` or `tests/contract-fixtures/`, so `npm run verify` is not
  required. If anything there changed, run `npm run verify` from the
  worktree root and explain why in the PR body.
- [ ] PR body (lead pushes and opens it): `Closes #45` (or `Refs #45`, per
  Q1), the gates run, "lead-only: gate B `noaa-hrrr` re-run (Task 5)", and
  the D4 orphan-id choice called out as a deliberate deviation from the
  issue's "strip then `splitext`" sketch.

### Task 5: Lead-only — gate B `noaa-hrrr` re-run (Docker + internet)

Singletons: the Docker stack and the standing demo belong to the lead.
Run this only after this branch's pipeline change is in the running image.

- [ ] **Step 1: Image.** `docker compose build pipeline && docker compose up -d pipeline`
  (repo root). Confirm `stac-higher-process-runtime-stactools:local` exists
  (`docker image ls`). If it does not, build it from
  `services/process-runtime/docker-bake.hcl` as on 2026-09-22.
- [ ] **Step 2: Set up, as on 2026-09-22 (#9):** an anonymous S3 connection
  to `noaa-hrrr-bdp-pds`, a scratch collection (`x5-hrrr`), and a re-pick of
  built-in **`stactools-noaa-hrrr`** through the picker (`POST
  /api/processes/builtin`, which recreates the soft-deleted process). Then
  an ingest association with: `source_path: hrrr.<YYYYMMDD>/conus/` (a
  recent cycle), include `**/hrrr.t04z.wrfsfcf00.grib2*`, `storage_mode:
  reference`, `grouping: { rule: shared_basename, timeout_seconds: 60 }`,
  `metadata.strategy: extractor` with that process.
- [ ] **Step 3: Observe.** The two ledger rows share one `item_id`
  `hrrr.t04z.wrfsfcf00`. The run log shows `1 draft(s) via
  stactools-noaa-hrrr==1.0.1` (it was `2 draft(s)` on 2026-09-22). Pass bar
  (spec §10, issue AC): an item lands with `forecast:*` and `cube:*`
  fields. Record seconds, fields produced and dropped assets.
- [ ] **Step 4: Expect a possible next failure (see Q2).** If the run fails
  with `AdapterInputError: no hrrr.YYYYMMDD/ segment in the draft's hrefs to
  date the cycle`, grouping is fixed: one draft now carries both files. The
  adapter is now failing on draft hrefs instead. Record that on #9 as the
  new HRRR blocker, open the follow-up issue (X queue), and apply the lead's
  Q1 ruling on whether #45 closes.
- [ ] **Step 5: Record and clean up.** Add a row to #9's gate B table (a new
  comment: package, file, seconds, fields produced, dropped assets). Remove the
  scratch collection, connection and association, soft-delete the built-in
  process, and resolve any `process_failed` alert, as on 2026-09-22.

## Open questions for the lead

- **Q1 · What closes #45.** The issue's second acceptance criterion (gate B
  lands an HRRR item) may be blocked by Q2, which grouping cannot fix.
  Options: (a) close #45 on grouping evidence: unit tests, plus a live log
  showing one draft carrying both files. Q2 becomes its own issue, and #9 stays
  open for it. (b) Keep #45 open until Q2 lands. The plan writes the PR body
  for either.
- **Q2 · HRRR cannot date its cycle from a live draft (likely, unverified
  live).** `noaa_hrrr.parse_parameters` reads `hrrr.YYYYMMDD/` from
  `hrefs_of(draft)`. But a live extractor draft's asset hrefs are canonical
  `/api/assets/{collection}/{item_id}/{filename}` in **both** storage modes:
  - `extract.build_extractor_draft` → `build_assets` → `asset_href`;
  - `tests/contract-fixtures/process-extract-manifest.json`: "the manifest
    keeps the catalog href for provenance";
  - the runtime passes `manifest_entry["item"]` straight to the adapter
    (`runner.py`).

  The adapter's own unit test pins the refusal for exactly that href
  (`test_stactools_adapters.py`: `parse_parameters(…, ["/api/assets/c/i/x.grib2"])`
  raises). The adapter tests pass because `_draft()` builds drafts with an
  archive URL. NAIP (`/<state>/<year>/` segment) has the same dependency.
  MRMS silently falls back to `CONUS` for its AOI. The fix needs a cross-runtime
  shape (e.g. the ledger's `source_path`/`source_href` carried into the
  extract manifest entry), so it needs a contract fixture and is outside #45.
- **Q3 · HRRR item ids repeat across cycles.** The item id is the
  basename stem, and HRRR basenames carry no date
  (`hrrr.20260922/conus/hrrr.t04z.wrfsfcf00.grib2` and
  `hrrr.20260923/conus/…` both give `hrrr.t04z.wrfsfcf00`). A standing HRRR
  association would upsert yesterday's item with today's, and the extractor
  merge keeps the draft's id. That is harmless for a one-granule gate and outside
  #45. It wants an id template or a path-derived id, a config-shape change.
- **Q4 · Suffix list breadth.** `.ovr` and `.msk` (GDAL external
  overviews/masks) have the same "append to the full filename" shape. With
  the sibling-aware rule, adding them is low-risk. They are left out because
  nothing asked for them.
- **Q5 · ISSUES.md.** Should the pre-existing "a member that settles after
  its group was emitted becomes its own item (or upserts over the full item
  when it shares the stem)" limitation get a `docs/ISSUES.md` entry? This
  plan only documents it for operators in `docs/processes.md`.
