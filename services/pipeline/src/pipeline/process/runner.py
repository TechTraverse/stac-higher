"""Prepare and submit one claimed run (spec §6; K-4 spec §5.3).

The join between the executor (which knows how to run a container) and the
ledger (which knows what a run means). Since K-4 this is the CLAIM half only:
parse, check, stage, mint, submit, record the handle, return. A failure
before submission is a verdict written here, fenced on the claim stamp (I3);
everything after submission is the Reconciler's (``process/reconcile.py``),
which keeps the §9/I-62 order: the log OBJECT is written before the ledger
row that references it.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from pipeline.config import Settings
from pipeline.images.policy import ImagePolicy
from pipeline.images.registry_auth import RegistryAuthUnavailable
from pipeline.images.repo import ImagesRepo
from pipeline.metrics import PROCESS_RUNS
from pipeline.process.config import ProcessConfigError, parse_process_env, parse_process_runtime
from pipeline.process.credentials import CredentialBudgetExceeded, RunCredentialsError
from pipeline.process.executor import (
    Executor,
    ExecutorUnavailable,
    HardwareUnavailable,
    ImageMissing,
    ImagePullFailed,
    RunHandle,
    RunStartFailed,
)
from pipeline.process.hardware import (
    HardwareProfileError,
    HardwareProfileSet,
    load_hardware_profiles,
)
from pipeline.process.inputs import (
    KIND_EXTRACT,
    KIND_TRANSFORM,
    InputPlanError,
    input_env,
    parse_canonical_href,
    plan_inputs,
)
from pipeline.process.launch import (
    HardwareProfileRejected,
    ImagePolicyUnavailable,
    ImageUnusable,
    NetworkCapExceeded,
    RuntimeImageUnavailable,
    SecretResolutionError,
    check_hardware_bounds_for,
    check_network_cap,
    resolve_run_image,
    submit_run,
)
from pipeline.process.ledger import (
    INFRA_RETRY_SECONDS,
    infrastructure_transition,
    outcome_transition,
    run_metric_status,
)
from pipeline.process.repo import ProcessRepo, QueuedRun, capacity_exempt
from pipeline.process.staging import InputStagingError, RemoteFetcher, stage_inputs

logger = logging.getLogger(__name__)

#: How long a failed run waits before the sweep re-drives it (ledger.py).
DEFAULT_RETRY_WAIT_SECONDS = INFRA_RETRY_SECONDS


@dataclass(frozen=True)
class RunResult:
    run_id: str
    #: The ledger status the claim path left: ``running`` once submitted (the
    #: Reconciler writes the verdict), a pre-submit verdict, ``queued`` for an
    #: infrastructure requeue, or ``skipped`` when the claim was lost.
    status: str
    log_ref: str | None = None
    error: str | None = None
    #: K-4: an operator asked to cancel before the run was even submitted.
    cancel_requested: bool = False


async def run_one(
    run: QueuedRun,
    *,
    repo: ProcessRepo,
    executor: Executor,
    settings: Settings,
    storage_client,
    resolve_secret,
    now: dt.datetime | None = None,
    sts_client=None,
    fetch_remote: RemoteFetcher | None = None,
    on_dead: Callable[[QueuedRun, str], Awaitable[None]] | None = None,
    profiles: HardwareProfileSet | None = None,
    images_repo: ImagesRepo | None = None,
    image_policy: ImagePolicy | None = None,
    master_key: bytes | None = None,
) -> RunResult:
    """Execute a claimed run and write its outcome. Never raises for a run
    that merely failed — that is a result, recorded in the ledger.

    Order (GOES spec §3.2, C-2 spec §8.4): parse -> code rule -> network cap
    -> run image (alias, or the user image re-checked by digest) -> hardware
    bounds -> plan inputs (repo reads) -> stage remote inputs -> mint
    credentials + SUBMIT (a user image is pulled by digest at submit). A
    failure anywhere before submit means no container ever existed.

    K-4 (spec §5.3): a submitted run is recorded (``record_submission``) and
    this RETURNS — the Procrastinate job holds no slot for the run's life.
    The Reconciler (``process/reconcile.py``) writes its verdict.
    """
    at = now or dt.datetime.now(dt.UTC)

    # A revision whose stored documents no longer parse is a CONTRACT
    # violation, not a transient fault: retrying cannot fix it, so the run
    # dies immediately instead of burning its budget.
    try:
        runtime = parse_process_runtime(run.runtime)
        env_entries = parse_process_env(run.env)
    except ProcessConfigError as err:
        await _finish(
            repo, run, "dead", None, f"unusable revision: {err}", None, at, on_dead=on_dead
        )
        return RunResult(run.id, "dead", error=str(err))

    # Kind 3 is the image's own entrypoint: it has no code by contract
    # (spec §3), and a stray code field on it is never run.
    code = None if runtime.kind == "container" else run.code
    if code is None and runtime.kind != "container":
        await _finish(
            repo,
            run,
            "dead",
            None,
            "revision carries no code to execute",
            None,
            at,
            on_dead=on_dead,
        )
        return RunResult(run.id, "dead", error="no code")

    # A revision above the deployment's network cap is configuration, not a
    # fault: it dies naming the level and the cap, never launches lower.
    try:
        check_network_cap(runtime, settings)
    except NetworkCapExceeded as err:
        await _finish(repo, run, "dead", None, str(err), None, at, on_dead=on_dead)
        return RunResult(run.id, "dead", error=str(err))

    # X-queue spec §8 + C-2 spec §8.4: the image this run launches on,
    # resolved before anything is staged or minted.
    try:
        resolved = await resolve_run_image(
            runtime,
            settings,
            repo=images_repo,
            policy=image_policy,
            master_key=master_key,
            now=at,
        )
    except (RuntimeImageUnavailable, ImageUnusable) as err:
        await _finish(repo, run, "dead", None, str(err), None, at, on_dead=on_dead)
        return RunResult(run.id, "dead", error=str(err))
    except (ImagePolicyUnavailable, RegistryAuthUnavailable) as err:
        # The deployment's policy or key is missing: our failure, not the
        # process's -- the hardware-profile precedent below.
        return await _requeue_infrastructure(repo, run, at, err)

    # K-1 spec §4: resolve the deployment's profile set. An unreadable or
    # missing profile document is OUR infrastructure failing, not the
    # process's, so it goes back to `queued` without spending an attempt —
    # the same shape as the executor-outage branch below.
    try:
        if profiles is not None:
            profile_set = profiles
        elif settings.process_hardware_profiles_file:
            profile_set = load_hardware_profiles(Path(settings.process_hardware_profiles_file))
        else:
            profile_set = load_hardware_profiles()
    except HardwareProfileError as err:
        return await _requeue_infrastructure(repo, run, at, err)

    # K-1 spec §4: the hardware block against the deployment's profile set —
    # the same check the app ran at deploy time, run again here because the
    # set is deployment config that may differ from the app's.
    try:
        profile = check_hardware_bounds_for(runtime, profile_set)
    except HardwareProfileRejected as err:
        await _finish(repo, run, "dead", None, str(err), None, at, on_dead=on_dead)
        return RunResult(run.id, "dead", error=str(err))

    # GOES spec §3: describe the inputs, stage the remote ones, THEN mint+launch.
    # §15: an extractor run (association-triggered) reads the collection its
    # association ingests into — its refs name it — since it has no sources.
    # Its refs also CARRY their documents (the draft), so pgstac is not read.
    is_extract = run.association_id is not None
    if is_extract:
        source_collections = tuple(
            sorted(
                {str(ref["collection_id"]) for ref in run.input_items if ref.get("collection_id")}
            )
        )
    else:
        source_collections = await repo.list_source_collections(run.process_id)
    documents: dict[tuple[str, str], dict] = {}
    for ref in run.input_items:
        coll = ref.get("collection_id") or (
            source_collections[0] if len(source_collections) == 1 else None
        )
        item_id = ref.get("item_id")
        if not coll or not item_id or (coll, item_id) in documents:
            continue
        if is_extract:
            # The draft the ref carries IS the document (§15) — the planner
            # reads it from the ref, and it is collected here so both kinds
            # go through the same reference-mode resolution below.
            draft = ref.get("draft")
            if isinstance(draft, dict):
                documents[(coll, item_id)] = draft
            continue
        doc = await repo.get_item(coll, item_id)
        if doc is not None:
            documents[(coll, item_id)] = doc

    # Reference-mode items are catalogued with canonical hrefs (the app resolves
    # them through ingest_files.source_href at request time); the planner needs
    # the same resolution or it grants a key that does not exist (G-6 Task 9b).
    source_hrefs: dict[tuple[str, str], dict[str, str]] = {}
    # #322: where each ledger-known file sits at its source, in either storage
    # mode; it rides the manifest as the asset's `source` and decides nothing.
    sources: dict[tuple[str, str], dict[str, str]] = {}
    for (coll, item_id), doc in documents.items():
        if any(
            parse_canonical_href(a.get("href"), settings.asset_href_base)
            for a in (doc.get("assets") or {}).values()
            if isinstance(a, dict)
        ):
            source_hrefs[(coll, item_id)] = await repo.reference_source_hrefs(coll, item_id)
            sources[(coll, item_id)] = await repo.source_locations(coll, item_id)

    try:
        plan = plan_inputs(
            run_id=run.id,
            process_id=run.process_id,
            # Slice 1: exactly one batch per run (§3.1).
            batch_id=uuid.uuid4().hex,
            kind=KIND_EXTRACT if is_extract else KIND_TRANSFORM,
            refs=run.input_items,
            documents=documents,
            source_collections=source_collections,
            bucket=settings.staging_bucket,
            asset_href_base=settings.asset_href_base,
            source_hrefs=source_hrefs,
            sources=sources,
        )
    except InputPlanError as err:
        await _finish(repo, run, "dead", None, f"unusable inputs: {err}", None, at, on_dead=on_dead)
        return RunResult(run.id, "dead", error=str(err))

    if fetch_remote is None:

        async def fetch_remote(href: str) -> bytes:
            raise InputStagingError(f"no remote fetcher configured for {href!r}")

    try:
        await stage_inputs(
            plan,
            storage_client=storage_client,
            bucket=settings.staging_bucket,
            fetch_remote=fetch_remote,
            concurrency=settings.process_input_stage_concurrency,
        )
    except InputStagingError as err:
        # The run's inputs could not be fetched — a per-run outcome that spends
        # an attempt (the source may be flaky), then goes dead on budget.
        transition = outcome_transition(
            exit_code=1,
            timed_out=False,
            attempts=run.attempts,
            max_attempts=runtime.max_attempts,
            now=at,
            retry_wait_seconds=DEFAULT_RETRY_WAIT_SECONDS,
            error=str(err),
        )
        await _finish(
            repo,
            run,
            transition.status,
            None,
            transition.error,
            transition.next_attempt_at,
            at,
            on_dead=on_dead,
        )
        return RunResult(run.id, transition.status, error=transition.error)

    try:
        submitted = await asyncio.to_thread(
            submit_run,
            executor,
            settings,
            run_id=run.id,
            process_id=run.process_id,
            runtime=runtime,
            code=code,
            env_entries=env_entries,
            resolve_secret=resolve_secret,
            sts_client=sts_client,
            read_prefixes=plan.read_prefixes,
            extra_env=input_env(run.id, plan.manifest_key),
            profile=profile,
            priority="interactive" if run.is_test else "triggered",
            image=resolved,
            # K-3 ruling: only an extractor on the default profile is uncapped.
            cpu_exempt=capacity_exempt(is_extract=is_extract, profile=profile.id),
            now=at,
        )
    except (ImagePullFailed, ImageMissing, RunStartFailed) as err:
        # Spec §8.4: the registry refused the digest. A per-run outcome that
        # spends an attempt, then dies on budget -- never an endless requeue.
        # #108: so is an image the daemon does not have (never built); dying
        # on budget is what raises the alert and, via on_dead, fails an
        # extractor's ledger rows.
        transition = outcome_transition(
            exit_code=1,
            timed_out=False,
            attempts=run.attempts,
            max_attempts=runtime.max_attempts,
            now=at,
            retry_wait_seconds=DEFAULT_RETRY_WAIT_SECONDS,
            error=str(err),
        )
        written = await _finish(
            repo,
            run,
            transition.status,
            None,
            transition.error,
            transition.next_attempt_at,
            at,
            on_dead=on_dead,
        )
        return RunResult(run.id, written or "skipped", error=transition.error)
    except HardwareUnavailable as err:
        # K-3: the host cannot provide what the profile promises (no NVIDIA
        # runtime, too few CPUs) -- configuration, like an unknown profile:
        # dead, naming it, no retry. K-5's submit-time refusals subclass it.
        await _finish(repo, run, "dead", None, str(err), None, at, on_dead=on_dead)
        return RunResult(run.id, "dead", error=str(err))
    except (ExecutorUnavailable, RunCredentialsError) as err:
        # OUR failure, not the process's: back to `queued` without spending an
        # attempt (see ledger.infrastructure_transition).
        transition = infrastructure_transition(
            now=at, retry_wait_seconds=DEFAULT_RETRY_WAIT_SECONDS, error=str(err)
        )
        outcome = await _requeue(repo, run, transition)
        logger.warning(
            "process run could not start; requeued without spending an attempt",
            extra={"run_id": run.id, "process_id": run.process_id, "error": str(err),
                   "outcome": outcome},
        )
        return RunResult(run.id, _requeue_status(outcome), error=str(err))
    except CredentialBudgetExceeded as err:
        # The run's queue wait + timeout + grace needs longer credentials than
        # the deployment allows. Configuration, not infrastructure: dead.
        await _finish(repo, run, "dead", None, str(err), None, at, on_dead=on_dead)
        return RunResult(run.id, "dead", error=str(err))
    except SecretResolutionError as err:
        # The revision names a secret that cannot be resolved. That is
        # configuration, and no amount of retrying fixes it.
        await _finish(repo, run, "dead", None, str(err), None, at, on_dead=on_dead)
        return RunResult(run.id, "dead", error=str(err))

    # K-4 I5: the run is the backend's now. Record the handle once, fenced on
    # the claim stamp; a lost claim means another worker owns the row, so
    # what this worker just submitted must not survive.
    try:
        record = await repo.record_submission(
            run.id,
            claimed_at=run.claimed_at,
            handle=submitted.handle.id,
            backend=executor.name,
            phase=executor.submitted_phase,
            submitted_at=at,
            credentials_expire_at=submitted.credentials_expire_at,
        )
    except BaseException:
        # Review P4: the ledger never learned the handle, so nothing would
        # ever reconcile this container. Remove it; the row's stall sweep
        # (still unsubmitted) requeues the run.
        with contextlib.suppress(Exception):
            await asyncio.to_thread(_discard, executor, submitted.handle)
        raise
    if record is None:
        await asyncio.to_thread(_discard, executor, submitted.handle)
        logger.warning(
            "submitted run lost its claim; container removed",
            extra={"run_id": run.id, "process_id": run.process_id},
        )
        return RunResult(run.id, "skipped")
    logger.info(
        "process run submitted",
        extra={"run_id": run.id, "process_id": run.process_id,
               "backend": executor.name, "cancel_requested": record.cancel_requested},
    )
    return RunResult(run.id, "running", cancel_requested=record.cancel_requested)


def _discard(executor: Executor, handle: RunHandle) -> None:
    """Stop and remove a run nobody will reconcile (a lost claim)."""
    with contextlib.suppress(ExecutorUnavailable):
        executor.cancel(handle)
    executor.reap(handle)


async def _finish(
    repo: ProcessRepo,
    run: QueuedRun,
    status: str,
    log_ref: str | None,
    error: str | None,
    next_attempt_at: dt.datetime | None,
    at: dt.datetime,
    *,
    on_dead: Callable[[QueuedRun, str], Awaitable[None]] | None = None,
) -> str | None:
    """The claiming worker's verdict on a run it never submitted (K-4 I3):
    fenced on the claim stamp. Returns the status written (``cancelled`` when
    an operator asked meanwhile) or None when a stale worker's write matched
    nothing; neither of those touches flow_stats or the extractor batch."""
    written = await repo.finish_run(
        run.id,
        status=status,
        error=error,
        log_ref=log_ref,
        next_attempt_at=next_attempt_at,
        claimed_at=run.claimed_at,
    )
    if written is None:
        logger.warning(
            "process run verdict dropped: its claim was lost",
            extra={"run_id": run.id, "process_id": run.process_id, "status": status},
        )
        return None
    PROCESS_RUNS.labels(outcome=written).inc()
    status = written
    # flow_stats is a per-SOURCE rollup, so a test run or a manual re-run
    # (both source-less) contributes nothing — otherwise an operator testing a
    # process would move the telemetry its expectation is judged against.
    if run.source_id and status in ("succeeded", "dead"):
        await repo.record_source_run(run.source_id, succeeded=status == "succeeded", at=at)
    # G-6: a dead extractor run fails every ledger row in its batch (spec
    # §6.2, §15: at TERMINAL dead, never on a retryable attempt — the retry
    # may still land the batch).
    if status == "dead" and run.association_id is not None and on_dead is not None:
        await on_dead(run, error or "run died")
    return status


async def _requeue(repo: ProcessRepo, run: QueuedRun, transition) -> str:
    """K-4 I4/R13: back to `queued`, attempt restored, retry time in
    next_attempt_at — fenced on the claim stamp."""
    outcome = await repo.requeue_without_attempt(
        run.id,
        claimed_at=run.claimed_at,
        error=transition.error or "",
        next_attempt_at=transition.next_attempt_at,
    )
    status = run_metric_status(outcome)
    if status is not None:
        PROCESS_RUNS.labels(outcome=status).inc()
    return outcome


def _requeue_status(outcome: str) -> str:
    """The RunResult status for a requeue outcome: `cancelled` and a lost
    claim (`skipped`) say so; requeued or folded is `queued`."""
    return outcome if outcome in ("cancelled", "skipped") else "queued"


async def _requeue_infrastructure(
    repo: ProcessRepo, run: QueuedRun, at: dt.datetime, err: Exception
) -> RunResult:
    """Back to `queued` without spending an attempt: the deployment is at
    fault (a missing policy, profile set or key), not the process."""
    transition = infrastructure_transition(
        now=at, retry_wait_seconds=DEFAULT_RETRY_WAIT_SECONDS, error=str(err)
    )
    outcome = await _requeue(repo, run, transition)
    logger.warning(
        "process run could not start: deployment configuration unavailable; requeued "
        "without spending an attempt",
        extra={
            "run_id": run.id,
            "process_id": run.process_id,
            "error": str(err),
            "cause": type(err).__name__,
            "outcome": outcome,
        },
    )
    return RunResult(run.id, _requeue_status(outcome), error=str(err))
