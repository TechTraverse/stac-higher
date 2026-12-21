"""`python -m pipeline.loadgen.index_probe`: do the every-minute queries on
the two record tables use an index when the tables are large? (#226)

Seeds a few million labelled rows into ``stac_higher.ingest_files`` and
``stac_higher.delivery_log``, runs ``EXPLAIN (ANALYZE, BUFFERS)`` on each
statement the pipeline runs every poll or every minute (the repos' own SQL
constants, not copies), prints the plans and a summary, and deletes its rows.
It exits 1 when a statement reads either table with a sequential scan or
misses the index it is meant to use.

    # from services/pipeline; DATABASE_URL names a SCRATCH database that has
    # the app's migrations (`npm run db:migrate` at the repo root)
    uv run python -m pipeline.loadgen.index_probe --label p1 run
    uv run python -m pipeline.loadgen.index_probe --label p1 run --baseline

    # or step by step
    uv run python -m pipeline.loadgen.index_probe --label p1 seed --rows 3000000
    uv run python -m pipeline.loadgen.index_probe --label p1 explain
    uv run python -m pipeline.loadgen.index_probe --label p1 teardown

**Scratch database only.** The seeded rows look like live work: a pipeline
attached to the same database would sweep the stalled ones and raise alerts
on the failed ones within a minute. ``seed`` refuses a database that holds
anyone else's enabled associations unless ``--force`` is given. ``--baseline``
additionally drops migration 037's indexes inside a transaction that is
rolled back, which locks both tables against every other session meanwhile.

The ``UPDATE`` statements run for real under ``EXPLAIN ANALYZE``; every probe
runs inside a savepoint that is rolled back, so the seeded rows are the same
for the next probe and for the next run.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field

import psycopg

from pipeline.config import (
    DEFAULT_DELIVERY_STALL_SECONDS,
    DEFAULT_INGEST_FAILED_RETRY_SECONDS,
    DEFAULT_INGEST_FETCH_STALL_SECONDS,
    DEFAULT_INGEST_MAX_RETRIES,
    DEFAULT_INGEST_STORED_STALL_SECONDS,
)
from pipeline.delivery.repo import LIST_DUE_RETRIES_SQL, SWEEP_STALLED_DELIVERIES_SQL
from pipeline.flow.repo import (
    HAS_BREACHING_DELIVERY_SQL,
    LIST_DEAD_DELIVERY_COUNTS_SQL,
    LIST_DEAD_PROCESS_RUNS_SQL,
    LIST_TERMINAL_INGEST_FAILURES_SQL,
)
from pipeline.ingest.repo import (
    LATEST_LEDGER_BATCH,
    LATEST_LEDGER_MANY_SQL,
    LIST_LEDGER_BY_STATUS_SQL,
    SWEEP_FAILED_FOR_RETRY_SQL,
    SWEEP_STUCK_EXTRACTING_SQL,
    SWEEP_STUCK_FETCHING_SQL,
    SWEEP_STUCK_STORED_SQL,
)
from pipeline.loadgen.fixtures import LOAD_CREATED_BY, LOAD_GROUP

#: `jobs/dispatch.py::RETRY_SWEEP_BATCH` (not imported: that module pulls in
#: the whole delivery worker).
RETRY_SWEEP_BATCH = 500
#: The SLO window the breach check is asked about. One hour: older than the
#: recent in-flight rows, so the healthy "nothing is late" case is what runs.
BREACH_WINDOW_SECONDS = 3600

INGEST_TABLE = "stac_higher.ingest_files"
DELIVERY_TABLE = "stac_higher.delivery_log"

#: Migration 037's indexes, by table.
NEW_INDEXES: dict[str, tuple[str, ...]] = {
    INGEST_TABLE: ("ingest_files_stalled_idx", "ingest_files_link_status_idx"),
    DELIVERY_TABLE: (
        "delivery_log_stalled_idx",
        "delivery_log_outstanding_idx",
        "delivery_log_dead_idx",
    ),
}

DEFAULT_ROWS = 3_000_000
DEFAULT_LINKS = 4
#: Rows per seeding statement (one transaction each).
SEED_CHUNK = 250_000
#: Seeded rows are spaced as if they arrived at the M3 target rate.
ROWS_PER_SECOND = 30
#: The newest rows of each table are still in flight.
INGEST_IN_FLIGHT_TAIL = 12_000
DELIVERY_IN_FLIGHT_TAIL = 4000
#: Rows changed by each write-cost probe.
WRITE_PROBE_ROWS = 2000


@dataclass(frozen=True)
class Context:
    """What the probes' parameters are drawn from."""

    ingest_link: str
    deliver_link: str
    #: paths for the batched discovery lookup: known, multi-version and unknown
    paths: list[str] = field(default_factory=list)
    settled_ids: list[str] = field(default_factory=list)
    pending_ids: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Probe:
    """One statement to EXPLAIN."""

    key: str
    what: str
    table: str
    sql: str
    params: Callable[[Context], tuple]
    #: the plan must use at least one of these; empty = reported, not checked
    indexes: tuple[str, ...]


PROBES: tuple[Probe, ...] = (
    Probe(
        "I1", "sweep_stuck_fetching (every minute)", INGEST_TABLE,
        SWEEP_STUCK_FETCHING_SQL,
        lambda c: (DEFAULT_INGEST_FETCH_STALL_SECONDS,),
        ("ingest_files_stalled_idx",),
    ),
    Probe(
        "I2", "sweep_failed_for_retry (every minute)", INGEST_TABLE,
        SWEEP_FAILED_FOR_RETRY_SQL,
        lambda c: (DEFAULT_INGEST_MAX_RETRIES, DEFAULT_INGEST_FAILED_RETRY_SECONDS),
        ("ingest_files_stalled_idx",),
    ),
    Probe(
        "I3", "sweep_stuck_stored (every minute)", INGEST_TABLE,
        SWEEP_STUCK_STORED_SQL,
        lambda c: (
            DEFAULT_INGEST_MAX_RETRIES,
            DEFAULT_INGEST_MAX_RETRIES,
            DEFAULT_INGEST_STORED_STALL_SECONDS,
        ),
        ("ingest_files_stalled_idx",),
    ),
    Probe(
        "I4", "sweep_stuck_extracting (every minute)", INGEST_TABLE,
        SWEEP_STUCK_EXTRACTING_SQL,
        lambda c: (DEFAULT_INGEST_STORED_STALL_SECONDS,),
        ("ingest_files_stalled_idx",),
    ),
    Probe(
        "I5", "list_ledger_by_status 'settled' (GROUP, per link per poll)", INGEST_TABLE,
        LIST_LEDGER_BY_STATUS_SQL,
        lambda c: (c.ingest_link, "settled"),
        ("ingest_files_link_status_idx",),
    ),
    Probe(
        "I6", "list_terminal_ingest_failures (monitor, every minute)", INGEST_TABLE,
        LIST_TERMINAL_INGEST_FAILURES_SQL,
        lambda c: (DEFAULT_INGEST_MAX_RETRIES,),
        ("ingest_files_link_status_idx", "ingest_files_stalled_idx"),
    ),
    Probe(
        "I7", "list_dead_process_runs (monitor, every minute)", INGEST_TABLE,
        LIST_DEAD_PROCESS_RUNS_SQL,
        lambda c: (),
        ("ingest_files_link_status_idx", "ingest_files_stalled_idx"),
    ),
    Probe(
        "I8", f"get_latest_ledger_many ({LATEST_LEDGER_BATCH} paths; DISCOVER, per poll)",
        INGEST_TABLE,
        LATEST_LEDGER_MANY_SQL,
        lambda c: (c.paths, c.ingest_link),
        # Either gives one probe per path; (association_id, source_path) has
        # at most a few versions to pick the highest from.
        (
            "ingest_files_association_id_source_path_version_key",
            "ingest_files_association_path_idx",
        ),
    ),
    Probe(
        "D1", "sweep_stalled_deliveries (every minute)", DELIVERY_TABLE,
        SWEEP_STALLED_DELIVERIES_SQL,
        lambda c: (DEFAULT_DELIVERY_STALL_SECONDS, RETRY_SWEEP_BATCH),
        ("delivery_log_stalled_idx",),
    ),
    Probe(
        "D2", "list_due_retries (every minute)", DELIVERY_TABLE,
        LIST_DUE_RETRIES_SQL,
        lambda c: (RETRY_SWEEP_BATCH,),
        ("delivery_log_next_attempt_idx",),
    ),
    Probe(
        "D3", "has_breaching_delivery (monitor, per link every minute)", DELIVERY_TABLE,
        HAS_BREACHING_DELIVERY_SQL,
        lambda c: (c.deliver_link, BREACH_WINDOW_SECONDS),
        ("delivery_log_outstanding_idx",),
    ),
    Probe(
        "D4", "list_dead_delivery_counts (monitor, every minute)", DELIVERY_TABLE,
        LIST_DEAD_DELIVERY_COUNTS_SQL,
        lambda c: (),
        ("delivery_log_dead_idx",),
    ),
)

#: What the new indexes cost a writer: the same status change, by primary
#: key, with and without them (`--baseline`). Reported, never checked. A
#: freshly seeded table has full pages, so neither run gets heap-only
#: updates; the pipeline throughput run is the real measure of that.
WRITE_PROBES: tuple[Probe, ...] = (
    Probe(
        "W1", f"{WRITE_PROBE_ROWS} ledger rows settled -> fetching, by id", INGEST_TABLE,
        "UPDATE stac_higher.ingest_files SET status = 'fetching', updated_at = now()"
        " WHERE id = ANY(%s::uuid[])",
        lambda c: (c.settled_ids,),
        (),
    ),
    Probe(
        "W2", f"{WRITE_PROBE_ROWS} delivery rows pending -> delivering, by id", DELIVERY_TABLE,
        "UPDATE stac_higher.delivery_log SET status = 'delivering', updated_at = now()"
        " WHERE id = ANY(%s::uuid[])",
        lambda c: (c.pending_ids,),
        (),
    ),
)


# ---------------------------------------------------------------------------
# Reading a plan
# ---------------------------------------------------------------------------

_SEQ_SCAN = re.compile(r"Seq Scan on (ingest_files|delivery_log)\b")
_INDEX_USED = re.compile(
    r"(?:Index (?:Only )?Scan(?: Backward)?|Bitmap Index Scan) (?:using|on) (\w+)"
)
_EXECUTION = re.compile(r"Execution Time: ([\d.]+) ms")
_BUFFERS = re.compile(r"Buffers: shared((?: \w+=\d+)+)")


def indexes_used(plan: str) -> list[str]:
    """Index names in the plan, in first-use order, without repeats."""
    return list(dict.fromkeys(_INDEX_USED.findall(plan)))


def check_plan(probe: Probe, plan: str) -> list[str]:
    """Why this plan fails the acceptance check; empty when it passes."""
    problems = [
        f"sequential scan on {table}" for table in dict.fromkeys(_SEQ_SCAN.findall(plan))
    ]
    used = indexes_used(plan)
    if probe.indexes and not any(index in used for index in probe.indexes):
        problems.append("does not use " + " or ".join(probe.indexes))
    return problems


def execution_ms(plan: str) -> float | None:
    match = _EXECUTION.search(plan)
    return float(match.group(1)) if match else None


def shared_buffers(plan: str) -> int | None:
    """Pages the statement touched: the top node's shared hit + read."""
    match = _BUFFERS.search(plan)
    if not match:
        return None
    counts = dict(pair.split("=") for pair in match.group(1).split())
    return int(counts.get("hit", 0)) + int(counts.get("read", 0))


def summary_line(probe: Probe, plan: str, problems: Sequence[str]) -> str:
    ms = execution_ms(plan)
    pages = shared_buffers(plan)
    verdict = "FAIL: " + "; ".join(problems) if problems else "ok"
    return (
        f"{probe.key:<3} {'' if ms is None else f'{ms:10.3f} ms'} "
        f"{'' if pages is None else f'{pages:>9} pages'}  "
        f"{', '.join(indexes_used(plan)) or '(no index)':<60} {verdict}"
    )


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------


def names(label: str) -> dict[str, str]:
    """Every name this label owns. All rows hang off these."""
    return {
        "connection": f"idxprobe-{label}",
        "collection_prefix": f"idxprobe-{label}-",
    }


def link_id(label: str, direction: str, index: int) -> str:
    """A stable association id per (label, direction, index), so `seed` is
    re-runnable and `explain` can find the links without a lookup table."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"stac-higher:idxprobe:{label}:{direction}:{index}"))


def seed_chunks(rows: int, chunk: int = SEED_CHUNK) -> Iterator[tuple[int, int]]:
    """Inclusive ``(first, last)`` ranges covering ``1..rows``."""
    first = 1
    while first <= rows:
        last = min(first + chunk - 1, rows)
        yield first, last
        first = last + 1


#: (link ids uuid[], link ids, first, last, rows, rows, tail). Row g is link g % n,
#: aged as if rows arrived at ROWS_PER_SECOND with row `rows` arriving now.
#: Mostly itemized; the newest `tail` rows are in flight and recent; a few
#: old rows are stuck in each in-flight status; ~1 in 2,500 is a standing
#: failure (seven in eight with the retry budget spent, as the retry sweep
#: leaves them); ~1 in 9,000 was dismissed. Rows with g % 50 = 11
#: are a superseded version 1 (one in twenty of those failed before it was
#: re-ingested): SEED_INGEST_V2_SQL adds their version 2.
SEED_INGEST_SQL = f"""
INSERT INTO stac_higher.ingest_files
  (association_id, source_path, version, status, size, fingerprint, item_id,
   retries, extract_run_id, created_at, updated_at)
SELECT (%s::uuid[])[1 + g %% cardinality(%s::uuid[])],
       'probe/' || (g / 1000) || '/f' || g || '.nc',
       1,
       s.status,
       1048576, 'fp-' || g, 'item-' || g,
       CASE WHEN s.status <> 'failed' THEN 0 WHEN (g / 2500) %% 8 = 0 THEN 1 ELSE 3 END,
       CASE WHEN s.status = 'failed' AND g %% 2 = 0 THEN gen_random_uuid() END,
       t.at, t.at
FROM generate_series(%s::bigint, %s::bigint) AS g
CROSS JOIN LATERAL (
  SELECT now() - (%s::bigint - g) * interval '1 second' / {ROWS_PER_SECOND} AS at) t
CROSS JOIN LATERAL (SELECT CASE
    WHEN g %% 1000 = 11 THEN 'failed'
    WHEN g %% 50 = 11 THEN 'itemized'
    WHEN %s::bigint - g < %s::bigint
      THEN (ARRAY['settled','fetching','stored','extracting','seen'])[1 + g %% 5]
    WHEN g %% 60000 = 7 THEN (ARRAY['fetching','stored','extracting'])[1 + (g / 60000) %% 3]
    WHEN g %% 2500 = 3 THEN 'failed'
    WHEN g %% 9000 = 5 THEN 'abandoned'
    ELSE 'itemized' END AS status) s
"""

#: (link ids, link ids, first, last, rows). Version 2 of every path whose
#: version 1 was superseded, an hour after it.
SEED_INGEST_V2_SQL = f"""
INSERT INTO stac_higher.ingest_files
  (association_id, source_path, version, status, size, fingerprint, item_id,
   created_at, updated_at)
SELECT (%s::uuid[])[1 + g %% cardinality(%s::uuid[])],
       'probe/' || (g / 1000) || '/f' || g || '.nc',
       2, 'itemized', 1048576, 'fp2-' || g, 'item-' || g,
       t.at, t.at
FROM generate_series(%s::bigint, %s::bigint) AS g
CROSS JOIN LATERAL (SELECT now() - (%s::bigint - g) * interval '1 second' / {ROWS_PER_SECOND}
                           + interval '1 hour' AS at) t
WHERE g %% 50 = 11
"""

#: (link ids, link ids, first, last, rows, rows, tail). Mostly delivered; the
#: newest `tail` rows are pending or delivering; a few old rows are stalled
#: in each; ~1 in 3,000 failed (half of them due for retry); ~1 in 8,000
#: dead. One row in ten has no item_created_at (the COALESCE's other arm).
SEED_DELIVERY_SQL = f"""
INSERT INTO stac_higher.delivery_log
  (association_id, item_id, status, attempts, bytes, item_created_at,
   delivered_at, next_attempt_at, created_at, updated_at)
SELECT (%s::uuid[])[1 + g %% cardinality(%s::uuid[])],
       'item-' || g,
       s.status, 1, 1048576,
       CASE WHEN g %% 10 <> 0 THEN t.at END,
       CASE WHEN s.status = 'delivered' THEN t.at END,
       CASE WHEN s.status = 'failed'
            THEN now() + (CASE WHEN g %% 2 = 0 THEN -1 ELSE 1 END) * interval '10 minutes' END,
       t.at, t.at
FROM generate_series(%s::bigint, %s::bigint) AS g
CROSS JOIN LATERAL (
  SELECT now() - (%s::bigint - g) * interval '1 second' / {ROWS_PER_SECOND} AS at) t
CROSS JOIN LATERAL (SELECT CASE
    WHEN %s::bigint - g < %s::bigint THEN (ARRAY['pending','delivering'])[1 + g %% 2]
    WHEN g %% 60000 = 7 THEN (ARRAY['pending','delivering'])[1 + (g / 60000) %% 2]
    WHEN g %% 3000 = 3 THEN 'failed'
    WHEN g %% 8000 = 5 THEN 'dead'
    ELSE 'delivered' END AS status) s
"""


def _link_ids(label: str, direction: str, links: int) -> list[str]:
    return [link_id(label, direction, index) for index in range(links)]


def foreign_enabled_associations(conn: psycopg.Connection, label: str) -> int:
    """Enabled, live associations that are not this label's: a sign the
    database is somebody's stack, not a scratch copy."""
    row = conn.execute(
        "SELECT count(*) FROM stac_higher.collection_connections"
        " WHERE enabled AND deleted_at IS NULL AND collection_id NOT LIKE %s",
        (names(label)["collection_prefix"] + "%",),
    ).fetchone()
    return int(row[0]) if row else 0


def cmd_seed(args: argparse.Namespace) -> int:
    n = names(args.label)
    with psycopg.connect(args.database_url, autocommit=True) as conn:
        others = foreign_enabled_associations(conn, args.label)
        if others and not args.force:
            print(
                f"refusing to seed: this database has {others} enabled association(s) that are"
                " not this label's, so it looks like a live stack. A pipeline attached to it"
                " would sweep and alert on the seeded rows. Use a scratch database, or pass"
                " --force.",
                file=sys.stderr,
            )
            return 2
        seeded = conn.execute(
            "SELECT count(*) FROM stac_higher.collection_connections WHERE collection_id LIKE %s",
            (n["collection_prefix"] + "%",),
        ).fetchone()
        if seeded and seeded[0]:
            print(f"label {args.label!r} is already seeded; run teardown first", file=sys.stderr)
            return 2

        connection_id = str(uuid.uuid4())
        with conn.transaction():
            # The connection is DISABLED (no poller lists a source through
            # it); the associations are enabled, because the monitor's
            # queries only count enabled links.
            conn.execute(
                "INSERT INTO stac_higher.connections"
                " (id, name, protocol, group_id, created_by, enabled)"
                " VALUES (%s, %s, 's3', %s, %s, false)",
                (connection_id, n["connection"], LOAD_GROUP, LOAD_CREATED_BY),
            )
            for direction in ("ingest", "deliver"):
                for index in range(args.links):
                    conn.execute(
                        "INSERT INTO stac_higher.collection_connections"
                        " (id, collection_id, connection_id, direction, created_by, enabled)"
                        " VALUES (%s, %s, %s, %s, %s, true)",
                        (
                            link_id(args.label, direction, index),
                            f"{n['collection_prefix']}{index}",
                            connection_id,
                            direction,
                            LOAD_CREATED_BY,
                        ),
                    )

        ingest = _link_ids(args.label, "ingest", args.links)
        deliver = _link_ids(args.label, "deliver", args.links)
        started = time.monotonic()
        for first, last in seed_chunks(args.rows):
            conn.execute(
                SEED_INGEST_SQL,
                (ingest, ingest, first, last, args.rows, args.rows, INGEST_IN_FLIGHT_TAIL),
            )
            conn.execute(SEED_INGEST_V2_SQL, (ingest, ingest, first, last, args.rows))
            conn.execute(
                SEED_DELIVERY_SQL,
                (deliver, deliver, first, last, args.rows, args.rows, DELIVERY_IN_FLIGHT_TAIL),
            )
            print(
                f"seeded rows {first:,}-{last:,} of {args.rows:,} per table"
                f" ({time.monotonic() - started:.0f}s)",
                file=sys.stderr,
            )
        # Fresh statistics and a visibility map, as autovacuum would leave
        # them on a table this size. (VACUUM cannot run in a transaction.)
        for table in (INGEST_TABLE, DELIVERY_TABLE):
            conn.execute(f"VACUUM (ANALYZE) {table}")
        _print_counts(conn)
    return 0


def _print_counts(conn: psycopg.Connection) -> None:
    for table in (INGEST_TABLE, DELIVERY_TABLE):
        rows = conn.execute(
            f"SELECT status, count(*) FROM {table} GROUP BY status ORDER BY status"
        ).fetchall()
        size = conn.execute(
            "SELECT pg_size_pretty(pg_table_size(%s::regclass))", (table,)
        ).fetchone()
        print(f"\n{table} ({size[0] if size else '?'}):")
        for status, count in rows:
            print(f"  {status:<12} {count:>12,}")
        for index in NEW_INDEXES[table]:
            row = conn.execute(
                "SELECT pg_size_pretty(pg_relation_size(c.oid))"
                " FROM pg_class c JOIN pg_namespace ns ON ns.oid = c.relnamespace"
                " WHERE ns.nspname = 'stac_higher' AND c.relname = %s",
                (index,),
            ).fetchone()
            print(f"  index {index}: {row[0] if row else 'MISSING (is migration 037 applied?)'}")


def cmd_teardown(args: argparse.Namespace) -> int:
    n = names(args.label)
    pattern = n["collection_prefix"] + "%"
    with psycopg.connect(args.database_url) as conn:
        owned = "(SELECT id FROM stac_higher.collection_connections WHERE collection_id LIKE %s)"
        deleted = {}
        for table in ("ingest_files", "delivery_log", "alerts"):
            cur = conn.execute(
                f"DELETE FROM stac_higher.{table} WHERE association_id IN {owned}", (pattern,)
            )
            deleted[table] = cur.rowcount
        conn.execute(
            "DELETE FROM stac_higher.collection_connections WHERE collection_id LIKE %s",
            (pattern,),
        )
        conn.execute(
            "DELETE FROM stac_higher.connections WHERE name = %s AND created_by = %s",
            (n["connection"], LOAD_CREATED_BY),
        )
    print(f"teardown {args.label!r}: " + ", ".join(f"{k} {v:,}" for k, v in deleted.items()))
    return 0


# ---------------------------------------------------------------------------
# Explaining
# ---------------------------------------------------------------------------


def load_context(conn: psycopg.Connection, label: str) -> Context:
    ingest_link = link_id(label, "ingest", 0)
    deliver_link = link_id(label, "deliver", 0)
    owned = (
        "(SELECT id FROM stac_higher.collection_connections"
        " WHERE collection_id LIKE %s AND direction = %s)"
    )
    pattern = names(label)["collection_prefix"] + "%"
    # Known paths (some of them with two versions) plus a tenth that were
    # never seen, as a poll of a busy prefix would carry.
    rows = conn.execute(
        "SELECT source_path FROM stac_higher.ingest_files"
        " WHERE association_id = %s ORDER BY source_path LIMIT %s",
        (ingest_link, LATEST_LEDGER_BATCH),
    ).fetchall()
    known = list(dict.fromkeys(row[0] for row in rows))
    known = known[: LATEST_LEDGER_BATCH - LATEST_LEDGER_BATCH // 10]
    unknown = [f"probe/never/f{i}.nc" for i in range(LATEST_LEDGER_BATCH - len(known))]
    settled = conn.execute(
        "SELECT id FROM stac_higher.ingest_files"
        f" WHERE association_id IN {owned} AND status = 'settled' LIMIT %s",
        (pattern, "ingest", WRITE_PROBE_ROWS),
    ).fetchall()
    pending = conn.execute(
        "SELECT id FROM stac_higher.delivery_log"
        f" WHERE association_id IN {owned} AND status = 'pending' LIMIT %s",
        (pattern, "deliver", WRITE_PROBE_ROWS),
    ).fetchall()
    return Context(
        ingest_link=ingest_link,
        deliver_link=deliver_link,
        paths=known + unknown,
        settled_ids=[str(r[0]) for r in settled],
        pending_ids=[str(r[0]) for r in pending],
    )


def explain(conn: psycopg.Connection, probe: Probe, context: Context) -> str:
    """The probe's plan, with the statement's effects rolled back."""
    with conn.transaction(force_rollback=True):
        rows = conn.execute(
            "EXPLAIN (ANALYZE, BUFFERS) " + probe.sql, probe.params(context)
        ).fetchall()
    return "\n".join(row[0] for row in rows)


def run_probes(
    conn: psycopg.Connection, context: Context, *, check: bool, show_plans: bool
) -> int:
    """Print every plan and the summary; the number of probes that failed."""
    lines, failed = [], 0
    for probe in (*PROBES, *WRITE_PROBES):
        plan = explain(conn, probe, context)
        problems = check_plan(probe, plan) if check and probe in PROBES else []
        failed += bool(problems)
        if show_plans:
            print(f"\n-- {probe.key}: {probe.what}\n{plan}")
        lines.append(summary_line(probe, plan, problems))
    print(f"\n{'':<3} {'execution':>13} {'buffers':>15}  {'indexes used':<60} check")
    print("\n".join(lines))
    return failed


def cmd_explain(args: argparse.Namespace) -> int:
    with psycopg.connect(args.database_url) as conn:
        context = load_context(conn, args.label)
        if not context.paths or not context.settled_ids:
            print(f"label {args.label!r} has no seeded rows; run seed first", file=sys.stderr)
            return 2
        version = conn.execute("SHOW server_version").fetchone()
        print(f"PostgreSQL {version[0] if version else '?'}")
        failed = 0
        if args.baseline:
            print("\n===== BASELINE: migration 037's indexes dropped (rolled back) =====")
            with conn.transaction(force_rollback=True):
                conn.execute("SET LOCAL lock_timeout = '10s'")
                for table_indexes in NEW_INDEXES.values():
                    for index in table_indexes:
                        conn.execute(f"DROP INDEX IF EXISTS stac_higher.{index}")
                run_probes(conn, context, check=False, show_plans=not args.summary_only)
            print("\n===== WITH migration 037's indexes =====")
        failed = run_probes(conn, context, check=True, show_plans=not args.summary_only)
        conn.rollback()
    if failed:
        print(f"\n{failed} statement(s) failed the index check", file=sys.stderr)
        return 1
    print("\nevery checked statement used an index on the record tables")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    code = cmd_seed(args)
    if code:
        return code
    try:
        return cmd_explain(args)
    finally:
        if args.keep:
            print(f"--keep: rows left in place (teardown with --label {args.label})")
        else:
            cmd_teardown(args)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pipeline.loadgen.index_probe",
        description="EXPLAIN the every-minute record-table queries on a seeded scratch database.",
    )
    parser.add_argument("--label", required=True, help="namespaces this run's rows")
    parser.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL"),
        help="a SCRATCH database with the app's migrations (default: $DATABASE_URL)",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    def seed_options(sub: argparse.ArgumentParser) -> None:
        sub.add_argument(
            "--rows", type=int, default=DEFAULT_ROWS,
            help="rows per table (below about a million the planner rightly prefers"
            " sequential scans for some statements, and the check reports them)",
        )
        sub.add_argument("--links", type=int, default=DEFAULT_LINKS, help="links per direction")
        sub.add_argument(
            "--force", action="store_true",
            help="seed even though the database has other enabled associations",
        )

    def explain_options(sub: argparse.ArgumentParser) -> None:
        sub.add_argument(
            "--baseline", action="store_true",
            help="also run with migration 037's indexes dropped (in a rolled-back"
            " transaction; locks both tables meanwhile)",
        )
        sub.add_argument("--summary-only", action="store_true", help="do not print the plans")

    seed = commands.add_parser("seed", help="insert the labelled rows")
    seed_options(seed)
    seed.set_defaults(func=cmd_seed)
    explain_cmd = commands.add_parser("explain", help="EXPLAIN (ANALYZE, BUFFERS) each statement")
    explain_options(explain_cmd)
    explain_cmd.set_defaults(func=cmd_explain)
    teardown = commands.add_parser("teardown", help="delete the label's rows")
    teardown.set_defaults(func=cmd_teardown)
    run = commands.add_parser("run", help="seed, explain, teardown")
    seed_options(run)
    explain_options(run)
    run.add_argument("--keep", action="store_true", help="skip the teardown")
    run.set_defaults(func=cmd_run)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.database_url:
        print("set DATABASE_URL or pass --database-url (a scratch database)", file=sys.stderr)
        return 2
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
