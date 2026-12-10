"""Repository seam for retention & GC (M2-F, ADR 0011).

Mirrors the other repos: a :class:`GcRepo` ABC the tick logic depends on
(unit-tested against ``FakeGcRepo``) plus a psycopg ``PgGcRepo`` whose methods
are ``# pragma: no cover`` — exercised at the M2-I rehearsal.

Ownership (ADR 0001): reads ``collection_settings``; deletes catalog items via
``pgstac.delete_item`` (the same call the app's connection-deletion path makes
— item DATA, not DDL); INSERT/UPDATEs rows in ``stac_higher.asset_gc``. The
app owns the DDL and writes its own marks (item/collection delete, archive
intent) into the same table.
"""

from __future__ import annotations

import abc
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from pipeline.cubes.config import CUBE_ITEM_ID

logger = logging.getLogger(__name__)

#: ``assets/{collection}/_cube/`` — a cube repository's prefix (ADR 0022).
_CUBE_REPOSITORY_PREFIX = re.compile(rf"^assets/[^/]+/{re.escape(CUBE_ITEM_ID)}/?$")


async def insert_asset_gc_mark(
    conn: Any,
    prefix: str,
    collection_id: str,
    item_id: str | None,
    reason: str,
    grace_days: int,
) -> bool:
    """The ONE ``asset_gc`` mark insert, shared by every Pg repository.

    Idempotent via the open-key unique index; True for a NEW mark. A cube
    repository's prefix is never marked here, whatever the caller (retention,
    the dispatcher's delete handler, the push rollback): Icechunk GC inside
    ``_cube/`` is the only byte deletion there, and the whole-collection mark
    is the only way the repository goes (ADR 0022, amending ADR 0011).
    """
    if item_id == CUBE_ITEM_ID or _CUBE_REPOSITORY_PREFIX.match(prefix):
        logger.warning(
            "refused an asset_gc mark on a cube repository prefix",
            extra={"prefix": prefix, "collection_id": collection_id, "reason": reason},
        )
        return False
    cur = await conn.execute(
        "INSERT INTO stac_higher.asset_gc"
        " (object_key, collection_id, item_id, reason, collect_after)"
        " VALUES (%s, %s, %s, %s, now() + make_interval(days => %s))"
        " ON CONFLICT (object_key) WHERE collected_at IS NULL DO NOTHING",
        (prefix, collection_id, item_id, reason, grace_days),
    )
    created = (cur.rowcount or 0) > 0
    await conn.commit()
    return created


@dataclass(frozen=True)
class RetentionCollection:
    """One collection the retention sweep must evaluate."""

    collection_id: str
    #: None for archived collections (every item expires regardless of age).
    retention_days: int | None
    gc_grace_days: int
    archived: bool = False
    #: W-2: keep the newest N by item datetime, expire the rest. None for no
    #: cap — and ALWAYS None for archived collections (the archive path
    #: expires everything; a cap would preserve N items the operator asked to
    #: empty). That override lives in ``list_gc_collections``, in one place.
    retention_max_items: int | None = None


@dataclass(frozen=True)
class DueMark:
    """An asset_gc row whose grace has passed."""

    id: str
    object_key: str  # key PREFIX under the platform bucket
    #: The catalog item this mark was written for, when it is item-scoped
    #: (whole-collection and cube marks carry None). The collector never
    #: deletes bytes while that item is in the catalog: it supersedes the mark.
    collection_id: str | None = None
    item_id: str | None = None
    #: Seconds past ``collect_after`` (how long the mark has been due).
    overdue_seconds: float = 0.0


class GcRepo(abc.ABC):
    @abc.abstractmethod
    async def list_gc_collections(self) -> list[RetentionCollection]:
        """Collections with work for the sweep: ``retention_days`` or
        ``retention_max_items`` declared, or ``archived`` (ADR 0009: archive =
        delete the data, keep the record). Nothing else is ever touched — a
        platform nobody configured deletes nothing (spec §5.3)."""

    @abc.abstractmethod
    async def list_expired_items(
        self,
        collection_id: str,
        retention_days: int | None,
        limit: int,
        *,
        retention_max_items: int | None = None,
    ) -> list[str]:
        """Item ids this collection's retention rules have expired.

        Two rules, UNIONed (W-2): ``pgstac.items.datetime`` older than
        now - retention_days, and beyond the newest ``retention_max_items``
        by datetime. Both None means ALL item ids — that is how
        ``list_gc_collections`` expresses the archive path. Batched by
        ``limit``; the periodic sweep drains large backlogs across ticks.
        A query error is RAISED, never returned as "no items"."""

    @abc.abstractmethod
    async def mark_asset_prefix(
        self,
        prefix: str,
        collection_id: str,
        item_id: str | None,
        reason: str,
        grace_days: int,
    ) -> bool:
        """Insert an ``asset_gc`` mark with ``collect_after = now() +
        grace_days`` — idempotent via the open-key unique index (re-marking an
        already-open prefix is a no-op). Returns True for a NEW mark."""

    @abc.abstractmethod
    async def delete_item(self, item_id: str, collection_id: str) -> bool:
        """``pgstac.delete_item``. True on success. A database error is logged
        and RAISED (the sweep logs and counts it and moves on, so one failing
        item cannot kill the tick, and a failure never looks like success)."""

    @abc.abstractmethod
    async def item_exists(self, item_id: str, collection_id: str) -> bool:
        """True while the item is still in the catalog. The collector's guard:
        bytes are never removed from under a live catalog item (#223). Raises
        on a database error."""

    @abc.abstractmethod
    async def existing_items(
        self, pairs: Sequence[tuple[str, str]]
    ) -> set[tuple[str, str]]:
        """M3-F: the ``(collection_id, item_id)`` pairs among ``pairs`` that are
        still in the catalog -- :meth:`item_exists` for a whole collect round
        in ONE query (the #223 guard must not cost a round trip per mark at
        10 000 marks a round). Raises on a database error."""

    @abc.abstractmethod
    async def list_due_marks(self, limit: int) -> list[DueMark]:
        """Open marks whose ``collect_after`` has passed, oldest first."""

    @abc.abstractmethod
    async def record_collected(self, mark_id: str) -> None:
        """Stamp ``collected_at`` (and clear any prior error)."""

    @abc.abstractmethod
    async def record_collected_many(self, mark_ids: Sequence[str]) -> None:
        """M3-F: the collector writes outcomes in bulk -- one statement per
        round, not one per mark. Stamps ``collected_at``, clears errors."""

    @abc.abstractmethod
    async def record_collect_errors(self, errors: Sequence[tuple[str, str]]) -> None:
        """M3-F: keep these ``(mark_id, error)`` marks open with the error,
        in one statement."""

    @abc.abstractmethod
    async def count_due_marks(self) -> int:
        """Open marks whose ``collect_after`` has passed (M3-F backlog gauge)."""

    @abc.abstractmethod
    async def supersede_mark(
        self, mark_id: str, note: str, collection_id: str, item_id: str
    ) -> bool:
        """Close an open mark WITHOUT deleting any bytes (``collected_at =
        now()``, ``error = note``) — but ONLY if the catalog item still exists,
        decided in the same statement as the close. Returns False (mark left
        open, to be collected normally) when the item is gone, which closes
        the race with a concurrent retention delete (#223). A later delete of
        the item writes a fresh mark with a full grace period."""

    @abc.abstractmethod
    async def record_collect_error(self, mark_id: str, error: str) -> None:
        """Keep the mark open with the error — retried next tick."""


@dataclass
class PgGcRepo(GcRepo):
    database_url: str

    async def _connect(self):  # pragma: no cover - thin pool wrapper
        # M3-B: a checkout from the process-wide pool, not a fresh backend.
        # `pool.connection()` is an async context manager with the same
        # commit-on-success / rollback-on-error semantics, so every
        # `async with await self._connect() as conn:` call site is unchanged.
        from pipeline.db.pool import get_async_pool

        return (await get_async_pool(self.database_url)).connection()

    async def list_gc_collections(self) -> list[RetentionCollection]:  # pragma: no cover
        async with await self._connect() as conn:
            cur = await conn.execute(
                "SELECT collection_id, retention_days, gc_grace_days, archived,"
                "       retention_max_items"
                "  FROM stac_higher.collection_settings"
                " WHERE retention_days IS NOT NULL OR archived = true"
                "    OR retention_max_items IS NOT NULL"
            )
            rows = await cur.fetchall()
        return [
            RetentionCollection(
                collection_id=r[0],
                # Archive expires everything — age and count are irrelevant
                # (ADR 0009). Both overrides here, so the sweep and the expiry
                # query below cannot disagree about what archived means.
                retention_days=None if r[3] else r[1],
                gc_grace_days=int(r[2]),
                archived=bool(r[3]),
                retention_max_items=None if r[3] else r[4],
            )
            for r in rows
        ]

    async def list_expired_items(  # pragma: no cover
        self,
        collection_id: str,
        retention_days: int | None,
        limit: int,
        *,
        retention_max_items: int | None = None,
    ) -> list[str]:
        # The SQL is assembled from the branches that apply rather than
        # parameterised over NULLs, because `OFFSET NULL` is an error, not a
        # no-op.
        async with await self._connect() as conn:
            # A failure here is logged and re-raised (#223); silently
            # returning [] would switch retention off with no trace.
            try:
                if retention_days is None and retention_max_items is None:
                    # archived (or a settings row with no rule at all)
                    cur = await conn.execute(
                        "SELECT id FROM pgstac.items WHERE collection = %s ORDER BY id LIMIT %s",
                        (collection_id, limit),
                    )
                else:
                    branches: list[str] = []
                    params: list[Any] = []
                    if retention_days is not None:
                        branches.append(
                            "SELECT id FROM pgstac.items"
                            " WHERE collection = %s"
                            "   AND datetime < now() - make_interval(days => %s)"
                        )
                        params += [collection_id, retention_days]
                    if retention_max_items is not None:
                        # Everything past the newest N. The id tiebreak makes
                        # OFFSET deterministic when datetimes collide — without
                        # it the sweep could mark a different arbitrary subset
                        # each tick.
                        branches.append(
                            "SELECT id FROM ("
                            "  SELECT id FROM pgstac.items WHERE collection = %s"
                            "   ORDER BY datetime DESC, id DESC OFFSET %s"
                            ") beyond_cap"
                        )
                        params += [collection_id, retention_max_items]
                    sql = " UNION ".join(branches) + " ORDER BY id LIMIT %s"
                    params.append(limit)
                    cur = await conn.execute(sql, tuple(params))
                rows = await cur.fetchall()
            except Exception:
                # Not logged here: the sweep logs every failure once, with
                # identifiers, including connection failures that never reach
                # this try (#223). Re-raise so it is never "no items".
                raise
        return [str(r[0]) for r in rows]

    async def mark_asset_prefix(  # pragma: no cover
        self,
        prefix: str,
        collection_id: str,
        item_id: str | None,
        reason: str,
        grace_days: int,
    ) -> bool:
        async with await self._connect() as conn:
            return await insert_asset_gc_mark(
                conn, prefix, collection_id, item_id, reason, grace_days
            )

    async def delete_item(self, item_id: str, collection_id: str) -> bool:  # pragma: no cover
        async with await self._connect() as conn:
            try:
                await conn.execute("SELECT pgstac.delete_item(%s, %s)", (item_id, collection_id))
                await conn.commit()
                return True
            except Exception:
                await conn.rollback()
                raise  # logged once by the sweep, which also sees connect errors

    async def item_exists(self, item_id: str, collection_id: str) -> bool:  # pragma: no cover
        async with await self._connect() as conn:
            cur = await conn.execute(
                "SELECT 1 FROM pgstac.items WHERE id = %s AND collection = %s LIMIT 1",
                (item_id, collection_id),
            )
            return await cur.fetchone() is not None

    async def existing_items(  # pragma: no cover
        self, pairs: Sequence[tuple[str, str]]
    ) -> set[tuple[str, str]]:
        if not pairs:
            return set()
        collections = [c for c, _ in pairs]
        ids = [i for _, i in pairs]
        async with await self._connect() as conn:
            cur = await conn.execute(
                "SELECT i.collection, i.id FROM pgstac.items i"
                " JOIN unnest(%s::text[], %s::text[]) AS p(collection, id)"
                "   ON i.collection = p.collection AND i.id = p.id",
                (collections, ids),
            )
            rows = await cur.fetchall()
        return {(str(r[0]), str(r[1])) for r in rows}

    async def list_due_marks(self, limit: int) -> list[DueMark]:  # pragma: no cover
        async with await self._connect() as conn:
            cur = await conn.execute(
                "SELECT id, object_key, collection_id, item_id,"
                "       extract(epoch FROM (now() - collect_after))::float8"
                "  FROM stac_higher.asset_gc"
                " WHERE collected_at IS NULL AND collect_after <= now()"
                " ORDER BY collect_after LIMIT %s",
                (limit,),
            )
            rows = await cur.fetchall()
        return [
            DueMark(
                id=str(r[0]), object_key=r[1], collection_id=r[2], item_id=r[3],
                overdue_seconds=float(r[4]),
            )
            for r in rows
        ]

    async def record_collected(self, mark_id: str) -> None:  # pragma: no cover
        async with await self._connect() as conn:
            await conn.execute(
                "UPDATE stac_higher.asset_gc SET collected_at = now(), error = NULL WHERE id = %s",
                (mark_id,),
            )
            await conn.commit()

    async def record_collected_many(self, mark_ids: Sequence[str]) -> None:  # pragma: no cover
        if not mark_ids:
            return
        async with await self._connect() as conn:
            await conn.execute(
                "UPDATE stac_higher.asset_gc SET collected_at = now(), error = NULL"
                " WHERE id = ANY(%s::uuid[]) AND collected_at IS NULL",
                (list(mark_ids),),
            )
            await conn.commit()

    async def record_collect_errors(  # pragma: no cover
        self, errors: Sequence[tuple[str, str]]
    ) -> None:
        if not errors:
            return
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.executemany(
                    "UPDATE stac_higher.asset_gc SET error = %s"
                    " WHERE id = %s AND collected_at IS NULL",
                    [(error, mark_id) for mark_id, error in errors],
                )
            await conn.commit()

    async def count_due_marks(self) -> int:  # pragma: no cover
        async with await self._connect() as conn:
            cur = await conn.execute(
                "SELECT count(*) FROM stac_higher.asset_gc"
                " WHERE collected_at IS NULL AND collect_after <= now()"
            )
            row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def record_collect_error(self, mark_id: str, error: str) -> None:  # pragma: no cover
        async with await self._connect() as conn:
            await conn.execute(
                "UPDATE stac_higher.asset_gc SET error = %s WHERE id = %s",
                (error, mark_id),
            )
            await conn.commit()

    async def supersede_mark(  # pragma: no cover
        self, mark_id: str, note: str, collection_id: str, item_id: str
    ) -> bool:
        async with await self._connect() as conn:
            cur = await conn.execute(
                "UPDATE stac_higher.asset_gc SET collected_at = now(), error = %s"
                " WHERE id = %s AND collected_at IS NULL"
                "   AND EXISTS (SELECT 1 FROM pgstac.items"
                "                WHERE id = %s AND collection = %s)",
                (note, mark_id, item_id, collection_id),
            )
            closed = (cur.rowcount or 0) > 0
            await conn.commit()
            return closed
