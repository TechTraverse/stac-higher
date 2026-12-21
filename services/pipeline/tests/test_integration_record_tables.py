"""#226 against a real Postgres: auto-skips unless DATABASE_URL is set.

    DATABASE_URL=postgresql://username:password@localhost:5433/postgis \\
        uv run pytest tests/test_integration_record_tables.py

Three things the fakes cannot show:

- the batched discovery lookup returns what the per-file lookups return;
- the "latest version" reads, rewritten from ``DISTINCT ON`` to "no higher
  version exists", still ignore superseded rows;
- every statement the pipeline runs each minute on ``ingest_files`` and
  ``delivery_log`` CAN use its index. A partial index is only usable when the
  planner can prove the query's status filter implies the index's ``WHERE``;
  edit one without the other and the query quietly goes back to reading the
  whole table.

Safe against the live stack: the association is disabled except in the two
tests that need the monitor to count it, its connection is disabled, and the
plan checks run on empty temporary copies of the tables.
"""

import os
import uuid

import psycopg
import pytest

from pipeline.loadgen.index_probe import DELIVERY_TABLE, INGEST_TABLE, NEW_INDEXES, PROBES, Context

DATABASE_URL = os.environ.get("DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="DATABASE_URL not set")


async def _exec(sql, params=()):
    async with await psycopg.AsyncConnection.connect(DATABASE_URL, autocommit=True) as conn:
        cur = await conn.execute(sql, params)
        return await cur.fetchall() if cur.description else None


@pytest.fixture
async def world():
    # An earlier module may have left the process-wide pool open on its own,
    # now closed, event loop. Awaiting that pool's close from this loop is
    # cancelled, so drop the reference and let this test open a fresh pool.
    from pipeline.db import pool as pool_module

    pool_module._pools.clear()
    ids = {k: str(uuid.uuid4()) for k in ("connection", "assoc", "other")}
    await _exec(
        "INSERT INTO stac_higher.connections (id, name, protocol, group_id, created_by, enabled)"
        " VALUES (%s, %s, 's3', 'itest', 'itest', false)",
        (ids["connection"], f"itest-226-{ids['connection'][:8]}"),
    )
    for key in ("assoc", "other"):
        await _exec(
            "INSERT INTO stac_higher.collection_connections"
            " (id, collection_id, connection_id, direction, created_by, enabled)"
            " VALUES (%s, %s, %s, 'ingest', 'itest', false)",
            (ids[key], f"itest-226-{ids[key][:8]}", ids["connection"]),
        )
    try:
        yield ids
    finally:
        # The Pg repos opened the process-wide pool on this test's event
        # loop; close it here, or a later test closes it from another loop.
        from pipeline.db.pool import close_pools

        await close_pools()
        for key in ("assoc", "other"):
            await _exec(
                "DELETE FROM stac_higher.ingest_files WHERE association_id = %s", (ids[key],))
            # A monitor attached to this database may have alerted on the
            # failures one test seeds; the alert references the association.
            await _exec("DELETE FROM stac_higher.alerts WHERE association_id = %s", (ids[key],))
            await _exec(
                "DELETE FROM stac_higher.collection_connections WHERE id = %s", (ids[key],))
        await _exec("DELETE FROM stac_higher.connections WHERE id = %s", (ids["connection"],))


async def _file(association_id, path, *, version=1, status="itemized", retries=0, age_minutes=0):
    await _exec(
        "INSERT INTO stac_higher.ingest_files"
        " (association_id, source_path, version, status, retries, fingerprint, created_at)"
        " VALUES (%s, %s, %s, %s, %s, %s, now() - make_interval(mins => %s))",
        (association_id, path, version, status, retries, f"{path}@{version}", age_minutes),
    )


# ---------------------------------------------------------------------------
# The batched discovery lookup
# ---------------------------------------------------------------------------


async def test_batched_lookup_matches_per_file_lookups(world, monkeypatch):
    from pipeline.ingest import repo as ingest_repo

    # Three paths per statement, so seven paths cross two chunk boundaries.
    monkeypatch.setattr(ingest_repo, "LATEST_LEDGER_BATCH", 3)
    repo = ingest_repo.PgIngestRepo(DATABASE_URL)
    for n in range(5):
        await _file(world["assoc"], f"dir/f{n}.nc")
    await _file(world["assoc"], "dir/f1.nc", version=2, status="settled")
    await _file(world["assoc"], "dir/f1.nc", version=3, status="failed")
    await _file(world["assoc"], "dir/f3.nc", version=2, status="seen")
    # Another link's newer version of the same path must not leak in.
    await _file(world["other"], "dir/f0.nc", version=7, status="seen")
    await _file(world["other"], "dir/only-other.nc")

    paths = [f"dir/f{n}.nc" for n in range(5)]
    paths += ["dir/never.nc", "dir/only-other.nc", "dir/f1.nc", "it's \"quoted\", {braced}.nc"]
    many = await repo.get_latest_ledger_many(world["assoc"], paths)

    expected = {}
    for path in paths:
        row = await repo.get_latest_ledger(world["assoc"], path)
        if row is not None:
            expected[path] = row
    assert many == expected
    assert set(many) == {f"dir/f{n}.nc" for n in range(5)}
    assert (many["dir/f1.nc"].version, many["dir/f1.nc"].status) == (3, "failed")
    assert (many["dir/f3.nc"].version, many["dir/f3.nc"].status) == (2, "seen")
    assert many["dir/f0.nc"].version == 1


async def test_batched_lookup_with_nothing_to_look_up(world):
    from pipeline.ingest.repo import PgIngestRepo

    repo = PgIngestRepo(DATABASE_URL)
    assert await repo.get_latest_ledger_many(world["assoc"], []) == {}
    assert await repo.get_latest_ledger_many(world["assoc"], ["dir/never.nc"]) == {}


# ---------------------------------------------------------------------------
# The "latest version" reads
# ---------------------------------------------------------------------------


async def test_list_ledger_by_status_returns_latest_versions_only_oldest_first(world):
    from pipeline.ingest.repo import PgIngestRepo

    repo = PgIngestRepo(DATABASE_URL)
    await _file(world["assoc"], "b.nc", status="settled", age_minutes=10)
    await _file(world["assoc"], "a.nc", status="settled", age_minutes=5)
    # settled once, since re-ingested: history, not GROUP's work
    await _file(world["assoc"], "old.nc", status="settled", age_minutes=30)
    await _file(world["assoc"], "old.nc", version=2, status="itemized", age_minutes=20)
    # the reverse: an itemized v1 whose v2 is settled now
    await _file(world["assoc"], "again.nc", status="itemized", age_minutes=40)
    await _file(world["assoc"], "again.nc", version=2, status="settled", age_minutes=1)
    await _file(world["assoc"], "seen.nc", status="seen")
    await _file(world["other"], "elsewhere.nc", status="settled")

    settled = await repo.list_ledger_by_status(world["assoc"], "settled")
    assert [(r.source_path, r.version) for r in settled] == [
        ("b.nc", 1),
        ("a.nc", 1),
        ("again.nc", 2),
    ]
    assert all(r.association_id == world["assoc"] for r in settled)
    assert await repo.list_ledger_by_status(world["assoc"], "fetching") == []


async def test_terminal_ingest_failures_count_latest_versions_only(world):
    from pipeline.flow.repo import PgFlowMonitorRepo

    await _exec(
        "UPDATE stac_higher.collection_connections SET enabled = true WHERE id = %s",
        (world["assoc"],),
    )
    repo = PgFlowMonitorRepo(DATABASE_URL)

    async def count():
        return dict(await repo.list_terminal_ingest_failures(3)).get(world["assoc"], 0)

    await _file(world["assoc"], "spent.nc", status="failed", retries=3)
    await _file(world["assoc"], "spent-too.nc", status="failed", retries=5)
    await _file(world["assoc"], "has-budget.nc", status="failed", retries=2)
    # failed with its budget spent, then re-ingested: not a standing failure
    await _file(world["assoc"], "superseded.nc", status="failed", retries=3)
    await _file(world["assoc"], "superseded.nc", version=2, status="itemized")
    # the reverse: fine once, the new version is the failure
    await _file(world["assoc"], "regressed.nc", status="itemized")
    await _file(world["assoc"], "regressed.nc", version=2, status="failed", retries=3)
    assert await count() == 3

    await _exec(
        "UPDATE stac_higher.collection_connections SET enabled = false WHERE id = %s",
        (world["assoc"],),
    )
    assert await count() == 0


# ---------------------------------------------------------------------------
# Each every-minute statement can use its index
# ---------------------------------------------------------------------------

_CONTEXT = Context(
    ingest_link=str(uuid.uuid4()),
    deliver_link=str(uuid.uuid4()),
    paths=["a.nc", "b.nc"],
)


async def _index_definitions(conn, table: str, names: tuple[str, ...]) -> list[str]:
    cur = await conn.execute(
        "SELECT pg_get_indexdef(i.indexrelid) FROM pg_index i"
        " JOIN pg_class c ON c.oid = i.indexrelid"
        " WHERE i.indrelid = %s::regclass AND c.relname = ANY(%s)",
        (table, list(names)),
    )
    return [row[0] for row in await cur.fetchall()]


@pytest.mark.parametrize("probe", PROBES, ids=[p.key for p in PROBES])
async def test_statement_can_use_its_index(probe):
    """The statement, run on an empty temporary copy of its table that has
    ONLY the index (or indexes) it is meant to use, with sequential scans
    discouraged: the plan uses one of them. A copy, because on the real
    table the planner may prefer another index while the table is small, and
    because nothing here should lock or read a live table."""
    table = probe.table.split(".")[1]
    async with await psycopg.AsyncConnection.connect(DATABASE_URL) as conn:
        definitions = await _index_definitions(conn, probe.table, probe.indexes)
        assert len(definitions) == len(probe.indexes), (
            f"{probe.table} is missing one of {probe.indexes}: is migration 037 applied?"
        )
        await conn.execute(
            f"CREATE TEMP TABLE {table} (LIKE {probe.table} INCLUDING DEFAULTS) ON COMMIT DROP"
        )
        for definition in definitions:
            assert f" ON {probe.table} " in definition
            await conn.execute(definition.replace(f" ON {probe.table} ", f" ON pg_temp.{table} "))
        await conn.execute("SET LOCAL enable_seqscan = off")
        cur = await conn.execute(
            "EXPLAIN " + probe.sql.replace(probe.table, f"pg_temp.{table}"),
            probe.params(_CONTEXT),
        )
        plan = "\n".join(row[0] for row in await cur.fetchall())
        await conn.rollback()
    assert any(f" {index}" in plan for index in probe.indexes), plan


async def test_migration_037_indexes_exist_and_are_valid():
    for table, names in NEW_INDEXES.items():
        rows = await _exec(
            "SELECT c.relname, i.indisvalid, pg_get_expr(i.indpred, i.indrelid)"
            " FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid"
            " WHERE i.indrelid = %s::regclass AND c.relname = ANY(%s)",
            (table, list(names)),
        )
        found = {name: (valid, predicate) for name, valid, predicate in rows}
        assert set(found) == set(names), table
        for name, (valid, predicate) in found.items():
            assert valid, f"{name} is INVALID (a failed CONCURRENTLY build?): drop and rebuild it"
            assert predicate and "status" in predicate, name
    assert {INGEST_TABLE, DELIVERY_TABLE} == set(NEW_INDEXES)
