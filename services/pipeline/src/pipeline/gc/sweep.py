"""Retention expiry + asset collection ticks (M2-F, spec §5.2, ADR 0011).

Two periodic passes over pure repo/storage seams:

- :func:`retention_tick` — for every collection with declared retention (or
  archived, ADR 0009), expire items in batches: **mark first, then delete**.
  A crash between the two re-runs harmlessly (the item is still expired next
  tick and the mark upsert is idempotent); the reverse order could orphan
  bytes — the exact bug (I-51) this slice closes.
- :func:`collect_tick` — delete platform-bucket objects under each due mark's
  key prefix and stamp ``collected_at``. Errors keep the mark open (retried
  every tick); an empty prefix (reference-mode item) is a normal zero.

Deleting from pgstac emits ``delete`` outbox events; the dispatcher already
drops them without matching (spec §6.4 — deletions never propagate to
delivery destinations).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass

from pipeline.config import GC_SUPERSEDE_MIN_OVERDUE_SECONDS
from pipeline.gc.repo import GcRepo
from pipeline.metrics import GC_FAILURES, GC_MARKS_SUPERSEDED
from pipeline.storage.keys import CANONICAL_PREFIX

logger = logging.getLogger(__name__)

#: reason values (mirrors the migration-017 CHECK; the app writes the other two)
REASON_RETENTION = "retention"
REASON_ARCHIVE = "archive"


#: ``asset_gc.error`` text on a mark closed by supersede (not a failure).
SUPERSEDED_NOTE = "superseded: catalog item still exists"


def item_prefix(collection_id: str, item_id: str) -> str:
    """The §5.3 canonical prefix holding ALL of one item's asset objects."""
    return f"{CANONICAL_PREFIX}/{collection_id}/{item_id}/"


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


@dataclass(frozen=True)
class CollectTickResult:
    collected_marks: int
    deleted_objects: int
    errors: int
    #: Due marks closed without deleting bytes (their catalog item exists).
    superseded: int = 0


async def collect_tick(
    repo: GcRepo,
    delete_under_prefix: Callable[[str], int],
    *,
    batch_limit: int,
) -> CollectTickResult:
    """``delete_under_prefix`` is blocking (boto3) — run via ``to_thread``."""
    collected = 0
    deleted = 0
    errors = 0
    superseded = 0
    for mark in await repo.list_due_marks(batch_limit):
        # Never remove bytes from under a live catalog item (#223). The mark
        # is written BEFORE the catalog delete, so a failed/crashed delete
        # leaves a due mark whose item still exists. Close it as superseded
        # (no bytes deleted): the retention sweep re-marks before every delete
        # attempt, so the eventual successful delete gets a fresh mark and a
        # full grace period, and a re-created id's mark stops blocking push
        # finalize. Marks younger than the overdue floor are left untouched —
        # the sweep may be between its mark and its delete.
        if mark.item_id is not None and mark.collection_id is not None:
            try:
                present = await repo.item_exists(mark.item_id, mark.collection_id)
            except Exception as exc:  # cannot prove the item is gone: keep bytes
                errors += 1
                GC_FAILURES.labels(stage="collect").inc()
                logger.exception(
                    "asset collect could not check the catalog; mark stays open",
                    extra={
                        "mark_id": mark.id,
                        "object_key": mark.object_key,
                        "collection_id": mark.collection_id,
                        "item_id": mark.item_id,
                    },
                )
                try:
                    await repo.record_collect_error(mark.id, f"item check failed: {exc}")
                except Exception:
                    logger.exception(
                        "could not record the catalog-check error on the mark",
                        extra={"mark_id": mark.id},
                    )
                continue
            if present:
                if mark.overdue_seconds < GC_SUPERSEDE_MIN_OVERDUE_SECONDS:
                    continue
                closed = await repo.supersede_mark(
                    mark.id, SUPERSEDED_NOTE, mark.collection_id, mark.item_id
                )
                if not closed:
                    # The item vanished between the check and the close (a
                    # concurrent retention delete): the mark stays open and is
                    # collected normally on the next tick.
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
                continue
        try:
            deleted += await asyncio.to_thread(delete_under_prefix, mark.object_key)
        except Exception as exc:  # storage outage must not kill the sweep
            errors += 1
            GC_FAILURES.labels(stage="collect").inc()
            logger.warning(
                "asset collect failed; mark stays open",
                extra={"mark_id": mark.id, "object_key": mark.object_key},
            )
            await repo.record_collect_error(mark.id, str(exc))
            continue
        await repo.record_collected(mark.id)
        collected += 1
    return CollectTickResult(
        collected_marks=collected, deleted_objects=deleted, errors=errors, superseded=superseded
    )
