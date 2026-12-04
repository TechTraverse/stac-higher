"""PgGcRepo failure paths against a pgstac database (#223) -- auto-skips
unless DATABASE_URL is set.

    DATABASE_URL=postgresql://username:password@localhost:5433/postgis \\
        uv run pytest tests/test_integration_gc_repo.py

Shared database: every test works in its own throwaway collection
(``itest-<uuid>``) and removes exactly what it created in a ``finally``.
"""

from __future__ import annotations

import json
import logging
import os
import uuid

import pytest

DATABASE_URL = os.environ.get("DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not DATABASE_URL, reason="DATABASE_URL not set -- skipping DB integration tests"
)


@pytest.fixture
async def repo():
    from pipeline.db.pool import close_pools
    from pipeline.gc.repo import PgGcRepo

    try:
        yield PgGcRepo(DATABASE_URL)
    finally:
        await close_pools()


async def test_list_expired_items_logs_and_raises_on_a_query_error(repo, caplog):
    # A negative OFFSET is a deterministic server-side error.
    with caplog.at_level(logging.ERROR, logger="pipeline.gc.repo"), pytest.raises(Exception):  # noqa: B017
        await repo.list_expired_items("no-such-collection", None, 10, retention_max_items=-1)
    rec = next(r for r in caplog.records if "listing expired items" in r.message)
    assert rec.collection_id == "no-such-collection"


async def test_delete_item_logs_and_raises_when_the_delete_fails(repo, caplog):
    item_id = f"itest-{uuid.uuid4().hex[:12]}"
    with caplog.at_level(logging.ERROR, logger="pipeline.gc.repo"), pytest.raises(Exception):  # noqa: B017
        await repo.delete_item(item_id, "no-such-collection")
    rec = next(r for r in caplog.records if "catalog item delete failed" in r.message)
    assert (rec.item_id, rec.collection_id) == (item_id, "no-such-collection")


async def test_item_exists_is_false_for_an_absent_item(repo):
    assert await repo.item_exists(f"itest-{uuid.uuid4().hex[:12]}", "no-such-collection") is False


@pytest.fixture
async def seeded():
    """A throwaway pgstac collection with one item, plus a raw connection."""
    import psycopg

    coll = f"itest-{uuid.uuid4().hex[:12]}"
    item = f"item-{uuid.uuid4().hex[:8]}"
    collection = {
        "type": "Collection", "id": coll, "stac_version": "1.0.0", "description": "itest",
        "license": "proprietary", "links": [],
        "extent": {
            "spatial": {"bbox": [[-180, -90, 180, 90]]},
            "temporal": {"interval": [["2020-01-01T00:00:00Z", None]]},
        },
    }
    doc = {
        "type": "Feature", "stac_version": "1.0.0", "id": item, "collection": coll,
        "geometry": {"type": "Point", "coordinates": [0, 0]}, "bbox": [0, 0, 0, 0],
        "properties": {"datetime": "2020-01-01T00:00:00Z"}, "links": [], "assets": {},
    }
    conn = await psycopg.AsyncConnection.connect(DATABASE_URL, autocommit=True)
    try:
        await conn.execute("SELECT pgstac.create_collection(%s::jsonb)", (json.dumps(collection),))
        await conn.execute("SELECT pgstac.create_item(%s::jsonb)", (json.dumps(doc),))
        yield conn, coll, item
    finally:
        await conn.execute("DELETE FROM stac_higher.asset_gc WHERE collection_id = %s", (coll,))
        await conn.execute("SELECT pgstac.delete_collection(%s)", (coll,))
        await conn.close()


async def test_item_exists_true_then_false_after_delete(repo, seeded):
    _, coll, item = seeded
    assert await repo.item_exists(item, coll) is True
    assert await repo.item_exists(item, "some-other-collection") is False
    assert await repo.delete_item(item, coll) is True
    assert await repo.item_exists(item, coll) is False


async def test_list_expired_items_returns_the_collections_items(repo, seeded):
    _, coll, item = seeded
    assert await repo.list_expired_items(coll, None, 10) == [item]


async def test_supersede_closes_the_mark_without_blocking_a_fresh_one(repo, seeded):
    from pipeline.finalize.repo import PgFinalizeRepo

    conn, coll, item = seeded
    prefix = f"assets/{coll}/{item}/"
    assert await repo.mark_asset_prefix(prefix, coll, item, "retention", 0) is True
    due = await repo.list_due_marks(500)
    mark = next(m for m in due if m.object_key == prefix)
    assert (mark.collection_id, mark.item_id) == (coll, item)
    assert mark.overdue_seconds >= 0

    finalize = PgFinalizeRepo(DATABASE_URL)
    assert await finalize.has_open_gc_mark(prefix) is True  # blocks push finalize

    await repo.supersede_mark(
        mark.id, "superseded: catalog item still exists", coll, item
    )
    cur = await conn.execute(
        "SELECT collected_at IS NOT NULL, error FROM stac_higher.asset_gc WHERE id = %s",
        (mark.id,),
    )
    assert await cur.fetchone() == (True, "superseded: catalog item still exists")
    assert await finalize.has_open_gc_mark(prefix) is False  # finalize unblocked
    assert all(m.id != mark.id for m in await repo.list_due_marks(500))
    # the open-key index only covers OPEN rows: a later delete gets a fresh mark
    assert await repo.mark_asset_prefix(prefix, coll, item, "retention", 7) is True


async def test_supersede_refuses_to_close_when_the_item_is_gone(repo, seeded):
    conn, coll, item = seeded
    prefix = f"assets/{coll}/{item}/"
    assert await repo.mark_asset_prefix(prefix, coll, item, "retention", 0) is True
    mark = next(m for m in await repo.list_due_marks(500) if m.object_key == prefix)

    # item present -> closed
    assert await repo.supersede_mark(mark.id, "superseded: test", coll, item) is True

    # a fresh mark, then the item goes: the atomic close must refuse
    assert await repo.mark_asset_prefix(prefix, coll, item, "retention", 0) is True
    mark2 = next(m for m in await repo.list_due_marks(500) if m.object_key == prefix)
    assert await repo.delete_item(item, coll) is True
    assert await repo.supersede_mark(mark2.id, "superseded: test", coll, item) is False
    cur = await conn.execute(
        "SELECT collected_at IS NULL FROM stac_higher.asset_gc WHERE id = %s", (mark2.id,)
    )
    assert (await cur.fetchone())[0] is True  # still open, collected normally
