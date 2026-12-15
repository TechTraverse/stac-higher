import datetime as dt

import pytest

from _delivery_fake import FakeDeliveryRepo
from pipeline.config import Settings
from pipeline.connections.repo import ConnectionRow
from pipeline.delivery.repo import DeliverTarget, PreRecord
from pipeline.jobs import dispatch
from pipeline.jobs.dispatch import (
    JOB_DELIVER,
    JOB_DISPATCH_POLL,
    JOB_RETRY_SWEEP,
    _entry_asset_keys,
)
from pipeline.main import build_queue
from pipeline.queue.memory import InMemoryQueue

pytestmark = pytest.mark.asyncio


class _PreRecordStub:
    """The M2-0 pre-record surface every deliver-handler stub needs: the handler
    records intent before it loads anything, so a stub without these methods
    never reaches the code under test."""

    def __init__(self, _url): ...

    async def pre_record(self, _aid, items):
        return [
            PreRecord(id=f"row{n}", item_id=item_id, created=True)
            for n, (item_id, _created_at) in enumerate(items, start=1)
        ]

    async def discard_pre_records(self, _row_ids): ...


def _s3_connection(endpoint):
    return ConnectionRow(
        id="c1",
        name="dest",
        protocol="s3",
        config={"bucket": "dest", "endpoint": endpoint},
        credentials=None,
        host_key=None,
    )


def test_register_wires_dispatch_poll_and_deliver_task():
    from pipeline.queue.interface import QUEUE_BYTES

    queue = InMemoryQueue()
    dispatch.register(queue, Settings.from_env(env={}))
    assert JOB_DISPATCH_POLL in queue.periodic
    assert JOB_RETRY_SWEEP in queue.periodic
    assert JOB_DELIVER in queue.tasks
    # I-55: a transient failure before deliver_item records anything would
    # otherwise lose the delivery (no delivery_log row for the sweep to see)
    assert JOB_DELIVER in queue.retry_specs
    # M3-D: deliver holds bytes in flight, so it runs on the bounded queue.
    assert queue.queues[JOB_DELIVER] == QUEUE_BYTES


async def test_the_poll_replays_flagged_given_up_changes_and_the_notify_wake_does_not(
    monkeypatch,
):
    """#252: the stored rows an operator flagged go back through the drain on
    the minute poll, with the configured retry budget."""
    from _dispatch_fake import GIVE_UP_ATTEMPTS, FakeDispatchRepo
    from pipeline.delivery.matcher import DeliverAssociation
    from pipeline.dispatcher.repo import ItemEvent

    class _Flaky(FakeDispatchRepo):
        healthy = False

        async def get_item(self, collection_id, item_id):
            if not self.healthy:
                raise TimeoutError("pool timeout")
            return await super().get_item(collection_id, item_id)

    repo = _Flaky(
        events=[
            ItemEvent(
                id=1, collection_id="c", item_id="a", op="insert",
                dispatch_attempts=GIVE_UP_ATTEMPTS,
            ),
            # Spent under the 60 s budget configured below, not the default.
            ItemEvent(id=2, collection_id="c", item_id="b", op="insert", dispatch_attempts=3),
        ],
        associations={"c": [DeliverAssociation("a1", "c", {"path_template": "{filename}"})]},
        items={
            ("c", "a"): {"id": "a", "collection": "c", "properties": {}, "assets": {"d": {}}},
            ("c", "b"): {"id": "b", "collection": "c", "properties": {}, "assets": {"d": {}}},
        },
    )
    monkeypatch.setattr(dispatch, "PgDispatchRepo", lambda _url: repo)
    monkeypatch.setattr(dispatch, "PgGcRepo", lambda _url: object())
    monkeypatch.setattr(dispatch, "PgCubeRepo", lambda _url: None)
    queue = InMemoryQueue()
    settings = Settings.from_env(env={"DISPATCH_GIVE_UP_SECONDS": "60"})
    dispatch.register(queue, settings)
    run = dispatch.build_dispatch_drain(queue, settings)

    await queue.periodic[JOB_DISPATCH_POLL].func(timestamp=0)
    assert sorted(d.event_id for d in repo.open_dead_letters()) == [1, 2]
    assert [j for j in queue.jobs if j.name == JOB_DELIVER] == []

    repo.healthy = True
    repo.request_replay([1, 2])
    await run(dispatch.WAKE_NOTIFY)
    assert len(repo.open_dead_letters()) == 2  # the NOTIFY wake leaves replays alone
    await queue.periodic[JOB_DISPATCH_POLL].func(timestamp=0)
    assert repo.open_dead_letters() == []
    delivered = [
        i["item_id"]
        for j in queue.jobs
        if j.name == JOB_DELIVER
        for i in j.payload["items"]
    ]
    assert sorted(delivered) == ["a", "b"]


def test_build_queue_includes_deliver_task():
    queue = build_queue(Settings.from_env(env={}))
    assert JOB_DELIVER in set(queue.app.tasks)


async def test_deliver_handler_calls_worker_per_item(monkeypatch):
    queue = InMemoryQueue()
    settings = Settings.from_env(env={})
    dispatch.register(queue, settings)

    target = DeliverTarget(
        id="a1",
        collection_id="col",
        config={"path_template": "{filename}"},
        connection=_s3_connection("http://minio:9000"),
    )

    class _Repo(_PreRecordStub):
        async def load_target(self, _aid):
            return target
        async def get_item(self, _c, item_id):
            return {"id": item_id, "collection": "col", "properties": {}, "assets": {}}

    calls: list[str] = []

    async def _fake_deliver_item(
        _repo, _adapter, _s3, _bucket, *, target, config, item, asset_keys,
        item_created_at, **kwargs,
    ):
        calls.append(item["id"])

    monkeypatch.setattr(dispatch, "load_key_or_skip", lambda _s, _j: b"key")
    monkeypatch.setattr(dispatch, "PgDeliveryRepo", _Repo)
    monkeypatch.setattr(dispatch, "build_adapter", lambda *_a, **_k: object())
    monkeypatch.setattr(dispatch, "build_platform_client", lambda _s: object())
    monkeypatch.setattr(dispatch, "deliver_item", _fake_deliver_item)

    await queue.tasks[JOB_DELIVER](
        association_id="a1",
        items=[
            {"item_id": "i1", "asset_keys": ["data"], "item_created_at": None},
            {"item_id": "i2", "asset_keys": ["data"], "item_created_at": None},
        ],
    )
    assert calls == ["i1", "i2"]


async def test_deliver_handler_noops_when_target_gone(monkeypatch):
    queue = InMemoryQueue()
    settings = Settings.from_env(env={})
    dispatch.register(queue, settings)

    class _Repo(_PreRecordStub):
        async def load_target(self, _aid):
            return None  # disabled/deleted between dispatch and delivery

    monkeypatch.setattr(dispatch, "load_key_or_skip", lambda _s, _j: b"key")
    monkeypatch.setattr(dispatch, "PgDeliveryRepo", _Repo)

    # must not raise
    await queue.tasks[JOB_DELIVER](
        association_id="a1",
        items=[{"item_id": "i1", "asset_keys": [], "item_created_at": None}],
    )


async def _run_deliver_capturing(monkeypatch, connection, settings):
    queue = InMemoryQueue()
    dispatch.register(queue, settings)
    target = DeliverTarget(
        id="a1", collection_id="col",
        config={"path_template": "{filename}"}, connection=connection,
    )

    class _Repo(_PreRecordStub):
        async def load_target(self, _aid):
            return target
        async def get_item(self, _c, item_id):
            return {"id": item_id, "collection": "col", "properties": {}, "assets": {}}

    captured: dict = {}

    async def _fake_deliver_item(_repo, _adapter, _s3, _bucket, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(dispatch, "load_key_or_skip", lambda _s, _j: b"key")
    monkeypatch.setattr(dispatch, "PgDeliveryRepo", _Repo)
    monkeypatch.setattr(dispatch, "build_adapter", lambda *_a, **_k: object())
    monkeypatch.setattr(dispatch, "build_platform_client", lambda _s: object())
    monkeypatch.setattr(dispatch, "deliver_item", _fake_deliver_item)
    await queue.tasks[JOB_DELIVER](
        association_id="a1",
        items=[{"item_id": "i1", "asset_keys": ["data"], "item_created_at": None}],
    )
    return captured


async def test_deliver_passes_copy_gate_when_endpoints_match(monkeypatch):
    settings = Settings.from_env(env={})
    captured = await _run_deliver_capturing(
        monkeypatch, _s3_connection(settings.staging_s3_endpoint), settings
    )
    assert captured["server_side_copy"] is True
    assert callable(captured["build_source_adapter"])


async def test_deliver_copy_gate_false_on_foreign_endpoint(monkeypatch):
    settings = Settings.from_env(env={})
    captured = await _run_deliver_capturing(
        monkeypatch, _s3_connection("http://elsewhere:9000"), settings
    )
    assert captured["server_side_copy"] is False


# --------------------------------------------------------------------------- #
# B-iii: retry sweep + concurrency
# --------------------------------------------------------------------------- #


def test_entry_asset_keys_passthrough_and_rederive():
    item = {"assets": {"a": {}, "b": {}}}
    # dispatch-time entries pass through untouched
    assert _entry_asset_keys(["a"], item, None) == ["a"]
    # sweep entries (None) re-derive: config null = all current assets
    assert _entry_asset_keys(None, item, None) == ["a", "b"]
    # config asset_keys intersect the item's current assets
    assert _entry_asset_keys(None, item, ("b", "missing")) == ["b"]


async def test_retry_sweep_requeues_and_enqueues_batches(monkeypatch):
    queue = InMemoryQueue()
    settings = Settings.from_env(env={})
    dispatch.register(queue, settings)

    repo = FakeDeliveryRepo()
    past = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)
    for rid, (assoc, item) in enumerate(
        [("a1", "i1"), ("a1", "i2"), ("a2", "i3")], start=1
    ):
        repo.rows[f"row{rid}"] = {
            "association_id": assoc,
            "item_id": item,
            "item_created_at": None,
            "status": "failed",
            "attempts": 1,
            "bytes": None,
            "error": "boom",
            "delivered_assets": {},
            "next_attempt_at": past,
        }
    # a dead row must never be swept
    repo.rows["dead"] = dict(
        repo.rows["row1"], item_id="i9", status="dead", next_attempt_at=None
    )
    monkeypatch.setattr(dispatch, "PgDeliveryRepo", lambda _url: repo)

    await queue.periodic[JOB_RETRY_SWEEP].func(timestamp=0)

    # due rows flipped to pending so the next tick cannot re-enqueue them
    assert all(
        rec["status"] == "pending"
        for rid, rec in repo.rows.items()
        if rid.startswith("row")
    )
    assert repo.rows["dead"]["status"] == "dead"
    batches = {
        job.payload["association_id"]: job.payload["items"] for job in queue.jobs
    }
    assert {i["item_id"] for i in batches["a1"]} == {"i1", "i2"}
    assert [i["item_id"] for i in batches["a2"]] == ["i3"]
    # sweep entries carry no stale asset keys — the deliver job re-derives
    assert all(i["asset_keys"] is None for b in batches.values() for i in b)


async def test_retry_sweep_noop_when_nothing_due(monkeypatch):
    queue = InMemoryQueue()
    dispatch.register(queue, Settings.from_env(env={}))
    monkeypatch.setattr(dispatch, "PgDeliveryRepo", lambda _url: FakeDeliveryRepo())
    await queue.periodic[JOB_RETRY_SWEEP].func(timestamp=0)
    assert queue.jobs == []


async def test_deliver_runs_items_concurrently_for_s3(monkeypatch):
    """cap > 1 on an S3 destination takes the gather path — every item still
    delivers exactly once."""
    queue = InMemoryQueue()
    settings = Settings.from_env(env={})
    dispatch.register(queue, settings)
    target = DeliverTarget(
        id="a1",
        collection_id="col",
        config={"path_template": "{filename}", "max_concurrent_transfers": 3},
        connection=_s3_connection("http://minio:9000"),
    )

    class _Repo(_PreRecordStub):
        async def load_target(self, _aid):
            return target
        async def get_item(self, _c, item_id):
            return {
                "id": item_id,
                "collection": "col",
                "properties": {},
                "assets": {"data": {"href": f"/api/assets/col/{item_id}/a.tif"}},
            }

    delivered: list[str] = []

    async def _fake_deliver_item(_repo, _adapter, _s3, _bucket, *, item, **kwargs):
        delivered.append(item["id"])

    monkeypatch.setattr(dispatch, "load_key_or_skip", lambda _s, _j: b"key")
    monkeypatch.setattr(dispatch, "PgDeliveryRepo", _Repo)
    monkeypatch.setattr(dispatch, "build_adapter", lambda *_a, **_k: object())
    monkeypatch.setattr(dispatch, "build_platform_client", lambda _s: object())
    monkeypatch.setattr(dispatch, "deliver_item", _fake_deliver_item)

    await queue.tasks[JOB_DELIVER](
        association_id="a1",
        items=[
            {"item_id": f"i{n}", "asset_keys": ["data"], "item_created_at": None}
            for n in range(5)
        ],
    )
    assert sorted(delivered) == [f"i{n}" for n in range(5)]


async def test_deliver_sftp_destination_runs_serial(monkeypatch):
    """Non-S3 destinations ignore the cap — single-channel clients are not
    concurrency-safe, so items run strictly in order."""
    queue = InMemoryQueue()
    dispatch.register(queue, Settings.from_env(env={}))
    conn = ConnectionRow(
        id="c1", name="dest", protocol="sftp",
        config={"host": "sftp-test"}, credentials=None, host_key=None,
    )
    target = DeliverTarget(
        id="a1",
        collection_id="col",
        config={"path_template": "{filename}", "max_concurrent_transfers": 8},
        connection=conn,
    )

    class _Repo(_PreRecordStub):
        async def load_target(self, _aid):
            return target
        async def get_item(self, _c, item_id):
            return {
                "id": item_id,
                "collection": "col",
                "properties": {},
                "assets": {"data": {"href": f"/api/assets/col/{item_id}/a.tif"}},
            }

    order: list[str] = []

    async def _fake_deliver_item(_repo, _adapter, _s3, _bucket, *, item, **kwargs):
        order.append(f"start:{item['id']}")
        order.append(f"end:{item['id']}")

    monkeypatch.setattr(dispatch, "load_key_or_skip", lambda _s, _j: b"key")
    monkeypatch.setattr(dispatch, "PgDeliveryRepo", _Repo)
    monkeypatch.setattr(dispatch, "build_adapter", lambda *_a, **_k: object())
    monkeypatch.setattr(dispatch, "build_platform_client", lambda _s: object())
    monkeypatch.setattr(dispatch, "deliver_item", _fake_deliver_item)

    await queue.tasks[JOB_DELIVER](
        association_id="a1",
        items=[
            {"item_id": "i1", "asset_keys": ["data"], "item_created_at": None},
            {"item_id": "i2", "asset_keys": ["data"], "item_created_at": None},
        ],
    )
    assert order == ["start:i1", "end:i1", "start:i2", "end:i2"]


# --------------------------------------------------------------------------- #
# P7-F: dispatch drain wiring — staged gate + delete-event GC mark (spec §7)
# --------------------------------------------------------------------------- #


async def test_dispatch_drain_routes_staged_and_delete_events(monkeypatch):
    """build_dispatch_drain wires the loop's finalize/GC seams for real: a
    staged event lands on the pipeline.finalize queue with the P7-E payload
    contract, and a delete event marks asset_gc via PgGcRepo with the gc
    sweep's item prefix, reason item_delete, and the collection's grace."""
    from _dispatch_fake import FakeDispatchRepo
    from pipeline.dispatcher.repo import ItemEvent
    from pipeline.jobs import finalize as finalize_jobs
    from pipeline.jobs.dispatch import REASON_ITEM_DELETE

    queue = InMemoryQueue()
    settings = Settings.from_env(env={})
    finalize_jobs.register(queue, settings)  # makes JOB_FINALIZE enqueueable

    repo = FakeDispatchRepo(
        events=[
            ItemEvent(id=1, collection_id="c", item_id="i1", op="insert"),
            ItemEvent(id=2, collection_id="c", item_id="gone", op="delete"),
        ],
        items={
            ("c", "i1"): {
                "id": "i1",
                "collection": "c",
                "properties": {},
                "assets": {"data": {"href": "staging://up1/scene.tif"}},
            }
        },
        grace_days={"c": 7},
    )
    marks: list[tuple] = []

    class _GcRepo:
        def __init__(self, _url): ...

        async def mark_asset_prefix(self, prefix, collection_id, item_id, reason, grace_days):
            marks.append((prefix, collection_id, item_id, reason, grace_days))
            return True

    monkeypatch.setattr(dispatch, "PgDispatchRepo", lambda _url: repo)
    monkeypatch.setattr(dispatch, "PgGcRepo", _GcRepo)
    run = dispatch.build_dispatch_drain(queue, settings)
    await run("poll")

    finalize_payloads = [
        job.payload for job in queue.jobs if job.name == finalize_jobs.JOB_FINALIZE
    ]
    assert finalize_payloads == [
        {"upload_id": "up1", "collection_id": "c", "item_id": "i1", "event_op": "insert"}
    ]
    assert marks == [("assets/c/gone/", "c", "gone", REASON_ITEM_DELETE, 7)]
    assert sorted(repo.processed) == [1, 2]
