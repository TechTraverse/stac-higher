"""Z-3 dispatcher matching (virtual cube spec §5.2)."""

import datetime as dt

import pytest

from _cube_fake import FakeCubeRepo, FakeSink
from _dispatch_fake import FakeDispatchRepo
from pipeline.config import Settings
from pipeline.cubes.repo import REASON_NO_DATETIME
from pipeline.delivery.matcher import DeliverAssociation
from pipeline.dispatcher.loop import dispatch_once, dispatch_until_empty
from pipeline.dispatcher.replay import ReplayDispatchRepo
from pipeline.dispatcher.repo import ItemEvent
from pipeline.jobs.cubes import JOB_CUBE_APPEND, cube_append_enqueuer, enqueue_cube_append
from pipeline.jobs.cubes import register as register_cube_jobs
from pipeline.queue.memory import InMemoryQueue

pytestmark = pytest.mark.asyncio

T0 = dt.datetime(2026, 10, 3, 17, 2, 36, 714359, tzinfo=dt.UTC)


def _item(item_id, collection="src", **properties):
    properties.setdefault("datetime", "2026-10-03T17:02:36.714359936Z")
    return {
        "id": item_id,
        "collection": collection,
        "properties": properties,
        "assets": {"data": {"href": f"s3://noaa-goes19/{item_id}.nc"}},
    }


def _event(event_id, item_id, op="insert", collection="src"):
    return ItemEvent(
        id=event_id,
        collection_id=collection,
        item_id=item_id,
        op=op,
        occurred_at=dt.datetime(2026, 10, 3, 18, 0, tzinfo=dt.UTC),
    )


async def _noop(*_args):
    return None


class Harness:
    """A dispatch repo + cube repo + in-memory queue with the real cube jobs."""

    def __init__(self, sinks=None):
        self.repo = FakeDispatchRepo()
        self.cubes = FakeCubeRepo(
            sinks=sinks
            if sinks is not None
            else [FakeSink("s1", "src", "cube1"), FakeSink("other", "elsewhere", "cube2")]
        )
        self.queue = InMemoryQueue()
        register_cube_jobs(self.queue, Settings.from_env(env={}), repo=self.cubes)
        self.deliveries: list[list[dict]] = []
        self.finalizes: list[dict] = []

    def add(self, event, item=None):
        self.repo.events.append(event)
        if item is not None:
            self.repo.items[(event.collection_id, event.item_id)] = item

    def deliver_to(self, association_id="d1"):
        # match_item needs a parseable config: path_template is required.
        self.repo.associations["src"] = [
            DeliverAssociation(
                id=association_id, collection_id="src", config={"path_template": "{filename}"}
            )
        ]

    async def _deliver(self, batches):
        self.deliveries.append(batches)

    async def _finalize(self, payloads):
        self.finalizes.extend(payloads)

    async def dispatch(self):
        return await dispatch_once(
            self.repo,
            self._deliver,
            enqueue_finalize=self._finalize,
            mark_delete_gc=_noop,
            cube_repo=self.cubes,
            enqueue_cube_appends=cube_append_enqueuer(self.queue),
        )

    def cube_jobs(self):
        return [j.payload["cube_sink_id"] for j in self.queue.jobs if j.name == JOB_CUBE_APPEND]


async def test_insert_on_a_source_writes_a_pending_row_and_wakes_the_sink():
    h = Harness()
    h.add(_event(1, "a"), _item("a"))
    result = await h.dispatch()
    [row] = h.cubes.rows("s1")
    assert (row.item_id, row.item_datetime, row.status, row.reason) == ("a", T0, "pending", None)
    assert h.cube_jobs() == ["s1"]
    job = h.queue.jobs[0]
    assert job.lock == job.queueing_lock == "cube:s1"
    assert h.repo.processed == [1]
    assert (result.cube_rows, result.cube_sinks) == (1, 1)


async def test_update_and_delete_events_never_match():
    h = Harness()
    h.add(_event(1, "a", op="update"), _item("a"))
    h.add(_event(2, "b", op="delete"))
    await h.dispatch()
    assert h.cubes.ledger == {}
    assert h.cube_jobs() == []
    assert sorted(h.repo.processed) == [1, 2]


async def test_a_put_delete_plus_insert_writes_one_row():
    h = Harness()
    h.add(_event(1, "a", op="delete"), _item("a"))  # the item is live: replace pair
    h.add(_event(2, "a", op="insert"))
    await h.dispatch()
    # The same PUT replayed later (another delete + insert) adds nothing.
    h.add(_event(3, "a", op="delete"))
    h.add(_event(4, "a", op="insert"))
    await h.dispatch()
    assert [r.item_id for r in h.cubes.rows("s1")] == ["a"]
    assert sorted(h.repo.processed) == [1, 2, 3, 4]


async def test_a_coalesced_enqueue_still_drains_the_event():
    h = Harness()
    await enqueue_cube_append(h.queue, "s1")  # a job is already waiting
    h.add(_event(1, "a"), _item("a"))
    await h.dispatch()
    assert h.cube_jobs() == ["s1"]  # no second job
    assert h.cubes.rows("s1")[0].status == "pending"  # the waiting job will read it
    assert h.repo.processed == [1]


async def test_a_sink_on_another_collection_is_untouched():
    h = Harness()
    h.add(_event(1, "a"), _item("a"))
    await h.dispatch()
    assert h.cubes.rows("other") == []
    assert "other" not in h.cube_jobs()


async def test_no_datetime_is_skipped_and_wakes_nothing():
    h = Harness()
    item = _item("a")
    item["properties"] = {"datetime": None}
    h.add(_event(1, "a"), item)
    await h.dispatch()
    [row] = h.cubes.rows("s1")
    assert (row.status, row.reason) == ("skipped", REASON_NO_DATETIME)
    assert row.item_datetime == dt.datetime(2026, 10, 3, 18, 0, tzinfo=dt.UTC)  # occurred_at
    assert h.cube_jobs() == []


async def test_start_datetime_is_the_fallback():
    h = Harness()
    item = _item("a", datetime=None, start_datetime="2026-10-03T17:00:00Z")
    h.add(_event(1, "a"), item)
    await h.dispatch()
    assert h.cubes.rows("s1")[0].item_datetime == dt.datetime(2026, 10, 3, 17, 0, tzinfo=dt.UTC)


async def test_an_unparseable_datetime_counts_as_missing():
    h = Harness()
    h.add(_event(1, "a"), _item("a", datetime="yesterday"))
    await h.dispatch()
    assert h.cubes.rows("s1")[0].reason == REASON_NO_DATETIME


async def test_nanosecond_datetime_lands_as_microseconds():
    h = Harness()
    h.add(_event(1, "a"), _item("a", datetime="2026-10-03T17:02:36.714359936Z"))
    await h.dispatch()
    assert h.cubes.rows("s1")[0].item_datetime == T0


async def test_one_job_per_sink_however_many_items():
    h = Harness(sinks=[FakeSink("s1", "src", "cube1"), FakeSink("s2", "src", "cube2")])
    for n in range(50):
        h.add(_event(n + 1, f"i{n}"), _item(f"i{n}"))
    result = await h.dispatch()
    assert sorted(h.cube_jobs()) == ["s1", "s2"]
    assert len(h.cubes.rows("s1")) == len(h.cubes.rows("s2")) == 50
    assert h.cubes.sink_calls == 1  # cached per collection per batch
    assert (result.cube_rows, result.cube_sinks) == (100, 2)


async def test_a_staged_insert_does_not_match():
    h = Harness()
    item = _item("a")
    item["assets"] = {"data": {"href": "staging://up1/scene.tif"}}
    h.add(_event(1, "a"), item)
    await h.dispatch()
    # Decision 13: the staged gate routes it to finalize, whose upsert emits
    # an update, which never feeds a cube. Asserting the finalize proves it
    # took the gate, not the poison-drain.
    assert [p["item_id"] for p in h.finalizes] == ["a"]
    assert h.cubes.ledger == {}


def _dropped_cube_counter():
    from pipeline.metrics import DISPATCH_DROPPED_PARTS

    return DISPATCH_DROPPED_PARTS.labels(part="cube_appends", reason="permanent")


async def test_a_missing_cube_table_is_quiet_and_does_not_stall_deliveries(caplog):
    """Plan decision 7 for an ABSENT table (42P01): no sink can exist, so
    nothing is lost. N events in one claim -> one lookup, one warning, zero
    counter; deliveries go out at once; the next claim looks again and heals."""
    from psycopg.errors import UndefinedTable

    child = _dropped_cube_counter()
    before = child._value.get()
    h = Harness()
    h.cubes.lookup_error = UndefinedTable('relation "stac_higher.cube_sinks" does not exist')
    h.deliver_to("d1")
    for n, item in enumerate("abc", start=1):
        h.add(_event(n, item), _item(item))
    with caplog.at_level("WARNING"):
        await h.dispatch()
    assert [i["item_id"] for i in h.deliveries[0][0]["items"]] == ["a", "b", "c"]
    assert h.repo.processed == [1, 2, 3]
    assert h.repo.released == []
    assert h.cubes.ledger == {}
    assert h.cubes.sink_calls == 1  # remembered for the rest of the claim
    recs = [r for r in caplog.records if "cube" in r.getMessage()]
    assert [r.levelname for r in recs] == ["WARNING"]
    assert recs[0].sqlstate == "42P01" and recs[0].affected_events == 3
    assert recs[0].exc_info is None
    assert child._value.get() == before
    assert h.repo.dead_letters == {}  # nothing was lost, so nothing is stored
    # Not remembered across claims: the next claim looks again and heals.
    h.cubes.lookup_error = None
    h.add(_event(4, "d"), _item("d"))
    await h.dispatch()
    assert h.cubes.sink_calls == 2
    assert [r.item_id for r in h.cubes.rows("s1")] == ["d"]


async def test_an_undefined_column_skips_appends_with_one_error_and_a_true_count(caplog):
    """42703 can mean sinks exist and appends are really lost: one lookup and
    one ERROR with traceback per claim, but the counter stays per event."""
    from psycopg.errors import UndefinedColumn

    child = _dropped_cube_counter()
    before = child._value.get()
    h = Harness()
    h.cubes.lookup_error = UndefinedColumn('column "enabled" does not exist')
    h.deliver_to("d1")
    for n, item in enumerate("abc", start=1):
        h.add(_event(n, item), _item(item))
    with caplog.at_level("WARNING"):
        await h.dispatch()
    assert [i["item_id"] for i in h.deliveries[0][0]["items"]] == ["a", "b", "c"]
    assert h.repo.processed == [1, 2, 3]
    assert h.cubes.sink_calls == 1
    recs = [r for r in caplog.records if "cube" in r.getMessage()]
    assert [r.levelname for r in recs] == ["ERROR"]
    assert recs[0].sqlstate == "42703" and recs[0].affected_events == 3
    assert recs[0].exc_info is not None
    assert child._value.get() - before == 3
    # #252: the skipped cube part of each event is stored for replay.
    rows = h.repo.open_dead_letters()
    assert [(d.event_id, d.reason, d.parts) for d in rows] == [
        (n, "schema_error", ("cube_appends",)) for n in (1, 2, 3)
    ]
    assert rows[0].error == "UndefinedColumn (42703)"


@pytest.mark.parametrize(
    ("sqlstate", "permanent", "lossy"),
    [
        ("42P01", True, False),
        ("3F000", True, False),
        ("42703", True, True),
        ("42704", True, True),
        ("42501", True, True),
        ("40001", False, False),  # serialization failure: temporary
        (None, False, False),
    ],
)
async def test_sqlstate_classifier(sqlstate, permanent, lossy):
    from pipeline.dispatcher.loop import LOSSY_SCHEMA_SQLSTATES, _is_permanent_schema_error

    exc = RuntimeError("x")
    exc.sqlstate = sqlstate  # type: ignore[attr-defined]
    assert _is_permanent_schema_error(exc) is permanent
    assert (sqlstate in LOSSY_SCHEMA_SQLSTATES) is lossy


async def test_a_sink_lookup_failure_defers_the_events_and_is_not_cached():
    """#220: a TEMPORARY lookup failure must not be cached as "no sinks" (that
    silently drained every insert in the claim without a cube append). Each
    event defers whole — nothing enqueued — and the retry feeds the cube."""
    h = Harness()
    h.cubes.lookup_error = RuntimeError("pool timeout")
    h.deliver_to("d1")
    h.add(_event(1, "a"), _item("a"))
    h.add(_event(2, "b"), _item("b"))
    await h.dispatch()
    assert h.repo.processed == []
    assert h.repo.released == [([1, 2], 15)]
    assert h.deliveries == []
    assert h.cubes.ledger == {}
    assert h.cubes.sink_calls == 2  # nothing cached: each event retried the lookup
    # The lookup recovers; the redrive delivers and feeds the cube exactly once.
    h.cubes.lookup_error = None
    h.repo.make_due([1, 2])
    await h.dispatch()
    assert [i["item_id"] for i in h.deliveries[0][0]["items"]] == ["a", "b"]
    assert [r.item_id for r in h.cubes.rows("s1")] == ["a", "b"]
    assert h.repo.processed == [1, 2]
    assert len(h.deliveries) == 1


def _broken_cube_item(item_id):
    """Properties that break the cube datetime read (a deterministic error
    AFTER the delivery match) without breaking delivery matching."""
    item = _item(item_id)
    item["properties"] = ["not", "a", "mapping"]
    return item


async def test_a_data_shape_error_in_the_cube_part_is_stored_at_once_and_the_rest_dispatch(
    caplog,
):
    """#252 (D5): an odd item is bad data, not a temporary fault. No retries:
    the delivery that computed goes out on the first handling, exactly once,
    and the cube part is stored for replay."""
    h = Harness()
    h.deliver_to("d1")
    h.add(_event(1, "a"), _broken_cube_item("a"))
    with caplog.at_level("ERROR"):
        await h.dispatch()
    assert len(h.deliveries) == 1
    assert [i["item_id"] for i in h.deliveries[0][0]["items"]] == ["a"]
    assert h.repo.processed == [1] and h.repo.released == []
    assert h.cubes.ledger == {}
    rec = next(r for r in caplog.records if r.levelname == "ERROR")
    assert rec.dropped_parts == ["cube appends"]
    assert rec.dispatched_parts == ["deliveries"]  # process runs not wired here
    assert rec.event_id == 1
    (row,) = h.repo.open_dead_letters()
    assert row.reason == "bad_data" and row.parts == ("cube_appends",)


def _deliver_to_plain(h, association_id="d2"):
    """A delivery association on a collection with no cube sink."""
    h.repo.associations["plain"] = [
        DeliverAssociation(
            id=association_id, collection_id="plain", config={"path_template": "{filename}"}
        )
    ]


def _delivered_items(h):
    return sorted(i["item_id"] for call in h.deliveries for b in call for i in b["items"])


def _sqlstate_error(cls_name, message="boom"):
    import psycopg.errors as pe

    return getattr(pe, cls_name)(message)


async def test_a_permanent_append_recording_error_does_not_stall_the_batch(caplog):
    """#262: record_appends failing for good (permission denied on the ledger)
    must not escape. It follows the #253 rule for cube lookups: the cube part
    is skipped at once, every event's other parts dispatch and the batch is
    marked done. Logged once per batch with data in extra, counted per event."""
    child = _dropped_cube_counter()
    before = child._value.get()
    h = Harness()
    h.cubes.record_error_exc = _sqlstate_error("InsufficientPrivilege")
    h.deliver_to("d1")
    _deliver_to_plain(h)
    h.add(_event(1, "a"), _item("a"))
    h.add(_event(2, "b"), _item("b"))
    h.add(_event(3, "x", collection="plain"), _item("x", collection="plain"))
    with caplog.at_level("WARNING"):
        result = await h.dispatch()
    assert _delivered_items(h) == ["a", "b", "x"]
    assert h.repo.processed == [1, 2, 3]
    assert h.repo.released == []
    assert h.cubes.ledger == {} and h.cube_jobs() == []
    assert (result.cube_rows, result.cube_sinks) == (0, 0)
    recs = [r for r in caplog.records if "cube append" in r.getMessage()]
    assert [r.levelname for r in recs] == ["ERROR"]
    assert recs[0].sqlstate == "42501" and recs[0].affected_events == 2
    assert recs[0].exc_info is not None
    assert child._value.get() - before == 2
    # #252: stored for the two events that fed the cube, not the third.
    assert [(d.event_id, d.reason, d.parts) for d in h.repo.open_dead_letters()] == [
        (1, "schema_error", ("cube_appends",)),
        (2, "schema_error", ("cube_appends",)),
    ]


async def test_a_temporary_append_recording_error_defers_only_the_cube_events():
    """A temporary failure defers the events that fed the cube (whole, so
    their deliveries are not sent twice). Events of other collections are
    unaffected and drain. The retry records and delivers exactly once."""
    h = Harness()
    h.cubes.record_error_exc = RuntimeError("pool timeout")
    h.deliver_to("d1")
    _deliver_to_plain(h)
    h.add(_event(1, "a"), _item("a"))
    h.add(_event(2, "x", collection="plain"), _item("x", collection="plain"))
    await h.dispatch()
    assert _delivered_items(h) == ["x"]
    assert h.repo.processed == [2]
    assert h.repo.released == [([1], 15)]
    assert h.cubes.ledger == {} and h.cube_jobs() == []
    h.cubes.record_error_exc = None
    h.repo.make_due([1])
    await h.dispatch()
    assert _delivered_items(h) == ["a", "x"]
    assert [r.item_id for r in h.cubes.rows("s1")] == ["a"]
    assert h.cube_jobs() == ["s1"]
    assert h.repo.processed == [2, 1]


async def test_a_persistent_append_recording_error_gives_up_at_the_cap(caplog):
    """Same budget as every other unexpected error (#253, #252): once it is
    spent, the final handling dispatches the rest, stores the cube part for
    replay and says so."""
    from _dispatch_fake import GIVE_UP_ATTEMPTS
    from pipeline.metrics import DISPATCH_DROPPED_PARTS

    child = DISPATCH_DROPPED_PARTS.labels(part="cube_appends", reason="final_handling")
    before = child._value.get()
    h = Harness()
    h.cubes.record_error_exc = RuntimeError("pool timeout")
    h.deliver_to("d1")
    h.add(_event(1, "a"), _item("a"))
    await h.dispatch()
    for _ in range(GIVE_UP_ATTEMPTS - 1):
        h.repo.make_due([1])
        await h.dispatch()
        assert h.deliveries == [] and h.repo.processed == []
    assert h.repo.dead_letters == {}
    h.repo.make_due([1])
    with caplog.at_level("ERROR"):
        await h.dispatch()
    assert _delivered_items(h) == ["a"] and len(h.deliveries) == 1
    assert h.repo.processed == [1]
    assert h.cubes.ledger == {}
    rec = next(r for r in caplog.records if r.levelname == "ERROR")
    assert rec.event_ids == [1] and rec.affected_events == 1
    assert rec.exc_info is not None
    assert child._value.get() - before == 1
    (row,) = h.repo.open_dead_letters()
    assert row.reason == "retry_cap" and row.parts == ("cube_appends",)
    assert row.error == "RuntimeError"
    # #252: the replay offers only the cube part; the delivery is not resent.
    h.cubes.record_error_exc = None
    h.repo.request_replay([1])
    await dispatch_once(
        ReplayDispatchRepo(h.repo),
        h._deliver,
        enqueue_finalize=h._finalize,
        mark_delete_gc=_noop,
        cube_repo=h.cubes,
        enqueue_cube_appends=cube_append_enqueuer(h.queue),
    )
    assert len(h.deliveries) == 1
    assert [r.item_id for r in h.cubes.rows("s1")] == ["a"]
    assert h.repo.open_dead_letters() == []


async def test_a_failed_sink_wake_after_the_ledger_write_retries_idempotently():
    """The wake (enqueue) failing is the same cube step: defer, then the redrive
    re-offers the rows (ON CONFLICT DO NOTHING) and wakes the sink."""
    h = Harness()
    h.deliver_to("d1")
    h.add(_event(1, "a"), _item("a"))
    real = cube_append_enqueuer(h.queue)
    calls = []

    async def flaky(ids):
        calls.append(ids)
        if len(calls) == 1:
            raise RuntimeError("queue down")
        await real(ids)

    async def run():
        return await dispatch_once(
            h.repo,
            h._deliver,
            enqueue_finalize=_noop,
            mark_delete_gc=_noop,
            cube_repo=h.cubes,
            enqueue_cube_appends=flaky,
        )

    await run()
    assert h.deliveries == [] and h.repo.released == [([1], 15)]
    h.repo.make_due([1])
    await run()
    assert [r.item_id for r in h.cubes.rows("s1")] == ["a"]  # one row, not two
    assert _delivered_items(h) == ["a"] and h.cube_jobs() == ["s1"]
    assert h.repo.processed == [1]


async def test_without_a_cube_repo_nothing_changes():
    h = Harness()
    h.add(_event(1, "a"), _item("a"))
    await dispatch_once(h.repo, h._deliver, enqueue_finalize=_noop, mark_delete_gc=_noop)
    assert h.cubes.ledger == {}
    assert h.repo.processed == [1]


async def test_dispatch_until_empty_passes_the_cube_hooks_through():
    h = Harness()
    h.add(_event(1, "a"), _item("a"))
    await dispatch_until_empty(
        h.repo,
        h._deliver,
        enqueue_finalize=_noop,
        mark_delete_gc=_noop,
        cube_repo=h.cubes,
        enqueue_cube_appends=cube_append_enqueuer(h.queue),
    )
    assert h.cube_jobs() == ["s1"]
