"""In-memory DispatchRepo for dispatcher-loop unit tests."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace

from pipeline.delivery.matcher import DeliverAssociation
from pipeline.dispatcher.loop import DEFAULT_GIVE_UP_SECONDS, retries_exhausted
from pipeline.dispatcher.repo import (
    DEFAULT_GC_GRACE_DAYS,
    RESOLUTION_REPLAYED,
    DeadLetter,
    DispatchRepo,
    ItemEvent,
)
from pipeline.process.matcher import ProcessSource

#: retries a failing event gets under the default budget before the dispatcher
#: gives up on it (#252): an event with this many ``dispatch_attempts`` is on
#: its final handling.
GIVE_UP_ATTEMPTS = next(
    n for n in range(1000) if retries_exhausted(n, DEFAULT_GIVE_UP_SECONDS)
)


@dataclass
class FakeDispatchRepo(DispatchRepo):
    events: list[ItemEvent] = field(default_factory=list)
    associations: dict[str, list[DeliverAssociation]] = field(default_factory=dict)
    items: dict[tuple[str, str], dict] = field(default_factory=dict)
    processed: list[int] = field(default_factory=list)
    #: number of list_deliver_associations calls (asserts the per-collection memo)
    assoc_calls: int = 0

    #: ids stamped by a prior claim (mirrors item_events.claimed_at, I-40).
    claimed: set[int] = field(default_factory=set)
    #: ids in their visibility cool-off (mirrors next_dispatch_at, I-38) —
    #: excluded from claims until a test calls make_due().
    deferred: set[int] = field(default_factory=set)
    #: (event_ids, retry_delay_seconds) per release_for_retry call.
    released: list[tuple[list[int], int]] = field(default_factory=list)
    #: per-collection gc_grace_days override (default mirrors the app's 30).
    grace_days: dict[str, int] = field(default_factory=dict)
    #: Phase 9 §6 — enabled item_event process sources per collection.
    process_sources: dict[str, list[ProcessSource]] = field(default_factory=dict)
    #: number of list_process_sources calls (asserts the per-collection memo)
    source_calls: int = 0
    #: #252 — dispatch_dead_letters rows keyed by event_id. Each is a dict:
    #: the DeadLetter under "entry" plus replay_requested / replay_claimed /
    #: resolution, mirroring the table's lifecycle columns.
    dead_letters: dict[int, dict] = field(default_factory=dict)
    #: set to make record_dead_letters raise (the store is down).
    record_error: Exception | None = None

    async def record_dead_letters(self, entries: Sequence[DeadLetter]) -> None:
        if self.record_error is not None:
            raise self.record_error
        for entry in entries:
            row = self.dead_letters.setdefault(entry.event_id, {"resolution": None})
            row.update(entry=entry, replay_requested=False, replay_claimed=False)

    def request_replay(self, event_ids: Sequence[int]) -> int:
        """Test helper: the app's replay request (open, not yet flagged)."""
        flagged = 0
        for event_id in event_ids:
            row = self.dead_letters[event_id]
            if row["resolution"] is None and not row["replay_requested"]:
                row["replay_requested"] = True
                flagged += 1
        return flagged

    def open_dead_letters(self) -> list[DeadLetter]:
        return [r["entry"] for r in self.dead_letters.values() if r["resolution"] is None]

    async def claim_replays(self, limit: int) -> list[ItemEvent]:
        rows = [
            r
            for r in self.dead_letters.values()
            if r["resolution"] is None and r["replay_requested"] and not r["replay_claimed"]
        ][:limit]
        for row in rows:
            row["replay_claimed"] = True
        return [
            ItemEvent(
                id=r["entry"].event_id,
                collection_id=r["entry"].collection_id,
                item_id=r["entry"].item_id,
                op=r["entry"].op,
                occurred_at=r["entry"].occurred_at,
                dispatch_attempts=r["entry"].attempts,
                only_parts=frozenset(r["entry"].parts)
                if r["entry"].parts is not None
                else None,
                final=True,
            )
            for r in rows
        ]

    async def mark_replayed(self, event_ids: Sequence[int]) -> None:
        for event_id in event_ids:
            row = self.dead_letters.get(event_id)
            if row and row["resolution"] is None and row["replay_claimed"]:
                row["resolution"] = RESOLUTION_REPLAYED
                row["replay_claimed"] = False

    async def claim_pending_events(self, limit: int) -> list[ItemEvent]:
        pending = [
            e
            for e in self.events
            if e.id not in self.processed
            and e.id not in self.claimed
            and e.id not in self.deferred
        ]
        batch = pending[:limit]
        self.claimed.update(e.id for e in batch)
        return batch

    async def mark_processed(self, event_ids: Sequence[int]) -> None:
        self.processed.extend(event_ids)

    async def release_for_retry(
        self, event_ids: Sequence[int], retry_delay_seconds: int
    ) -> None:
        ids = list(event_ids)
        self.released.append((ids, retry_delay_seconds))
        for i, event in enumerate(self.events):
            if event.id in ids:
                self.events[i] = replace(
                    event, dispatch_attempts=event.dispatch_attempts + 1
                )
        self.claimed.difference_update(ids)
        self.deferred.update(ids)

    def make_due(self, event_ids: Sequence[int]) -> None:
        """Test helper: expire the cool-off (next_dispatch_at passes)."""
        self.deferred.difference_update(event_ids)

    async def list_deliver_associations(self, collection_id: str) -> list[DeliverAssociation]:
        self.assoc_calls += 1
        return self.associations.get(collection_id, [])

    async def list_process_sources(self, collection_id: str) -> list[ProcessSource]:
        self.source_calls += 1
        return self.process_sources.get(collection_id, [])

    async def get_item(self, collection_id: str, item_id: str) -> dict | None:
        return self.items.get((collection_id, item_id))

    async def get_gc_grace_days(self, collection_id: str) -> int:
        return self.grace_days.get(collection_id, DEFAULT_GC_GRACE_DAYS)
