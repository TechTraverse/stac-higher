"""The `process_checks` vocabulary the drain writes and the app reads (#55).

A UI test-run request moves `pending` -> `running` -> `done | failed`. The
status strings are the migration's CHECK and the app's `ApiProcessCheck`; the
result keys are what `TestRunCard` renders. Both are pinned against the app by
`tests/contract-fixtures/process-check.json`.
"""

from __future__ import annotations

from typing import Any

#: Every value the `process_checks.status` CHECK admits.
CHECK_STATUSES = ("pending", "running", "done", "failed")
#: The UI stops polling at these; the drain never rewrites one (`finish_check`).
CHECK_TERMINAL = ("done", "failed")
#: The keys of a finished check's `result` (#55 D7). A check that never got a
#: run (expired, refused, lost) carries `error` alone, plus `run_id` if known.
RESULT_KEYS = ("run_id", "run_status", "output_items", "error")

DELETED_ERROR = "process was deleted"
LOST_ERROR = "lost: the run was never attached or no longer exists"


def expired_error(max_age_seconds: int) -> str:
    if max_age_seconds % 60 == 0:
        minutes = max_age_seconds // 60
        span = f"{minutes} minute{'s' if minutes != 1 else ''}"
    else:
        span = f"{max_age_seconds} seconds"
    return f"expired: not started within {span}"


def start_error(err: BaseException) -> str:
    """Only the exception's type: its message may carry SQL or a host name."""
    return f"could not start: {type(err).__name__}"


def run_result(
    *, run_id: str, run_status: str, output_items: int, error: str | None
) -> dict[str, Any]:
    """A finished check's result, keys in `RESULT_KEYS` order."""
    return {
        "run_id": run_id,
        "run_status": run_status,
        "output_items": output_items,
        "error": error,
    }


def check_status_for_run(run_status: str) -> str:
    """A terminal run's verdict as a check status (#55 D4)."""
    return "done" if run_status == "succeeded" else "failed"
