"""Replay of stored given-up changes (#252).

An operator flags rows of ``stac_higher.dispatch_dead_letters`` in the app
(a row the pipeline drains, ADR 0004). :class:`ReplayDispatchRepo` presents
those rows to ``dispatch_once`` as its claim, so a replay runs through exactly
the handling an outbox event gets, with no second copy of it:

- the claimed events are ``final`` (never deferred) and carry the row's
  ``only_parts``, so a part that already went out is not sent again;
- a replay that dispatches is resolved as ``replayed`` (``mark_processed``);
- one that fails again is re-recorded by the loop through the same
  ``record_dead_letters`` upsert, which updates the row and clears its flag
  and claim, so ``mark_replayed`` then leaves it open;
- if that write itself fails the loop asks for a release; the row simply
  keeps its claim, which is reclaimable after ``STALE_CLAIM_SECONDS``. That
  cool-off is what stops ``dispatch_until_empty`` from spinning on it.

Everything else (item, associations, sources, grace) is the wrapped repo's.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from pipeline.delivery.matcher import DeliverAssociation
from pipeline.dispatcher.repo import DeadLetter, DispatchRepo, ItemEvent
from pipeline.process.matcher import ProcessSource


@dataclass
class ReplayDispatchRepo(DispatchRepo):
    inner: DispatchRepo

    async def claim_pending_events(self, limit: int) -> list[ItemEvent]:
        return await self.inner.claim_replays(limit)

    async def mark_processed(self, event_ids: Sequence[int]) -> None:
        await self.inner.mark_replayed(event_ids)

    async def release_for_retry(
        self, event_ids: Sequence[int], retry_delay_seconds: int
    ) -> None:
        return None

    async def record_dead_letters(self, entries: Sequence[DeadLetter]) -> None:
        await self.inner.record_dead_letters(entries)

    async def claim_replays(self, limit: int) -> list[ItemEvent]:
        return await self.inner.claim_replays(limit)

    async def mark_replayed(self, event_ids: Sequence[int]) -> None:
        await self.inner.mark_replayed(event_ids)

    async def list_deliver_associations(self, collection_id: str) -> list[DeliverAssociation]:
        return await self.inner.list_deliver_associations(collection_id)

    async def list_process_sources(self, collection_id: str) -> list[ProcessSource]:
        return await self.inner.list_process_sources(collection_id)

    async def get_item(self, collection_id: str, item_id: str) -> dict[str, Any] | None:
        return await self.inner.get_item(collection_id, item_id)

    async def get_gc_grace_days(self, collection_id: str) -> int:
        return await self.inner.get_gc_grace_days(collection_id)
