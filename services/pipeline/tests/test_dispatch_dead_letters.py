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
    assert repo.dead_letters[7]["replay_claimed"] is False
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


async def test_a_failed_store_keeps_the_change_in_the_outbox(caplog):
    """A change leaves the outbox only once its row exists."""
    repo = FakeDispatchRepo(
        events=[
            _event(1, "a", attempts=CAP),
            _event(2, "b", collection="other"),
        ],
        associations=ASSOC,
        process_sources={**SOURCES, "other": []},
        items={("c", "a"): _item("a"), ("other", "b"): _item("b")},
    )
    repo.record_error = TimeoutError("pool timeout")

    async def _assoc(collection_id):
        if collection_id == "c":
            raise TimeoutError("assoc timeout")
        return []

    repo.list_deliver_associations = _assoc
    h = Harness(repo)
    with caplog.at_level("ERROR"):
        result = await h.dispatch()
    # Event 1 is neither drained nor partly dispatched; event 2 is untouched.
    assert repo.processed == [2]
    assert repo.released == [([1], DISPATCH_RETRY_MAX_SECONDS)]
    assert h.runs == [] and h.deliveries == []
    assert repo.dead_letters == {} and result.dead_letters == 0
    assert any("could not be stored" in r.getMessage() for r in caplog.records)
    # The store recovers: the next handling stores it and sends the rest once.
    repo.record_error = None
    repo.make_due([1])
    await h.dispatch()
    assert repo.processed == [2, 1]
    assert h.ran() == ["a"]
    assert [d.parts for d in repo.open_dead_letters()] == [("deliveries",)]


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
    assert row["resolution"] is None and row["replay_claimed"] is True
    # Claimed, so the same wake does not pick it up again.
    assert (await h.replay()).claimed == 0
