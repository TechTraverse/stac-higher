"""The record-table index probe's decidable parts (#226).

The probe itself is run against a scratch database. What is testable here is
what a silent mistake would turn into a false "every query used an index":
which statements it measures, and how it reads a plan.
"""

from __future__ import annotations

from pipeline.delivery import repo as delivery_repo
from pipeline.flow import repo as flow_repo
from pipeline.ingest import repo as ingest_repo
from pipeline.loadgen import index_probe
from pipeline.loadgen.index_probe import (
    PROBES,
    WRITE_PROBES,
    Context,
    check_plan,
    execution_ms,
    indexes_used,
    link_id,
    seed_chunks,
    shared_buffers,
)

CONTEXT = Context(ingest_link="in", deliver_link="out", paths=["a"], settled_ids=[], pending_ids=[])


def _probe(key: str):
    return next(p for p in PROBES if p.key == key)


def test_the_probe_measures_the_repos_own_statements():
    # Identity, not equality: a probe that carried its own copy of the SQL
    # would keep passing after the repo's statement changed.
    measured = {id(p.sql) for p in PROBES}
    for module, constants in (
        (
            ingest_repo,
            (
                "SWEEP_STUCK_FETCHING_SQL",
                "SWEEP_FAILED_FOR_RETRY_SQL",
                "SWEEP_STUCK_STORED_SQL",
                "SWEEP_STUCK_EXTRACTING_SQL",
                "LIST_LEDGER_BY_STATUS_SQL",
                "LATEST_LEDGER_MANY_SQL",
            ),
        ),
        (delivery_repo, ("SWEEP_STALLED_DELIVERIES_SQL", "LIST_DUE_RETRIES_SQL")),
        (
            flow_repo,
            (
                "HAS_BREACHING_DELIVERY_SQL",
                "LIST_DEAD_DELIVERY_COUNTS_SQL",
                "LIST_TERMINAL_INGEST_FAILURES_SQL",
                "LIST_DEAD_PROCESS_RUNS_SQL",
            ),
        ),
    ):
        for name in constants:
            assert id(getattr(module, name)) in measured, name
    assert len(PROBES) == 12


def test_every_statement_constant_in_the_repos_is_probed():
    # A new every-minute statement lifted into a constant has to be measured.
    for module in (ingest_repo, delivery_repo, flow_repo):
        for name, value in vars(module).items():
            if name.endswith("_SQL") and name != "LATEST_VERSION_SQL":
                assert any(p.sql is value for p in PROBES), f"{module.__name__}.{name}"


def test_each_probe_has_as_many_parameters_as_its_statement_has_placeholders():
    for probe in (*PROBES, *WRITE_PROBES):
        placeholders = probe.sql.replace("%%", "").count("%s")
        assert len(probe.params(CONTEXT)) == placeholders, probe.key


def test_checked_probes_name_an_index_and_the_new_ones_are_all_required_somewhere():
    for probe in PROBES:
        assert probe.indexes, probe.key
    required = {index for probe in PROBES for index in probe.indexes}
    for indexes in index_probe.NEW_INDEXES.values():
        assert set(indexes) <= required


def test_retry_batch_matches_the_job():
    from pipeline.jobs.dispatch import RETRY_SWEEP_BATCH

    assert index_probe.RETRY_SWEEP_BATCH == RETRY_SWEEP_BATCH


INDEXED = """\
Update on ingest_files  (cost=0.29..8.31 rows=0 width=0) (actual time=0.010..0.010 rows=0 loops=1)
  Buffers: shared hit=120 read=3
  ->  Index Scan using ingest_files_stalled_idx on ingest_files  (cost=0.29..8.31 rows=1 width=46)
        Index Cond: ((status = 'fetching'::text) AND (updated_at < (now() - '00:30:00'::interval)))
        Buffers: shared hit=2
Planning Time: 0.050 ms
Execution Time: 0.218 ms"""

SEQUENTIAL = """\
Update on ingest_files  (cost=0.00..31063.01 rows=0 width=0)
  Buffers: shared hit=20846
  ->  Gather  (cost=1000.00..31063.01 rows=1 width=46)
        ->  Parallel Seq Scan on ingest_files  (cost=0.00..30062.91 rows=1 width=46)
              Filter: ((status = 'fetching'::text) AND (updated_at < (now() - '00:30:00')))
Execution Time: 52.386 ms"""

OTHER_INDEX = """\
Sort  (cost=10..11 rows=1 width=100)
  ->  Nested Loop Anti Join
        ->  Bitmap Heap Scan on ingest_files f
              ->  Bitmap Index Scan on ingest_files_association_idx
      ->  Index Only Scan using ingest_files_association_id_source_path_version_key on ingest_files
Execution Time: 40.785 ms"""


def test_a_plan_on_its_index_passes():
    assert check_plan(_probe("I1"), INDEXED) == []
    assert indexes_used(INDEXED) == ["ingest_files_stalled_idx"]
    assert execution_ms(INDEXED) == 0.218
    assert shared_buffers(INDEXED) == 123


def test_a_sequential_scan_on_a_record_table_fails():
    problems = check_plan(_probe("I1"), SEQUENTIAL)
    assert "sequential scan on ingest_files" in problems
    assert "does not use ingest_files_stalled_idx" in problems


def test_an_index_scan_on_the_wrong_index_fails():
    # The pre-#226 GROUP plan: every row of the link through the link index.
    assert check_plan(_probe("I5"), OTHER_INDEX) == [
        "does not use ingest_files_link_status_idx"
    ]
    assert indexes_used(OTHER_INDEX) == [
        "ingest_files_association_idx",
        "ingest_files_association_id_source_path_version_key",
    ]


def test_a_sequential_scan_on_another_table_is_not_a_failure():
    plan = INDEXED + "\n  ->  Seq Scan on collection_connections cc"
    assert check_plan(_probe("I1"), plan) == []


def test_seed_chunks_cover_every_row_once():
    assert list(seed_chunks(10, 4)) == [(1, 4), (5, 8), (9, 10)]
    assert list(seed_chunks(8, 4)) == [(1, 4), (5, 8)]
    assert list(seed_chunks(0, 4)) == []
    covered = [g for first, last in seed_chunks(1001, 250) for g in range(first, last + 1)]
    assert covered == list(range(1, 1002))


def test_link_ids_are_stable_and_distinct():
    assert link_id("a", "ingest", 0) == link_id("a", "ingest", 0)
    ids = {
        link_id(label, direction, index)
        for label in ("a", "b")
        for direction in ("ingest", "deliver")
        for index in (0, 1)
    }
    assert len(ids) == 8


def test_seed_statements_take_the_parameters_seed_passes():
    for sql, count in (
        (index_probe.SEED_INGEST_SQL, 7),
        (index_probe.SEED_INGEST_V2_SQL, 5),
        (index_probe.SEED_DELIVERY_SQL, 7),
    ):
        assert sql.replace("%%", "").count("%s") == count
