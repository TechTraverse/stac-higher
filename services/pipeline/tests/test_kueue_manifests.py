"""K-6: static checks of infra/kueue, infra/kind, the runs namespace's
default-deny policy and infra/hardware-profiles/kind.json — no cluster.

The kind leg (`.github/workflows/kind.yml`) proves these objects on a real
API server; here they are pinned against the executor's own constants, so a
rename on either side fails in the ordinary pipeline job first."""

from __future__ import annotations

import ast
import copy
import importlib.util
import json
import re
from pathlib import Path

import pytest
import yaml

import _admission_rules as rules
from _kube_executor_fixtures import NAME, spec
from pipeline.config import (
    DEFAULT_PROCESS_K8S_DEFAULT_QUEUE,
    DEFAULT_PROCESS_K8S_NAMESPACE,
    DEFAULT_PROCESS_K8S_RUN_SERVICE_ACCOUNT,
)
from pipeline.process import kubernetes_executor as kx
from pipeline.process import kubernetes_manifests as km
from pipeline.process.executor import PRIORITIES, RUN_ID_LABEL, RUN_KIND_LABEL
from pipeline.process.hardware import kubernetes_backend, load_hardware_profiles
from test_kubernetes_rbac import (
    HOST_FIELDS,
    JOB_KUEUE_LABELS,
    KUEUE_KEY,
    MAX_GRACE_SECONDS,
    MAX_JOB_DEADLINE_SECONDS,
    MAX_POD_DEADLINE_SECONDS,
    PLACEMENT_FIELDS,
    SECRET_TYPES,
    admitted_as,
    vap_job_violations,
    vap_pod_update_violations,
    vap_secret_violations,
)

REPO = Path(__file__).resolve().parents[3]
KUEUE = REPO / "infra" / "kueue"
CONFIG = KUEUE / "config"


def _load(path: Path) -> list[dict]:
    """Every YAML document in ``path``, without the empty ones."""
    return [doc for doc in yaml.safe_load_all(path.read_text()) if doc is not None]


def _env_file(path: Path) -> dict[str, str]:
    """A ``KEY=value`` file (``#`` comments, blank lines) as bash sources it."""
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        assert sep and re.fullmatch(r"[A-Z][A-Z0-9_]*", key), f"{path.name}: bad line {line!r}"
        assert key not in values, f"{path.name}: {key} set twice"
        values[key] = value
    return values


def _duration_seconds(raw: str) -> int:
    """A Go duration as Kueue's config writes it (``30s``, ``10m``, ``1h``)."""
    match = re.fullmatch(r"(\d+)([smh])", raw)
    assert match, f"unsupported duration {raw!r}"
    return int(match.group(1)) * {"s": 1, "m": 60, "h": 3600}[match.group(2)]


# -- Task 1: the pin and the controller configuration ------------------------

#: The four keys in which the kind config may differ from production (K6-R7).
KIND_TIMING_KEYS = (
    ("waitForPodsReady", "timeout"),
    ("waitForPodsReady", "requeuingStrategy", "backoffLimitCount"),
    ("waitForPodsReady", "requeuingStrategy", "backoffBaseSeconds"),
    ("waitForPodsReady", "requeuingStrategy", "backoffMaxSeconds"),
)


def _pop(doc: dict, path: tuple[str, ...]) -> object:
    for key in path[:-1]:
        doc = doc[key]
    return doc.pop(path[-1])


def test_kueue_env_pins_one_release():
    env = _env_file(KUEUE / "kueue.env")
    assert set(env) == {"KUEUE_VERSION", "KUEUE_MANIFESTS_SHA256"}
    # K6-R1: a new 0.20 patch is a bump; a new minor is a plan change.
    assert re.fullmatch(r"v0\.20\.\d+", env["KUEUE_VERSION"])
    assert re.fullmatch(r"[0-9a-f]{64}", env["KUEUE_MANIFESTS_SHA256"])


def test_the_production_config_is_what_k6_decided():
    [config] = _load(CONFIG / "production.yaml")
    assert config["apiVersion"] == "config.kueue.x-k8s.io/v1beta2"
    assert config["kind"] == "Configuration"
    assert config["manageJobsWithoutQueueName"] is False
    assert config["integrations"]["frameworks"] == ["batch/job"]
    wait = config["waitForPodsReady"]
    assert "enable" not in wait  # v1beta2 has none: present = on
    assert wait["timeout"] == "10m"
    assert wait["blockAdmission"] is False
    assert wait["requeuingStrategy"] == {
        "timestamp": "Eviction", "backoffLimitCount": 3,
        "backoffBaseSeconds": 60, "backoffMaxSeconds": 3600,
    }


def test_the_kind_config_differs_only_in_wait_for_pods_ready_timing():
    [production] = _load(CONFIG / "production.yaml")
    [kind] = _load(CONFIG / "kind.yaml")
    production, kind = copy.deepcopy(production), copy.deepcopy(kind)
    kind_values = [_pop(kind, path) for path in KIND_TIMING_KEYS]
    for path in KIND_TIMING_KEYS:
        _pop(production, path)
    assert kind == production
    assert kind_values == ["30s", 1, 5, 10]


def test_pods_ready_timeout_outlasts_the_executors_start_grace():
    """K6-R23 (K-5 hand-off item 6): Kueue must not evict a pod still pulling
    its image before the executor's own start-failure grace would fail it."""
    [production] = _load(CONFIG / "production.yaml")
    timeout = _duration_seconds(production["waitForPodsReady"]["timeout"])
    assert timeout > kx.START_FAILURE_GRACE_SECONDS, (
        f"waitForPodsReady.timeout {timeout}s must exceed the executor's "
        f"START_FAILURE_GRACE_SECONDS ({kx.START_FAILURE_GRACE_SECONDS}s)"
    )


# -- Task 2: the Kueue objects, the admission policy, the default-deny ------

COMMON = KUEUE / "common"
KIND = KUEUE / "kind"
K8S = REPO / "infra" / "kubernetes"
#: K-10: the postgres admission mode's variants of the admission policy and the Role.
POSTGRES_ADMISSION = K8S / "postgres-admission"
POLICY_FILES = {
    "kueue": COMMON / "admission-policy.yaml",
    "postgres": POSTGRES_ADMISSION / "admission-policy.yaml",
}
#: The four validations that assume Kueue, absent from the postgres variant.
KUEUE_ONLY_RULE_IDS = ("queue-label", "priority-class", "kueue-keys", "suspended")
RBAC_TESTS = Path(__file__).resolve().parent / "test_kubernetes_rbac.py"


def _docs(*dirs: Path) -> list[dict]:
    return [doc for d in dirs for path in sorted(d.glob("*.yaml")) for doc in _load(path)]


def _one(docs: list[dict], kind: str, name: str | None = None) -> dict:
    found = [d for d in docs if d["kind"] == kind
             and (name is None or d["metadata"]["name"] == name)]
    assert len(found) == 1, f"expected one {kind} {name or ''}, found {len(found)}"
    return found[0]


def _cluster_queue() -> dict:
    return _one(_load(KIND / "clusterqueue.yaml"), "ClusterQueue")


def test_every_kueue_object_is_v1beta2():
    kueue_docs = [d for d in _docs(COMMON, KIND)
                  if d["apiVersion"].split("/")[0] == "kueue.x-k8s.io"]
    assert kueue_docs
    for doc in kueue_docs:
        assert doc["apiVersion"] == f"kueue.x-k8s.io/{km.KUEUE_API_VERSION}" == (
            "kueue.x-k8s.io/v1beta2"
        ), doc["metadata"]["name"]


def test_priority_classes_are_the_executors():
    classes = {d["metadata"]["name"]: d for d in _load(COMMON / "workloadpriorityclasses.yaml")}
    assert set(classes) == set(PRIORITIES)
    assert classes["interactive"]["value"] == 1000
    assert classes["triggered"]["value"] == 100
    assert km.SCAN_PRIORITY in classes


def test_the_local_queue_is_the_executors_default():
    queue = _one(_load(COMMON / "localqueue.yaml"), "LocalQueue")
    assert queue["metadata"]["name"] == DEFAULT_PROCESS_K8S_DEFAULT_QUEUE
    assert queue["metadata"]["namespace"] == DEFAULT_PROCESS_K8S_NAMESPACE
    assert queue["spec"]["clusterQueue"] == _cluster_queue()["metadata"]["name"]


def test_the_cluster_queue_is_what_k6_decided():
    spec = _cluster_queue()["spec"]
    assert spec["queueingStrategy"] == "BestEffortFIFO"
    assert spec["preemption"] == {"withinClusterQueue": "LowerPriority",
                                  "reclaimWithinCohort": "Never"}
    assert spec["namespaceSelector"] == {
        "matchLabels": {"kubernetes.io/metadata.name": DEFAULT_PROCESS_K8S_NAMESPACE}
    }
    flavors = {d["metadata"]["name"] for d in _load(KIND / "resourceflavors.yaml")}
    for group in spec["resourceGroups"]:
        assert group["coveredResources"] == ["cpu", "memory"]
        for flavor in group["flavors"]:
            assert flavor["name"] in flavors
            assert [r["name"] for r in flavor["resources"]] == ["cpu", "memory"]


def test_the_runs_namespace_default_deny_is_what_the_executor_requires():
    """K6-R19: the shipped policy passes K-5's own fail-closed check."""
    policy = _one(_load(K8S / "runs-default-deny.yaml"), "NetworkPolicy")
    assert policy["metadata"]["name"] == km.DEFAULT_DENY_POLICY
    assert policy["metadata"]["namespace"] == DEFAULT_PROCESS_K8S_NAMESPACE
    assert km.isolation_problem(policy, DEFAULT_PROCESS_K8S_NAMESPACE) is None


def _policies(mode: str = "kueue") -> list[dict]:
    return _load(POLICY_FILES[mode])


@pytest.mark.parametrize("mode", rules.MODES)
def test_the_admission_policies_cover_the_runs_namespace(mode):
    docs = _policies(mode)
    assert {d["metadata"]["name"] for d in docs} == set(rules.POLICIES)
    for name in rules.POLICIES:
        policy = _one(docs, "ValidatingAdmissionPolicy", name)
        binding = _one(docs, "ValidatingAdmissionPolicyBinding", name)
        assert binding["spec"]["policyName"] == name
        assert binding["spec"]["validationActions"] == ["Deny"]
        assert binding["spec"]["matchResources"] == {"namespaceSelector": {
            "matchLabels": {"kubernetes.io/metadata.name": DEFAULT_PROCESS_K8S_NAMESPACE}
        }}
        assert policy["spec"]["failurePolicy"] == "Fail"
        for validation in policy["spec"]["validations"]:
            # K6-R21: 422 -> RunRejected, never 403 -> a silent requeue.
            assert validation["reason"] == "Invalid", validation["message"]
    [jobs] = _one(docs, "ValidatingAdmissionPolicy", rules.JOB_POLICY)["spec"][
        "matchConstraints"]["resourceRules"]
    assert jobs == {"apiGroups": ["batch"], "apiVersions": ["v1"],
                    "operations": ["CREATE", "UPDATE"], "resources": ["jobs"]}
    pods = _one(docs, "ValidatingAdmissionPolicy", rules.POD_UPDATE_POLICY)["spec"]
    assert pods["matchConstraints"]["resourceRules"] == [{
        "apiGroups": [""], "apiVersions": ["v1"], "operations": ["UPDATE"],
        "resources": ["pods"],
    }]
    secrets = _one(docs, "ValidatingAdmissionPolicy", rules.SECRET_POLICY)["spec"]
    assert secrets["matchConstraints"]["resourceRules"] == [{
        "apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE", "UPDATE"],
        "resources": ["secrets"],
    }]
    [types] = re.findall(r"in \[([^\]]*)\]", secrets["validations"][0]["expression"])
    assert tuple(re.findall(r"'([^']*)'", types)) == SECRET_TYPES


def test_the_admission_policy_names_the_executors_values():
    """The literals in the CEL are the executor's and K-5's manifests'."""
    docs = _policies()
    jobs = _one(docs, "ValidatingAdmissionPolicy", rules.JOB_POLICY)
    by_id = {rules.rule_id_of(v["message"]): v["expression"]
             for v in jobs["spec"]["validations"]}
    assert km.QUEUE_LABEL in by_id["queue-label"]
    assert km.PRIORITY_LABEL in by_id["priority-class"]
    [literal] = re.findall(r"in \[([^\]]*)\]", by_id["priority-class"])
    assert tuple(re.findall(r"'([^']*)'", literal)) == PRIORITIES
    assert f"'{DEFAULT_PROCESS_K8S_RUN_SERVICE_ACCOUNT}'" in by_id["service-account"]
    # Lead ruling: the (run-kind, network-level) pairs, keyed on the
    # executor's scan-name prefix, and the labels the template must repeat.
    pairs = by_id["run-labels"]
    for literal in (km.NAME_PREFIX["image_scan"], RUN_KIND_LABEL, km.NETWORK_LEVEL_LABEL,
                    "image_scan", km.SCANNER_NETWORK_LEVEL, "process",
                    *km.ENFORCEABLE_NETWORK_LEVELS):
        assert f"'{literal}'" in pairs, literal
    [keys] = re.findall(r"\[('[^\]]*')\]\.all", by_id["template-labels"])
    assert set(re.findall(r"'([^']*)'", keys)) == {RUN_KIND_LABEL, km.NETWORK_LEVEL_LABEL,
                                                    RUN_ID_LABEL}
    [condition] = _one(docs, "ValidatingAdmissionPolicy", rules.POD_UPDATE_POLICY)["spec"][
        "matchConditions"]
    [subject] = _one(_load(K8S / "pipeline-rolebinding.yaml"), "RoleBinding")["subjects"]
    user = f"system:serviceaccount:{subject['namespace']}:{subject['name']}"
    assert f"'{user}'" in condition["expression"]


def _pure_problems(function: str) -> set[str]:
    """Every problem string ``function`` in test_kubernetes_rbac.py can return
    (the constants it appends), read from its source."""
    tree = ast.parse(RBAC_TESTS.read_text())
    [node] = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == function]
    found = set()
    for call in ast.walk(node):
        if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                and call.func.attr == "append" and call.args):
            arg = call.args[0]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                found.add(arg.value)
            elif isinstance(arg, ast.Name):  # e.g. problems.append(key)
                for loop in ast.walk(node):
                    if (isinstance(loop, ast.For) and isinstance(loop.target, ast.Name)
                            and loop.target.id == arg.id and isinstance(loop.iter, ast.Tuple)):
                        found.update(e.value for e in loop.iter.elts
                                     if isinstance(e, ast.Constant))
            else:
                raise AssertionError(f"{function}: cannot read problem {ast.dump(arg)}")
    return found


@pytest.mark.parametrize("mode", rules.MODES)
def test_the_cel_and_k5s_pure_rules_are_the_same_rules(mode):
    """K6-R21: the YAML's rule ids, _admission_rules' table and the problems
    K-5's pure rules can report correspond exactly (K-10: per admission mode,
    each policy file against its mode's rule set)."""
    docs = _policies(mode)
    yaml_ids = {
        rules.rule_id_of(v["message"])
        for name in rules.POLICIES
        for v in _one(docs, "ValidatingAdmissionPolicy", name)["spec"]["validations"]
    }
    assert None not in yaml_ids, "every validation message must start with [rule-id]"
    assert yaml_ids == rules.rule_ids_for(mode)
    job_ids = {rules.rule_id_of(v["message"]) for v in _one(
        docs, "ValidatingAdmissionPolicy", rules.JOB_POLICY)["spec"]["validations"]}
    assert job_ids == {i for r in rules.rules_for(mode) for i in r.rule_ids}
    assert rules.rule_ids_for("kueue") | rules.rule_ids_for("postgres") == rules.RULE_IDS
    assert _pure_problems("vap_job_violations") == {
        p for r in rules.JOB_RULES for p in r.problems}
    assert _pure_problems("vap_pod_update_violations") == {
        r.problem for r in rules.POD_UPDATE_RULES}
    assert _pure_problems("vap_secret_violations") == {r.problem for r in rules.SECRET_RULES}


def test_the_kueue_keys_rule_is_the_twins():
    """The CEL's key pattern and allowlist are the pure twin's, and the
    allowlist is exactly the labels build_job sets in Kueue's domain."""
    jobs = _one(_policies(), "ValidatingAdmissionPolicy", rules.JOB_POLICY)
    [cel] = [v["expression"] for v in jobs["spec"]["validations"]
             if rules.rule_id_of(v["message"]) == "kueue-keys"]
    patterns = set(re.findall(r"matches\('([^']*)'\)", cel))
    assert patterns == {KUEUE_KEY.pattern.replace("\\", "\\\\")}
    [allowed] = re.findall(r"k in \[([^\]]*)\]", cel)
    assert tuple(re.findall(r"'([^']*)'", allowed)) == JOB_KUEUE_LABELS
    built = _built_job()
    keys = [*built["metadata"]["labels"], *built["spec"]["template"]["metadata"]["labels"],
            *built["spec"]["template"]["metadata"].get("annotations", {})]
    assert {k for k in keys if KUEUE_KEY.match(k)} == set(JOB_KUEUE_LABELS)
    assert KUEUE_KEY.match("provreq.kueue.x-k8s.io/x") and not KUEUE_KEY.match("kueue.io/x")


def test_the_deadline_bounds_are_the_platforms():
    """N2: the CEL's numbers are MAX_TIMEOUT_SECONDS, plus the executor's Job
    slack, and the grace bound."""
    jobs = _one(_policies(), "ValidatingAdmissionPolicy", rules.JOB_POLICY)
    [cel] = [v["expression"] for v in jobs["spec"]["validations"]
             if rules.rule_id_of(v["message"]) == "deadlines"]
    assert sorted(int(n) for n in re.findall(r"<= (\d+)", cel)) == sorted(
        [MAX_JOB_DEADLINE_SECONDS, MAX_POD_DEADLINE_SECONDS, MAX_GRACE_SECONDS])
    assert f"spec.activeDeadlineSeconds <= {MAX_JOB_DEADLINE_SECONDS}" in cel
    assert f"pod.activeDeadlineSeconds <= {MAX_POD_DEADLINE_SECONDS}" in cel
    assert f"terminationGracePeriodSeconds <= {MAX_GRACE_SECONDS}" in cel
    assert km.TERMINATION_GRACE_SECONDS <= MAX_GRACE_SECONDS


def test_the_placement_and_host_rules_name_every_field_the_twin_forbids():
    """The CEL's has() list and the twin's field tables are the same fields."""
    jobs = _one(_policies(), "ValidatingAdmissionPolicy", rules.JOB_POLICY)
    by_id = {rules.rule_id_of(v["message"]): v["expression"]
             for v in jobs["spec"]["validations"]}
    for rule_id, fields in (("placement", PLACEMENT_FIELDS), ("host", HOST_FIELDS)):
        named = set(re.findall(r"variables\.pod\.(\w+)", by_id[rule_id]))
        assert named == set(fields), rule_id
        for field, default in fields.items():
            if isinstance(default, str):
                assert f"'{default}'" in by_id[rule_id], field


def _built_job(mode: str = "kueue") -> dict:
    ctx = km.JobContext(DEFAULT_PROCESS_K8S_NAMESPACE, DEFAULT_PROCESS_K8S_DEFAULT_QUEUE,
                        DEFAULT_PROCESS_K8S_RUN_SERVICE_ACCOUNT, {}, admission=mode)
    return km.build_job(spec(), name=NAME, ctx=ctx, pull_secret=None)


@pytest.mark.parametrize("rule", rules.SECRET_RULES, ids=lambda r: r.rule_id)
def test_each_secret_mutation_breaks_exactly_its_rule(rule):
    ctx = km.JobContext(DEFAULT_PROCESS_K8S_NAMESPACE, DEFAULT_PROCESS_K8S_DEFAULT_QUEUE,
                        DEFAULT_PROCESS_K8S_RUN_SERVICE_ACCOUNT, {})
    secret = km.build_env_secret(spec(), name=NAME, owner_uid="uid", ctx=ctx)
    assert vap_secret_violations(secret) == []
    rule.mutate(secret)
    assert vap_secret_violations(secret) == [rule.problem]


@pytest.mark.parametrize(
    ("mode", "rule"),
    [(mode, rule) for mode in rules.MODES for rule in rules.rules_for(mode)],
    ids=lambda v: v if isinstance(v, str) else v.rule_id,
)
def test_each_job_mutation_breaks_exactly_its_rule(mode, rule):
    job = _built_job(mode)
    assert vap_job_violations(admitted_as(job, mode), mode) == []
    rule.mutate(job)
    assert vap_job_violations(admitted_as(job, mode), mode) == rule.problems


@pytest.mark.parametrize("rule", rules.POD_UPDATE_RULES, ids=lambda r: r.rule_id)
def test_each_pod_update_mutation_breaks_exactly_its_rule(rule):
    template = _built_job()["spec"]["template"]
    old = {"metadata": copy.deepcopy(template["metadata"]),
           "spec": copy.deepcopy(template["spec"])}
    new = copy.deepcopy(old)
    rule.mutate(new)
    assert vap_pod_update_violations(old, new) == [rule.problem]


# -- Task 3: the kind hardware-profile set ------------------------------------

KIND_PROFILES = REPO / "infra" / "hardware-profiles" / "kind.json"


def _quantity(raw: str) -> float:
    """A Kubernetes quantity as the ClusterQueue writes it: cpu ``1`` /
    ``500m``, memory ``4Gi`` / ``512Mi`` (memory in MiB)."""
    for suffix, factor in (("Gi", 1024), ("Mi", 1), ("m", 0.001)):
        if raw.endswith(suffix):
            return float(raw[: -len(suffix)]) * factor
    return float(raw)


def _quota() -> dict[str, float]:
    [group] = _cluster_queue()["spec"]["resourceGroups"]
    [flavor] = group["flavors"]
    return {r["name"]: _quantity(str(r["nominalQuota"])) for r in flavor["resources"]}


def test_kind_profiles_fit_the_cluster_queue():
    """K6-R11: a profile whose maximum exceeds the quota would pend forever."""
    quota = _quota()
    for profile in load_hardware_profiles(KIND_PROFILES).profiles:
        assert profile.cpu.max <= quota["cpu"], profile.id
        assert profile.memory_mb.max <= quota["memory"], profile.id
        assert profile.gpu_count is None, f"{profile.id}: no GPU flavor on kind"


def test_kind_profiles_name_the_local_queue_and_existing_flavors():
    queue = _one(_load(COMMON / "localqueue.yaml"), "LocalQueue")["metadata"]["name"]
    flavor_labels = [(d.get("spec") or {}).get("nodeLabels") or {}
                     for d in _load(KIND / "resourceflavors.yaml")]
    for profile in load_hardware_profiles(KIND_PROFILES).profiles:
        block = kubernetes_backend(profile)
        assert block.queue == queue, profile.id
        # spec §3.4: the selector must equal its flavor's labels.
        assert dict(block.node_selector) in flavor_labels, profile.id


# -- Task 4: the kind cluster's pins -------------------------------------------

KIND_DIR = REPO / "infra" / "kind"


def _minor(version: str) -> str:
    match = re.match(r"v?(\d+\.\d+)", version)
    assert match, version
    return match.group(1)


def _shell_value(path: Path, name: str) -> str:
    [value] = re.findall(rf"^{name}=(\S+)$", path.read_text(), re.MULTILINE)
    return value.strip('"')


def test_kind_runs_the_charts_kubernetes_minor():
    env = _env_file(KIND_DIR / "versions.env")
    assert set(env) == {"KIND_VERSION", "KIND_SHA256", "KIND_NODE_IMAGE",
                        "KUBECTL_VERSION", "KUBECTL_SHA256", "KIND_NODE_IMAGE_CURRENT",
                        "KUBECTL_VERSION_CURRENT", "KUBECTL_SHA256_CURRENT"}
    check_helm = REPO / "scripts" / "check-helm.sh"
    # K-12: the floor (the chart's) and a current version, each a node image
    # pinned by digest (kind's release notes) and its kubectl at the same patch.
    versions = {}
    for suffix, helm_var in (("", "kube"), ("_CURRENT", "kube_current")):
        image = re.fullmatch(r"kindest/node:(v(\d+\.\d+)\.\d+)@sha256:[0-9a-f]{64}",
                             env[f"KIND_NODE_IMAGE{suffix}"])
        assert image, env[f"KIND_NODE_IMAGE{suffix}"]
        assert image.group(1) == env[f"KUBECTL_VERSION{suffix}"]
        helm_kube = _shell_value(check_helm, helm_var)
        assert image.group(2) == _minor(helm_kube)
        versions[helm_var] = helm_kube
    floor, current = (tuple(int(x) for x in _minor(versions[v]).split("."))
                      for v in ("kube", "kube_current"))
    assert current > floor
    # The same two versions everywhere the chart and the Kueue objects are
    # validated: scripts/check-kueue.sh and helm.yml's kubeconform.
    check_kueue = REPO / "scripts" / "check-kueue.sh"
    assert _shell_value(check_kueue, "KUBE_VERSION") == versions["kube"]
    assert _shell_value(check_kueue, "KUBE_VERSION_CURRENT") == versions["kube_current"]
    helm_yml = (REPO / ".github" / "workflows" / "helm.yml").read_text()
    assert f"validate {versions['kube']} rendered/*.yaml" in helm_yml
    assert f"validate {versions['kube_current']} rendered/kube-{versions['kube_current']}/*.yaml" \
        in helm_yml
    # K6-R20: kindnet enforces NetworkPolicy from kind v0.24.0.
    major, minor = (int(x) for x in _minor(env["KIND_VERSION"]).split("."))
    assert (major, minor) >= (0, 24)
    for key in ("KIND_SHA256", "KUBECTL_SHA256", "KUBECTL_SHA256_CURRENT"):
        assert re.fullmatch(r"[0-9a-f]{64}", env[key]), key
    [cluster] = _load(KIND_DIR / "cluster.yaml")
    assert "image" not in json.dumps(cluster)  # the digest lives once
    assert cluster["networking"]["apiServerAddress"] == "127.0.0.1"


# -- K-6 review R3: Kueue's webhooks narrowed to the runs namespace -------------

NARROW_SCRIPT = REPO / "scripts" / "kueue-narrow-webhooks.py"


def _narrower():
    loaded = importlib.util.spec_from_file_location("kueue_narrow_webhooks", NARROW_SCRIPT)
    module = importlib.util.module_from_spec(loaded)
    loaded.loader.exec_module(module)
    return module


SAMPLE = """apiVersion: v1
kind: ConfigMap
metadata:
  name: untouched   # a comment that must survive
data: {a: '1'}
---
apiVersion: admissionregistration.k8s.io/v1
kind: MutatingWebhookConfiguration
metadata:
  name: kueue-mutating-webhook-configuration
webhooks:
- name: mpod.kb.io
  namespaceSelector:
    matchExpressions:
    - {key: kubernetes.io/metadata.name, operator: NotIn, values: [kube-system]}
  rules:
  - {apiGroups: [''], apiVersions: [v1], operations: [CREATE], resources: [pods]}
- name: mworkload.kb.io
  rules:
  - {apiGroups: [kueue.x-k8s.io], apiVersions: [v1beta2], operations: [CREATE],
     resources: [workloads]}
"""


def test_the_narrowing_rewrites_only_selectors_of_webhook_configurations():
    text, seen = _narrower().narrow(SAMPLE, [DEFAULT_PROCESS_K8S_NAMESPACE])
    assert seen == {"mpod.kb.io": "narrowed", "mworkload.kb.io": "kueue-only"}
    assert "# a comment that must survive" in text  # other documents verbatim
    [_config, hooks] = [d for d in yaml.safe_load_all(text) if d]
    by_name = {h["name"]: h for h in hooks["webhooks"]}
    assert by_name["mpod.kb.io"]["namespaceSelector"] == {
        "matchLabels": {"kubernetes.io/metadata.name": DEFAULT_PROCESS_K8S_NAMESPACE}}
    assert "namespaceSelector" not in by_name["mworkload.kb.io"]


def test_the_narrowing_refuses_an_unscoped_webhook_on_another_api():
    unscoped = SAMPLE.replace("kueue.x-k8s.io", "apps")
    with pytest.raises(SystemExit, match=r"mworkload\.kb\.io has no namespaceSelector"):
        _narrower().narrow(unscoped, [DEFAULT_PROCESS_K8S_NAMESPACE])


def test_the_narrowing_covers_every_runs_namespace():
    """R-12: one Kueue, several kueue-mode releases: every narrowed webhook
    selects each release's runs namespace (sorted, deduplicated)."""
    text, seen = _narrower().narrow(SAMPLE, ["second-runs", "stac-higher-runs", "second-runs"])
    assert seen == {"mpod.kb.io": "narrowed", "mworkload.kb.io": "kueue-only"}
    [_config, hooks] = [d for d in yaml.safe_load_all(text) if d]
    by_name = {h["name"]: h for h in hooks["webhooks"]}
    assert by_name["mpod.kb.io"]["namespaceSelector"] == {"matchExpressions": [{
        "key": "kubernetes.io/metadata.name", "operator": "In",
        "values": ["second-runs", "stac-higher-runs"],
    }]}
    assert "namespaceSelector" not in by_name["mworkload.kb.io"]
    assert "&id" not in text  # each webhook its own selector, never a YAML alias


def test_the_narrowing_refuses_a_bad_namespace():
    with pytest.raises(SystemExit, match="'Bad_NS'"):
        _narrower().narrow(SAMPLE, ["stac-higher-runs", "Bad_NS"])
    with pytest.raises(SystemExit, match="no runs namespace"):
        _narrower().narrow(SAMPLE, [])
    with pytest.raises(TypeError):
        _narrower().narrow(SAMPLE, "stac-higher-runs")


def test_the_narrowing_cli_takes_one_namespace_per_release(tmp_path, capsys):
    manifests = tmp_path / "manifests.yaml"
    manifests.write_text(SAMPLE)
    narrower = _narrower()

    def selector_of(out):
        hooks = [d for d in yaml.safe_load_all(out.read_text()) if d][1]["webhooks"]
        return {h["name"]: h for h in hooks}["mpod.kb.io"]["namespaceSelector"]

    two = tmp_path / "two.yaml"
    assert narrower.main(["x", str(manifests), str(two),
                          "--namespace", "stac-higher-runs", "--namespace", "second-runs"]) == 0
    assert selector_of(two) == {"matchExpressions": [{
        "key": "kubernetes.io/metadata.name", "operator": "In",
        "values": ["second-runs", "stac-higher-runs"],
    }]}
    assert "second-runs, stac-higher-runs" in capsys.readouterr().out
    default = tmp_path / "default.yaml"
    assert narrower.main(["x", str(manifests), str(default)]) == 0
    assert selector_of(default) == {
        "matchLabels": {"kubernetes.io/metadata.name": DEFAULT_PROCESS_K8S_NAMESPACE}}
    with pytest.raises(SystemExit, match="'Bad_NS'"):
        narrower.main(["x", str(manifests), str(tmp_path / "bad.yaml"), "--namespace", "Bad_NS"])


def test_the_narrowing_cli_names_the_default_namespace_on_stderr(tmp_path, capsys):
    """R-12 follow-up: without --namespace the script says, on stderr only, that
    it used the default and how to pass others; an explicit --namespace says
    nothing of the kind. stdout and the output file are as before."""
    manifests = tmp_path / "manifests.yaml"
    manifests.write_text(SAMPLE)
    narrower = _narrower()

    default = tmp_path / "default.yaml"
    assert narrower.main(["x", str(manifests), str(default)]) == 0
    out, err = capsys.readouterr()
    assert err.splitlines() == [
        "kueue-narrow-webhooks: no --namespace given, narrowing to the default "
        f"{DEFAULT_PROCESS_K8S_NAMESPACE}; give --namespace once per kueue-mode "
        "release's runs namespace for others"
    ]
    assert out == (
        f"kueue-narrow-webhooks: 1 webhooks narrowed to {DEFAULT_PROCESS_K8S_NAMESPACE}, "
        "1 on Kueue's own API left as released\n"
    )

    explicit = tmp_path / "explicit.yaml"
    assert narrower.main(["x", str(manifests), str(explicit),
                          "--namespace", DEFAULT_PROCESS_K8S_NAMESPACE]) == 0
    out_explicit, err_explicit = capsys.readouterr()
    assert err_explicit == ""
    assert out_explicit == out
    assert explicit.read_text() == default.read_text()


def test_the_webhook_list_is_well_formed():
    expected = _narrower().read_expected(str(KUEUE / "webhooks.txt"))
    assert expected and set(expected.values()) <= {"narrowed", "kueue-only"}
    assert {"mpod.kb.io", "vpod.kb.io", "mdeployment.kb.io", "vjob.kb.io"} <= set(expected)
    assert all(expected[n] == "narrowed"
               for n in ("mpod.kb.io", "vpod.kb.io", "mdeployment.kb.io", "vstatefulset.kb.io"))


# -- K-10: the postgres admission mode's policy and Role variants ------------------


def _validations(docs: list[dict]) -> list[dict]:
    return _one(docs, "ValidatingAdmissionPolicy", rules.JOB_POLICY)["spec"]["validations"]


#: The postgres variant's own rules, each in the place of a Kueue rule (K-10
#: review): Kueue rule id -> the postgres rule id that replaces it.
POSTGRES_REPLACEMENTS = {"kueue-keys": "no-kueue-keys", "suspended": "not-suspended"}


def test_the_postgres_policy_is_the_kueue_policy_without_its_kueue_rules():
    """Plan D4: the same three policies and bindings; the Job policy differs
    only in its validations: the four Kueue rules go, [no-kueue-keys] takes
    [kueue-keys]' place and [not-suspended] [suspended]'s, every other rule
    ([no-owner], [single-pod] and the shape rules included) stays, in order,
    with the same id and expression (its message may be worded for the
    mode, K-10 review)."""
    kueue, postgres = _policies("kueue"), _policies("postgres")
    assert [(d["kind"], d["metadata"]["name"]) for d in postgres] == [
        (d["kind"], d["metadata"]["name"]) for d in kueue]
    for want, got in zip(kueue, postgres, strict=True):
        if (want["kind"], want["metadata"]["name"]) != (
                "ValidatingAdmissionPolicy", rules.JOB_POLICY):
            assert got == want, got["metadata"]["name"]
            continue
        assert {k: v for k, v in got["spec"].items() if k != "validations"} == {
            k: v for k, v in want["spec"].items() if k != "validations"}
        assert {k: v for k, v in got.items() if k != "spec"} == {
            k: v for k, v in want.items() if k != "spec"}
        expected, replaced = [], set()
        for validation in want["spec"]["validations"]:
            rule_id = rules.rule_id_of(validation["message"])
            if rule_id in POSTGRES_REPLACEMENTS:
                expected.append(POSTGRES_REPLACEMENTS[rule_id])
                replaced.add(rule_id)
            elif rule_id not in KUEUE_ONLY_RULE_IDS:
                expected.append(validation)
        assert replaced == set(POSTGRES_REPLACEMENTS)
        got_validations = got["spec"]["validations"]
        assert len(got_validations) == len(expected)
        for have, wanted in zip(got_validations, expected, strict=True):
            if isinstance(wanted, str):
                assert rules.rule_id_of(have["message"]) == wanted
                assert have["reason"] == "Invalid"
            else:
                assert rules.rule_id_of(have["message"]) == rules.rule_id_of(wanted["message"])
                assert have["expression"] == wanted["expression"], wanted["message"]
                assert {k: v for k, v in have.items() if k != "message"} == {
                    k: v for k, v in wanted.items() if k != "message"}
    ids = {rules.rule_id_of(v["message"]) for v in _validations(postgres)}
    assert ids.isdisjoint(KUEUE_ONLY_RULE_IDS)
    assert {"no-owner", "run-labels", "service-account", "deadlines", "single-pod"} <= ids
    # K-10 review: the postgres [no-owner] does not speak of Kueue.
    [no_owner] = [v["message"] for v in _validations(postgres)
                  if rules.rule_id_of(v["message"]) == "no-owner"]
    assert "Kueue" not in no_owner


def test_the_postgres_policy_and_the_rule_table_agree():
    """Every rule id in the postgres file has postgres among its modes in
    _admission_rules, and every rule there with postgres is in the file."""
    in_file = {rules.rule_id_of(v["message"])
               for name in rules.POLICIES
               for v in _one(_policies("postgres"), "ValidatingAdmissionPolicy", name)[
                   "spec"]["validations"]}
    assert in_file == rules.rule_ids_for("postgres")
    assert {i for r in rules.JOB_RULES if "postgres" in r.modes for i in r.rule_ids} == {
        i for i in in_file if i in {j for r in rules.JOB_RULES for j in r.rule_ids}}
    assert {r.rule_id for r in rules.JOB_RULES if r.modes == ("kueue",)} == set(
        KUEUE_ONLY_RULE_IDS)
    assert {r.rule_id for r in rules.JOB_RULES if r.modes == ("postgres",)} == set(
        POSTGRES_REPLACEMENTS.values())


def test_the_no_kueue_keys_rule_is_the_twins():
    """[no-kueue-keys]' key pattern is the pure twin's, with no allowlist,
    over the Job's and its pod template's labels and annotations."""
    [cel] = [v["expression"] for v in _validations(_policies("postgres"))
             if rules.rule_id_of(v["message"]) == "no-kueue-keys"]
    patterns = re.findall(r"matches\('([^']*)'\)", cel)
    assert set(patterns) == {KUEUE_KEY.pattern.replace("\\", "\\\\")}
    assert len(patterns) == 4
    for field in ("object.metadata.labels", "object.metadata.annotations",
                  "object.spec.template.metadata.labels",
                  "object.spec.template.metadata.annotations"):
        assert f"{field}.all(k," in cel, field
    assert " in [" not in cel
    built = _built_job("postgres")
    assert vap_job_violations(built, "postgres") == []
    assert "kueue.x-k8s.io" not in json.dumps(built)


def test_the_postgres_role_is_the_role_without_its_kueue_grants():
    """Scope change to D6: in postgres mode the pipeline's Role carries no
    Kueue grant (the necessity test runs in both modes); everything else,
    the name and namespace included, is the Role's."""
    kueue = _one(_load(K8S / "pipeline-role.yaml"), "Role")
    postgres = _one(_load(POSTGRES_ADMISSION / "pipeline-role.yaml"), "Role")
    assert {k: v for k, v in postgres.items() if k != "rules"} == {
        k: v for k, v in kueue.items() if k != "rules"}
    kueue_rules = [r for r in kueue["rules"]
                   if any(group == "kueue.x-k8s.io" for group in r["apiGroups"])]
    assert kueue_rules and all(r["apiGroups"] == ["kueue.x-k8s.io"] for r in kueue_rules)
    assert postgres["rules"] == [r for r in kueue["rules"] if r not in kueue_rules]


@pytest.mark.parametrize("mode", rules.MODES)
def test_the_single_pod_rule_is_the_executors_job_shape(mode):
    """K-10 review: [single-pod] (both modes) requires exactly the three
    fields build_job sets, each present, at build_job's values."""
    [cel] = [v["expression"] for v in _validations(_policies(mode))
             if rules.rule_id_of(v["message"]) == "single-pod"]
    built = _built_job(mode)["spec"]
    for field, value in (("parallelism", 1), ("completions", 1), ("backoffLimit", 0)):
        assert f"has(object.spec.{field}) && object.spec.{field} == {value}" in cel, field
        assert built[field] == value, field
    assert sorted(re.findall(r"object\.spec\.(\w+) ==", cel)) == sorted(
        ["parallelism", "completions", "backoffLimit"])


def test_the_not_suspended_rule_admits_what_the_executor_builds():
    """K-10 review: [not-suspended] (postgres only) refuses spec.suspend true
    and admits a Job with no suspend field, as build_job makes it."""
    [cel] = [v["expression"] for v in _validations(_policies("postgres"))
             if rules.rule_id_of(v["message"]) == "not-suspended"]
    assert "!has(object.spec.suspend) || object.spec.suspend == false" in cel
    assert "suspend" not in _built_job("postgres")["spec"]
    assert "not-suspended" not in rules.rule_ids_for("kueue")
