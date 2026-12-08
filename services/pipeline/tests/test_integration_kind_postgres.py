"""K-10: process runs on a kind cluster with NO Kueue installed, admitted by
Postgres (``PROCESS_K8S_ADMISSION=postgres``; issue #270, plan Task 5).

Skips unless ``KIND_INTEGRATION=1`` (see ``test_integration_kind_executor.py``,
which the same leg runs for a run, a cancel, a timeout, the log and the
watch). With it set, importing this module FAILS unless the cluster is in
postgres mode and ``DATABASE_URL`` names a database with the app's schema:
the kind leg's JUnit gate fails on any skip, so a half-configured leg must
fail rather than skip. Every executor call runs as the pipeline's
ServiceAccount; the admin kubeconfig is the harness's (``tests/_kind.py``).

What only this mode shows on a real API server:

- the cluster has no Kueue, and the executor's Jobs need none;
- the variant admission policy
  (``infra/kubernetes/postgres-admission/admission-policy.yaml``) admits
  every Job the executor builds in this mode and refuses each violation in
  ``_admission_rules.rules_for("postgres")``; a Kueue-mode Job (pipeline and
  cluster in different modes) is refused at create with ``[no-kueue-keys]``;
- an image scan carries the chart's ``PROCESS_K8S_SCAN_PLACEMENT`` (the
  default family's placement) and the chart's placement policy, without the
  scan-without-placement branch, admits it and refuses a scan placed
  elsewhere;
- K-11: a run of a family placed explicitly on a node pool the chart does
  not own (the kind values' ``existing-pool``) is admitted and runs; its
  selector without its tolerations is refused at submit;
- the claim, not Kueue, holds a second run on a one-slot profile as
  *Waiting for capacity* (``pending_capacity``) until the first one's verdict
  frees the slot, then it starts (claim -> executor -> Reconciler, against
  the pgstac service the leg runs);
- K-10 review: a run no node can take reads *waiting for a node* and then
  ``lost`` once the executor's wait for a node passes, and ``discard_lost``
  removes its Job; a run past the chart's ResourceQuota on the runs
  namespace never gets a pod and is ``lost`` the same way; cancelling a run
  that never started deletes its Job."""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import json
import os
import uuid

import psycopg
import pytest

import _admission_rules as rules
import _kind
from _kind import code_spec, kget, kubectl, observe, printing
from pipeline.jobs.process import _claim_admission
from pipeline.process import kubernetes_executor as kx
from pipeline.process.executor import RUN_ID_LABEL, ExitStatus, RunRejected
from pipeline.process.hardware import load_hardware_profiles
from pipeline.process.kube_api import KubeNotFound
from pipeline.process.ledger import capacity_detail
from pipeline.process.reconcile import Reconciler
from pipeline.process.repo import PgProcessRepo

pytestmark = _kind.skip_unless_kind
_kind.require()  # at import: a half-configured CI run fails, never skips

DATABASE_URL = os.environ.get("DATABASE_URL")
if _kind.ENABLED:
    if _kind.ADMISSION != "postgres":
        raise RuntimeError(
            f"test_integration_kind_postgres.py needs a cluster in postgres admission mode, "
            f"not {_kind.ADMISSION!r}: run scripts/kind-up.sh <out> postgres and source its "
            "kind.env"
        )
    if not DATABASE_URL:
        raise RuntimeError(
            "test_integration_kind_postgres.py needs DATABASE_URL (a database with the app's "
            "migrations applied: npm run db:migrate); export it before scripts/kind-up.sh"
        )


@pytest.fixture(autouse=True)
def _clean():
    kx.reset_isolation_cache()
    _kind.clean_namespace()
    yield
    _kind.clean_namespace()


def _jobs_of_run(run_id: str) -> list[dict]:
    return (kget("jobs", selector=f"{RUN_ID_LABEL}={run_id}") or {}).get("items") or []


# -- no Kueue ---------------------------------------------------------------------


def test_kueue_is_not_installed():
    """The acceptance's premise: nothing of Kueue on the cluster, and the
    pipeline's discovery of its API answers 404."""
    versions = kubectl("api-versions").stdout.split()
    assert not [v for v in versions if v.split("/")[0] == "kueue.x-k8s.io"], versions
    assert kget("namespace", "kueue-system", namespace=None) is None
    with pytest.raises(KubeNotFound):
        _kind.api().get("/apis/kueue.x-k8s.io")


def test_a_kueue_mode_job_is_refused_naming_the_mismatch():
    """Review focus 1: a pipeline in kueue mode against a cluster set up for
    postgres mode. Its first Job is refused at create ([no-kueue-keys]) and
    the run dies naming the rule; nothing is left on the cluster."""
    ex = _kind.executor(PROCESS_K8S_ADMISSION="kueue", PROCESS_K8S_SCAN_PLACEMENT="")
    spec = code_spec("pass")
    with pytest.raises(RunRejected) as err:
        ex.submit(spec)
    observe("mode-mismatch", error=str(err.value))
    assert "[no-kueue-keys]" in str(err.value), err.value
    assert _jobs_of_run(spec.run_id) == []


# -- image scans: the default family's placement (plan D3, D5) -------------------


def test_a_scan_carries_the_charts_scan_placement_and_runs():
    """kind-up.sh renders the chart's PROCESS_K8S_SCAN_PLACEMENT (the default
    family's placement; on kind the family has none) into kind.env. The scan
    Job carries exactly it, the chart's placement policy admits it, and the
    scan runs."""
    placement = _kind.settings().process_k8s_scan_placement
    assert placement is not None, (
        "PROCESS_K8S_SCAN_PLACEMENT is unset: scripts/kind-up.sh writes the chart's in postgres "
        "mode")
    ex = _kind.executor()
    spec = dataclasses.replace(code_spec(printing(1)), kind="image_scan", profile=None)
    handle = ex.submit(spec)
    with _kind.reaping(ex, handle):
        job = _kind.job_of(handle)
        assert job["metadata"]["name"].startswith("stac-scan-"), job["metadata"]["name"]
        assert _kind.kueue_keys(job) == [] and not job["spec"].get("suspend"), job["metadata"]
        template = job["spec"]["template"]["spec"]
        assert template.get("nodeSelector", {}) == dict(placement.node_selector), template
        assert template.get("tolerations", []) == [dict(t) for t in placement.tolerations]
        assert template.get("runtimeClassName") == placement.runtime_class, template
        state = _kind.wait_state(ex, handle, {"exited", "lost"})
        observe("postgres-scan", state=state, placement=dataclasses.asdict(placement))
        assert state.phase == "exited" and state.exit == ExitStatus(0), state
        pod_tolerations = (_kind.pod_of(handle) or {}).get("spec", {}).get("tolerations") or []
        assert all(dict(t) in pod_tolerations for t in placement.tolerations), pod_tolerations


def test_a_scan_placed_outside_every_family_is_refused():
    """Plan D5: without Kueue nothing places a scan after create, so the
    chart's placement policy has no scan-without-placement branch and binds
    a scan's placement to a family's: a scan placement no family has is
    refused at create and the scan dies naming the rule."""
    foreign = json.dumps({"node_selector": {"stac-higher.io/flavor": "nowhere"}})
    ex = _kind.executor(PROCESS_K8S_SCAN_PLACEMENT=foreign)
    spec = dataclasses.replace(code_spec("pass"), kind="image_scan", profile=None)
    with pytest.raises(RunRejected) as err:
        ex.submit(spec)
    assert _kind.PLACEMENT_RULE in str(err.value), err.value
    assert _jobs_of_run(spec.run_id) == []


@pytest.mark.parametrize("mutate",
                         _kind.FOREIGN_PLACEMENTS + _kind.EXISTING_POOL_FOREIGN_PLACEMENTS,
                         ids=lambda f: f.__name__.lstrip("_"))
def test_the_charts_placement_policy_refuses_a_foreign_placement(mutate):
    """R-8's case in postgres mode (the policy rendered from
    tests/values/kind-postgres.yaml by kind-up.sh)."""
    _kind.check_foreign_placement_refused(mutate)


# -- K-11: a family on a node pool the chart does not own --------------------------
# Postgres mode only: in kueue mode the chart refuses an explicit family beside
# the kind values' cpu-default, whose flavor Kueue could assign its runs.


def test_a_run_on_an_existing_pool_family_runs():
    """K-11 (#271, plan D8): a run whose profile carries the postgres kind
    values' existing-pool family's explicit placement (the node's own label, two
    tolerations with keys outside stac-higher.io, one Exists without a value)
    is admitted by the chart's placement policy and runs; its pod carries the
    placement as given."""
    placement = _kind.existing_pool_placement()
    ex = _kind.executor()
    handle = ex.submit(code_spec("pass", profile=_kind.existing_pool_profile()))
    with _kind.reaping(ex, handle):
        seen: list[tuple[str, str | None]] = []
        state = _kind.wait_state(ex, handle, {"exited", "lost"}, seen=seen)
        pod_spec = (_kind.pod_of(handle) or {}).get("spec") or {}
        selector = pod_spec.get("nodeSelector") or {}
        tolerations = pod_spec.get("tolerations") or []
        observe("existing-pool-run", seen=seen, node_selector=selector, tolerations=tolerations)
        assert state.phase == "exited" and state.exit == ExitStatus(0), (state, seen)
        assert {k: selector.get(k) for k in placement["node_selector"]} == (
            placement["node_selector"]), selector
        for want in placement["tolerations"]:
            assert any(all(t.get(k) == v for k, v in want.items()) for t in tolerations), (
                want, tolerations)


def test_a_run_placed_on_no_family_is_refused_at_submit():
    """K-11: the existing pool's node selector without its tolerations is no
    family's placement: the chart's placement policy refuses the Job at
    create and the run dies naming the rule; nothing is left on the cluster."""
    placement = _kind.existing_pool_placement()
    spec = code_spec("pass", profile=_kind.profile_with(
        node_selector=placement["node_selector"], tolerations=()))
    ex = _kind.executor()
    with pytest.raises(RunRejected) as err:
        ex.submit(spec)
    observe("existing-pool-selector-only", error=str(err.value))
    assert _kind.PLACEMENT_RULE in str(err.value), err.value
    assert _jobs_of_run(spec.run_id) == []


# -- the variant admission policy -------------------------------------------------


def test_every_job_the_executor_builds_is_admitted():
    """The variant policy, the placement policy and PSA restricted admit every
    shape build_job makes in postgres mode (a scan with its placement
    included), and both Secret types."""
    for name, job in _kind.job_variants():
        assert _kind.kueue_keys(job) == [], (name, _kind.kueue_keys(job))
    _kind.check_every_built_job_admitted()


@pytest.mark.parametrize("rule", rules.SECRET_RULES, ids=lambda r: r.rule_id)
def test_each_secret_rule_refuses_its_violation(rule):
    _kind.check_secret_rule(rule)


@pytest.mark.parametrize(
    "rule", rules.rules_for("postgres"),
    ids=[f"{r.rule_id}-{i}" for i, r in enumerate(rules.rules_for("postgres"))])
def test_each_job_rule_refuses_its_violation(rule):
    """K6-R21 for the variant: the CEL catches what its pure twin catches."""
    _kind.check_job_rule(rule)


def test_the_pipeline_may_change_a_run_pod_only_by_lowering_its_deadline():
    """The variant carries the pod-update policy unchanged; it still admits
    the executor's own cancel patch."""
    _kind.check_pod_update_rules()


# -- capacity: the claim admits (plan D1, D2; review focus 4) ---------------------


async def _exec(sql: str, params: tuple = ()) -> list | None:
    async with await psycopg.AsyncConnection.connect(DATABASE_URL, autocommit=True) as conn:
        cur = await conn.execute(sql, params)
        return await cur.fetchall() if cur.description else None


@pytest.fixture
async def one_slot():
    """A disabled process whose revision runs on a throwaway profile with
    ``standard``'s kind block (``backend.kubernetes.capacity: 1``), and the
    deployment's profile set with that profile added. The id is unique per
    test (test_integration_process_capacity.py's convention), so no other
    row on the database is ever counted."""
    tag = uuid.uuid4().hex[:8]
    process_id, revision_id = str(uuid.uuid4()), str(uuid.uuid4())
    profile_id = f"itest-k10-one-{tag}"
    kind_profiles = load_hardware_profiles(_kind.KIND_PROFILES)
    profiles = dataclasses.replace(kind_profiles, profiles=(
        *kind_profiles.profiles, dataclasses.replace(kind_profiles.standard, id=profile_id)))
    await _exec(
        "INSERT INTO stac_higher.processes (id, name, group_id, created_by, enabled)"
        " VALUES (%s, %s, 'itest', 'itest', false)",
        (process_id, f"itest-k10-{tag}"),
    )
    runtime = {"kind": "inline_python", "hardware": {"profile": profile_id, "cpu": 1,
                                                       "gpu_count": 0}}
    await _exec(
        "INSERT INTO stac_higher.process_revisions (id, process_id, runtime, created_by)"
        " VALUES (%s, %s, %s::jsonb, 'itest')",
        (revision_id, process_id, json.dumps(runtime)),
    )
    try:
        yield {"process_id": process_id, "revision_id": revision_id, "profile": profile_id,
               "profiles": profiles}
    finally:
        await _exec("DELETE FROM stac_higher.process_runs WHERE process_id = %s", (process_id,))
        await _exec(
            "DELETE FROM stac_higher.process_revisions WHERE process_id = %s", (process_id,))
        await _exec("DELETE FROM stac_higher.processes WHERE id = %s", (process_id,))


async def _queued(slot: dict) -> str:
    # A production run, not a test one: the slot test asserts the verdict
    # enqueues finalize, which a test run never does (#55 D1).
    rows = await _exec(
        "INSERT INTO stac_higher.process_runs (process_id, revision_id, status, input_items,"
        " is_test) VALUES (%s, %s, 'queued', '[{\"item_id\": \"i\"}]'::jsonb, false)"
        " RETURNING id",
        (slot["process_id"], slot["revision_id"]),
    )
    return str(rows[0][0])


async def _row(run_id: str) -> tuple:
    rows = await _exec(
        "SELECT status, phase, phase_detail, next_attempt_at, executor_backend, attempts"
        "  FROM stac_higher.process_runs WHERE id = %s",
        (run_id,),
    )
    return rows[0]


class _Store:
    """The Reconciler's object store: records the log keys it was asked to put."""

    def __init__(self) -> None:
        self.keys: list[str] = []

    def put_object(self, **kwargs) -> None:
        self.keys.append(kwargs["Key"])


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


async def _until_verdict(reconciler: Reconciler, run_id: str, *, timeout: float = 180) -> str:
    """Reconcile ``run_id`` (as the run watcher and the tick do) until the
    Reconciler writes a verdict; every outcome is returned in order."""
    deadline = asyncio.get_running_loop().time() + timeout
    outcomes: list[str | None] = []
    while True:
        outcome = await reconciler.reconcile_id(run_id)
        if not outcomes or outcomes[-1] != outcome:
            outcomes.append(outcome)
        if outcome not in ("phase", "unchanged", "unavailable"):
            return outcome
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"{run_id}: no verdict in {timeout}s; outcomes {outcomes}")
        await asyncio.sleep(1)


async def test_a_second_run_on_a_one_slot_profile_waits_then_starts(one_slot):
    """Issue #270's acceptance: on a one-slot profile a second run shows
    *Waiting for capacity* (queued, ``pending_capacity``, with the claim's
    capacity detail, and nothing on the cluster) while the first runs, and
    starts when the first one's verdict frees the slot. The claim's
    capacities are the worker's own (``_claim_admission`` with a
    postgres-mode executor), the runs are real Jobs, and K-4's Reconciler
    writes the verdict and wakes the waiter."""
    ex = _kind.executor()
    profile = one_slot["profile"]
    admission = _claim_admission(ex, one_slot["profiles"])
    assert admission["backend"] == "kubernetes", admission
    assert admission["capacities"][profile] == 1, admission  # kind.json: standard has 1
    repo = PgProcessRepo(DATABASE_URL)
    woken: list[str] = []
    finalized: list[str] = []

    async def wake(run_id: str) -> None:
        woken.append(run_id)

    async def finalize(run_id: str, _process_id: str) -> None:
        finalized.append(run_id)

    store = _Store()
    reconciler = Reconciler(repo=repo, executor=ex, settings=_kind.settings(),
                            storage_client=store, enqueue_finalize=finalize,
                            enqueue_run_now=wake)
    first, second = await _queued(one_slot), await _queued(one_slot)
    handles = []
    try:
        claimed = await repo.claim_run(first, _now(), **admission)
        assert claimed is not None and claimed.id == first
        a = await asyncio.to_thread(ex.submit, code_spec(printing(15), run_id=first))
        handles.append(a)
        assert await repo.record_submission(
            first, claimed_at=claimed.claimed_at, handle=a.id, backend=ex.name,
            phase=ex.submitted_phase, submitted_at=_now(), credentials_expire_at=None,
        ) is not None
        await asyncio.to_thread(_kind.wait_state, ex, a, {"running"})

        # The slot is held: the second run is not claimed, waits for capacity
        # in the ledger, and reaches no cluster.
        assert await repo.claim_run(second, _now(), **admission) is None
        status, phase, detail, _next, backend, attempts = await _row(second)
        observe("postgres-capacity-wait", status=status, phase=phase, detail=detail)
        assert (status, phase, backend, attempts) == ("queued", "pending_capacity", None, 0)
        assert detail == capacity_detail(profile, 1), detail
        assert _jobs_of_run(second) == []

        # The first run's verdict frees the slot and wakes the waiter.
        assert await _until_verdict(reconciler, first) == "succeeded"
        assert (await _row(first))[0] == "succeeded"
        assert woken == [second], woken
        assert finalized == [first] and len(store.keys) == 1, (finalized, store.keys)

        claimed = await repo.claim_run(second, _now(), **admission)
        assert claimed is not None and claimed.id == second, await _row(second)
        b = await asyncio.to_thread(ex.submit, code_spec(printing(1), run_id=second))
        handles.append(b)
        assert await repo.record_submission(
            second, claimed_at=claimed.claimed_at, handle=b.id, backend=ex.name,
            phase=ex.submitted_phase, submitted_at=_now(), credentials_expire_at=None,
        ) is not None
        assert await _until_verdict(reconciler, second) == "succeeded"
        assert (await _row(second))[0] == "succeeded"
    finally:
        for handle in handles:
            await asyncio.to_thread(ex.reap, handle)


# -- K-10 review: no node, no pod, and the ResourceQuota ---------------------------


def test_a_run_no_node_can_take_is_lost_after_the_wait_for_a_node():
    """Without Kueue's waitForPodsReady the executor bounds the wait itself:
    a run asking for more CPUs than the node has (within the runs
    ResourceQuota, so its pod exists) reads *waiting for a node* with the
    scheduler's words, then ``lost`` naming them once node_wait_seconds have
    passed since its Job was created; discard_lost (what the Reconciler calls
    before the requeue) deletes the Job so it can never start later."""
    ex = _kind.no_node_executor()
    cpu = _kind.unschedulable_cpu()
    handle = ex.submit(code_spec("pass", cpu=cpu))
    with _kind.reaping(ex, handle):
        seen: list = []
        state = _kind.wait_state(ex, handle, {"lost", "exited", "running"}, seen=seen,
                                 timeout=_kind.NODE_WAIT_TEST_SECONDS + 60)
        pod = _kind.pod_of(handle)
        observe("postgres-no-node", cpu=cpu, seen=seen, state=state,
                pod_conditions=_kind.condition_summary(pod))
        assert state.phase == "lost", (state, seen)
        prefix = f"{kx.NO_NODE_PREFIX} {_kind.NODE_WAIT_TEST_SECONDS} s: "
        assert state.detail and state.detail.startswith(prefix), state
        assert "Insufficient cpu" in state.detail, state
        assert any(phase == "pending_capacity" and detail
                   and detail.startswith(kx.WAITING_FOR_NODE_PREFIX)
                   for phase, detail in seen), seen
        ex.discard_lost(handle)
        _kind.wait_for(lambda: _kind.job_of(handle), lambda job: job is None,
                       what="the lost run's Job deleted", timeout=90)
        assert ex.status(handle).phase == "lost"


def test_a_run_past_the_resourcequota_gets_no_pod_and_is_lost():
    """The chart's ResourceQuota on the runs namespace (postgres mode) is the
    cluster-side bound: a Job whose pod asks for more than it holds is
    created, its pod is refused (the Job controller retries in vain), and
    the run reads ``lost`` with the no-pod words once node_wait_seconds have
    passed."""
    hard, _used = _kind.runs_quota_cpu()
    ex = _kind.no_node_executor()
    cpu = int(hard) + 1
    handle = ex.submit(code_spec("pass", cpu=cpu))
    with _kind.reaping(ex, handle):
        state = _kind.wait_state(ex, handle, {"lost", "exited", "running"},
                                 timeout=_kind.NODE_WAIT_TEST_SECONDS + 60)
        events = (kget("events") or {}).get("items") or []
        refusals = [e.get("message") for e in events
                    if (e.get("involvedObject") or {}).get("name") == handle.id
                    and e.get("reason") == "FailedCreate"]
        observe("postgres-no-pod", cpu=cpu, quota_cpu=hard, state=state, refusals=refusals)
        assert (state.phase, state.detail) == (
            "lost", kx.no_pod_detail(_kind.NODE_WAIT_TEST_SECONDS)), state
        assert _kind.pod_of(handle) is None
        assert any("exceeded quota" in (m or "") for m in refusals), refusals


def test_cancel_of_a_run_that_never_started_deletes_it():
    """The kueue module's queued-run cancel, without Kueue: a run waiting for
    a node has no started pod, so cancel deletes its Job (and the pod with
    it) instead of lowering a deadline."""
    ex = _kind.executor()
    handle = ex.submit(code_spec("pass", cpu=_kind.unschedulable_cpu()))
    with _kind.reaping(ex, handle):
        _kind.wait_state(ex, handle, {"pending_capacity"}, timeout=60)
        ex.cancel(handle)
        _kind.wait_for(lambda: (_kind.job_of(handle), _kind.pod_of(handle)),
                       lambda objs: objs == (None, None),
                       what="the never-started run's Job and pod gone", timeout=90)
        state = ex.status(handle)
        assert (state.phase, state.detail) == ("lost", kx.JOB_GONE_DETAIL), state
