"""#225: a delivery whose item is gone (or has nothing to deliver) settles
after ONE attempt instead of cycling pending -> stalled-failed -> pending.

The loop it replaces: the deliver job returned early before the attempt was
counted, the row stayed ``pending``, the stall sweep flipped it to ``failed``
and due, the retry sweep requeued it, forever (never reaching ``dead``).
"""

from __future__ import annotations

import datetime as dt

import pytest

from _delivery_fake import FakeDeliveryRepo
from pipeline.config import Settings
from pipeline.connections.repo import ConnectionRow
from pipeline.delivery.repo import DeliverTarget
from pipeline.jobs import dispatch
from pipeline.jobs.dispatch import JOB_DELIVER, JOB_RETRY_SWEEP

SKIP_ITEM_GONE = "skipped: item_not_found"
SKIP_NO_FILES = "skipped: no_matching_files"
from pipeline.queue.memory import InMemoryQueue

pytestmark = pytest.mark.asyncio


def _target(config: dict | None = None) -> DeliverTarget:
    return DeliverTarget(
        id="a1",
        collection_id="col",
        config=config or {"path_template": "{filename}"},
        connection=ConnectionRow(
            id="c1",
            name="dest",
            protocol="s3",
            config={"bucket": "dest", "endpoint": "http://minio:9000"},
            credentials=None,
            host_key=None,
        ),
    )


def _wire(monkeypatch, fake: FakeDeliveryRepo):
    queue = InMemoryQueue()
    dispatch.register(queue, Settings.from_env(env={}))
    monkeypatch.setattr(dispatch, "load_key_or_skip", lambda _s, _j: b"key")
    monkeypatch.setattr(dispatch, "PgDeliveryRepo", lambda _url: fake)
    monkeypatch.setattr(dispatch, "build_adapter", lambda *_a, **_k: object())
    monkeypatch.setattr(dispatch, "build_platform_client", lambda _s: object())
    return queue


def _age(fake: FakeDeliveryRepo) -> None:
    for rec in fake.rows.values():
        rec["updated_at"] = dt.datetime.now(dt.UTC) - dt.timedelta(hours=2)


async def _sweep_and_count_requeued(queue) -> int:
    before = len([j for j in queue.jobs if j.name == JOB_DELIVER])
    await queue.run_periodic(JOB_RETRY_SWEEP, 0)
    return len([j for j in queue.jobs if j.name == JOB_DELIVER]) - before


async def test_deleted_item_settles_after_one_attempt(monkeypatch):
    fake = FakeDeliveryRepo()
    fake.targets["a1"] = _target()  # no item in fake.items: it was deleted
    queue = _wire(monkeypatch, fake)

    await queue.tasks[JOB_DELIVER](
        association_id="a1",
        items=[{"item_id": "i1", "asset_keys": ["data"], "item_created_at": None}],
    )

    (row,) = fake.rows.values()
    assert row["attempts"] == 1
    assert row["status"] == "failed"
    assert row["next_attempt_at"] is None, "no retry may be scheduled"
    assert row["error"].startswith(SKIP_ITEM_GONE)

    # The sweeps leave it alone, even long after the stall window.
    _age(fake)
    assert await _sweep_and_count_requeued(queue) == 0
    assert row["status"] == "failed"
    assert row["attempts"] == 1


async def test_item_without_matching_files_settles_after_one_attempt(monkeypatch):
    fake = FakeDeliveryRepo()
    fake.targets["a1"] = _target({"path_template": "{filename}", "asset_keys": ["data"]})
    fake.items[("col", "i1")] = {"id": "i1", "assets": {"thumb": {"href": "/x/t.png"}}}
    queue = _wire(monkeypatch, fake)

    # Sweep-requeue shape: asset_keys None => re-derived from current assets.
    await queue.tasks[JOB_DELIVER](
        association_id="a1",
        items=[{"item_id": "i1", "asset_keys": None, "item_created_at": None}],
    )

    (row,) = fake.rows.values()
    assert (row["status"], row["attempts"]) == ("failed", 1)
    assert row["next_attempt_at"] is None
    assert row["error"].startswith(SKIP_NO_FILES)
    _age(fake)
    assert await _sweep_and_count_requeued(queue) == 0


async def test_a_new_event_restarts_a_settled_skip(monkeypatch):
    """The skip is final for the sweeps, not for the item: if the item is
    re-created / gains files, the new event starts a fresh cycle (I-44)."""
    fake = FakeDeliveryRepo()
    fake.targets["a1"] = _target()
    queue = _wire(monkeypatch, fake)
    entry = {"item_id": "i1", "asset_keys": ["data"], "item_created_at": None}
    await queue.tasks[JOB_DELIVER](association_id="a1", items=[entry])

    delivered: list[str] = []

    async def _fake_deliver_item(repo, *_a, item, **_k):
        row_id = await repo.upsert_pending("a1", item["id"], None)
        await repo.mark_delivering(row_id)
        await repo.mark_delivered(row_id, 1, {})
        delivered.append(item["id"])

    monkeypatch.setattr(dispatch, "deliver_item", _fake_deliver_item)
    fake.items[("col", "i1")] = {"id": "i1", "assets": {"data": {"href": "/x/d.tif"}}}
    await queue.tasks[JOB_DELIVER](association_id="a1", items=[entry])

    assert delivered == ["i1"]
    (row,) = fake.rows.values()
    assert row["status"] == "delivered"


async def test_a_delivered_row_is_not_downgraded_when_the_item_is_gone(monkeypatch):
    """History stays history: a row that already delivered keeps its status."""
    fake = FakeDeliveryRepo()
    fake.targets["a1"] = _target()
    row_id = await fake.upsert_pending("a1", "i1", None)
    await fake.mark_delivered(row_id, 5, {})
    queue = _wire(monkeypatch, fake)

    await queue.tasks[JOB_DELIVER](
        association_id="a1",
        items=[{"item_id": "i1", "asset_keys": ["data"], "item_created_at": None}],
    )

    assert fake.rows[row_id]["status"] == "delivered"
    assert fake.rows[row_id]["attempts"] == 0


async def test_a_transient_get_item_error_still_retries(monkeypatch):
    """Not a skip: a DB error propagates (queue retry) and leaves the row
    pending for the stall sweep, exactly as before."""
    fake = FakeDeliveryRepo()
    fake.targets["a1"] = _target()

    async def _boom(_c, _i):
        raise RuntimeError("db unavailable")

    fake.get_item = _boom
    queue = _wire(monkeypatch, fake)

    with pytest.raises(RuntimeError):
        await queue.tasks[JOB_DELIVER](
            association_id="a1",
            items=[{"item_id": "i1", "asset_keys": ["data"], "item_created_at": None}],
        )

    (row,) = fake.rows.values()
    assert row["status"] == "pending"
    _age(fake)
    assert await _sweep_and_count_requeued(queue) == 1
