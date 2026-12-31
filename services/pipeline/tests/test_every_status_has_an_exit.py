"""#227: every non-terminal status of every record table has a way out.

The vocabularies come from the app's migrations (each status/state column's
CHECK is the schema's own truth), so a new status -- or a new table with a
status column -- fails here until it is classified. A non-terminal status
needs an Exit: a PERIODIC job (crash-independent: it re-reads the table,
never trusting a job's arguments) and the code that selects rows in that
status. Each Exit is checked against the code: the job must be a periodic
build_queue registers, and the selector's source (with the string constants
it names) must name the table and the status. A status with no such exit
is a Waiver naming the GitHub issue that tracks the gap.
"""

from __future__ import annotations

import inspect
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from pipeline.config import Settings
from pipeline.connections.repo import PgConnectionsRepo
from pipeline.cubes.repo import PgCubeRepo
from pipeline.delivery.backfill import PgBackfillRepo
from pipeline.delivery.repo import PgDeliveryRepo
from pipeline.finalize.repo import PgFinalizeRepo
from pipeline.flow.repo import PgFlowMonitorRepo
from pipeline.gc.repo import PgGcRepo
from pipeline.images.repo import PgImagesRepo
from pipeline.ingest import discover, group
from pipeline.ingest.repo import PgIngestRepo
from pipeline.jobs import backfill as backfill_jobs
from pipeline.jobs import cubes as cube_jobs
from pipeline.jobs import dispatch as dispatch_jobs
from pipeline.jobs import drain as drain_jobs
from pipeline.jobs import finalize as finalize_jobs
from pipeline.jobs import gc as gc_jobs
from pipeline.jobs import image_scans as image_jobs
from pipeline.jobs import ingest as ingest_jobs
from pipeline.jobs import monitor as monitor_jobs
from pipeline.jobs import notify as notify_jobs
from pipeline.jobs import process as process_jobs
from pipeline.jobs import process_checks as check_jobs
from pipeline.jobs import stalled_jobs
from pipeline.main import build_queue
from pipeline.notify.repo import PgNotifyRepo
from pipeline.process import ledger
from pipeline.process.repo import PgProcessRepo
from pipeline.queue.procrastinate_backend import ProcrastinateQueue

REPO = Path(__file__).resolve().parents[3]
MIGRATE_TS = REPO / "app" / "src" / "lib" / "db" / "migrate.ts"
FIXTURES = REPO / "tests" / "contract-fixtures"

_TABLE = re.compile(r"(?:CREATE TABLE(?: IF NOT EXISTS)?|ALTER TABLE)\s+stac_higher\.(\w+)")
_CHECK = re.compile(r"CHECK\s*\(\s*(status|state)\s+IN\s*\(([^)]*)\)\s*\)")
_STATUS_COLUMN = re.compile(r"^\s*(?:status|state)\s+text\b", re.MULTILINE)
_CONSTANT = re.compile(r"\b_?[A-Z][A-Z0-9_]+\b")


def schema_vocabularies() -> dict[str, tuple[str, ...]]:
    """table -> its status (or state) values, from the LAST CHECK naming
    them: migrations apply in array order and a later CHECK replaces the
    earlier one (034 for ingest_files, 031 for process_runs)."""
    text = MIGRATE_TS.read_text()
    found: dict[str, tuple[str, ...]] = {}
    for match in _CHECK.finditer(text):
        table = _TABLE.findall(text, 0, match.start())[-1]
        found[table] = tuple(v.strip().strip("'") for v in match.group(2).split(","))
    return found


TERMINAL = "terminal"


@dataclass(frozen=True)
class Exit:
    """One crash-independent way out of a status."""

    job: str  # a periodic build_queue registers
    selects: tuple[Callable, ...]  # the code that picks the rows (+ its SQL, if separate)
    matches: str  # text in that code that targets this status
    goes: str  # where the rows go, in words
    table_text: str | None = None  # default f"stac_higher.{table}"


@dataclass(frozen=True)
class Waiver:
    issue: str  # "#<n>"
    why: str


def ex(job, selects, matches, goes, **kw) -> list[Exit]:
    return [Exit(job, selects, matches, goes, **kw)]


LIFECYCLE: dict[str, dict[str, object]] = {
    # Health verdicts, re-evaluated by the health sweep; never owed work.
    "connections": {"unverified": TERMINAL, "ok": TERMINAL, "error": TERMINAL},
    "connection_checks": {
        "pending": ex(drain_jobs.JOB_NAME, (PgConnectionsRepo.claim_pending,),
                      "status = 'pending'", "running"),
        "running": Waiver(
            "#325",  # a connection test left running by a crashed worker
            "only the same drain pass's record_check finishes it; a crash or hang"
            " mid-probe leaves it until the 30-day retention delete"
            " (fail_stranded_checks covers soft-deleted connections only)",
        ),
        "done": TERMINAL,
        "failed": TERMINAL,
    },
    "ingest_files": {
        # Conditional: a file deleted at the source while 'seen' stays 'seen'.
        "seen": ex(ingest_jobs.JOB_POLL, (discover._reconcile, PgIngestRepo.set_ledger_fields),
                   "STATUS_SEEN", "settled (unchanged across two polls)"),
        "settled": ex(ingest_jobs.JOB_POLL, (group.group_stage, PgIngestRepo.list_ledger_by_status),
                      "STATUS_SETTLED", "a FETCH job per ready group"),
        "fetching": ex(ingest_jobs.JOB_RECOVERY_SWEEP, (PgIngestRepo.sweep_stuck_fetching,),
                       "status = 'fetching'", "settled"),
        "stored": ex(ingest_jobs.JOB_RECOVERY_SWEEP, (PgIngestRepo.sweep_stuck_stored,),
                     "status = 'stored'", "settled, or failed at the retry budget"),
        "extracting": ex(ingest_jobs.JOB_RECOVERY_SWEEP, (PgIngestRepo.sweep_stuck_extracting,),
                         "status = 'extracting'", "failed (its run vanished or closed)"),
        # At the retry budget only the operator's Retry/Dismiss (#75) moves it.
        "failed": ex(ingest_jobs.JOB_RECOVERY_SWEEP, (PgIngestRepo.sweep_failed_for_retry,),
                     "status = 'failed'", "settled, under the retry budget"),
        "itemized": TERMINAL,
        "abandoned": TERMINAL,
    },
    "delivery_log": {
        "pending": ex(dispatch_jobs.JOB_RETRY_SWEEP, (PgDeliveryRepo.sweep_stalled_deliveries,),
                      "'pending', 'delivering'", "failed and due"),
        "delivering": ex(dispatch_jobs.JOB_RETRY_SWEEP,
                         (PgDeliveryRepo.sweep_stalled_deliveries,),
                         "'pending', 'delivering'", "failed and due"),
        # A #225 skip (next_attempt_at NULL) is terminal by design.
        "failed": ex(dispatch_jobs.JOB_RETRY_SWEEP, (PgDeliveryRepo.list_due_retries,),
                     "status = 'failed'", "pending + a deliver job"),
        "delivered": TERMINAL,
        "dead": TERMINAL,
    },
    "delivery_backfills": {
        "queued": ex(backfill_jobs.JOB_NAME, (PgBackfillRepo.claim_open_backfills,),
                     "status = 'queued'", "running"),
        "running": ex(backfill_jobs.JOB_NAME, (PgBackfillRepo.claim_open_backfills,),
                      "status = 'running'", "reclaimed after the stale window"),
        "completed": TERMINAL,
        "failed": TERMINAL,
    },
    "alerts": {
        "firing": ex(monitor_jobs.JOB_NAME, (PgFlowMonitorRepo.sync_alerts,),
                     "state <> 'resolved'", "resolved when its condition clears"),
        "acknowledged": ex(monitor_jobs.JOB_NAME, (PgFlowMonitorRepo.sync_alerts,),
                           "state <> 'resolved'", "resolved when its condition clears"),
        "resolved": TERMINAL,
    },
    "notification_deliveries": {
        "pending": ex(notify_jobs.SWEEP_JOB_NAME, (PgNotifyRepo.list_dispatchable_deliveries,),
                      "status = 'pending'", "a webhook_notify job"),
        "delivering": ex(notify_jobs.SWEEP_JOB_NAME, (PgNotifyRepo.revive_stalled_deliveries,),
                         "status = 'delivering'", "failed, or dead at the cap"),
        "failed": ex(notify_jobs.SWEEP_JOB_NAME, (PgNotifyRepo.list_dispatchable_deliveries,),
                     "status = 'failed'", "a webhook_notify job after the cool-off"),
        "delivered": TERMINAL,
        "dead": TERMINAL,
    },
    "staged_uploads": {
        "pending": ex(finalize_jobs.JOB_SWEEP, (PgFinalizeRepo.expire_pending,),
                      "STATUS_PENDING", "expired past the TTL"),
        "finalizing": ex(finalize_jobs.JOB_SWEEP, (PgFinalizeRepo.list_stale_finalizing,),
                         "STATUS_FINALIZING", "a finalize job again"),
        "finalized": TERMINAL,
        "rejected": TERMINAL,
        "expired": TERMINAL,
    },
    "process_runs": {
        "queued": ex(process_jobs.JOB_RUN_TICK,
                     (PgProcessRepo.claim_due_runs, PgProcessRepo._admit_and_claim),
                     "_QUEUED_DUE", "running"),
        "running": [
            Exit(process_jobs.JOB_SWEEP, (PgProcessRepo.reset_stalled_runs,),
                 "status = 'running'", "queued (unsubmitted, stalled)"),
            Exit(process_jobs.JOB_RUN_TICK, (PgProcessRepo.list_submitted_runs,),
                 "r.status = 'running'", "the Reconciler's verdict (submitted runs)"),
        ],
        "failed": ex(process_jobs.JOB_RUN_TICK,
                     (PgProcessRepo.claim_due_runs, PgProcessRepo._admit_and_claim),
                     "_FAILED_DUE", "running (retry due)"),
        "succeeded": TERMINAL,
        "dead": TERMINAL,
        "cancelled": TERMINAL,
    },
    "process_checks": {
        "pending": [
            Exit(check_jobs.JOB_CHECK_DRAIN, (PgProcessRepo.expire_process_checks,),
                 "status = 'pending'", "failed (expired)"),
            Exit(check_jobs.JOB_CHECK_DRAIN, (PgProcessRepo.claim_process_checks,),
                 "status = 'pending'", "running"),
        ],
        "running": [
            Exit(check_jobs.JOB_CHECK_DRAIN, (PgProcessRepo.list_finishable_checks,),
                 "c.status = 'running'", "done/failed from its run"),
            Exit(check_jobs.JOB_CHECK_DRAIN, (PgProcessRepo.fail_lost_checks,),
                 "status = 'running' AND run_id IS NULL", "failed (lost)"),
        ],
        "done": TERMINAL,
        "failed": TERMINAL,
    },
    # Verdicts (approved .. scan_failed) are re-evaluated by rescans and
    # admin actions; only pending/scanning are owed work.
    "container_images": {
        "pending": ex(image_jobs.JOB_NAME, (PgImagesRepo.claim_pending_scan,),
                      "status IN ('pending', 'scan_failed')", "scanning"),
        "scanning": ex(image_jobs.JOB_NAME, (PgImagesRepo.fail_stalled_scans,),
                       "'pending', 'scanning'", "scan_failed (stalled)"),
        "approved": TERMINAL,
        "rejected": TERMINAL,
        "flagged": TERMINAL,
        "revoked": TERMINAL,
        "scan_failed": TERMINAL,
    },
    "image_scans": {
        "pending": ex(image_jobs.JOB_NAME, (PgImagesRepo.claim_pending_scan,),
                      "status = 'pending'", "running"),
        "running": ex(image_jobs.JOB_NAME, (PgImagesRepo.fail_stalled_scans,),
                      "s.status = 'running'", "failed (stalled)"),
        "done": TERMINAL,
        "failed": TERMINAL,
    },
    "cube_appends": {
        # Conditional: rows of a disabled sink wait for re-enable.
        "pending": ex(cube_jobs.JOB_CUBE_KICK, (PgCubeRepo.sinks_with_stale_pending,),
                      "a.status = 'pending'", "a cube_append job"),
        "appended": TERMINAL,
        "skipped": TERMINAL,
        "failed": TERMINAL,
    },
}

#: Lifecycles without a status column.
IMPLICIT: dict[str, dict[str, list[Exit]]] = {
    "asset_gc": {
        "open (collected_at IS NULL)": ex(
            gc_jobs.COLLECT_JOB_NAME, (PgGcRepo.list_due_marks,), "collected_at IS NULL",
            "collected, or kept open with its error and retried next tick",
        ),
    },
    "procrastinate_jobs": {
        "doing": ex(
            stalled_jobs.JOB_NAME, (ProcrastinateQueue.retry_stalled,), "get_stalled_jobs",
            "todo (requeued), or failed at the cap / when covered",
            table_text="get_stalled_jobs",
        ),
    },
}


def _code(fn: Callable) -> str:
    """fn's source plus the module/class string constants it names (SQL
    often lives in a constant: _CLAIM_SQL, _SUBMITTED_SELECT, ...)."""
    fn = inspect.unwrap(fn)
    source = inspect.getsource(fn)
    module = inspect.getmodule(fn)
    owner: object = module
    for part in fn.__qualname__.split(".")[:-1]:
        owner = getattr(owner, part, None)
    parts = [source]
    for name in set(_CONSTANT.findall(source)):
        for scope in (owner, module):
            value = getattr(scope, name, None)
            if isinstance(value, str):
                parts.append(value)
    return "\n".join(parts)


EXITS = [
    (table, status, way_out)
    for table, statuses in {**LIFECYCLE, **IMPLICIT}.items()
    for status, how in statuses.items()
    if isinstance(how, list)
    for way_out in how
]


@pytest.fixture(scope="module")
def periodic_jobs() -> set[str]:
    queue = build_queue(Settings.from_env(env={}))  # opens no connection
    return {name for name, _ in queue.app.periodic_registry.periodic_tasks}


def test_the_parser_finds_a_check_for_every_status_column():
    vocab = schema_vocabularies()
    declared = len(_STATUS_COLUMN.findall(MIGRATE_TS.read_text()))
    assert len(vocab) == declared, (
        "a status/state column without a CHECK (status IN (...)) this parser"
        " understands: give it one, or teach the parser its shape"
    )
    assert vocab["ingest_files"][-1] == "abandoned"  # 034 replaced 027's CHECK
    assert "cancelled" in vocab["process_runs"]  # 031 replaced 020's


def test_every_status_is_classified():
    vocab = schema_vocabularies()
    assert set(LIFECYCLE) == set(vocab), "classify every table with a status column"
    for table, statuses in vocab.items():
        assert set(LIFECYCLE[table]) == set(statuses), (
            f"{table}: every status needs TERMINAL, its exits, or a Waiver"
        )
        for status, how in LIFECYCLE[table].items():
            assert how == TERMINAL or isinstance(how, Waiver) or how, f"{table}.{status}"


@pytest.mark.parametrize(
    ("table", "status", "way_out"),
    EXITS,
    ids=[f"{t}.{s}.{i}" for i, (t, s, _) in enumerate(EXITS)],
)
def test_each_exit_is_a_periodic_whose_code_targets_the_status(
    periodic_jobs, table, status, way_out
):
    assert way_out.job in periodic_jobs, (
        f"{table}.{status}: {way_out.job} is not a periodic build_queue registers"
    )
    code = "\n".join(_code(fn) for fn in way_out.selects)
    assert (way_out.table_text or f"stac_higher.{table}") in code
    assert way_out.matches in code, f"{table}.{status}: the selector no longer targets it"


def test_waivers_name_their_issue():
    for table, statuses in LIFECYCLE.items():
        for status, how in statuses.items():
            if isinstance(how, Waiver):
                assert re.fullmatch(r"#\d+", how.issue), f"{table}.{status}"


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


@pytest.mark.parametrize(
    ("table", "pinned"),
    [
        ("process_runs", set(ledger.TERMINAL_STATUSES)),
        ("process_checks", set(_fixture("process-check.json")["terminal"])),
        ("staged_uploads", set(_fixture("push-upload-status.json")["terminal"])),
        ("cube_appends", set(_fixture("cube-append-status.json")["terminal"])),
    ],
)
def test_terminal_statuses_match_the_pinned_ones(table, pinned):
    assert {s for s, how in LIFECYCLE[table].items() if how == TERMINAL} == pinned
