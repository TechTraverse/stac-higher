"""Derived dead extractor runs (#75) — auto-skips unless DATABASE_URL is set.

    DATABASE_URL=postgresql://username:password@localhost:5433/postgis \\
        uv run pytest tests/test_integration_dead_extractor_runs.py

``process_failed`` counts a dead transform run until it is rerun, but a dead
extractor run only while a file it handled is still failed (latest version,
enabled live association). Retrying, dismissing or re-ingesting the file, or
disabling or deleting the association, clears it.

Safe against the live stack: both processes are disabled, every run is
``dead`` (never claimed), and the association has no reachable source.
Assertions look at this test's processes only.
"""

import os
import uuid

import psycopg
import pytest

DATABASE_URL = os.environ.get("DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="DATABASE_URL not set")


async def _exec(sql, params=()):
    async with await psycopg.AsyncConnection.connect(DATABASE_URL, autocommit=True) as conn:
        cur = await conn.execute(sql, params)
        return await cur.fetchone() if cur.description else None


@pytest.fixture
async def world():
    ids = {k: str(uuid.uuid4()) for k in (
        "extractor", "extractor_rev", "transform", "transform_rev", "connection", "assoc")}
    for kind in ("extractor", "transform"):
        await _exec(
            "INSERT INTO stac_higher.processes (id, name, group_id, created_by, enabled, kind)"
            " VALUES (%s, %s, 'itest', 'itest', false, %s)",
            (ids[kind], f"itest-dead-{kind}-{ids[kind][:8]}", kind),
        )
        await _exec(
            "INSERT INTO stac_higher.process_revisions (id, process_id, created_by)"
            " VALUES (%s, %s, 'itest')",
            (ids[f"{kind}_rev"], ids[kind]),
        )
    await _exec(
        "INSERT INTO stac_higher.connections (id, name, protocol, group_id, created_by)"
        " VALUES (%s, %s, 's3', 'itest', 'itest')",
        (ids["connection"], f"itest-dead-{ids['connection'][:8]}"),
    )
    await _exec(
        "INSERT INTO stac_higher.collection_connections"
        " (id, collection_id, connection_id, direction, created_by, enabled)"
        " VALUES (%s, %s, %s, 'ingest', 'itest', true)",
        (ids["assoc"], f"itest-dead-{ids['assoc'][:8]}", ids["connection"]),
    )
    try:
        yield ids
    finally:
        # PgFlowMonitorRepo opened the process-wide pool on this test's event
        # loop; close it here, or a later test closes it from another loop.
        from pipeline.db.pool import close_pools

        await close_pools()
        for process in ("extractor", "transform"):
            await _exec(
                "DELETE FROM stac_higher.process_runs WHERE process_id = %s", (ids[process],))
        await _exec(
            "DELETE FROM stac_higher.ingest_files WHERE association_id = %s", (ids["assoc"],))
        await _exec(
            "DELETE FROM stac_higher.collection_connections WHERE id = %s", (ids["assoc"],))
        await _exec("DELETE FROM stac_higher.connections WHERE id = %s", (ids["connection"],))
        for process in ("extractor", "transform"):
            await _exec(
                "DELETE FROM stac_higher.process_revisions WHERE process_id = %s",
                (ids[process],))
            await _exec("DELETE FROM stac_higher.processes WHERE id = %s", (ids[process],))


async def _dead_run(world, process):
    row = await _exec(
        "INSERT INTO stac_higher.process_runs (process_id, revision_id, status)"
        " VALUES (%s, %s, 'dead') RETURNING id",
        (world[process], world[f"{process}_rev"]),
    )
    return str(row[0])


async def _file(world, path, *, status, run_id, version=1):
    row = await _exec(
        "INSERT INTO stac_higher.ingest_files"
        " (association_id, source_path, version, status, extract_run_id)"
        " VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (world["assoc"], path, version, status, run_id),
    )
    return str(row[0])


async def _counts(world):
    from pipeline.flow.repo import PgFlowMonitorRepo

    rows = dict(await PgFlowMonitorRepo(DATABASE_URL).list_dead_process_runs())
    return rows.get(world["extractor"], 0), rows.get(world["transform"], 0)


async def test_a_dead_transform_run_counts(world):
    await _dead_run(world, "transform")
    assert await _counts(world) == (0, 1)


async def test_a_dead_extractor_run_counts_only_while_its_file_is_failed(world):
    run = await _dead_run(world, "extractor")
    assert await _counts(world) == (0, 0), "no file failed under it"

    file_id = await _file(world, "a.nc", status="failed", run_id=run)
    assert await _counts(world) == (1, 0)

    # An operator's retry settles it; dismiss abandons it: either clears.
    for status in ("settled", "abandoned"):
        await _exec("UPDATE stac_higher.ingest_files SET status = %s WHERE id = %s",
                    (status, file_id))
        assert await _counts(world) == (0, 0), status


async def test_a_newer_version_supersedes_the_failed_one(world):
    run = await _dead_run(world, "extractor")
    await _file(world, "a.nc", status="failed", run_id=run)
    await _file(world, "a.nc", status="seen", run_id=None, version=2)
    assert await _counts(world) == (0, 0)


async def test_a_disabled_or_deleted_association_does_not_count(world):
    run = await _dead_run(world, "extractor")
    await _file(world, "a.nc", status="failed", run_id=run)
    await _exec("UPDATE stac_higher.collection_connections SET enabled = false WHERE id = %s",
                (world["assoc"],))
    assert await _counts(world) == (0, 0)
    await _exec(
        "UPDATE stac_higher.collection_connections SET enabled = true, deleted_at = now()"
        " WHERE id = %s",
        (world["assoc"],),
    )
    assert await _counts(world) == (0, 0)
