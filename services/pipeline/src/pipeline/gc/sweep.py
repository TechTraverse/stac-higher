"""Retention expiry + asset collection ticks (M2-F, spec §5.2, ADR 0011).

Two periodic passes over pure repo/storage seams:

- :func:`retention_tick` — for every collection with declared retention (or
  archived, ADR 0009), expire items in batches: **mark first, then delete**.
  A crash between the two re-runs harmlessly (the item is still expired next
  tick and the mark upsert is idempotent); the reverse order could orphan
  bytes — the exact bug (I-51) this slice closes.
- :func:`collect_tick` — one ROUND of the collector (M3-F): claim due marks,
  list their keys concurrently, delete in per-collection ``DeleteObjects``
  batches (:func:`plan_delete_batches`; a batch never spans two collections)
  and stamp ``collected_at`` in bulk. Errors keep exactly the affected marks
  open (retried next round/tick); an empty prefix (reference-mode item) is a
  normal zero. Never removes bytes from under a live catalog item (#223).

Deleting from pgstac emits ``delete`` outbox events; the dispatcher already
drops them without matching (spec §6.4 — deletions never propagate to
delivery destinations).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from pipeline.config import GC_SUPERSEDE_MIN_OVERDUE_SECONDS
from pipeline.gc.repo import DueMark, GcRepo
from pipeline.metrics import (
    ASSET_GC_MARKS_COLLECTED,
    ASSET_GC_OBJECTS_DELETED,
    GC_FAILURES,
    GC_MARKS_SUPERSEDED,
)
from pipeline.storage.keys import item_asset_prefix, key_within_collection
from pipeline.storage.platform import DeleteOutcome

logger = logging.getLogger(__name__)

#: reason values (mirrors the migration-017 CHECK; the app writes the other two)
REASON_RETENTION = "retention"
REASON_ARCHIVE = "archive"


#: ``asset_gc.error`` text on a mark closed by supersede (not a failure).
SUPERSEDED_NOTE = "superseded: catalog item still exists"


def item_prefix(collection_id: str, item_id: str) -> str:
    """The §5.3 canonical prefix holding ALL of one item's asset objects."""
    return item_asset_prefix(collection_id, item_id)


@dataclass(frozen=True)
class RetentionTickResult:
    collections: int
    expired_items: int
    marks_created: int
    #: Collections whose expiry query failed + item deletes that failed. The
    #: tick keeps going past each one; the job raises at the end if > 0.
    failures: int = 0


async def retention_tick(repo: GcRepo, *, batch_limit: int) -> RetentionTickResult:
    collections = 0
    expired = 0
    marks = 0
    failures = 0
    for c in await repo.list_gc_collections():
        collections += 1
        reason = REASON_ARCHIVE if c.archived else REASON_RETENTION
        try:
            items = await repo.list_expired_items(
                c.collection_id,
                c.retention_days,
                batch_limit,
                retention_max_items=c.retention_max_items,
            )
        except Exception:  # one collection's failure must not stop the others
            failures += 1
            GC_FAILURES.labels(stage="list_expired").inc()
            # The one place every list failure is logged — repo errors and
            # pool/connect errors alike (#223).
            logger.exception(
                "retention sweep could not list expired items; collection skipped",
                extra={"collection_id": c.collection_id},
            )
            continue
        for item_id in items:
            # Mark BEFORE delete — see module docstring. (The repository's
            # shared insert refuses a cube repository's prefix — ADR 0022.)
            if await repo.mark_asset_prefix(
                item_prefix(c.collection_id, item_id),
                c.collection_id,
                item_id,
                reason,
                c.gc_grace_days,
            ):
                marks += 1
            try:
                deleted = await repo.delete_item(item_id, c.collection_id)
            except Exception:
                # The mark stays; the collector will not touch the bytes while
                # the item is still in the catalog (collect_tick guard), and
                # the next tick retries this delete.
                failures += 1
                GC_FAILURES.labels(stage="delete_item").inc()
                logger.exception(
                    "retention sweep could not delete a catalog item",
                    extra={"collection_id": c.collection_id, "item_id": item_id},
                )
                continue
            if deleted:
                expired += 1
                # A collector running concurrently may have superseded this
                # item's mark between our mark and this delete (it saw the
                # item still present). Re-mark now that the delete has
                # committed; idempotent when the mark is still open (#223).
                try:
                    if await repo.mark_asset_prefix(
                        item_prefix(c.collection_id, item_id),
                        c.collection_id,
                        item_id,
                        reason,
                        c.gc_grace_days,
                    ):
                        marks += 1
                except Exception:
                    failures += 1
                    GC_FAILURES.labels(stage="remark").inc()
                    logger.exception(
                        "retention sweep could not re-mark after a catalog delete",
                        extra={"collection_id": c.collection_id, "item_id": item_id},
                    )
    return RetentionTickResult(
        collections=collections,
        expired_items=expired,
        marks_created=marks,
        failures=failures,
    )


#: DeleteObjects' hard limit per call.
MAX_DELETE_KEYS = 1000


@dataclass(frozen=True)
class DeleteBatch:
    """<=1000 keys of ONE collection and the marks they belong to. The
    per-collection grouping is the spec §3 safety rule: a bulk delete can
    never reach across collections, whatever a mark says."""

    collection_id: str
    keys: tuple[str, ...]
    mark_ids: tuple[str, ...]


def plan_delete_batches(
    listed: Sequence[tuple[DueMark, Sequence[str]]],
) -> tuple[list[DeleteBatch], list[tuple[str, str]]]:
    """Group listed keys into per-collection DeleteObjects batches.

    The single place batches are built. A mark with no collection, or whose
    listing contains a key outside its own collection prefix, is refused whole
    (recorded as an error, none of its keys planned) -- the mark or the
    listing is wrong and the collector never guesses which. A key listed by
    two marks (an item mark under a whole-collection mark) is sent once."""
    errors: list[tuple[str, str]] = []
    #: collection -> key -> marks that listed it (insertion-ordered)
    per_collection: dict[str, dict[str, list[str]]] = {}
    for mark, keys in listed:
        collection = mark.collection_id
        if not collection:
            errors.append((mark.id, "mark has no collection; refusing to delete"))
            continue
        stray = [k for k in keys if not key_within_collection(k, collection)]
        if stray:
            errors.append(
                (mark.id, f"listing strayed outside collection {collection!r}: {stray[0]}")
            )
            continue
        owners = per_collection.setdefault(collection, {})
        for key in keys:
            owners.setdefault(key, []).append(mark.id)
    batches: list[DeleteBatch] = []
    for collection, owners in per_collection.items():
        keys = list(owners)
        for start in range(0, len(keys), MAX_DELETE_KEYS):
            chunk = keys[start : start + MAX_DELETE_KEYS]
            batches.append(
                DeleteBatch(
                    collection_id=collection,
                    keys=tuple(chunk),
                    mark_ids=tuple(dict.fromkeys(m for k in chunk for m in owners[k])),
                )
            )
    return batches, errors


@dataclass(frozen=True)
class CollectTickResult:
    marks_seen: int
    collected_marks: int
    deleted_objects: int
    errors: int
    #: Due marks closed without deleting bytes (their catalog item exists).
    superseded: int = 0


async def collect_tick(
    repo: GcRepo,
    *,
    list_keys_under: Callable[[str], list[str]],
    delete_keys: Callable[[Sequence[str]], DeleteOutcome],
    batch_limit: int,
    list_concurrency: int,
) -> CollectTickResult:
    """One round: claim <= ``batch_limit`` due marks, list their keys
    concurrently, guard against live catalog items, delete in per-collection
    batches, write the outcomes in bulk.

    Both callables are blocking boto3 -- they run under ``to_thread``.
    Failure is per mark: a listing that raised, a key the daemon refused, a
    batch call that raised, or an unusable mark keeps exactly the affected
    marks open with the error; the rest are stamped collected. ADR 0011's
    ordering and grace are untouched. The #223 catalog guard runs AFTER the
    listing and immediately before the deletes, so the window in which a
    re-created item could be missed stays as short as the round allows.
    """
    marks = await repo.list_due_marks(batch_limit)
    if not marks:
        return CollectTickResult(0, 0, 0, 0)
    failed: dict[str, str] = {}

    def _fail(mark_id: str, error: str) -> None:
        failed.setdefault(mark_id, error)

    gate = asyncio.Semaphore(max(1, list_concurrency))

    async def _list(mark: DueMark) -> tuple[DueMark, list[str] | Exception]:
        async with gate:
            try:
                return mark, await asyncio.to_thread(list_keys_under, mark.object_key)
            except Exception as exc:  # storage outage must not kill the round
                return mark, exc

    # An unusable mark is refused BEFORE any listing: no collection to scope
    # the delete to, or a prefix that is not under that collection (a mangled
    # or unscoped key must never reach list/delete).
    usable: list[DueMark] = []
    for mark in marks:
        if not mark.collection_id or not key_within_collection(
            mark.object_key, mark.collection_id
        ):
            _fail(mark.id, "mark prefix is not scoped to its collection; refusing to collect")
            logger.warning(
                "asset collect refused an unscoped mark",
                extra={"mark_id": mark.id, "object_key": mark.object_key},
            )
        else:
            usable.append(mark)

    listed: list[tuple[DueMark, list[str]]] = []
    for mark, keys in await asyncio.gather(*(_list(m) for m in usable)):
        if isinstance(keys, Exception):
            _fail(mark.id, str(keys))
            logger.warning(
                "asset collect failed; mark stays open",
                extra={"mark_id": mark.id, "object_key": mark.object_key},
            )
        else:
            listed.append((mark, keys))

    # Never remove bytes from under a live catalog item (#223). One query for
    # the whole round.
    superseded = 0
    skipped: set[str] = set()
    scoped = [(m.collection_id, m.item_id) for m, _ in listed if m.item_id is not None]
    present: set[tuple[str, str]] = set()
    if scoped:
        try:
            present = await repo.existing_items(scoped)
        except Exception as exc:  # cannot prove the items are gone: keep bytes
            logger.exception("asset collect could not check the catalog; item marks stay open")
            for mark, _ in listed:
                if mark.item_id is not None:
                    _fail(mark.id, f"item check failed: {exc}")
                    skipped.add(mark.id)
    for mark, _ in listed:
        if mark.item_id is None or mark.id in skipped:
            continue
        if (mark.collection_id, mark.item_id) not in present:
            continue
        skipped.add(mark.id)  # never delete this mark's bytes this round
        # The mark is written BEFORE the catalog delete, so a failed/crashed
        # delete leaves a due mark whose item still exists. Close it as
        # superseded (no bytes deleted): the retention sweep re-marks before
        # every delete attempt, so the eventual successful delete gets a fresh
        # mark and a full grace period. Marks younger than the overdue floor
        # are left untouched -- the sweep may be between its mark and delete.
        if mark.overdue_seconds < GC_SUPERSEDE_MIN_OVERDUE_SECONDS:
            continue
        try:
            closed = await repo.supersede_mark(
                mark.id, SUPERSEDED_NOTE, mark.collection_id, mark.item_id
            )
        except Exception as exc:
            _fail(mark.id, f"supersede failed: {exc}")
            logger.exception("asset collect could not supersede a mark", extra={"mark_id": mark.id})
            continue
        if not closed:
            # The item vanished between the check and the close (a concurrent
            # retention delete): the mark stays open and is collected normally
            # on the next round/tick.
            continue
        superseded += 1
        GC_MARKS_SUPERSEDED.inc()
        logger.warning(
            "asset mark superseded: catalog item exists, no bytes deleted",
            extra={
                "mark_id": mark.id,
                "object_key": mark.object_key,
                "collection_id": mark.collection_id,
                "item_id": mark.item_id,
            },
        )

    to_delete = [(m, keys) for m, keys in listed if m.id not in skipped and m.id not in failed]
    batches, stray_errors = plan_delete_batches(to_delete)
    for mark_id, error in stray_errors:
        _fail(mark_id, error)
    key_owners: dict[str, list[str]] = {}
    for mark, keys in to_delete:
        for key in keys:
            key_owners.setdefault(key, []).append(mark.id)

    deleted = 0
    for batch in batches:
        try:
            outcome = await asyncio.to_thread(delete_keys, batch.keys)
        except Exception as exc:
            for mark_id in batch.mark_ids:
                _fail(mark_id, str(exc))
            logger.warning(
                "asset collect batch delete failed; marks stay open",
                extra={
                    "collection_id": batch.collection_id,
                    "marks": len(batch.mark_ids),
                    "keys": len(batch.keys),
                },
            )
            continue
        deleted += len(outcome.deleted)
        for key, error in outcome.failed.items():
            for mark_id in key_owners.get(key, batch.mark_ids):
                _fail(mark_id, error)

    collected_ids = [m.id for m, _ in to_delete if m.id not in failed]
    # Collected first: if the error write raises, the stamps are already down
    # and the bytes are gone; the failed marks just stay open untouched.
    await repo.record_collected_many(collected_ids)
    try:
        await repo.record_collect_errors(sorted(failed.items()))
    except Exception:
        # The marks stay open either way; a lost error note must not hide the
        # round's result. The job still fails on result.errors.
        logger.exception(
            "asset collect could not record mark errors", extra={"marks": len(failed)}
        )
    if failed:
        GC_FAILURES.labels(stage="collect").inc(len(failed))
    ASSET_GC_OBJECTS_DELETED.inc(deleted)
    ASSET_GC_MARKS_COLLECTED.inc(len(collected_ids))
    return CollectTickResult(
        marks_seen=len(marks),
        collected_marks=len(collected_ids),
        deleted_objects=deleted,
        errors=len(failed),
        superseded=superseded,
    )
