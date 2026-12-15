"""#252: changes the dispatcher gives up on are stored, and can be replayed.

``FakeDispatchRepo.dead_letters`` mirrors ``stac_higher.dispatch_dead_letters``
(upsert on event_id, the replay flag and claim, the resolution);
``request_replay`` stands in for the app's replay route.
"""

import pytest

from _dispatch_fake import GIVE_UP_ATTEMPTS as CAP
from _dispatch_fake import FakeDispatchRepo
from pipeline.delivery.matcher import DeliverAssociation
from pipeline.dispatcher.loop import (
    DEFAULT_GIVE_UP_SECONDS,
    DISPATCH_RETRY_MAX_SECONDS,
    MAX_VISIBILITY_ATTEMPTS,
    dispatch_once,
    dispatch_until_empty,
    retries_exhausted,
    retry_delay_seconds,
)
from pipeline.dispatcher.replay import ReplayDispatchRepo
from pipeline.dispatcher.repo import ItemEvent
from pipeline.process.matcher import ProcessSource

pytestmark = pytest.mark.asyncio

ASSOC = {"c": [DeliverAssociation("a1", "c", {"path_template": "{filename}"})]}
SOURCES = {
    "c": [
        ProcessSource(
            id="s1", process_id="p1", collection_id="c", trigger={"kind": "item_event"}
        )
    ]
}


def _event(event_id, item_id, *, attempts=0, op="insert", collection="c"):
    return ItemEvent(
        id=event_id,
        collection_id=collection,
        item_id=item_id,
        op=op,
        dispatch_attempts=attempts,
    )


def _item(item_id):
    return {"id": item_id, "collection": "c", "properties": {}, "assets": {"data": {}}}


class Harness:
    """A fake repo plus collectors for everything dispatch hands on."""

    def __init__(self, repo):
        self.repo = repo
        self.deliveries: list[list[dict]] = []
        self.runs: list[list[dict]] = []
        self.finalizes: list[list[dict]] = []
        self.marks: list[tuple[str, str]] = []
        self.mark_error: Exception | None = None

    async def _deliver(self, batches):
        self.deliveries.append(batches)

    async def _runs(self, batches):
        self.runs.append(batches)

    async def _finalize(self, payloads):
        self.finalizes.append(payloads)

    async def _mark(self, collection_id, item_id):
        if self.mark_error is not None:
            raise self.mark_error
        self.marks.append((collection_id, item_id))

    def _kwargs(self):
        return {
            "enqueue_finalize": self._finalize,
            "mark_delete_gc": self._mark,
            "enqueue_process_runs": self._runs,
        }

    async def dispatch(self, **extra):
        return await dispatch_once(self.repo, self._deliver, **self._kwargs(), **extra)

    async def replay(self):
        return await dispatch_once(ReplayDispatchRepo(self.repo), self._deliver, **self._kwargs())

    def delivered(self):
        return [i["item_id"] for call in self.deliveries for b in call for i in b["items"]]

    def ran(self):
        return [i["item_id"] for call in self.runs for b in call for i in b["items"]]


class _FlakyRepo(FakeDispatchRepo):
    """get_item raises while ``healthy`` is False."""

    healthy: bool = False

    async def get_item(self, collection_id, item_id):
        if not self.healthy:
            raise TimeoutError("pool timeout")
        return await super().get_item(collection_id, item_id)


class _NoAssociations(FakeDispatchRepo):
    """The delivery lookup raises while ``healthy`` is False."""

    healthy: bool = False

    async def list_deliver_associations(self, collection_id):
        if not self.healthy:
            raise TimeoutError("assoc timeout")
        return await super().list_deliver_associations(collection_id)


# --------------------------------------------------------------------------- #
# the retry budget (D4)


async def test_backoff_doubles_from_15_seconds_to_a_5_minute_ceiling():
    assert [retry_delay_seconds(n) for n in range(7)] == [15, 30, 60, 120, 240, 300, 300]
    assert retry_delay_seconds(500) == DISPATCH_RETRY_MAX_SECONDS


async def test_the_default_budget_is_about_an_hour_of_cool_offs():
    assert CAP == 16
    assert not retries_exhausted(CAP - 1, DEFAULT_GIVE_UP_SECONDS)
    assert sum(retry_delay_seconds(n) for n in range(CAP)) >= 3600
    # A shorter budget gives up sooner; attempts alone decide it.
    assert retries_exhausted(3, 100) and not retries_exhausted(2, 100)


async def test_a_temporary_error_defers_with_the_backoff_for_its_attempt():
    repo = _FlakyRepo(
        events=[
            _event(1, "a"),
            _event(2, "b", attempts=3),
            _event(3, "d", attempts=3),
        ]
    )
    h = Harness(repo)
    await h.dispatch()
    assert repo.processed == [] and repo.dead_letters == {}
    assert sorted(repo.released) == [([1], 15), ([2, 3], 120)]


async def test_a_change_older_than_the_old_cap_is_still_retried():
    """The #220 cap (5 retries) lost a change in about a minute of outage."""
    repo = _FlakyRepo(
        events=[
            ItemEvent(
                id=1,
                collection_id="c",
                item_id="a",
                op="insert",
                dispatch_attempts=MAX_VISIBILITY_ATTEMPTS + 1,
            )
        ]
    )
    await Harness(repo).dispatch()
    assert repo.processed == [] and repo.dead_letters == {}
    assert repo.released == [([1], 300)]


async def test_the_budget_is_a_setting():
    repo = _FlakyRepo(
        events=[_event(1, "a", attempts=3)]
    )
    await Harness(repo).dispatch(give_up_seconds=100)
    assert repo.processed == [1]
    assert [d.reason for d in repo.open_dead_letters()] == ["retry_cap"]


# --------------------------------------------------------------------------- #
# the acceptance criterion: drained at the cap → stored → replayable


async def test_a_change_drained_at_the_cap_lands_in_the_table_and_can_be_replayed(caplog):
    repo = _FlakyRepo(
        events=[_event(7, "a", attempts=CAP)],
        associations=ASSOC,
        process_sources=SOURCES,
        items={("c", "a"): _item("a")},
    )
    h = Harness(repo)
    with caplog.at_level("ERROR"):
        result = await h.dispatch()
    # Given up: drained from the outbox, nothing handed on, one stored row.
    assert repo.processed == [7] and repo.released == []
    assert h.deliveries == [] and h.runs == []
    assert result.dead_letters == 1
    (row,) = repo.open_dead_letters()
    assert (row.event_id, row.collection_id, row.item_id, row.op) == (7, "c", "a", "insert")
    assert row.reason == "retry_cap" and row.parts is None
    assert row.attempts == CAP + 1
    assert row.error == "TimeoutError"
    rec = next(r for r in caplog.records if r.levelname == "ERROR")
    assert rec.event_id == 7 and rec.dead_letter_reason == "retry_cap"

    # Not flagged: the replay drain has nothing to do.
    assert (await h.replay()).claimed == 0

    # The fault clears and an operator asks for a replay.
    repo.healthy = True
    assert repo.request_replay([7]) == 1
    replayed = await h.replay()
    assert replayed.claimed == 1
    assert h.delivered() == ["a"] and h.ran() == ["a"]
    assert repo.open_dead_letters() == []
    assert repo.dead_letters[7]["resolution"] == "replayed"
    # Resolved rows are not replayed twice.
    assert (await h.replay()).claimed == 0
    assert len(h.deliveries) == 1


async def test_a_replay_that_fails_again_stays_open_with_new_reason_and_attempts():
    repo = _FlakyRepo(
        events=[_event(7, "a", attempts=CAP)],
        associations=ASSOC,
        items={("c", "a"): _item("a")},
    )
    h = Harness(repo)
    await h.dispatch()
    repo.request_replay([7])
    await h.replay()  # still failing: no deferral, straight back to the row
    assert h.deliveries == []
    (row,) = repo.open_dead_letters()
    assert row.attempts == CAP + 2 and row.reason == "retry_cap"
    assert repo.dead_letters[7]["replay_requested"] is False
    assert repo.dead_letters[7]["replay_claimed"] is None
    # The flag is gone, so the drain does not spin on it.
    assert await dispatch_until_empty(
        ReplayDispatchRepo(repo), h._deliver, enqueue_finalize=h._finalize, mark_delete_gc=h._mark
    ) == 0
    # A second request, with the fault gone, recovers it.
    repo.healthy = True
    repo.request_replay([7])
    await h.replay()
    assert h.delivered() == ["a"] and repo.open_dead_letters() == []


async def test_a_replay_of_an_item_that_is_gone_resolves_the_row():
    repo = _FlakyRepo(
        events=[_event(7, "a", attempts=CAP)],
        associations=ASSOC,
    )
    h = Harness(repo)
    await h.dispatch()
    repo.healthy = True  # the item was deleted meanwhile: get_item is None
    repo.request_replay([7])
    await h.replay()
    assert h.deliveries == [] and repo.released == []
    assert repo.dead_letters[7]["resolution"] == "replayed"


# --------------------------------------------------------------------------- #
# what else is stored


async def test_bad_data_is_stored_at_once():
    item = _item("a")
    item["assets"] = {"data": {"href": "staging://../evil"}}
    repo = FakeDispatchRepo(
        events=[_event(1, "a")],
        items={("c", "a"): item},
    )
    h = Harness(repo)
    await h.dispatch()
    assert repo.processed == [1] and repo.released == []
    (row,) = repo.open_dead_letters()
    assert row.reason == "bad_data" and row.parts is None and row.attempts == 1
    assert row.error.startswith("InvalidKeySegment")


@pytest.mark.parametrize("assets", [["not", "a", "mapping"], 7])
async def test_a_data_shape_error_is_bad_data_not_a_temporary_fault(assets):
    """D5: an odd item raises TypeError / AttributeError; retrying cannot help."""
    item = _item("a")
    item["assets"] = assets
    repo = FakeDispatchRepo(
        events=[_event(1, "a")],
        associations=ASSOC,
        items={("c", "a"): item},
    )
    await Harness(repo).dispatch()
    assert repo.processed == [1] and repo.released == []
    assert [d.reason for d in repo.open_dead_letters()] == ["bad_data"]


async def test_a_part_failing_at_the_cap_stores_only_that_part_and_replay_sends_only_it():
    repo = _NoAssociations(
        events=[_event(1, "a", attempts=CAP)],
        associations=ASSOC,
        process_sources=SOURCES,
        items={("c", "a"): _item("a")},
    )
    h = Harness(repo)
    await h.dispatch()
    # #253: the process run that computed still goes out on the final handling.
    assert h.ran() == ["a"] and h.deliveries == []
    (row,) = repo.open_dead_letters()
    assert row.parts == ("deliveries",) and row.reason == "retry_cap"

    repo.healthy = True
    repo.request_replay([1])
    await h.replay()
    assert h.delivered() == ["a"]
    assert h.ran() == ["a"]  # NOT run a second time
    assert repo.open_dead_letters() == []


async def test_a_whole_event_failure_on_a_partial_replay_keeps_the_parts():
    """A replay limited to one part that cannot even load the item must not
    widen the row to the whole change."""

    class _Both(_NoAssociations):
        item_down: bool = False

        async def get_item(self, collection_id, item_id):
            if self.item_down:
                raise TimeoutError("pool timeout")
            return await super().get_item(collection_id, item_id)

    repo = _Both(
        events=[_event(1, "a", attempts=CAP)],
        associations=ASSOC,
        items={("c", "a"): _item("a")},
    )
    h = Harness(repo)
    await h.dispatch()
    repo.item_down = True
    repo.request_replay([1])
    await h.replay()
    (row,) = repo.open_dead_letters()
    assert row.parts == ("deliveries",)


async def test_a_delete_whose_gc_mark_fails_at_the_cap_is_stored_and_replayable():
    repo = FakeDispatchRepo(
        events=[_event(2, "gone", attempts=CAP, op="delete")]
    )
    h = Harness(repo)
    h.mark_error = RuntimeError("db down")
    await h.dispatch()
    assert repo.processed == [2]
    (row,) = repo.open_dead_letters()
    assert row.op == "delete" and row.reason == "retry_cap" and row.parts is None
    h.mark_error = None
    repo.request_replay([2])
    await h.replay()
    assert h.marks == [("c", "gone")]
    assert repo.open_dead_letters() == []


async def test_an_item_that_never_became_visible_is_not_stored():
    """I-38: there is no item, so nothing to dispatch and nothing to replay."""
    repo = FakeDispatchRepo(
        events=[
            ItemEvent(
                id=3,
                collection_id="c",
                item_id="race",
                op="insert",
                dispatch_attempts=MAX_VISIBILITY_ATTEMPTS,
            )
        ],
        associations=ASSOC,
    )
    await Harness(repo).dispatch()
    assert repo.processed == [3] and repo.dead_letters == {}


# --------------------------------------------------------------------------- #
# the store itself failing


async def test_a_failed_store_keeps_a_wholly_given_up_change_in_the_outbox(caplog):
    """A change that was not dispatched at all leaves the outbox only once its
    row exists."""
    repo = _FlakyRepo(
        events=[
            _event(1, "a", attempts=CAP),
            _event(2, "b", collection="other"),
        ],
        associations=ASSOC,
        items={("c", "a"): _item("a"), ("other", "b"): _item("b")},
    )
    repo.record_error = TimeoutError("pool timeout")

    async def _get_item(collection_id, item_id):
        if collection_id == "c":
            raise TimeoutError("pool timeout")
        return _item(item_id)

    repo.get_item = _get_item
    h = Harness(repo)
    with caplog.at_level("ERROR"):
        result = await h.dispatch()
    # Event 1 is not drained; event 2 is untouched by the failure.
    assert repo.processed == [2]
    assert repo.released == [([1], DISPATCH_RETRY_MAX_SECONDS)]
    assert repo.dead_letters == {} and result.dead_letters == 0
    rec = next(r for r in caplog.records if "could not be stored" in r.getMessage())
    assert rec.event_ids == [1]
    # The store recovers: the next handling stores it and drains it.
    repo.record_error = None
    repo.make_due([1])
    await h.dispatch()
    assert repo.processed == [2, 1]
    assert [d.parts for d in repo.open_dead_letters()] == [None]


async def test_a_failed_store_does_not_hold_back_the_parts_that_computed(caplog):
    """Review of #252: a PARTIAL give-up whose row cannot be written (for
    example migration 036 is not applied) must not stall the change's other
    parts. They dispatch, the event drains, and the loss is logged."""
    repo = _NoAssociations(
        events=[_event(1, "a", attempts=CAP)],
        associations=ASSOC,
        process_sources=SOURCES,
        items={("c", "a"): _item("a")},
    )
    repo.record_error = TimeoutError("pool timeout")
    h = Harness(repo)
    with caplog.at_level("WARNING"):
        result = await h.dispatch()
    assert h.ran() == ["a"]  # the process run that computed went out
    assert repo.processed == [1] and repo.released == []
    assert repo.dead_letters == {} and result.dead_letters == 0
    rec = next(r for r in caplog.records if "partial give-up" in r.getMessage())
    assert rec.levelname == "WARNING"
    assert rec.event_ids == [1] and rec.unrecorded_parts == ["deliveries"]
    assert rec.exc_info is not None


async def test_a_mixed_failed_store_holds_only_the_whole_changes():
    class _Mixed(_NoAssociations):
        async def get_item(self, collection_id, item_id):
            if item_id == "whole":
                raise TimeoutError("pool timeout")
            return await super().get_item(collection_id, item_id)

    repo = _Mixed(
        events=[_event(1, "whole", attempts=CAP), _event(2, "part", attempts=CAP)],
        associations=ASSOC,
        process_sources=SOURCES,
        items={("c", "whole"): _item("whole"), ("c", "part"): _item("part")},
    )
    repo.record_error = TimeoutError("pool timeout")
    h = Harness(repo)
    await h.dispatch()
    assert h.ran() == ["part"]
    assert repo.processed == [2]
    assert repo.released == [([1], DISPATCH_RETRY_MAX_SECONDS)]


# --------------------------------------------------------------------------- #
# review of #252: a stored row must not outlive a change that dispatched


async def test_a_row_stored_before_a_failed_enqueue_is_closed_when_the_change_later_dispatches():
    """The row is written before the enqueues. If an enqueue then raises, the
    claim is neither drained nor released; after the stale-claim window the
    event is handled again and may dispatch in full. Its row must close, or
    the alert is false and a replay would dispatch the change twice."""
    repo = _NoAssociations(
        events=[_event(1, "a", attempts=CAP)],
        associations=ASSOC,
        process_sources=SOURCES,
        items={("c", "a"): _item("a")},
    )
    h = Harness(repo)

    async def _queue_down(_batches):
        raise ConnectionError("queue down")

    with pytest.raises(ConnectionError):
        await dispatch_once(
            repo,
            h._deliver,
            enqueue_finalize=h._finalize,
            mark_delete_gc=h._mark,
            enqueue_process_runs=_queue_down,
        )
    # Stored, but the event is still claimed and not drained.
    assert [d.parts for d in repo.open_dead_letters()] == [("deliveries",)]
    assert repo.processed == []

    # The claim goes stale; the fault is gone; the event dispatches in full.
    repo.claimed.discard(1)
    repo.healthy = True
    await h.dispatch()
    assert h.delivered() == ["a"] and h.ran() == ["a"]
    assert repo.processed == [1]
    assert repo.open_dead_letters() == []
    assert repo.dead_letters[1]["resolution"] == "dispatched"
    # Nothing is left to replay.
    assert repo.request_replay([1]) == 0
    assert (await h.replay()).claimed == 0
    assert len(h.deliveries) == 1


async def test_only_events_that_completed_without_a_give_up_are_closed():
    repo = _FlakyRepo(
        events=[_event(1, "a", attempts=CAP), _event(2, "b"), _event(3, "c")],
        associations=ASSOC,
        items={("c", "a"): _item("a")},
    )

    async def _get_item(collection_id, item_id):
        if item_id == "a":
            raise TimeoutError("pool timeout")
        if item_id == "c":
            return None  # not yet visible: deferred
        return _item(item_id)

    repo.get_item = _get_item
    h = Harness(repo)
    await h.dispatch()
    assert repo.closed == [[2]]  # not the given-up one, not the deferred one
    assert [d.event_id for d in repo.open_dead_letters()] == [1]


async def test_a_failed_close_never_stalls_the_outbox(caplog):
    """On a database without migration 036 the close fails on every claim."""
    repo = FakeDispatchRepo(
        events=[_event(1, "a")], associations=ASSOC, items={("c", "a"): _item("a")}
    )
    repo.close_error = RuntimeError("relation does not exist")
    h = Harness(repo)
    with caplog.at_level("WARNING"):
        await h.dispatch()
    assert h.delivered() == ["a"] and repo.processed == [1]
    rec = next(r for r in caplog.records if "could not be closed" in r.getMessage())
    assert rec.levelname == "WARNING" and rec.affected_events == 1


async def test_storing_again_reopens_a_replayed_row_but_never_a_dismissed_one():
    repo = _FlakyRepo(events=[_event(1, "a", attempts=CAP), _event(2, "b", attempts=CAP)])
    h = Harness(repo)
    await h.dispatch()
    repo.dead_letters[1]["resolution"] = "replayed"
    repo.dismiss([2])
    # Both events are handled again (a claim re-driven after a crash).
    repo.processed.clear()
    repo.claimed.clear()
    await h.dispatch()
    assert repo.dead_letters[1]["resolution"] is None
    assert repo.dead_letters[2]["resolution"] == "dismissed"


async def test_a_replay_does_not_close_its_own_row_as_dispatched():
    repo = _FlakyRepo(
        events=[_event(7, "a", attempts=CAP)],
        associations=ASSOC,
        items={("c", "a"): _item("a")},
    )
    h = Harness(repo)
    await h.dispatch()
    repo.healthy = True
    repo.request_replay([7])
    await h.replay()
    assert repo.dead_letters[7]["resolution"] == "replayed"
    assert repo.closed == []


# --------------------------------------------------------------------------- #
# review of #252: a failed replay must never be resolved as replayed


async def test_a_failed_replay_reclaimed_by_an_overlapping_poll_is_not_resolved():
    """The replay fails and is re-recorded (flag and claim cleared). Before
    this pass reaches mark_replayed, an operator flags the row again and an
    overlapping poll claims it. The first pass must not resolve it."""

    class _Raced(_FlakyRepo):
        race: bool = False

        async def record_dead_letters(self, entries):
            await super().record_dead_letters(entries)
            if self.race:
                self.race = False
                self.request_replay([e.event_id for e in entries])
                await self.claim_replays(10)  # the overlapping poll's claim

    repo = _Raced(
        events=[_event(7, "a", attempts=CAP)],
        associations=ASSOC,
        items={("c", "a"): _item("a")},
    )
    h = Harness(repo)
    await h.dispatch()
    repo.request_replay([7])
    repo.race = True
    await h.replay()
    row = repo.dead_letters[7]
    assert row["resolution"] is None  # nothing was delivered
    assert row["replay_claimed"] is not None  # the other poll still holds it
    assert h.deliveries == []


async def test_mark_replayed_matches_the_claim_it_was_given():
    """The table-level guard: a row claimed again since is left alone."""
    repo = _FlakyRepo(events=[_event(7, "a", attempts=CAP)])
    await Harness(repo).dispatch()
    repo.request_replay([7])
    (first,) = await repo.claim_replays(10)
    assert first.replay_claimed_at is not None
    # Released and claimed again by someone else.
    repo.dead_letters[7]["replay_claimed"] = None
    (second,) = await repo.claim_replays(10)
    assert second.replay_claimed_at != first.replay_claimed_at
    await repo.mark_replayed([(7, first.replay_claimed_at)])
    assert repo.dead_letters[7]["resolution"] is None
    await repo.mark_replayed([(7, second.replay_claimed_at)])
    assert repo.dead_letters[7]["resolution"] == "replayed"


async def test_a_partial_replay_whose_store_fails_is_held_not_half_dispatched():
    """Item 3 is for outbox events. A replayed row that cannot be re-recorded
    keeps its claim and dispatches nothing, so the retry after the stale-claim
    window does not send the computed parts twice."""

    repo = _NoAssociations(
        events=[_event(1, "a", attempts=CAP)],
        associations=ASSOC,
        process_sources=SOURCES,
        items={("c", "a"): _item("a")},
    )
    h = Harness(repo)

    async def _no_sources(_collection_id):
        raise TimeoutError("sources timeout")

    repo.list_process_sources = _no_sources
    await h.dispatch()  # both parts owed
    assert [d.parts for d in repo.open_dead_letters()] == [("deliveries", "process_runs")]
    # Replay: deliveries now work, process runs still fail, the store is down.
    repo.healthy = True
    repo.request_replay([1])
    repo.record_error = TimeoutError("pool timeout")
    await h.replay()
    assert h.deliveries == []
    row = repo.dead_letters[1]
    assert row["resolution"] is None and row["replay_claimed"] is not None
    assert row["entry"].parts == ("deliveries", "process_runs")


async def test_a_failed_store_on_replay_leaves_the_row_claimed_not_resolved():
    repo = _FlakyRepo(
        events=[_event(7, "a", attempts=CAP)],
        associations=ASSOC,
        items={("c", "a"): _item("a")},
    )
    h = Harness(repo)
    await h.dispatch()
    repo.request_replay([7])
    repo.record_error = TimeoutError("pool timeout")
    await h.replay()
    row = repo.dead_letters[7]
    assert row["resolution"] is None and row["replay_claimed"] is not None
    # Claimed, so the same wake does not pick it up again.
    assert (await h.replay()).claimed == 0
