"""PgGcRepo failure paths against a pgstac database (#223) -- auto-skips
unless DATABASE_URL is set.

    DATABASE_URL=postgresql://username:password@localhost:5433/postgis \\
        uv run pytest tests/test_integration_gc_repo.py

Read-only apart from one ``pgstac.delete_item`` of an id that does not exist
(which must fail), so it is safe on the shared demo database.
"""

from __future__ import annotations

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
