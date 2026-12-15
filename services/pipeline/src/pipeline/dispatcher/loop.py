"""Dispatch orchestration (Slice B-i: grouping + enqueue; Slice C: NOTIFY wake).

dispatch_once claims one batch of pending outbox rows, matches each non-delete
item against its collection's delivery associations, groups the matches into
one delivery batch per association, hands them to ``enqueue``, THEN marks the
claimed batch processed so the outbox drains. The primary wake path is the
LISTEN loop (``dispatcher.listener``); the minute poll stays as fallback —
both call this via ``dispatch_until_empty``.

Staged gate (Phase 7 spec §7.1/§7.2): an insert/update event whose current
item carries any ``staging://`` asset href is not deliverable — it is routed
to ``enqueue_finalize`` (payload per event: ``{upload_id, collection_id,
item_id, event_op}``, upload_id parsed from the FIRST staged href) and
drained without matching associations. No delivery ever streams from staging.
Finalize's upsert emits a fresh update event whose hrefs are canonical, and
THAT event dispatches to delivery once — the href content is the readiness
marker, so there is no state machine here. The gate is per-item-content:
items with no staged hrefs dispatch exactly as before.

Delete-event GC mark (spec §7.3): a claimed ``delete`` event marks the item's
canonical asset prefix in ``asset_gc`` (via ``mark_delete_gc``) BEFORE
draining, closing the I-51-shaped orphan an external proxy DELETE would
otherwise leave. A mark failure is routed through the I-38 defer path
(release with cool-off) rather than a drain, so the event is not drained
until the mark commits or the bounded retry budget is spent. Since #220 every
unexpected handling error takes the same defer path; only malformed data
(``BAD_DATA_ERRORS``) drains at once.
Delete events still never match delivery associations.

Giving up (#252): a change that drains without being fully dispatched (bad
data, the retry budget spent, a cube part skipped for a lossy schema error)
is first written to ``stac_higher.dispatch_dead_letters`` with the parts
still owed. A change given up on WHOLE leaves the outbox only once that row
exists; if the write fails it is released for retry instead. A change given
up on in PART is never held back by a failed write: its other parts dispatch
and the loss is logged. An event that completes without a give-up closes any
open row an earlier, interrupted handling left for it. The budget is time
spent retrying
(``retries_exhausted``), about an hour by default. An operator's replay runs
the stored rows back through this same function (``dispatcher.replay``).

Cube sinks (Z-3, virtual cube spec §5.2): an ``insert`` event on a source
collection with enabled cube sinks writes one ``cube_appends`` row per sink
(``ON CONFLICT DO NOTHING``; a PUT's delete + insert yields one row) and wakes
each sink's single writer under its ``cube:{id}`` lock before the drain.
Update and delete events never feed a cube. A temporary cube failure defers
the event like any other (#220); a permanent one (missing tables) skips only
the cube part at once, so deliveries are never stalled by it.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from pipeline.cubes.repo import REASON_NO_DATETIME, CubeRepo, CubeSinkRef, LedgerEntry
from pipeline.delivery.matcher import DeliverAssociation, Match, match_item
from pipeline.dispatcher.repo import (
    PART_CUBE_APPENDS,
    REASON_BAD_DATA,
    REASON_RETRY_CAP,
    REASON_SCHEMA_ERROR,
    DeadLetter,
    DispatchRepo,
    ItemEvent,
)
from pipeline.metrics import DISPATCH_DROPPED_PARTS
from pipeline.process.matcher import ProcessMatch, ProcessSource, match_process_sources
from pipeline.storage.keys import InvalidKeySegment, is_staged_href, parse_staged_href

logger = logging.getLogger(__name__)

#: enqueue callback: given the grouped delivery batches, hand them to the queue.
EnqueueDeliveries = Callable[[list[dict[str, Any]]], Awaitable[None]]

#: enqueue callback for staged events: one ``pipeline.finalize`` payload per
#: event (``{upload_id, collection_id, item_id, event_op}``), batched per
#: claim like delivery batches.
EnqueueFinalizes = Callable[[list[dict[str, Any]]], Awaitable[None]]

#: GC-mark callback for delete events: ``(collection_id, item_id)`` → mark the
#: item's canonical prefix in ``asset_gc`` (idempotent; reason ``item_delete``).
MarkDeleteGc = Callable[[str, str], Awaitable[None]]

#: Phase 9 §6: enqueue one process run per matched SOURCE per tick. Each entry
#: is ``{source_id, process_id, items: [{item_id}]}`` — one run = N trigger
#: items, so a bulk upsert into a watched collection produces one run, not N.
EnqueueProcessRuns = Callable[[list[dict[str, Any]]], Awaitable[None]]

#: Z-3 (virtual cube spec §5.2): wake each listed cube sink's single writer.
#: Wired to ``jobs.cubes.cube_append_enqueuer`` (per-sink lock + queueing
#: lock; a coalesced enqueue is success).
EnqueueCubeAppends = Callable[[list[str]], Awaitable[None]]

#: Bounded retry for the visibility race (I-38): an event whose item is not
#: yet visible is released (cool-off below) up to this many times — so 5
#: retries, 6 handlings in all — before it drains for good. The retry is
#: driven by the next wake (NOTIFY or the minute poll), so the worst case is
#: ~MAX_VISIBILITY_ATTEMPTS minutes on a quiet outbox. Such a drain is not
#: stored (#252): there is no item, so nothing to dispatch or replay.
MAX_VISIBILITY_ATTEMPTS = 5
#: cool-off keeping a released event out of the claim window, so the listener's
#: drain-until-empty loop cannot burn the whole budget in one wake.
VISIBILITY_RETRY_SECONDS = 15
#: Retry for an unexpected error (#220, #252): the cool-off doubles from the
#: base to the ceiling (15, 30, 60, 120, 240, 300, 300, ... seconds), and the
#: event is given up on once the cool-offs it has already served add up to the
#: give-up budget (``DISPATCH_GIVE_UP_SECONDS``, default an hour: 16 retries).
#: The budget is time spent retrying, counted from ``dispatch_attempts``, not
#: the event's age: a change that only waited while the pipeline was down has
#: spent none of it.
DISPATCH_RETRY_BASE_SECONDS = VISIBILITY_RETRY_SECONDS
DISPATCH_RETRY_MAX_SECONDS = 300
DEFAULT_GIVE_UP_SECONDS = 3600
#: Errors that mean the event's OWN data is bad, so a retry cannot succeed and
#: the event is given up on at once (stored, logged at error level): a staged
#: href a mint could never have produced, and the data-shape errors an odd
#: item raises (#252: they are replayable now, so there is no reason to spend
#: an hour retrying them). Anything else is presumed temporary (pool timeout,
#: failover) and defers under the give-up budget (#220).
BAD_DATA_ERRORS: tuple[type[Exception], ...] = (
    InvalidKeySegment,
    TypeError,
    AttributeError,
    KeyError,
    IndexError,
)
#: longest ``dispatch_dead_letters.error`` text kept.
MAX_ERROR_TEXT = 500


def retry_delay_seconds(attempts: int) -> int:
    """The cool-off before retry number ``attempts + 1`` of a failing event."""
    doubled = DISPATCH_RETRY_BASE_SECONDS * 2 ** min(max(attempts, 0), 16)
    return min(doubled, DISPATCH_RETRY_MAX_SECONDS)


def retries_exhausted(attempts: int, give_up_seconds: int) -> bool:
    """True once the cool-offs of ``attempts`` retries add up to the budget."""
    waited = 0
    for attempt in range(attempts):
        waited += retry_delay_seconds(attempt)
        if waited >= give_up_seconds:
            return True
    return waited >= give_up_seconds


def _give_up_reason(
    event: ItemEvent, errors: list[Exception], give_up_seconds: int
) -> str | None:
    """Why this failing event is given up on now, or None to defer it."""
    if errors and all(isinstance(exc, BAD_DATA_ERRORS) for exc in errors):
        return REASON_BAD_DATA
    if event.final or retries_exhausted(event.dispatch_attempts, give_up_seconds):
        return REASON_RETRY_CAP
    return None


def _error_text(errors: list[Exception]) -> str:
    """What is stored about the failure: the exception class, its SQLSTATE if
    it has one, and the message for bad data only. Database error text is
    never stored (#74); the traceback is in the log under ``event_id``."""
    texts: list[str] = []
    for exc in errors:
        text = type(exc).__name__
        state = _sqlstate(exc)
        if state:
            text += f" ({state})"
        elif isinstance(exc, BAD_DATA_ERRORS):
            text += f": {exc}"
        texts.append(text)
    return "; ".join(dict.fromkeys(texts))[:MAX_ERROR_TEXT]


def _wants(event: ItemEvent, part: str) -> bool:
    """False for a part a replayed event does not owe (#252)."""
    return event.only_parts is None or part.replace(" ", "_") in event.only_parts


@dataclass
class DispatchResult:
    """One dispatch_once outcome. ``claimed`` drives drain-until-empty (a wake
    keeps dispatching while claims come back non-empty); ``matches`` is what
    was handed to ``enqueue``."""

    claimed: int = 0
    matches: list[Match] = field(default_factory=list)
    #: staged events routed to finalize this pass (spec §7.1).
    finalizes: int = 0
    #: process-source batches enqueued this pass (Phase 9 §6).
    process_runs: int = 0
    #: cube ledger rows offered this pass, and sinks woken (Z-3).
    cube_rows: int = 0
    cube_sinks: int = 0
    #: changes given up on and stored this pass (#252).
    dead_letters: int = 0


#: SQLSTATEs meaning the schema or object a query needs is not there or cannot
#: be used: undefined_table, undefined_column, undefined_object,
#: invalid_schema_name, insufficient_privilege. Retrying cannot help, so a cube
#: part failing with one of these is skipped at once instead of deferred.
#: Matched on the driver's ``sqlstate``, never on message text; everything not
#: listed is treated as temporary.
#:
#: Two classes. ABSENT (42P01, 3F000): ``cube_sinks`` or its schema does not
#: exist, so no sink can exist and nothing is lost: quiet. LOSSY (42703, 42704,
#: 42501): the table may exist with sinks, so appends really are skipped.
ABSENT_SCHEMA_SQLSTATES = frozenset({"42P01", "3F000"})
LOSSY_SCHEMA_SQLSTATES = frozenset({"42703", "42704", "42501"})
PERMANENT_SCHEMA_SQLSTATES = ABSENT_SCHEMA_SQLSTATES | LOSSY_SCHEMA_SQLSTATES


@dataclass
class _StagedEvent:
    """One event's fully computed contributions, merged into the claim's
    batches only after the cube step settles (#262), so an event deferred by
    a failed cube step leaves no partial work behind."""

    event: ItemEvent
    process: list[ProcessMatch]
    matches: list[Match]
    cube: dict[tuple[str, str], LedgerEntry]


def _sqlstate(exc: BaseException) -> str | None:
    return getattr(exc, "sqlstate", None)


def _is_permanent_schema_error(exc: BaseException) -> bool:
    return _sqlstate(exc) in PERMANENT_SCHEMA_SQLSTATES


def _first_staged_href(item: dict[str, Any]) -> str | None:
    """The first ``staging://`` asset href in the item, in asset order, or
    None when the item is fully canonical/external (the hot path)."""
    for asset in (item.get("assets") or {}).values():
        href = asset.get("href") if isinstance(asset, dict) else None
        if is_staged_href(href):
            return href
    return None


def _cube_item_datetime(item: dict[str, Any]) -> dt.datetime | None:
    """The item's time for the cube ledger (spec §5.2): ``datetime``, else
    ``start_datetime``. A value that does not parse counts as missing.
    Nanosecond strings truncate to microseconds (Postgres precision)."""
    properties = item.get("properties") or {}
    for key in ("datetime", "start_datetime"):
        value = properties.get(key)
        if not isinstance(value, str) or not value:
            continue
        try:
            parsed = dt.datetime.fromisoformat(value)
        except ValueError:
            continue
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=dt.UTC)
    return None


async def dispatch_once(
    repo: DispatchRepo,
    enqueue: EnqueueDeliveries,
    *,
    enqueue_finalize: EnqueueFinalizes,
    mark_delete_gc: MarkDeleteGc,
    enqueue_process_runs: EnqueueProcessRuns | None = None,
    cube_repo: CubeRepo | None = None,
    enqueue_cube_appends: EnqueueCubeAppends | None = None,
    batch_size: int = 100,
    give_up_seconds: int = DEFAULT_GIVE_UP_SECONDS,
) -> DispatchResult:
    """Claim a batch of outbox rows, route staged items to finalize and mark
    delete events for GC, match the remaining non-delete items against their
    collections' delivery associations, group matches into per-association
    delivery batches, hand them to their queues, THEN drain the outbox.

    Enqueue-before-drain gives at-least-once delivery/finalize: if either
    enqueue raises, the outbox rows stay pending and a later tick re-drives
    them (finalize's ledger claim makes the duplicate a no-op).

    Cube sinks (Z-3, virtual cube spec §5.2): an ``insert`` event on a
    collection with enabled sinks queues one ledger row per sink, written with
    ``ON CONFLICT DO NOTHING`` and followed by one ``cube_append`` per sink
    with a pending row, all before the drain. The cube step runs first among
    the post-loop writes because it is fully idempotent.

    Given-up changes (#252) are stored after the cube step and before any
    enqueue; a wholly given-up change whose row cannot be written is released
    for retry. Events that complete with no give-up close any open row of
    theirs just before the drain.
    """
    events = await repo.claim_pending_events(batch_size)
    if not events:
        return DispatchResult()

    # Cache deliver associations per collection for this batch (a bulk upsert of
    # N items into one collection shares collection_id → one lookup, not N).
    assoc_cache: dict[str, list[DeliverAssociation]] = {}
    # Same per-collection caching for process sources, for the same reason.
    source_cache: dict[str, list[ProcessSource]] = {}
    # source_id → batch payload; §6 batches matches into ONE run per source
    # per tick rather than one run per item.
    process_batches: dict[str, dict[str, Any]] = {}
    matches: list[Match] = []
    # association_id → batch payload (preserves association + item order).
    batches: dict[str, dict[str, Any]] = {}
    # pipeline.finalize payloads for staged events (spec §7.1), claim-batched.
    finalizes: list[dict[str, Any]] = []
    # Events released for a later retry instead of drained, with each one's
    # cool-off: fixed for the visibility race (I-38), backed off for errors.
    deferred: dict[int, int] = {}
    # #252: changes given up on in this claim, by event id; stored before the
    # enqueues. An event that ends up deferred is dropped from it again.
    dead: dict[int, DeadLetter] = {}

    def give_up(
        event: ItemEvent,
        reason: str,
        errors: list[Exception],
        parts: list[str] | None = None,
    ) -> None:
        """Note that ``event`` drains without ``parts`` (stored names; None =
        everything this handling owed). A second note for one event (a part
        error, then the cube step) adds its parts."""
        if parts is None:
            owed = tuple(sorted(event.only_parts)) if event.only_parts is not None else None
        else:
            owed = tuple(sorted(parts))
        error = _error_text(errors)
        prior = dead.get(event.id)
        if prior is not None:
            if prior.parts is None or owed is None:
                owed = None
            else:
                owed = tuple(sorted({*prior.parts, *owed}))
            reason = prior.reason
            error = "; ".join(dict.fromkeys([prior.error or "", error]))[:MAX_ERROR_TEXT]
        dead[event.id] = DeadLetter(
            event_id=event.id,
            collection_id=event.collection_id,
            item_id=event.item_id,
            op=event.op,
            occurred_at=event.occurred_at,
            parts=owed,
            reason=reason,
            error=error,
            attempts=event.dispatch_attempts + 1,
        )

    # Z-3: enabled cube sinks per source collection, cached per batch like
    # process sources; ledger rows keyed (sink, item) so a replace pair or a
    # repeated insert in one claim offers one row.
    sink_cache: dict[str, list[CubeSinkRef]] = {}
    # A permanent cube-lookup failure is remembered for the rest of THIS claim
    # only (never across claims, so it heals within one claim of the fix): the
    # lookup then runs once per claim, not once per insert event. Events that
    # skipped the cube part because of it are counted for one summary log.
    cube_permanent: Exception | None = None
    cube_skip_events = 0
    cube_entries: dict[tuple[str, str], LedgerEntry] = {}
    # Events that computed cleanly, in claim order; merged after the cube step.
    staged_events: list[_StagedEvent] = []
    # Cube matching runs only with both hooks wired (tests may pass neither).
    cubes = cube_repo if enqueue_cube_appends is not None else None

    for event in events:
        # Per-event isolation (ISSUES I-39): one failing event must never abort
        # the batch — an uncaught raise here would leave the whole claim
        # unprocessed and busy-loop on the offending row every tick. Bad data
        # (BAD_DATA_ERRORS) is logged at error level and drained; any other
        # error is presumed temporary and the event is deferred for retry
        # (#220), up to the retry cap. The event's contributions to the
        # batch structures are staged in locals and merged only once nothing
        # below can raise, so a deferred event leaves no partial work behind.
        try:
            # Deletions never propagate to destinations (ROADMAP §6.4), but
            # they DO mark asset_gc first (spec §7.3): an external proxy
            # DELETE runs nothing app-side, so this mark is what keeps the
            # item's canonical bytes from orphaning. Idempotent against
            # app/pipeline marks (open-key unique index). A mark failure is
            # transient-until-proven-otherwise: defer via the I-38 path (the
            # poison-drain would drain the event with no mark written).
            if event.op == "delete":
                # I-46 guard: the transaction-API write path splits a client
                # PUT into delete+insert events, so a delete event does NOT
                # prove the item is gone. Marking on the delete leg of a
                # replace pair would schedule a LIVE item's canonical bytes
                # for collection. If the item exists right now, this delete
                # was superseded — skip the mark and drain. (A true delete
                # followed by an independent recreate before this claim also
                # skips — the old version's bytes orphan, the I-74 class.)
                try:
                    if await repo.get_item(event.collection_id, event.item_id) is not None:
                        logger.info(
                            "dispatch: delete event for a live item (replace"
                            " pair, I-46) — skipping gc mark",
                            extra={
                                "event_id": event.id,
                                "collection_id": event.collection_id,
                                "item_id": event.item_id,
                            },
                        )
                        continue
                    await mark_delete_gc(event.collection_id, event.item_id)
                except Exception as exc:
                    reason = _give_up_reason(event, [exc], give_up_seconds)
                    if reason is None:
                        deferred[event.id] = retry_delay_seconds(event.dispatch_attempts)
                        logger.warning(
                            "dispatch: gc mark failed, deferring delete event",
                            exc_info=True,
                            extra={
                                "event_id": event.id,
                                "collection_id": event.collection_id,
                                "item_id": event.item_id,
                                "dispatch_attempts": event.dispatch_attempts,
                            },
                        )
                    else:
                        give_up(event, reason, [exc])
                        logger.exception(
                            "dispatch: gc mark failed, giving up on the delete"
                            " event and storing it for replay — canonical bytes"
                            " may be orphaned until then",
                            extra={
                                "event_id": event.id,
                                "collection_id": event.collection_id,
                                "item_id": event.item_id,
                                "dispatch_attempts": event.dispatch_attempts,
                                "dead_letter_reason": reason,
                            },
                        )
                continue
            item = await repo.get_item(event.collection_id, event.item_id)
            if item is None:
                # Race (I-38): the outbox row beat the item's visibility.
                # Bounded retry: release the claim with a cool-off so a later
                # wake re-drives it; at the cap, drain with a loud log. Not
                # stored (#252): with no item there is nothing to replay. A
                # replayed event is never deferred, so it drains (resolves).
                if not event.final and event.dispatch_attempts < MAX_VISIBILITY_ATTEMPTS:
                    deferred[event.id] = VISIBILITY_RETRY_SECONDS
                    logger.info(
                        "dispatch: item not yet visible, deferring event",
                        extra={
                            "event_id": event.id,
                            "collection_id": event.collection_id,
                            "item_id": event.item_id,
                            "dispatch_attempts": event.dispatch_attempts,
                        },
                    )
                else:
                    logger.warning(
                        "dispatch: item never became visible, draining event",
                        extra={
                            "event_id": event.id,
                            "collection_id": event.collection_id,
                            "item_id": event.item_id,
                            "dispatch_attempts": event.dispatch_attempts,
                        },
                    )
                continue
            # Staged gate (spec §7.1): a staged item is visible but not
            # deliverable — route it to finalize instead of delivery. The
            # parse is strict; an href a mint could never have produced
            # raises InvalidKeySegment and takes the poison-drain (retrying
            # cannot fix a malformed href).
            staged_href = _first_staged_href(item)
            if staged_href is not None:
                parts = parse_staged_href(staged_href)
                finalizes.append(
                    {
                        "upload_id": parts.upload_id,
                        "collection_id": event.collection_id,
                        "item_id": event.item_id,
                        "event_op": event.op,
                    }
                )
                logger.info(
                    "dispatch: staged item routed to finalize",
                    extra={
                        "event_id": event.id,
                        "collection_id": event.collection_id,
                        "item_id": event.item_id,
                        "upload_id": parts.upload_id,
                        "event_op": event.op,
                    },
                )
                continue
            # Each part is computed in its own step into per-event locals; a
            # failure is recorded in ``part_errors`` and does not stop the
            # other parts. Nothing touches the claim's batches until the
            # commit point below, so a deferred event leaves no partial work.
            staged_process: list[ProcessMatch] = []
            item_matches: list[Match] = []
            staged_cube: dict[tuple[str, str], LedgerEntry] = {}
            part_errors: dict[str, Exception] = {}
            # Parts that computed fully (only those that applied to this
            # event are listed), and a PERMANENT cube failure (skipped at
            # once, never deferred; see _is_permanent_schema_error).
            ran_parts: list[str] = []
            cube_skipped: Exception | None = None
            # Phase 9 §6: the same landing item may also trigger processes.
            # This runs BEFORE delivery matching and independently of it — a
            # collection can have process sources and no delivery
            # associations, or both, and neither should gate the other.
            if enqueue_process_runs is not None and _wants(event, "process runs"):
                try:
                    if event.collection_id not in source_cache:
                        source_cache[event.collection_id] = await repo.list_process_sources(
                            event.collection_id
                        )
                    staged_process = match_process_sources(item, source_cache[event.collection_id])
                    ran_parts.append("process runs")
                except Exception as exc:
                    part_errors["process runs"] = exc

            if _wants(event, "deliveries"):
                try:
                    if event.collection_id not in assoc_cache:
                        assoc_cache[event.collection_id] = await repo.list_deliver_associations(
                            event.collection_id
                        )
                    item_matches = match_item(item, assoc_cache[event.collection_id])
                    ran_parts.append("deliveries")
                except Exception as exc:
                    part_errors["deliveries"] = exc
            occurred = event.occurred_at.isoformat() if event.occurred_at else None
            # Z-3 (spec §5.2): only an INSERT feeds a cube; update and delete
            # never do (ADR 0022). A failed sink lookup is NEVER cached (a
            # cached empty list would silently skip the cube for every insert
            # in this claim). A TEMPORARY failure (pool timeout, failover) is
            # recorded like any other part failure, so the event defers and
            # retries. A PERMANENT one (the cube tables or schema are missing
            # or unusable: pipeline newer than the DB, plan decision 7) must
            # not stall deliveries: the cube part is skipped at once and the
            # event's other parts dispatch on this handling. That event's
            # cube append is skipped; when the tables may hold sinks (a lossy
            # error) the event is stored with that part owed (#252). The next
            # event checks again, so it heals when the tables appear.
            if cubes is not None and event.op == "insert" and _wants(event, "cube appends"):
                try:
                    if cube_permanent is not None:
                        # Known unusable for this claim: no query, no new log.
                        raise cube_permanent
                    if event.collection_id not in sink_cache:
                        sink_cache[event.collection_id] = await cubes.enabled_sinks_for_source(
                            event.collection_id
                        )
                    sinks = sink_cache[event.collection_id]
                    if sinks:
                        when = _cube_item_datetime(item)
                        for sink in sinks:
                            staged_cube.setdefault(
                                (sink.id, event.item_id),
                                LedgerEntry(
                                    cube_sink_id=sink.id,
                                    item_id=event.item_id,
                                    item_datetime=when
                                    or event.occurred_at
                                    or dt.datetime.now(dt.UTC),
                                    status="pending" if when is not None else "skipped",
                                    reason=None if when is not None else REASON_NO_DATETIME,
                                ),
                            )
                    ran_parts.append("cube appends")
                except Exception as exc:
                    staged_cube = {}
                    if _is_permanent_schema_error(exc):
                        cube_skipped = exc
                        cube_permanent = exc
                    else:
                        part_errors["cube appends"] = exc
            if part_errors:
                ident = {
                    "event_id": event.id,
                    "collection_id": event.collection_id,
                    "item_id": event.item_id,
                    "event_op": event.op,
                    "dispatch_attempts": event.dispatch_attempts,
                }
                reason = _give_up_reason(event, list(part_errors.values()), give_up_seconds)
                if reason is None:
                    # Defer the WHOLE event; none of its parts is merged, so
                    # the retry enqueues each exactly once.
                    deferred[event.id] = retry_delay_seconds(event.dispatch_attempts)
                    for part, exc in part_errors.items():
                        logger.warning(
                            "dispatch: error handling event, deferring for retry",
                            exc_info=exc,
                            extra={
                                **ident,
                                "failed_part": part,
                                "failed_parts": sorted(part_errors),
                            },
                        )
                    continue
                # Final handling (the retry budget is spent, or every failed
                # part is bad data): drain, but still dispatch every part
                # that was fully computed. The failed parts are stored for
                # replay (#252). One record per failed part so each traceback
                # is kept.
                give_up(
                    event,
                    reason,
                    list(part_errors.values()),
                    parts=[part.replace(" ", "_") for part in part_errors],
                )
                for part, exc in part_errors.items():
                    DISPATCH_DROPPED_PARTS.labels(
                        part=part.replace(" ", "_"),
                        reason="bad_data" if reason == REASON_BAD_DATA else "final_handling",
                    ).inc()
                    logger.error(
                        "dispatch: error at the final handling of an event,"
                        " draining it; the failed parts are stored for replay,"
                        " the rest still dispatch",
                        exc_info=exc,
                        extra={
                            **ident,
                            "failed_part": part,
                            "dropped_parts": sorted(part_errors),
                            "dispatched_parts": sorted(ran_parts),
                            "dead_letter_reason": reason,
                        },
                    )
            if cube_skipped is not None:
                # Permanent: counted only for an event that commits (not per
                # deferred handling). The one log per claim is after the loop.
                cube_skip_events += 1
                if _sqlstate(cube_skipped) in LOSSY_SCHEMA_SQLSTATES:
                    DISPATCH_DROPPED_PARTS.labels(part="cube_appends", reason="permanent").inc()
                    give_up(event, REASON_SCHEMA_ERROR, [cube_skipped], parts=[PART_CUBE_APPENDS])
            # Commit point for the event: nothing below can raise. Its parts
            # are merged into the claim's batches after the cube step.
            staged_events.append(_StagedEvent(event, staged_process, item_matches, staged_cube))
        except BAD_DATA_ERRORS as exc:
            # Retrying cannot fix the event's own data: store it and drain it
            # (nothing was merged into the batches), and say so loudly.
            give_up(event, REASON_BAD_DATA, [exc])
            logger.exception(
                "dispatch: event has unusable data, draining without dispatching;"
                " stored for replay",
                extra={
                    "event_id": event.id,
                    "collection_id": event.collection_id,
                    "item_id": event.item_id,
                    "event_op": event.op,
                    "dispatch_attempts": event.dispatch_attempts,
                    "dead_letter_reason": REASON_BAD_DATA,
                },
            )
        except Exception as exc:
            # Presumed temporary (pool timeout, failover) while loading the
            # item: nothing was computed yet, so defer for retry under the
            # give-up budget.
            if _give_up_reason(event, [exc], give_up_seconds) is None:
                deferred[event.id] = retry_delay_seconds(event.dispatch_attempts)
                logger.warning(
                    "dispatch: unexpected error handling event, deferring for retry",
                    exc_info=True,
                    extra={
                        "event_id": event.id,
                        "collection_id": event.collection_id,
                        "item_id": event.item_id,
                        "event_op": event.op,
                        "dispatch_attempts": event.dispatch_attempts,
                    },
                )
            else:
                give_up(event, REASON_RETRY_CAP, [exc])
                logger.exception(
                    "dispatch: unexpected error at the final handling (retry"
                    " budget spent), draining event — its deliveries, process"
                    " runs and cube appends are stored for replay",
                    extra={
                        "event_id": event.id,
                        "collection_id": event.collection_id,
                        "item_id": event.item_id,
                        "event_op": event.op,
                        "dispatch_attempts": event.dispatch_attempts,
                        "dead_letter_reason": REASON_RETRY_CAP,
                    },
                )

    if cube_skip_events and cube_permanent is not None:
        state = _sqlstate(cube_permanent)
        ident = {"sqlstate": state, "affected_events": cube_skip_events}
        if state in LOSSY_SCHEMA_SQLSTATES:
            logger.error(
                "dispatch: cube sink lookup is unusable; the cube appends of"
                " these insert events were skipped and stored for replay;"
                " their other parts dispatched",
                exc_info=cube_permanent,
                extra=ident,
            )
        else:
            # Table/schema absent: no sink can exist, so nothing was lost.
            logger.warning(
                "dispatch: cube tables not present (pipeline newer than the"
                " DB?); no cube sinks checked for these insert events",
                extra=ident,
            )

    # Z-3: ledger rows, then one cube_append per sink with a pending row,
    # before the drain (spec §5.2). First among the post-loop writes: both are
    # idempotent (ON CONFLICT DO NOTHING, queueing_lock), so a retry after a
    # partial success records nothing twice.
    #
    # #262: this step is GUARDED. Its failure must never escape (that left the
    # claim neither drained nor released, so the attempt count never rose and
    # every collection's deliveries stalled). It is the cube part of the events
    # that fed a cube, handled like any other cube part failure (#253): a
    # permanent schema error skips the cube part at once; anything else defers
    # those events whole under the shared retry budget, and once it is spent
    # they dispatch without their cube appends. Either way the skipped cube
    # part is stored for replay (#252). Events that fed no cube are untouched.
    for staged in staged_events:
        for key, entry in staged.cube.items():
            cube_entries.setdefault(key, entry)
    cube_sink_ids: list[str] = []
    if cube_entries and cubes is not None and enqueue_cube_appends is not None:
        entries = list(cube_entries.values())
        try:
            await cubes.record_appends(entries)
            cube_sink_ids = list(
                dict.fromkeys(e.cube_sink_id for e in entries if e.status == "pending")
            )
            if cube_sink_ids:
                await enqueue_cube_appends(cube_sink_ids)
        except Exception as exc:
            cube_entries = {}
            cube_sink_ids = []
            feeders = [st for st in staged_events if st.cube]
            ident = {
                "sqlstate": _sqlstate(exc),
                "affected_events": len(feeders),
                "event_ids": [st.event.id for st in feeders],
            }
            if _is_permanent_schema_error(exc):
                # Retrying cannot help: skip the cube part, dispatch the rest.
                for st in feeders:
                    st.cube = {}
                    DISPATCH_DROPPED_PARTS.labels(part="cube_appends", reason="permanent").inc()
                    give_up(st.event, REASON_SCHEMA_ERROR, [exc], parts=[PART_CUBE_APPENDS])
                logger.error(
                    "dispatch: recording cube appends failed permanently; the"
                    " cube appends of these insert events were skipped and"
                    " stored for replay; their other parts dispatched",
                    exc_info=exc,
                    extra=ident,
                )
            else:
                reasons = {
                    st.event.id: _give_up_reason(st.event, [exc], give_up_seconds)
                    for st in feeders
                }
                final = [st for st in feeders if reasons[st.event.id] is not None]
                retry = [st for st in feeders if reasons[st.event.id] is None]
                for st in final:
                    st.cube = {}
                    DISPATCH_DROPPED_PARTS.labels(
                        part="cube_appends", reason="final_handling"
                    ).inc()
                    give_up(
                        st.event, reasons[st.event.id] or REASON_RETRY_CAP, [exc],
                        parts=[PART_CUBE_APPENDS],
                    )
                if final:
                    logger.error(
                        "dispatch: recording cube appends failed at the final"
                        " handling of these events, draining them; the cube"
                        " appends are stored for replay, the other parts still"
                        " dispatch",
                        exc_info=exc,
                        extra={
                            **ident,
                            "affected_events": len(final),
                            "event_ids": [st.event.id for st in final],
                        },
                    )
                if retry:
                    logger.warning(
                        "dispatch: recording cube appends failed, deferring these events for retry",
                        exc_info=exc,
                        extra={
                            **ident,
                            "affected_events": len(retry),
                            "event_ids": [st.event.id for st in retry],
                        },
                    )
                    retried = {st.event.id for st in retry}
                    for st in retry:
                        deferred[st.event.id] = retry_delay_seconds(st.event.dispatch_attempts)
                    staged_events = [st for st in staged_events if st.event.id not in retried]
    # #252: store the changes given up on, BEFORE anything is enqueued. A
    # deferred event is handled whole again later, so it is not stored now.
    # The upsert is keyed by event id, so a claim handled twice stores one row.
    #
    # If the write fails (the database is the usual reason a change got here,
    # or migration 036 is not applied yet):
    # - a change given up on WHOLE (parts None) is not drained. It goes back
    #   to the outbox with the longest cool-off and reaches this point again,
    #   so it leaves the outbox only once its row exists. Nothing of it was
    #   going to be dispatched, so nothing is held back.
    # - a change given up on in PART is NOT held back: stalling its
    #   deliveries and process runs behind a table that may not exist would
    #   undo #253/#262. Its computed parts dispatch and it drains; the failed
    #   parts go unrecorded, with a warning.
    # - a replayed row (``final``) is the exception: it is held whole. Its
    #   stored row still lists every part owed, and it keeps its claim, so the
    #   retry after the stale-claim window sends nothing twice.
    for event_id in deferred:
        dead.pop(event_id, None)
    #: events that gave up this pass (stored or not): never closed below.
    gave_up = set(dead)
    if dead:
        try:
            await repo.record_dead_letters(list(dead.values()))
        except Exception as exc:
            final_ids = {e.id for e in events if e.final}
            held = sorted(
                event_id
                for event_id, entry in dead.items()
                if entry.parts is None or event_id in final_ids
            )
            unrecorded = sorted(set(dead) - set(held))
            if held:
                logger.exception(
                    "dispatch: given-up events could not be stored; keeping"
                    " them in the outbox for retry",
                    extra={"affected_events": len(held), "event_ids": held},
                )
                for event_id in held:
                    deferred[event_id] = DISPATCH_RETRY_MAX_SECONDS
                staged_events = [st for st in staged_events if st.event.id not in held]
            if unrecorded:
                logger.warning(
                    "dispatch: a partial give-up could not be stored; the"
                    " other parts of these events still dispatch and the"
                    " failed parts are not recorded for replay",
                    exc_info=exc,
                    extra={
                        "affected_events": len(unrecorded),
                        "event_ids": unrecorded,
                        "unrecorded_parts": sorted(
                            {part for i in unrecorded for part in dead[i].parts or ()}
                        ),
                        "sqlstate": _sqlstate(exc),
                    },
                )
            dead = {}
    # Merge the surviving events' parts into the claim's batches.
    for staged in staged_events:
        event = staged.event
        occurred = event.occurred_at.isoformat() if event.occurred_at else None
        for pm in staged.process:
            batch = process_batches.setdefault(
                pm.source_id,
                {
                    "source_id": pm.source_id,
                    "process_id": pm.process_id,
                    "items": [],
                },
            )
            # GOES spec §3: the run needs the collection (to look the
            # document up) and the op (surfaced in the manifest).
            batch["items"].append(
                {
                    "item_id": pm.item_id,
                    "collection_id": event.collection_id,
                    "op": event.op,
                }
            )
        for m in staged.matches:
            batch = batches.setdefault(
                m.association_id,
                {"association_id": m.association_id, "items": []},
            )
            batch["items"].append(
                {
                    "item_id": m.item_id,
                    "asset_keys": list(m.asset_keys),
                    "item_created_at": occurred,
                }
            )
        matches.extend(staged.matches)

    if finalizes:
        await enqueue_finalize(finalizes)
    if process_batches and enqueue_process_runs is not None:
        await enqueue_process_runs(list(process_batches.values()))
    if batches:
        await enqueue(list(batches.values()))
    done = [e.id for e in events if e.id not in deferred]
    # #252: an event that completed with no give-up may still have an open
    # row from an earlier handling that stored it and then failed before the
    # drain (an enqueue raised, or the worker died; the claim went stale and
    # was handled again). Close it, or the alert is false and a replay would
    # dispatch the change twice. Guarded: this must never stall the outbox
    # (it fails on every claim until migration 036 is applied).
    completed = [event_id for event_id in done if event_id not in gave_up]
    if completed:
        try:
            await repo.close_dead_letters(completed)
        except Exception as exc:
            logger.warning(
                "dispatch: open dead-letter rows of completed events could"
                " not be closed",
                exc_info=True,
                extra={"affected_events": len(completed), "sqlstate": _sqlstate(exc)},
            )
    await repo.mark_processed(done)
    by_delay: dict[int, list[int]] = {}
    for event_id, delay in deferred.items():
        by_delay.setdefault(delay, []).append(event_id)
    for delay, event_ids in sorted(by_delay.items()):
        await repo.release_for_retry(sorted(event_ids), delay)
    return DispatchResult(
        claimed=len(events),
        matches=matches,
        finalizes=len(finalizes),
        process_runs=len(process_batches),
        cube_rows=len(cube_entries),
        cube_sinks=len(cube_sink_ids),
        dead_letters=len(dead),
    )


async def dispatch_until_empty(
    repo: DispatchRepo,
    enqueue: EnqueueDeliveries,
    *,
    enqueue_finalize: EnqueueFinalizes,
    mark_delete_gc: MarkDeleteGc,
    enqueue_process_runs: EnqueueProcessRuns | None = None,
    cube_repo: CubeRepo | None = None,
    enqueue_cube_appends: EnqueueCubeAppends | None = None,
    batch_size: int = 100,
    max_batches: int = 1000,
    give_up_seconds: int = DEFAULT_GIVE_UP_SECONDS,
) -> int:
    """Run dispatch_once until a claim comes back empty (or the safety cap);
    returns the total match count. A count, not the accumulated Match lists —
    the wake paths only log it, and holding up to max_batches * batch_size
    Match objects across a large drain would be pure ballast.

    Deferred I-38 events don't spin this loop: their cool-off keeps them out of
    the claim window, so the terminating empty claim still happens.
    """
    total = 0
    for _ in range(max_batches):
        result = await dispatch_once(
            repo,
            enqueue,
            enqueue_finalize=enqueue_finalize,
            mark_delete_gc=mark_delete_gc,
            enqueue_process_runs=enqueue_process_runs,
            cube_repo=cube_repo,
            enqueue_cube_appends=enqueue_cube_appends,
            batch_size=batch_size,
            give_up_seconds=give_up_seconds,
        )
        if not result.claimed:
            break
        total += len(result.matches)
    else:
        logger.warning(
            "dispatch hit its per-wake batch cap; more may remain",
            extra={"max_batches": max_batches, "batch_size": batch_size},
        )
    return total
