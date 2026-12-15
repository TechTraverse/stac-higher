"""Repository seam over the event outbox + delivery associations + pgstac items.

Mirrors pipeline.ingest.repo: a DispatchRepo ABC the loop depends on (unit-tested
against an in-memory fake) plus a psycopg PgDispatchRepo for production. Pg
methods open a short-lived AsyncConnection and are ``# pragma: no cover`` — the
SQL is exercised by the live dispatch verification (Task 9), not unit tests.

Ownership (ADR 0001/0007): reads stac_higher.item_events + collection_connections
+ collection_settings (gc_grace_days, for the §7.3 delete-event GC mark) and
pgstac items; UPDATEs only item_events.claimed_at/processed_at. Reads and
writes rows of stac_higher.dispatch_dead_letters (#252, migration 036): the
stored record of changes the dispatcher gave up on. Never runs DDL.
(The asset_gc INSERT itself goes through gc.repo.PgGcRepo — wired in
jobs/dispatch.py — so the mark SQL lives in exactly one place.)
"""

from __future__ import annotations

import abc
import datetime as dt
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from pipeline.delivery.matcher import DeliverAssociation
from pipeline.process.matcher import ProcessSource


@dataclass(frozen=True)
class ItemEvent:
    id: int
    collection_id: str
    item_id: str
    op: str
    occurred_at: dt.datetime | None = None
    #: prior deferrals (I-38, #220): how many claims released this event for
    #: retry — the item was not yet visible, or handling hit a temporary error.
    dispatch_attempts: int = 0
    #: #252, replay only: the parts still owed (``PARTS`` names). None means
    #: the whole change, which is every event claimed from the outbox.
    only_parts: frozenset[str] | None = None
    #: #252, replay only: never deferred. A failure goes straight back to the
    #: stored row instead of waiting out another retry budget.
    final: bool = False
    #: #252, replay only: the row's ``replay_claimed_at`` as this claim
    #: stamped it. ``mark_replayed`` matches on it, so a row released and
    #: claimed again since is never resolved by the earlier claim.
    replay_claimed_at: dt.datetime | None = None


#: The parts of a change the dispatcher hands on, as stored in
#: ``dispatch_dead_letters.parts`` (contract fixture
#: ``dispatch-dead-letters.json``; the migration's CHECK lists the same).
PART_PROCESS_RUNS = "process_runs"
PART_DELIVERIES = "deliveries"
PART_CUBE_APPENDS = "cube_appends"
PARTS = (PART_PROCESS_RUNS, PART_DELIVERIES, PART_CUBE_APPENDS)

#: Why a change was given up on (``dispatch_dead_letters.reason``).
REASON_BAD_DATA = "bad_data"
REASON_RETRY_CAP = "retry_cap"
REASON_SCHEMA_ERROR = "schema_error"
REASONS = (REASON_BAD_DATA, REASON_RETRY_CAP, REASON_SCHEMA_ERROR)

#: How a stored row was closed (``dispatch_dead_letters.resolution``). The
#: pipeline writes ``replayed`` (an operator's replay worked) and
#: ``dispatched`` (the outbox event itself completed after the row was
#: written: an enqueue failed or the worker died between the two, and the
#: re-handled claim dispatched in full); the app writes ``dismissed``.
RESOLUTION_REPLAYED = "replayed"
RESOLUTION_DISMISSED = "dismissed"
RESOLUTION_DISPATCHED = "dispatched"
RESOLUTIONS = (RESOLUTION_REPLAYED, RESOLUTION_DISMISSED, RESOLUTION_DISPATCHED)


@dataclass(frozen=True)
class DeadLetter:
    """One change the dispatcher gave up on (#252), as it is stored."""

    event_id: int
    collection_id: str
    item_id: str
    op: str
    occurred_at: dt.datetime | None
    #: the parts NOT dispatched, sorted; None = the whole change.
    parts: tuple[str, ...] | None
    reason: str
    #: the exception class (and SQLSTATE); never a traceback (#74).
    error: str | None
    #: handlings so far, this one included.
    attempts: int


#: A claimed-but-unprocessed row older than this is presumed crashed and is
#: reclaimable (I-40): the claim is atomic (claimed_at stamped in the claiming
#: statement) so overlapping dispatch runs cannot double-claim inside the
#: window, while the crash direction stays safe — rows are redelivered, never
#: lost.
STALE_CLAIM_SECONDS = 600

#: mirror of the app's collection_settings default (migrate.ts: DEFAULT 30) —
#: used when a collection has no settings row.
DEFAULT_GC_GRACE_DAYS = 30


class DispatchRepo(abc.ABC):
    @abc.abstractmethod
    async def claim_pending_events(self, limit: int) -> list[ItemEvent]:
        """Atomically claim pending outbox rows in id order: stamp claimed_at
        on unclaimed (or stale-claimed) unprocessed rows and return them
        (I-40 — FOR UPDATE SKIP LOCKED + claimed_at in one statement in Pg)."""

    @abc.abstractmethod
    async def mark_processed(self, event_ids: Sequence[int]) -> None:
        """Stamp processed_at = now() for the given event ids."""

    @abc.abstractmethod
    async def release_for_retry(
        self, event_ids: Sequence[int], retry_delay_seconds: int
    ) -> None:
        """Release claimed events for a later retry — the item was not yet
        visible (I-38) or handling hit an unexpected error (#220): clear
        the claim, count the attempt, and push ``next_dispatch_at`` out by the
        cool-off so a drain-until-empty loop cannot burn the retry budget in
        one wake."""

    @abc.abstractmethod
    async def record_dead_letters(self, entries: Sequence[DeadLetter]) -> None:
        """Store the changes given up on (#252), one row per ``event_id``. An
        existing row (a replay that failed again, or a claim re-handled after
        a crash) has its parts, reason, error, attempts and ``last_failed_at``
        updated and its replay flag and claim cleared. A row resolved as
        ``replayed`` or ``dispatched`` is reopened (the change failed again);
        one an operator ``dismissed`` stays dismissed. All rows or none."""

    @abc.abstractmethod
    async def close_dead_letters(self, event_ids: Sequence[int]) -> None:
        """Resolve as ``dispatched`` any OPEN stored row of these outbox
        events, which have just completed without a give-up. Such a row exists
        only when an earlier handling stored it and then failed before the
        drain. Without this it would raise a false alert, and a replay would
        dispatch the change a second time."""

    @abc.abstractmethod
    async def claim_replays(self, limit: int) -> list[ItemEvent]:
        """Atomically claim open stored rows an operator flagged for replay,
        oldest request first, as ``final`` events carrying the row's parts,
        attempts and the claim's ``replay_claimed_at``. A claim older than
        :data:`STALE_CLAIM_SECONDS` is reclaimable, like an outbox claim."""

    @abc.abstractmethod
    async def mark_replayed(self, claims: Sequence[tuple[int, dt.datetime]]) -> None:
        """Resolve as ``replayed`` the rows still held by exactly these
        ``(event_id, replay_claimed_at)`` claims. A row re-recorded since (its
        claim cleared), claimed again by another pass (a different stamp) or
        already resolved is left alone."""

    @abc.abstractmethod
    async def list_deliver_associations(self, collection_id: str) -> list[DeliverAssociation]:
        """Enabled direction='deliver' associations for a collection."""

    @abc.abstractmethod
    async def list_process_sources(self, collection_id: str) -> list[ProcessSource]:
        """Enabled `item_event` process sources for a collection, on enabled
        non-deleted processes that have something deployed (Phase 9 §6)."""

    @abc.abstractmethod
    async def get_item(self, collection_id: str, item_id: str) -> dict[str, Any] | None:
        """The full STAC item from pgstac, or None if not (yet) present."""

    @abc.abstractmethod
    async def get_gc_grace_days(self, collection_id: str) -> int:
        """The collection's ``gc_grace_days`` from collection_settings, or
        :data:`DEFAULT_GC_GRACE_DAYS` when no settings row exists (feeds the
        §7.3 delete-event GC mark's ``collect_after``)."""


@dataclass
class PgDispatchRepo(DispatchRepo):
    database_url: str

    async def _connect(self):  # pragma: no cover - thin pool wrapper
        # M3-B: a checkout from the process-wide pool, not a fresh backend.
        # `pool.connection()` is an async context manager with the same
        # commit-on-success / rollback-on-error semantics, so every
        # `async with await self._connect() as conn:` call site is unchanged.
        from pipeline.db.pool import get_async_pool

        return (await get_async_pool(self.database_url)).connection()

    async def claim_pending_events(self, limit: int) -> list[ItemEvent]:  # pragma: no cover
        async with await self._connect() as conn:
            cur = await conn.execute(
                "UPDATE stac_higher.item_events e"
                " SET claimed_at = now()"
                " WHERE e.id IN ("
                "   SELECT id FROM stac_higher.item_events"
                "    WHERE processed_at IS NULL"
                "      AND (claimed_at IS NULL"
                "           OR claimed_at < now() - make_interval(secs => %s))"
                # I-38: a visibility-deferred event is out of the claim window
                # until its cool-off passes.
                "      AND (next_dispatch_at IS NULL OR next_dispatch_at <= now())"
                "    ORDER BY id"
                "    FOR UPDATE SKIP LOCKED"
                "    LIMIT %s)"
                " RETURNING e.id, e.collection_id, e.item_id, e.op, e.occurred_at,"
                "           e.dispatch_attempts",
                (STALE_CLAIM_SECONDS, limit),
            )
            rows = await cur.fetchall()
            await conn.commit()
        # RETURNING order is not guaranteed — restore outbox (id) order.
        rows = sorted(rows, key=lambda r: int(r[0]))
        return [
            ItemEvent(
                id=int(r[0]),
                collection_id=r[1],
                item_id=r[2],
                op=r[3],
                occurred_at=r[4],
                dispatch_attempts=int(r[5]),
            )
            for r in rows
        ]

    async def mark_processed(self, event_ids: Sequence[int]) -> None:  # pragma: no cover
        if not event_ids:
            return
        async with await self._connect() as conn:
            await conn.execute(
                "UPDATE stac_higher.item_events SET processed_at = now()"
                " WHERE id = ANY(%s)",
                (list(event_ids),),
            )
            await conn.commit()

    async def release_for_retry(  # pragma: no cover
        self, event_ids: Sequence[int], retry_delay_seconds: int
    ) -> None:
        if not event_ids:
            return
        async with await self._connect() as conn:
            await conn.execute(
                "UPDATE stac_higher.item_events"
                " SET claimed_at = NULL,"
                "     dispatch_attempts = dispatch_attempts + 1,"
                "     next_dispatch_at = now() + make_interval(secs => %s)"
                " WHERE id = ANY(%s)",
                (retry_delay_seconds, list(event_ids)),
            )
            await conn.commit()

    async def record_dead_letters(  # pragma: no cover
        self, entries: Sequence[DeadLetter]
    ) -> None:
        if not entries:
            return
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.executemany(
                    "INSERT INTO stac_higher.dispatch_dead_letters AS d"
                    " (event_id, collection_id, item_id, op, occurred_at,"
                    "  parts, reason, error, attempts)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
                    " ON CONFLICT (event_id) DO UPDATE SET"
                    "   parts = EXCLUDED.parts,"
                    "   reason = EXCLUDED.reason,"
                    "   error = EXCLUDED.error,"
                    "   attempts = EXCLUDED.attempts,"
                    "   last_failed_at = now(),"
                    "   replay_requested_at = NULL,"
                    "   replay_requested_by = NULL,"
                    "   replay_claimed_at = NULL,"
                    # Reopen a row the pipeline had closed; an operator's
                    # dismissal stands. (CASE without ELSE yields NULL.)
                    "   resolved_at = CASE WHEN d.resolution = 'dismissed'"
                    "                      THEN d.resolved_at END,"
                    "   resolution = CASE WHEN d.resolution = 'dismissed'"
                    "                     THEN d.resolution END",
                    [
                        (
                            e.event_id,
                            e.collection_id,
                            e.item_id,
                            e.op,
                            e.occurred_at,
                            list(e.parts) if e.parts is not None else None,
                            e.reason,
                            e.error,
                            e.attempts,
                        )
                        for e in entries
                    ],
                )
            await conn.commit()

    async def close_dead_letters(self, event_ids: Sequence[int]) -> None:  # pragma: no cover
        if not event_ids:
            return
        async with await self._connect() as conn:
            await conn.execute(
                "UPDATE stac_higher.dispatch_dead_letters"
                " SET resolved_at = now(), resolution = %s,"
                "     replay_requested_at = NULL, replay_requested_by = NULL,"
                "     replay_claimed_at = NULL"
                " WHERE event_id = ANY(%s) AND resolved_at IS NULL",
                (RESOLUTION_DISPATCHED, list(event_ids)),
            )
            await conn.commit()

    async def claim_replays(self, limit: int) -> list[ItemEvent]:  # pragma: no cover
        async with await self._connect() as conn:
            cur = await conn.execute(
                "UPDATE stac_higher.dispatch_dead_letters d"
                " SET replay_claimed_at = now()"
                " WHERE d.id IN ("
                "   SELECT id FROM stac_higher.dispatch_dead_letters"
                "    WHERE resolved_at IS NULL"
                "      AND replay_requested_at IS NOT NULL"
                "      AND (replay_claimed_at IS NULL"
                "           OR replay_claimed_at < now() - make_interval(secs => %s))"
                "    ORDER BY replay_requested_at, id"
                "    FOR UPDATE SKIP LOCKED"
                "    LIMIT %s)"
                " RETURNING d.event_id, d.collection_id, d.item_id, d.op,"
                "           d.occurred_at, d.attempts, d.parts, d.replay_requested_at,"
                "           d.replay_claimed_at",
                (STALE_CLAIM_SECONDS, limit),
            )
            rows = await cur.fetchall()
            await conn.commit()
        rows = sorted(rows, key=lambda r: (r[7], int(r[0])))
        return [
            ItemEvent(
                id=int(r[0]),
                collection_id=r[1],
                item_id=r[2],
                op=r[3],
                occurred_at=r[4],
                dispatch_attempts=int(r[5]),
                only_parts=frozenset(r[6]) if r[6] is not None else None,
                final=True,
                replay_claimed_at=r[8],
            )
            for r in rows
        ]

    async def mark_replayed(  # pragma: no cover
        self, claims: Sequence[tuple[int, dt.datetime]]
    ) -> None:
        if not claims:
            return
        async with await self._connect() as conn:
            await conn.execute(
                "UPDATE stac_higher.dispatch_dead_letters d"
                " SET resolved_at = now(), resolution = %s,"
                "     replay_claimed_at = NULL"
                " FROM unnest(%s::bigint[], %s::timestamptz[])"
                "      AS c(event_id, claimed_at)"
                " WHERE d.event_id = c.event_id"
                "   AND d.replay_claimed_at = c.claimed_at"
                "   AND d.resolved_at IS NULL",
                (
                    RESOLUTION_REPLAYED,
                    [event_id for event_id, _ in claims],
                    [claimed_at for _, claimed_at in claims],
                ),
            )
            await conn.commit()

    async def list_deliver_associations(  # pragma: no cover
        self, collection_id: str
    ) -> list[DeliverAssociation]:
        async with await self._connect() as conn:
            cur = await conn.execute(
                "SELECT cc.id, cc.collection_id, cc.config"
                " FROM stac_higher.collection_connections cc"
                " JOIN stac_higher.connections c ON c.id = cc.connection_id"
                " WHERE cc.collection_id = %s AND cc.direction = 'deliver'"
                " AND cc.enabled = true AND c.enabled = true"
                " AND cc.deleted_at IS NULL AND c.deleted_at IS NULL",
                (collection_id,),
            )
            rows = await cur.fetchall()
        return [
            DeliverAssociation(id=str(r[0]), collection_id=r[1], config=dict(r[2]) if r[2] else {})
            for r in rows
        ]

    async def list_process_sources(  # pragma: no cover
        self, collection_id: str
    ) -> list[ProcessSource]:
        async with await self._connect() as conn:
            cur = await conn.execute(
                "SELECT s.id, s.process_id, s.collection_id, s.trigger"
                "  FROM stac_higher.process_sources s"
                "  JOIN stac_higher.processes p ON p.id = s.process_id"
                " WHERE s.collection_id = %s AND s.enabled"
                "   AND p.enabled AND p.deleted_at IS NULL"
                # A process with nothing deployed has no revision to pin, so a
                # run would be unrunnable the moment it was queued.
                "   AND p.current_revision IS NOT NULL"
                # G-6: an extractor is never dispatched by item events or cron.
                "   AND p.kind = 'transform'"
                "   AND s.trigger->>'kind' = 'item_event'",
                (collection_id,),
            )
            rows = await cur.fetchall()
        return [
            ProcessSource(
                id=str(r[0]),
                process_id=str(r[1]),
                collection_id=r[2],
                trigger=dict(r[3]) if r[3] else {},
            )
            for r in rows
        ]

    async def get_item(  # pragma: no cover
        self, collection_id: str, item_id: str
    ) -> dict[str, Any] | None:
        async with await self._connect() as conn:
            cur = await conn.execute(
                "SELECT pgstac.get_item(%s, %s)", (item_id, collection_id)
            )
            row = await cur.fetchone()
        return dict(row[0]) if row and row[0] else None

    async def get_gc_grace_days(self, collection_id: str) -> int:  # pragma: no cover
        async with await self._connect() as conn:
            cur = await conn.execute(
                "SELECT gc_grace_days FROM stac_higher.collection_settings"
                " WHERE collection_id = %s",
                (collection_id,),
            )
            row = await cur.fetchone()
        return int(row[0]) if row else DEFAULT_GC_GRACE_DAYS
