"""`PgProcessRepo.source_locations` (#322) — auto-skips unless DATABASE_URL is set.

    DATABASE_URL=postgresql://username:password@localhost:5433/postgis \
        uv run pytest tests/test_integration_source_locations.py

The manifest's `source` comes from this query: a reference-mode file's
`source_href`, or — for a copied file, whose ledger path is relative to the
association's `source_path` — the two joined and rooted. Safe against the live
stack: the associations are disabled and nothing else names these ids.
"""

import json
import os
import uuid

import psycopg
import pytest

from pipeline.process.repo import PgProcessRepo

DATABASE_URL = os.environ.get("DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="DATABASE_URL not set")


@pytest.fixture
async def ledger():
    """Two disabled ingest associations on one collection: a copy-mode one
    rooted at `hrrr.20261213/conus/` and a reference-mode one."""
    collection = f"itest-source-{uuid.uuid4().hex[:8]}"
    # One connection each: a collection takes one live ingest association per
    # connection.
    copy_conn, ref_conn = str(uuid.uuid4()), str(uuid.uuid4())
    copy_assoc, ref_assoc = str(uuid.uuid4()), str(uuid.uuid4())
    async with await psycopg.AsyncConnection.connect(DATABASE_URL, autocommit=True) as conn:
        for connection_id, assoc, config in (
            (copy_conn, copy_assoc, {"source_path": "hrrr.20261213/conus/"}),
            (ref_conn, ref_assoc, {"source_path": "", "storage_mode": "reference"}),
        ):
            await conn.execute(
                "INSERT INTO stac_higher.connections (id, name, protocol, group_id, created_by)"
                " VALUES (%s, %s, 's3', 'itest', 'itest')",
                (connection_id, f"itest-source-{connection_id[:8]}"),
            )
            await conn.execute(
                "INSERT INTO stac_higher.collection_connections"
                " (id, collection_id, connection_id, direction, created_by, enabled, config)"
                " VALUES (%s, %s, %s, 'ingest', 'itest', false, %s::jsonb)",
                (assoc, collection, connection_id, json.dumps(config)),
            )

        async def add(assoc, path, item, *, version=1, href=None, removed=False):
            await conn.execute(
                "INSERT INTO stac_higher.ingest_files"
                " (association_id, source_path, version, status, item_id, source_href,"
                "  reference_removed_at)"
                " VALUES (%s, %s, %s, 'itemized', %s, %s, CASE WHEN %s THEN now() END)",
                (assoc, path, version, item, href, removed),
            )

        try:
            yield {"collection": collection, "copy": copy_assoc, "ref": ref_assoc, "add": add}
        finally:
            await conn.execute(
                "DELETE FROM stac_higher.ingest_files WHERE association_id IN (%s, %s)",
                (copy_assoc, ref_assoc),
            )
            await conn.execute(
                "DELETE FROM stac_higher.collection_connections WHERE id IN (%s, %s)",
                (copy_assoc, ref_assoc),
            )
            await conn.execute(
                "DELETE FROM stac_higher.connections WHERE id IN (%s, %s)", (copy_conn, ref_conn)
            )


async def test_a_copied_file_is_located_under_the_association_source_path(ledger):
    await ledger["add"](ledger["copy"], "hrrr.t12z.wrfsfcf00.grib2", "hrrr.t12z.wrfsfcf00")
    await ledger["add"](ledger["copy"], "hrrr.t12z.wrfsfcf00.grib2.idx", "hrrr.t12z.wrfsfcf00")
    await ledger["add"](ledger["copy"], "hrrr.t13z.wrfsfcf00.grib2", "hrrr.t13z.wrfsfcf00")

    found = await PgProcessRepo(DATABASE_URL).source_locations(
        ledger["collection"], "hrrr.t12z.wrfsfcf00"
    )

    assert found == {
        "hrrr.t12z.wrfsfcf00.grib2": "/hrrr.20261213/conus/hrrr.t12z.wrfsfcf00.grib2",
        "hrrr.t12z.wrfsfcf00.grib2.idx": "/hrrr.20261213/conus/hrrr.t12z.wrfsfcf00.grib2.idx",
    }


async def test_a_reference_file_is_located_by_its_latest_source_href(ledger):
    url = "https://naip-analytic.s3.amazonaws.com/va/2021/60cm/m_1.tif"
    await ledger["add"](ledger["ref"], "va/2021/60cm/m_1.tif", "m_1", href="https://old/m_1.tif")
    await ledger["add"](ledger["ref"], "va/2021/60cm/m_1.tif", "m_1", version=2, href=url)
    # A reference whose source was removed has no URL left: the path stands in.
    await ledger["add"](
        ledger["ref"], "va/2021/60cm/m_1.xml", "m_1", href="https://gone/m_1.xml", removed=True
    )

    found = await PgProcessRepo(DATABASE_URL).source_locations(ledger["collection"], "m_1")

    assert found == {"m_1.tif": url, "m_1.xml": "/va/2021/60cm/m_1.xml"}


async def test_an_item_the_ledger_does_not_know_has_no_locations(ledger):
    assert await PgProcessRepo(DATABASE_URL).source_locations(ledger["collection"], "nope") == {}
