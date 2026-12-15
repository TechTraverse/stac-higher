"""Replay of stored given-up changes (#252).

An operator flags rows of ``stac_higher.dispatch_dead_letters`` in the app
(a row the pipeline drains, ADR 0004). :class:`ReplayDispatchRepo` presents
those rows to ``dispatch_once`` as its claim, so a replay runs through exactly
the handling an outbox event gets, with no second copy of it:

- the claimed events are ``final`` (never deferred) and carry the row's
  ``only_parts``, so a part that already went out is not sent again;
- a replay that dispatches is resolved as ``replayed`` (``mark_processed``),
  matched on the ``replay_claimed_at`` this pass's claim stamped;
- one that fails again is re-recorded by the loop through the same
  ``record_dead_letters`` upsert, which updates the row and clears its flag
  and claim. Every id handed to that upsert is left out of the resolve, so a
  row an operator flags again and another poll claims in between is not
  resolved by this pass (the claim stamp guards the same race in the table);
- if that write itself fails the loop asks for a release; the row simply
  keeps its claim, which is reclaimable after ``STALE_CLAIM_SECONDS``. That
  cool-off is what stops ``dispatch_until_empty`` from spinning on it.

``close_dead_letters`` is a no-op here: the row IS the event, and
``mark_replayed`` resolves it.

Everything else (item, associations, sources, grace) is the wrapped repo's.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from pipeline.delivery.matcher import DeliverAssociation
from pipeline.dispatcher.repo import DeadLetter, DispatchRepo, ItemEvent
from pipeline.process.matcher import ProcessSource


@dataclass
class ReplayDispatchRepo(DispatchRepo):
    inner: DispatchRepo
    #: event_id -> the ``replay_claimed_at`` of this repo's live claim.
    _claims: dict[int, dt.datetime] = field(default_factory=dict)
    #: ids handed to ``record_dead_letters`` since they were claimed: failed
    #: again (or the write failed), so never resolved by this claim.
    _recorded: set[int] = field(default_factory=set)

    async def claim_pending_events(self, limit: int) -> list[ItemEvent]:
        events = await self.inner.claim_replays(limit)
        for event in events:
            self._recorded.discard(event.id)
            if event.replay_claimed_at is not None:
                self._claims[event.id] = event.replay_claimed_at
        return events

    async def mark_processed(self, event_ids: Sequence[int]) -> None:
        claims = [
            (event_id, self._claims[event_id])
            for event_id in event_ids
            if event_id in self._claims and event_id not in self._recorded
        ]
        await self.inner.mark_replayed(claims)
        for event_id in event_ids:
            self._claims.pop(event_id, None)
            self._recorded.discard(event_id)

    async def release_for_retry(
        self, event_ids: Sequence[int], retry_delay_seconds: int
    ) -> None:
        for event_id in event_ids:
            self._claims.pop(event_id, None)
            self._recorded.discard(event_id)

    async def record_dead_letters(self, entries: Sequence[DeadLetter]) -> None:
        # Before the write: an id whose write fails is not resolved either.
        self._recorded.update(entry.event_id for entry in entries)
        await self.inner.record_dead_letters(entries)

    async def close_dead_letters(self, event_ids: Sequence[int]) -> None:
        return None

    async def claim_replays(self, limit: int) -> list[ItemEvent]:
        return await self.inner.claim_replays(limit)

    async def mark_replayed(self, claims: Sequence[tuple[int, dt.datetime]]) -> None:
        await self.inner.mark_replayed(claims)

    async def list_deliver_associations(self, collection_id: str) -> list[DeliverAssociation]:
        return await self.inner.list_deliver_associations(collection_id)

    async def list_process_sources(self, collection_id: str) -> list[ProcessSource]:
        return await self.inner.list_process_sources(collection_id)

    async def get_item(self, collection_id: str, item_id: str) -> dict[str, Any] | None:
        return await self.inner.get_item(collection_id, item_id)

    async def get_gc_grace_days(self, collection_id: str) -> int:
        return await self.inner.get_gc_grace_days(collection_id)
