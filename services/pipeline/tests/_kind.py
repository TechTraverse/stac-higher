"""The kind leg's harness (K-6, plan Task 5 and addendum A).

Two identities, kept apart (K6-R3):

- The executor under test is built ONLY from the pipeline ServiceAccount's
  token (``PROCESS_K8S_TOKEN_FILE``), exactly as the worker builds it
  (``build_executor``), so least privilege is proven against the real
  authorizer. :func:`api` is the same identity, for reviews and raw probes.
- The kind admin kubeconfig is used ONLY through :func:`kubectl`, for fault
  injection (delete a Job, evict a pod, remove a policy) and observation (pod
  status, Workload conditions). Nothing here builds a ``KubeApi`` or an
  executor from admin credentials.

The integration modules skip unless ``KIND_INTEGRATION=1``; with it set and a
variable missing, importing this module's :func:`require` fails collection
(K6-R16), so a half-configured CI run fails instead of skipping.

Each unverified K-5 assumption is settled by a recording scenario (K6-R22):
:func:`observe` prints what was seen and appends it to
``$KIND_OUT/observations.jsonl`` (object status and test-made text only --
never Secret data), which CI uploads on every run."""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import datetime as dt
import json
import os
import subprocess
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml

import _admission_rules as rules
from pipeline.config import Settings
from pipeline.process import kubernetes_manifests as km
from pipeline.process.executor import Executor, RegistryAuth, RunHandle, RunSpec, RunState
from pipeline.process.factory import build_executor
from pipeline.process.hardware import HardwareProfile, load_hardware_profiles
from pipeline.process.kube_api import KubeApi, KubeApiError
from pipeline.process.kubernetes_manifests import KUEUE_JOB_UID_LABEL, POD_JOB_LABEL

ENABLED = os.environ.get("KIND_INTEGRATION") == "1"
REQUIRED_ENV = ("PROCESS_K8S_API_URL", "PROCESS_K8S_TOKEN_FILE", "PROCESS_K8S_CA_FILE",
                "KIND_ADMIN_KUBECONFIG", "KIND_RUNTIME_IMAGE", "KIND_NODE_IMAGE")
NAMESPACE = "stac-higher-runs"
PIPELINE_NAMESPACE = "stac-higher"
PIPELINE_SA = "stac-higher-pipeline"
PIPELINE_USER = f"system:serviceaccount:{PIPELINE_NAMESPACE}:{PIPELINE_SA}"
WAIT_SECONDS = 120
MARKER = "K6-MARKER"
REPO = Path(__file__).resolve().parents[3]
KIND_PROFILES = REPO / "infra" / "hardware-profiles" / "kind.json"
DEFAULT_DENY_FILE = REPO / "infra" / "kubernetes" / "runs-default-deny.yaml"
#: K-10: the admission mode scripts/kind-up.sh set the cluster up for (it
#: writes ``PROCESS_K8S_ADMISSION`` to kind.env): ``kueue`` installs Kueue and
#: infra/kueue/common's policy; ``postgres`` installs no Kueue and applies
#: infra/kubernetes/postgres-admission/. The executor under test runs in it.
ADMISSION = os.environ.get("PROCESS_K8S_ADMISSION") or "kueue"
#: K-11 (#271, plan D8): the postgres kind values' second family, placed
#: explicitly as on a node pool the chart does not own (the kind node's label,
#: tolerations of taints no node has). No kind.json profile maps to it. Only the
#: postgres leg has it: in kueue mode the chart refuses it beside cpu-default,
#: whose flavor (no labels, no taints) Kueue could assign its runs.
EXISTING_POOL = "existing-pool"
EXISTING_POOL_VALUES = (REPO / "infra" / "helm" / "stac-higher" / "tests" / "values"
                        / "kind-postgres.yaml")

skip_unless_kind = pytest.mark.skipif(
    not ENABLED, reason="KIND_INTEGRATION is not set (the kind CI leg sets it)"
)


def require() -> None:
    """K6-R16: with ``KIND_INTEGRATION=1``, every variable must be set."""
    if not ENABLED:
        return
    missing = [name for name in REQUIRED_ENV if not os.environ.get(name)]
    if missing:
        raise RuntimeError(
            f"KIND_INTEGRATION=1 but {missing} unset — run scripts/kind-up.sh and "
            "source its kind.env"
        )


def env_file(path: Path) -> dict[str, str]:
    """A ``KEY=value`` pin file (infra/kind/versions.env, infra/kueue/kueue.env)."""
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            key, _sep, value = line.partition("=")
            values[key] = value
    return values


# -- the pipeline's identity ---------------------------------------------------


def settings(**overrides: str) -> Settings:
    return Settings.from_env({**os.environ, "PROCESS_EXECUTOR": "kubernetes",
                              "PROCESS_K8S_ADMISSION": ADMISSION, **overrides})


def executor(**overrides: str) -> Executor:
    """The worker's own construction path (C2), as the pipeline."""
    return build_executor(settings(**overrides))


def api(**overrides: str) -> KubeApi:
    """A raw client as the pipeline (reviews, denial probes)."""
    return KubeApi.from_settings(settings(**overrides))


# -- the admin's view, through kubectl only ------------------------------------


def pipeline_role_file() -> Path:
    """The pipeline's Role as kind-up.sh applied it in this mode (K-10: the
    postgres variant has no Kueue grant)."""
    base = REPO / "infra" / "kubernetes"
    if ADMISSION == "postgres":
        return base / "postgres-admission" / "pipeline-role.yaml"
    return base / "pipeline-role.yaml"


def kubectl(*args: str, input: str | None = None, check: bool = True,
            timeout: float = 90) -> subprocess.CompletedProcess[str]:
    """``kubectl --kubeconfig $KIND_ADMIN_KUBECONFIG …``. Callers never pass
    Secret data in or ask for it out."""
    cmd = ["kubectl", "--kubeconfig", os.environ["KIND_ADMIN_KUBECONFIG"], *args]
    done = subprocess.run(cmd, input=input, capture_output=True, text=True,
                          timeout=timeout, check=False)
    if check and done.returncode != 0:
        raise AssertionError(
            f"kubectl {' '.join(args)} failed ({done.returncode}): "
            f"{done.stderr.strip()[:2000]} {done.stdout.strip()[:500]}"
        )
    return done


def kget(resource: str, name: str | None = None, *, namespace: str | None = NAMESPACE,
         selector: str | None = None) -> Any:
    """``get -o json``; None when the named object does not exist."""
    args = ["get", resource]
    if name:
        args.append(name)
    if namespace:
        args += ["-n", namespace]
    if selector:
        args += ["-l", selector]
    done = kubectl(*args, "-o", "json", check=False)
    if done.returncode != 0:
        if "NotFound" in done.stderr or "not found" in done.stderr:
            return None
        raise AssertionError(f"kubectl get {resource} {name or ''}: {done.stderr.strip()}")
    return json.loads(done.stdout)


def kapply(doc: Mapping[str, Any]) -> None:
    kubectl("apply", "-f", "-", input=json.dumps(doc))


def job_of(handle: RunHandle) -> dict | None:
    return kget("jobs", handle.id)


def _newest(items: list[dict]) -> dict | None:
    return max(items, key=lambda o: o["metadata"].get("creationTimestamp") or "",
               default=None)


def pod_of(handle: RunHandle) -> dict | None:
    """The Job's newest pod (admin)."""
    pods = kget("pods", selector=f"{POD_JOB_LABEL}={handle.id}")
    return _newest((pods or {}).get("items") or [])


def workload_of(handle: RunHandle) -> dict | None:
    """The Job's Kueue Workload, by the Job's uid (admin)."""
    job = job_of(handle)
    if job is None:
        return None
    uid = job["metadata"]["uid"]
    found = kget("workloads.kueue.x-k8s.io", selector=f"{KUEUE_JOB_UID_LABEL}={uid}")
    return _newest((found or {}).get("items") or [])


def kueue_keys(job: Mapping[str, Any]) -> list[str]:
    """Every label or annotation key in a Kueue domain (``kueue.x-k8s.io`` or
    a subdomain of it), on a Job or its pod template (K-10)."""
    template = job["spec"]["template"]["metadata"]
    keys = [*(job["metadata"].get("labels") or {}), *(job["metadata"].get("annotations") or {}),
            *(template.get("labels") or {}), *(template.get("annotations") or {})]
    return [k for k in keys
            if (domain := k.split("/", 1)[0] if "/" in k else "") == "kueue.x-k8s.io"
            or domain.endswith(".kueue.x-k8s.io")]


def conditions(obj: Mapping[str, Any] | None) -> dict[str, dict]:
    """``status.conditions`` by type ({} for None)."""
    if not obj:
        return {}
    return {c["type"]: c for c in (obj.get("status") or {}).get("conditions") or []}


def condition_summary(obj: Mapping[str, Any] | None) -> dict[str, str]:
    """``{type: "status/reason"}`` — the shape the recordings keep."""
    return {t: f"{c.get('status')}/{c.get('reason') or ''}" for t, c in conditions(obj).items()}


# -- what a run is -------------------------------------------------------------


def standard_profile() -> HardwareProfile:
    return load_hardware_profiles(KIND_PROFILES).standard


def profile_with(**kubernetes: Any) -> HardwareProfile:
    """``standard`` with its parsed kubernetes block replaced."""
    base = standard_profile()
    return dataclasses.replace(
        base, kubernetes=dataclasses.replace(base.kubernetes, **kubernetes)
    )


def existing_pool_placement() -> dict[str, Any]:
    """The ``existing-pool`` family's placement as the postgres kind values
    state it, in ``backend.kubernetes`` keys (tolerations as given)."""
    values = yaml.safe_load(EXISTING_POOL_VALUES.read_text())
    placement = values["processRuns"]["families"][EXISTING_POOL]["placement"]
    return {"node_selector": dict(placement["nodeSelector"]),
            "tolerations": [dict(t) for t in placement.get("tolerations") or []]}


def existing_pool_profile() -> HardwareProfile:
    """``standard`` placed on the ``existing-pool`` family, as a profile the
    chart mapped to that family would be."""
    placement = existing_pool_placement()
    return profile_with(node_selector=placement["node_selector"],
                        tolerations=tuple(placement["tolerations"]))


def code_spec(code: str, *, run_id: str | None = None, timeout_seconds: int = 120,
              memory_mb: int = 256, cpu: float = 1.0, priority: str = "triggered",
              env: Mapping[str, str] | None = None,
              profile: HardwareProfile | None = None) -> RunSpec:
    """An inline_python run on the real platform runtime image."""
    return RunSpec(
        run_id=run_id or str(uuid.uuid4()),
        process_id="k6-process",
        image=os.environ["KIND_RUNTIME_IMAGE"],
        env={**(env or {}),
             "STAC_HIGHER_PROCESS_CODE_B64": base64.b64encode(code.encode()).decode()},
        memory_mb=memory_mb,
        timeout_seconds=timeout_seconds,
        cpu=cpu,
        priority=priority,
        profile=profile or standard_profile(),
        kind="process",
    )


def printing(seconds: float) -> str:
    """Code that prints :data:`MARKER` then sleeps."""
    return f"import time\nprint({MARKER!r}, flush=True)\ntime.sleep({seconds})\n"


# -- waiting -------------------------------------------------------------------


def wait_for[T](probe: Callable[[], T], done: Callable[[T], bool], *, what: str,
                timeout: float = WAIT_SECONDS, interval: float = 1.0) -> T:
    deadline = time.monotonic() + timeout
    last: Any = None
    while True:
        last = probe()
        if done(last):
            return last
        if time.monotonic() >= deadline:
            raise AssertionError(f"{what}: not reached in {timeout}s; last={last!r}")
        time.sleep(interval)


def wait_state(ex: Executor, handle: RunHandle, phases: set[str], *,
               seen: list[tuple[str, str | None]] | None = None,
               timeout: float = WAIT_SECONDS) -> RunState:
    """Poll ``status()`` until its phase is one of ``phases``; every distinct
    ``(phase, detail)`` is appended to ``seen``."""
    seen = seen if seen is not None else []

    def probe() -> RunState:
        state = ex.status(handle)
        if not seen or seen[-1] != (state.phase, state.detail):
            seen.append((state.phase, state.detail))
        return state

    return wait_for(probe, lambda s: s.phase in phases,
                    what=f"{handle.id} reaching {sorted(phases)} (seen {seen})",
                    timeout=timeout)


def wait_log(ex: Executor, handle: RunHandle, needle: bytes, *, timeout: float = 60) -> bytes:
    return wait_for(lambda: ex.logs(handle, 65536), lambda b: needle in b,
                    what=f"{needle!r} in the log of {handle.id}", timeout=timeout)


def diagnose_log_loss(handle: RunHandle) -> str:
    """K6-R12: why a stopped run's log is not readable, and what follows."""
    pod = pod_of(handle)
    if pod is None:
        return ("pod gone — something deleted it: a K-5 bug (the stop must keep the pod), "
                "not the read-before-stop fallback")
    status = pod.get("status") or {}
    container = next(iter(status.get("containerStatuses") or []), {})
    state = container.get("state") or {}
    started = bool((state.get("terminated") or {}).get("startedAt")
                   or "running" in state or container.get("started"))
    if not started:
        return (f"the container never started (pod phase={status.get('phase')}, "
                f"reason={status.get('reason')}, container={state}): the deadline fired "
                "before the run could print anything — a test-timing problem, not log loss")
    return (f"pod present (phase={status.get('phase')}, reason={status.get('reason')}, "
            f"container={state}) — the container ran and its log was lost by the kubelet: "
            "take the read-before-stop fallback (KubernetesExecutor._stop_keeping_the_log, "
            "I-178)")


# -- capacity on the node and in the runs namespace (K-10 review) --------------

#: The ResourceQuota the chart renders on the runs namespace in postgres mode
#: (templates/runs-quota.yaml; scripts/kind-up.sh applies it).
RUNS_QUOTA = "stac-higher-runs"


def cpu_quantity(raw: object) -> float:
    """A Kubernetes cpu quantity (``4``, ``3900m``, ``0.5``) in CPUs."""
    text = str(raw)
    return int(text[:-1]) / 1000 if text.endswith("m") else float(text)


def node_allocatable_cpu() -> float:
    """The single kind node's allocatable CPUs (admin)."""
    nodes = (kget("nodes", namespace=None) or {}).get("items") or []
    assert len(nodes) == 1, [n["metadata"]["name"] for n in nodes]
    return cpu_quantity(nodes[0]["status"]["allocatable"]["cpu"])


def runs_quota_cpu() -> tuple[float, float]:
    """(hard, used) ``requests.cpu`` of the runs namespace's ResourceQuota."""
    quota = kget("resourcequota", RUNS_QUOTA)
    assert quota is not None, (
        f"no ResourceQuota {RUNS_QUOTA} in {NAMESPACE}: scripts/kind-up.sh applies the chart's in "
        "postgres mode")
    status = quota.get("status") or {}
    hard = (status.get("hard") or quota["spec"]["hard"])["requests.cpu"]
    used = (status.get("used") or {}).get("requests.cpu", "0")
    return cpu_quantity(hard), cpu_quantity(used)


def unschedulable_cpu() -> int:
    """A cpu request no node can hold (more than the node's allocatable) that
    the runs namespace's ResourceQuota still admits: the pod is created and
    stays Unschedulable. The chart's kind values give the quota 6 CPUs
    (``standard``'s one slot of 1 CPU, one scan's, four extractors'); the kind
    leg's runner node has fewer."""
    request = int(node_allocatable_cpu()) + 1
    hard, used = runs_quota_cpu()
    assert request <= hard - used, (
        f"the kind node's {node_allocatable_cpu()} CPUs leave no request between the node and "
        f"the runs ResourceQuota ({hard} hard, {used} used): an unschedulable run needs one")
    return request


def no_node_executor(**overrides: str) -> Executor:
    """The worker's executor with a short wait for a node (``node_wait_seconds``
    is a constructor field, not a setting)."""
    return dataclasses.replace(executor(**overrides), node_wait_seconds=NODE_WAIT_TEST_SECONDS)


#: The postgres kind module's wait for a node (the executor's default is 300 s).
NODE_WAIT_TEST_SECONDS = 20


# -- cleanup -------------------------------------------------------------------


def clean_namespace() -> None:
    """K6-R17: no Job, run Secret, pod or Workload left in the runs namespace
    (K-10: without Kueue there is no Workload API to ask)."""
    kubectl("delete", "jobs", "--all", "-n", NAMESPACE, "--cascade=foreground",
            "--wait=true", "--timeout=90s", "--ignore-not-found", timeout=120)
    kubectl("delete", "secrets", "-l", "stac-higher.run-id", "-n", NAMESPACE,
            "--wait=true", "--ignore-not-found")
    kubectl("delete", "pods", "--all", "-n", NAMESPACE, "--wait=true", "--timeout=90s",
            "--ignore-not-found", "--grace-period=1", timeout=120)

    def left() -> tuple[int, int]:
        pods = (kget("pods") or {}).get("items") or []
        if ADMISSION == "postgres":
            return len(pods), 0
        workloads = (kget("workloads.kueue.x-k8s.io") or {}).get("items") or []
        return len(pods), len(workloads)

    wait_for(left, lambda n: n == (0, 0), what="an empty runs namespace (pods, workloads)",
             timeout=120, interval=2)


@contextlib.contextmanager
def reaping(ex: Executor, *handles: RunHandle):
    """Reap every handle on the way out, whatever the test did."""
    try:
        yield
    finally:
        for handle in handles:
            with contextlib.suppress(Exception):
                ex.reap(handle)


# -- admission: what the executor builds, sent as the pipeline -----------------
# Shared by the kueue and postgres modules (K-10): each mode's cluster runs
# its own admission policy file against the Jobs the executor builds in that
# mode, so the checks below take the mode from the settings, never a constant.

JOBS = f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs"
#: A server-side dry run: admission (policies and webhooks) runs, nothing persists.
DRY_RUN_JOBS = f"{JOBS}?dryRun=All"
PODS = f"/api/v1/namespaces/{NAMESPACE}/pods"
DRY_RUN_SECRETS = f"/api/v1/namespaces/{NAMESPACE}/secrets?dryRun=All"
#: R-8 (#144, plan addendum A-R3): the Helm chart's own admission policy, which
#: scripts/kind-up.sh renders with kind-equivalent values (the default family,
#: not dedicated, whose placement is none; in postgres mode also K-11's
#: ``existing-pool`` family, placed explicitly) and applies. It binds a run
#: Job's nodeSelector, tolerations and runtimeClassName to one family's.
PLACEMENT_POLICY = "stac-higher-runs-placement"
PLACEMENT_RULE = "[placement-profile]"


def job_context(**overrides: Any) -> km.JobContext:
    """The JobContext the executor builds in this cluster's admission mode
    (K-10: the mode and the scan placement come from the settings)."""
    s = settings()
    base = dict(namespace=NAMESPACE, default_queue="process-runs",
                run_service_account="stac-higher-run", registry_mirrors={},
                admission=s.process_k8s_admission,
                scan_placement=s.process_k8s_scan_placement)
    return km.JobContext(**{**base, **overrides})


def built_job(spec: RunSpec | None = None, *, ctx: km.JobContext | None = None,
              suffix: str = "c0ffee") -> dict:
    """A Job exactly as the executor builds it (its naming included)."""
    spec = spec or code_spec("pass")
    name = km.job_name(spec.kind, spec.run_id, suffix)
    pull = f"{name}-pull" if spec.registry_auth else None
    return km.build_job(spec, name=name, ctx=ctx or job_context(), pull_secret=pull)


def refusal(path: str, body: dict) -> KubeApiError | None:
    """POST as the pipeline; the API error, or None when admitted."""
    try:
        api().create(path, body)
    except KubeApiError as err:
        return err
    return None


def _private_user_run() -> RunSpec:
    digest = "sha256:" + "b" * 64
    return dataclasses.replace(
        code_spec("pass"), image=f"registry.example/acme/tool@{digest}", user_image=True,
        registry_auth=RegistryAuth(username="u", password="p", server="registry.example"))


def job_variants() -> list[tuple[str, dict]]:
    """Every shape ``build_job`` makes: a process run, an interactive one, a
    private user image, an image scan (no profile), and in postgres mode
    (K-11) a run on the ``existing-pool`` family's explicit placement."""
    scan = dataclasses.replace(code_spec("pass"), kind="image_scan", profile=None)
    variants = [
        ("process", built_job()),
        ("interactive", built_job(code_spec("pass", priority="interactive"))),
        ("user-image", built_job(_private_user_run())),
        ("image-scan", built_job(scan)),
    ]
    if ADMISSION == "postgres":
        variants.append(
            ("existing-pool", built_job(code_spec("pass", profile=existing_pool_profile()))))
    return variants


def built_secrets() -> list[tuple[str, dict]]:
    """The env and pull Secrets the executor builds for a private user image."""
    run = _private_user_run()
    name = km.job_name(run.kind, run.run_id, "c0ffee")
    owner = "00000000-0000-4000-8000-000000000001"
    return [("env", km.build_env_secret(run, name=name, owner_uid=owner, ctx=job_context())),
            ("pull", km.build_pull_secret(run, name=name, owner_uid=owner, ctx=job_context()))]


def placement_refusal(job: dict, *, timeout: float = 30) -> KubeApiError | None:
    """The dry run's refusal once the placement policy answers (the binding
    is applied by kind-up.sh just before the tests; give it a moment)."""
    deadline = time.monotonic() + timeout
    while True:
        err = refusal(DRY_RUN_JOBS, job)
        refused = err is not None and PLACEMENT_RULE in err.server_message
        if refused or time.monotonic() > deadline:
            return err
        time.sleep(1)


def _foreign_selector(pod: dict) -> None:
    pod["nodeSelector"] = {"stac-higher.io/flavor": "nowhere"}


def _tolerate_everything(pod: dict) -> None:
    pod.setdefault("tolerations", []).append({"operator": "Exists"})


def _duplicated_toleration(pod: dict) -> None:
    runs = {"key": "stac-higher.io/runs", "operator": "Equal", "value": "true",
            "effect": "NoSchedule"}
    pod["tolerations"] = [dict(runs), dict(runs)]


def _unknown_runtime_class(pod: dict) -> None:
    pod["runtimeClassName"] = "stac-higher-nowhere"


def _existing_pool_selector_only(pod: dict) -> None:
    """K-11: the existing pool's node selector without its tolerations."""
    pod["nodeSelector"] = existing_pool_placement()["node_selector"]
    pod.pop("tolerations", None)


def _existing_pool_plus_a_foreign_toleration(pod: dict) -> None:
    """K-11: the existing pool's placement and one toleration more."""
    placement = existing_pool_placement()
    pod["nodeSelector"] = placement["node_selector"]
    pod["tolerations"] = [*placement["tolerations"],
                          {"key": "example.com/elsewhere", "operator": "Exists",
                           "effect": "NoSchedule"}]


#: Pod-template placements no processRuns family has (the kind family has none).
FOREIGN_PLACEMENTS = (_foreign_selector, _tolerate_everything, _duplicated_toleration,
                      _unknown_runtime_class)
#: K-11: placements near the postgres kind values' existing pool that no family
#: has (the postgres leg only; the kueue values have no such family).
EXISTING_POOL_FOREIGN_PLACEMENTS = (_existing_pool_selector_only,
                                    _existing_pool_plus_a_foreign_toleration)


def check_every_built_job_admitted() -> None:
    """The policies, PSA restricted (and in kueue mode Kueue's webhooks)
    admit every shape build_job makes, and both Secret types (a server dry
    run, as the pipeline)."""
    refused = {name: f"{err.status} {err.server_message}"
               for name, job in job_variants() if (err := refusal(DRY_RUN_JOBS, job))}
    refused.update({f"secret-{name}": f"{err.status} {err.server_message}"
                    for name, secret in built_secrets()
                    if (err := refusal(DRY_RUN_SECRETS, secret))})
    assert refused == {}, refused


def check_secret_rule(rule: rules.SecretRule) -> None:
    _name, secret = built_secrets()[0]
    rule.mutate(secret)
    err = refusal(DRY_RUN_SECRETS, secret)
    assert err is not None, f"[{rule.rule_id}] the server admitted the violating Secret"
    observe("secret-rule", rule=rule.rule_id, status=err.status, message=err.server_message)
    assert err.status == 422 and f"[{rule.rule_id}]" in err.server_message, (
        err.status, err.server_message)


def check_job_rule(rule: rules.JobRule) -> None:
    """The CEL catches what its pure twin catches (same mutation). The API
    server names the first failing rule in policy order; a violation that
    breaks more than one may name any of them (all are recorded)."""
    assert ADMISSION in rule.modes, (rule.rule_id, rule.modes, ADMISSION)
    ex = executor()
    owner = None
    if rule.owner:
        # N1: a real run Job to own the violating Job (in kueue mode
        # queue-labelled, so Kueue's webhook decides on suspension as it
        # would in an attack).
        owner = ex.submit(code_spec(printing(120)))
    with reaping(ex, *([owner] if owner else [])):
        job = built_job()
        rule.mutate(job)
        if owner is not None:
            uid = job_of(owner)["metadata"]["uid"]
            job = json.loads(json.dumps(job).replace(rules.OWNER_NAME, owner.id)
                             .replace(rules.OWNER_UID, uid))
        err = refusal(DRY_RUN_JOBS, job)
        assert err is not None, f"[{rule.rule_id}] the server admitted the violating Job"
        named = [i for i in rule.rule_ids if f"[{i}]" in err.server_message]
        observe("job-rule", rule=rule.rule_id, expected=rule.rule_ids, named=named,
                status=err.status, message=err.server_message, admission=ADMISSION)
        assert err.status == 422, (err.status, err.server_message)
        if not rule.api_may_answer_first:
            assert named, (rule.rule_ids, err.server_message)
            assert rules.JOB_POLICY in err.server_message, err.server_message


def check_pod_update_rules() -> None:
    """Each forbidden pod patch is refused (422, its rule id), a relabel
    included; the executor's own cancel patch is admitted."""
    ex = executor()
    handle = ex.submit(code_spec(printing(300), timeout_seconds=600))
    with reaping(ex, handle):
        wait_state(ex, handle, {"running"})
        pod = pod_of(handle)
        path = f"{PODS}/{pod['metadata']['name']}"
        outcomes = {}
        for rule in rules.POD_UPDATE_RULES:
            try:
                api().patch(path, rule.patch(pod))
                outcomes[rule.rule_id] = "ADMITTED"
            except KubeApiError as err:
                outcomes[rule.rule_id] = f"{err.status} {err.server_message}"
        observe("pod-update-rules", outcomes=outcomes)
        for rule in rules.POD_UPDATE_RULES:
            outcome = outcomes[rule.rule_id]
            assert outcome.startswith("422"), (rule.rule_id, outcomes)
            if not rule.api_may_answer_first:
                assert f"[{rule.rule_id}]" in outcome, (rule.rule_id, outcomes)
        after = pod_of(handle)
        assert after["metadata"]["labels"] == pod["metadata"]["labels"]  # no relabel
        ex.cancel(handle)  # the one patch the pipeline may make
        state = wait_state(ex, handle, {"exited", "lost"}, timeout=90)
        assert state.phase == "exited", state


def check_foreign_placement_refused(mutate: Callable[[dict], None]) -> None:
    """The chart's placement policy refuses a pod template placed outside
    every processRuns family."""
    job = built_job()
    assert refusal(DRY_RUN_JOBS, job) is None, "the unmutated Job must be admitted"
    mutate(job["spec"]["template"]["spec"])
    err = placement_refusal(job)
    assert err is not None, "the server admitted a foreign placement"
    observe("placement-rule", case=mutate.__name__, status=err.status, message=err.server_message)
    assert err.status == 422 and PLACEMENT_RULE in err.server_message, (
        err.status, err.server_message)
    assert PLACEMENT_POLICY in err.server_message, err.server_message


# -- recordings (K6-R22) -------------------------------------------------------


def observe(scenario: str, **facts: Any) -> None:
    """Print ``facts`` and append them to ``$KIND_OUT/observations.jsonl``."""
    record = {"at": dt.datetime.now(dt.UTC).isoformat(), "scenario": scenario, **facts}
    line = json.dumps(record, default=repr, sort_keys=True)
    print(f"K6-OBSERVATION {line}")
    out = os.environ.get("KIND_OUT")
    if out:
        with open(Path(out) / "observations.jsonl", "a") as handle:
            handle.write(line + "\n")


# -- bare probe pods (network controls; never in the runs namespace's Jobs) ----


def probe_pod(namespace: str, name: str, code: str, *, env: Mapping[str, str] | None = None,
              labels: Mapping[str, str] | None = None, wait: bool = True,
              timeout: float = 120) -> tuple[int | None, str]:
    """Run ``code`` on the runtime image in a bare pod (admin) and return its
    exit code and log; with ``wait=False`` return at once (a server)."""
    env = {**(env or {}),
           "STAC_HIGHER_PROCESS_CODE_B64": base64.b64encode(code.encode()).decode()}
    kapply({
        "apiVersion": "v1", "kind": "Pod",
        "metadata": {"name": name, "namespace": namespace, "labels": dict(labels or {})},
        "spec": {
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "securityContext": {"runAsNonRoot": True, "runAsUser": 10001,
                                "seccompProfile": {"type": "RuntimeDefault"}},
            "containers": [{
                "name": "probe", "image": os.environ["KIND_RUNTIME_IMAGE"],
                "env": [{"name": k, "value": v} for k, v in env.items()],
                "securityContext": {"allowPrivilegeEscalation": False,
                                    "capabilities": {"drop": ["ALL"]}},
            }],
        },
    })
    if not wait:
        return None, ""
    pod = wait_for(lambda: kget("pods", name, namespace=namespace),
                   lambda p: p is not None and p["status"].get("phase") in ("Succeeded",
                                                                           "Failed"),
                   what=f"probe pod {namespace}/{name} finishing", timeout=timeout)
    state = next(iter(pod["status"].get("containerStatuses") or []), {}).get("state") or {}
    code_ = (state.get("terminated") or {}).get("exitCode")
    log = kubectl("logs", name, "-n", namespace, check=False).stdout
    return code_, log


#: Probe code: try each target in K6_TARGETS ([[label, host, port, tries]];
#: a host or port ``$NAME`` is read from the pod's environment), print one
#: JSON line ``K6-NET {label: true|false}`` and exit 0.
REACH_CODE = """
import json, os, socket, time
results = {}
for label, host, port, tries in json.loads(os.environ["K6_TARGETS"]):
    if str(host).startswith("$"):
        host = os.environ.get(host[1:], "")
    if str(port).startswith("$"):
        port = int(os.environ.get(port[1:], "0"))
    ok = False
    for attempt in range(tries):
        try:
            socket.create_connection((host, port), timeout=3).close()
            ok = True
            break
        except OSError:
            time.sleep(1)
    results[label] = ok
print("K6-NET " + json.dumps(results), flush=True)
"""


#: Phased probe code (K6-R27): separates "blocked from the start" from
#: "reachable until the CNI learns the new pod". K6_TARGETS is
#: [[label, host, port]] (``$NAME`` read from the environment); K6_WINDOW is
#: the label polled during the window. Phases, timed from process start:
#:   t0       one attempt per target at once (2 s timeout);
#:   window   a fresh connection to K6_WINDOW every ~0.25 s until it is
#:            refused or times out, or K6_SETTLE_S passes: when it was last
#:            reachable and first blocked;
#:   settled  from K6_SETTLE_S on, three fresh attempts per target (any
#:            success = reachable).
#: Prints one line ``K6-NET {"t0": {...}, "window": {...}, "settled": {...},
#: "settled_at_s": n}``; a result is True only for a completed TCP handshake.
PHASED_REACH_CODE = """
import json, os, socket, time
start = time.monotonic()
def now():
    return round(time.monotonic() - start, 2)
def resolve(value):
    return os.environ.get(value[1:], "") if str(value).startswith("$") else value
targets = [(label, resolve(host), int(resolve(port)))
           for label, host, port in json.loads(os.environ["K6_TARGETS"])]
settle = float(os.environ.get("K6_SETTLE_S", "15"))
def reach(host, port, timeout):
    try:
        socket.create_connection((host, port), timeout=timeout).close()
        return True
    except OSError:
        return False
out = {"t0": {}, "t0_at_s": now()}
for label, host, port in targets:
    out["t0"][label] = reach(host, port, 2)
window = {"target": os.environ["K6_WINDOW"], "last_reachable_s": None,
          "first_blocked_s": None}
_, host, port = next(t for t in targets if t[0] == window["target"])
while now() < settle:
    at = now()
    if reach(host, port, 1):
        window["last_reachable_s"] = at
        time.sleep(0.25)
    else:
        window["first_blocked_s"] = at
        break
out["window"] = window
while now() < settle:
    time.sleep(0.2)
out["settled_at_s"] = now()
out["settled"] = {label: any(reach(host, port, 2) for _ in range(3))
                  for label, host, port in targets}
print("K6-NET " + json.dumps(out), flush=True)
"""


def reach_results(log: str) -> dict | None:
    for line in log.splitlines():
        if line.startswith("K6-NET "):
            return json.loads(line[len("K6-NET "):])
    return None
