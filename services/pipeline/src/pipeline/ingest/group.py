"""GROUP stage: settled files → product groups (ROADMAP §6.1, §5.1 grouping).

Reads the association's ``settled`` ledger rows and forms product groups, one per
STAC item:

* ``rule = "none"`` — one file per product (the common raster case). Each settled
  file is its own group, ready immediately; the item id is the filename stem.
* ``rule = "shared_basename"`` — files sharing a basename stem in the same
  directory form one product (e.g. ``scene.tif`` + ``scene.xml`` sidecar). A
  file whose name is a settled sibling's FULL name plus a known sidecar
  suffix joins that sibling's product too (``x.grib2`` + ``x.grib2.idx``,
  ``x.tif`` + ``x.tif.aux.xml``, delivery's ``x.tif.sha256``); the item id
  stays the primary's stem (or, with ``grouping.item_id = "path"``, its
  directory + stem; see ``_item_id``). There
  is no manifest telling us a group is "complete", so a group waits
  ``timeout_seconds`` from when its earliest member settled — giving late
  siblings time to arrive — then is emitted (``on_timeout: ingest_partial``) or
  dropped (``on_timeout: discard`` → members marked ``failed``).

GROUP does not mutate emitted members' status; FETCH flips ``settled → fetching``.
Re-running GROUP before FETCH re-emits the same groups, which FETCH handles
idempotently.
"""

from __future__ import annotations

import datetime as dt
import logging
import posixpath
from dataclasses import dataclass, field

from pipeline.ingest.config import IngestConfig
from pipeline.ingest.repo import (
    STATUS_FAILED,
    STATUS_SETTLED,
    IngestRepo,
    LedgerEntry,
)

logger = logging.getLogger(__name__)


@dataclass
class ReadyGroup:
    """A product ready for FETCH: an item id and its settled source files."""

    item_id: str
    members: list[LedgerEntry]


@dataclass
class GroupResult:
    ready: list[ReadyGroup] = field(default_factory=list)
    waiting: int = 0
    discarded: int = 0


def _stem(relpath: str) -> str:
    return posixpath.splitext(posixpath.basename(relpath))[0]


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


def _safe_item_id(name: str) -> str:
    """A filesystem/URL-safe single-segment item id (no separators/traversal)."""
    cleaned = name.strip().replace("/", "_").replace("\\", "_")
    if cleaned in ("", ".", ".."):
        return "item"
    return cleaned


def _item_id(directory: str, stem: str, mode: str) -> str:
    """The item id for a product at ``directory`` (relative to the association's
    source path) whose primary has ``stem``. ``stem`` mode is the filename stem
    alone; ``path`` keeps the directory segments too (``d1/conus/x`` →
    ``d1_conus_x``) so a name repeated under dated directories stays distinct.
    A top-level file gets the same id in both modes."""
    if mode == "path":
        segments = [seg for seg in directory.replace("\\", "/").split("/") if seg not in ("", ".")]
        stem = "/".join([*segments, stem])
    return _safe_item_id(stem)


async def group_stage(
    repo: IngestRepo,
    association_id: str,
    config: IngestConfig,
    now: dt.datetime,
) -> GroupResult:
    """Form ready product groups from the association's settled files."""
    settled = await repo.list_ledger_by_status(association_id, STATUS_SETTLED)
    if config.grouping.rule == "shared_basename":
        return await _group_shared_basename(repo, association_id, config, settled, now)
    return _group_none(settled, config.grouping.item_id)


def _group_none(settled: list[LedgerEntry], id_mode: str = "stem") -> GroupResult:
    result = GroupResult()
    for entry in settled:
        directory, name = posixpath.split(entry.source_path)
        item_id = _item_id(directory, _stem(name), id_mode)
        result.ready.append(ReadyGroup(item_id=item_id, members=[entry]))
    return result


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
    for (directory, stem), members in buckets.items():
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
        result.ready.append(ReadyGroup(
                item_id=_item_id(directory, stem, config.grouping.item_id), members=ordered
            ))
    return result
