"""Hardware profiles (K-1, process-compute spec §3): the reader, the checkout
fallback, and the bounds check both write gates share."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pipeline.process.hardware import (
    DEFAULT_HARDWARE_CPU,
    DEFAULT_HARDWARE_GPU_COUNT,
    DEFAULT_HARDWARE_PROFILE,
    PROFILES_ENV_VAR,
    HardwareProfileError,
    KubernetesBackend,
    check_hardware_bounds,
    hardware_profiles_path,
    kubernetes_backend,
    load_hardware_profiles,
    parse_hardware_profiles,
)

FIXTURE = (
    Path(__file__).resolve().parents[3] / "tests" / "contract-fixtures" / "hardware-profiles.json"
)
LOCAL_SET = Path(__file__).resolve().parents[3] / "infra" / "hardware-profiles" / "local.json"
KIND_SET = LOCAL_SET.with_name("kind.json")


def _fixture() -> dict:
    return json.loads(FIXTURE.read_text())


def test_parse_the_sample_document():
    profiles = parse_hardware_profiles(_fixture()["document"])
    assert profiles.version == 1
    assert [p.id for p in profiles.profiles] == ["standard", "gpu-l4"]
    standard = profiles.standard
    assert standard.cpu.default == DEFAULT_HARDWARE_CPU == 1.0
    assert standard.memory_mb.default == 512
    assert standard.gpu_count is None and standard.accelerator is None
    gpu = profiles.get("gpu-l4")
    assert gpu is not None and gpu.gpu_count is not None and gpu.gpu_count.max == 1
    assert gpu.accelerator == {"vendor": "nvidia", "model": "l4", "memory_gb": 24}
    assert gpu.image == "process-runtime-cuda"
    # backend stays opaque — K-3/K-5 read it
    assert gpu.backend["kubernetes"]["queue"] == "process-runs"
    assert profiles.get("nope") is None


def test_an_empty_accelerator_object_survives_parsing():
    """`accelerator: {}` is a bare-vendor-info-less GPU declaration, not the
    same thing as no accelerator — `gpu_count` still says which of the two it
    is. The reader must not fold the empty object into `None` (K-1 final
    review Item 3; the app's schema is strict and rejects this document —
    the pipeline reader is deliberately lenient)."""
    document = {
        "version": 1,
        "profiles": [
            {
                "id": "standard",
                "tier": "gpu",
                "accelerator": {},
                "cpu": {"min": 0.25, "max": 4, "default": 1},
                "memory_mb": {"min": 128, "max": 16384, "default": 512},
                "gpu_count": {"min": 0, "max": 1, "default": 0},
                "max_queue_wait_seconds": 0,
                "image": None,
                "backend": {},
            }
        ],
    }
    profiles = parse_hardware_profiles(document)
    standard = profiles.standard
    assert standard.accelerator == {}
    assert standard.gpu_count is not None and standard.gpu_count.max == 1


def test_default_constants_match_the_shipped_standard_profile():
    """Both readers default an absent `hardware` block to these; the shipped
    sets must agree or a stored revision without the block would launch
    outside the bounds the UI shows."""
    for path in (FIXTURE, LOCAL_SET):
        doc = json.loads(path.read_text())
        doc = doc.get("document", doc)
        standard = parse_hardware_profiles(doc).standard
        assert standard.id == DEFAULT_HARDWARE_PROFILE == "standard"
        assert standard.cpu.default == DEFAULT_HARDWARE_CPU
        assert DEFAULT_HARDWARE_GPU_COUNT == 0 and standard.gpu_count is None


def test_the_local_set_parses():
    profiles = load_hardware_profiles(LOCAL_SET)
    assert [p.id for p in profiles.profiles] == ["standard", "cpu-large"]
    assert profiles.get("cpu-large").backend["docker"]["capacity"] == 1


def test_the_kind_set_parses_and_agrees_with_the_defaults():
    """K-6: the kind CI deployment's set (infra/hardware-profiles/kind.json)."""
    standard = load_hardware_profiles(KIND_SET).standard
    assert standard.cpu.default == DEFAULT_HARDWARE_CPU
    assert standard.gpu_count is None
    # K-10: one slot, read only in postgres admission mode.
    assert kubernetes_backend(standard) == KubernetesBackend(queue="process-runs", capacity=1)


def test_the_charts_postgres_mode_block_without_a_queue_parses():
    """K-10 review: in postgres admission mode the chart derives each block
    without ``queue`` (kind.json minus its queue, as the postgres kind
    scenario renders it); the pipeline reads it as no queue."""
    doc = json.loads(KIND_SET.read_text())
    for profile in doc["profiles"]:
        del profile["backend"]["kubernetes"]["queue"]
    standard = parse_hardware_profiles(doc).standard
    assert kubernetes_backend(standard) == KubernetesBackend(queue=None, capacity=1)


def test_path_prefers_the_env_var_then_the_checkout(tmp_path):
    custom = tmp_path / "profiles.json"
    assert hardware_profiles_path({PROFILES_ENV_VAR: str(custom)}) == custom
    assert hardware_profiles_path({}) == LOCAL_SET


def test_load_reports_an_unreadable_file(tmp_path):
    with pytest.raises(HardwareProfileError, match="could not read"):
        load_hardware_profiles(tmp_path / "missing.json")


def test_bounds_returns_the_resolved_profile():
    profiles = parse_hardware_profiles(_fixture()["document"])
    profile = check_hardware_bounds(
        profiles=profiles, profile_id="gpu-l4", cpu=4, gpu_count=1, memory_mb=16384
    )
    assert profile.id == "gpu-l4"


@pytest.mark.parametrize(
    "case", json.loads(FIXTURE.read_text())["bounds_cases"], ids=lambda c: c["name"]
)
def test_bounds_cases_from_the_fixture(case):
    profiles = parse_hardware_profiles(_fixture()["document"])
    kwargs = dict(
        profiles=profiles,
        profile_id=case["hardware"]["profile"],
        cpu=case["hardware"]["cpu"],
        gpu_count=case["hardware"]["gpu_count"],
        memory_mb=case["memory_mb"],
    )
    if case["pipeline"] == "accept":
        check_hardware_bounds(**kwargs)
    else:
        with pytest.raises(HardwareProfileError) as err:
            check_hardware_bounds(**kwargs)
        assert str(err.value) == case["reason"]


def test_checkout_fallback_is_lazy_and_survives_a_shallow_install(monkeypatch):
    """K-1 landed note: the image has this module at /app/src/pipeline/process
    (five ancestors, not six); computing the checkout fallback at import time
    raised IndexError and crash-looped the worker. Resolving it lazily — and
    tolerating a shallow path — is what lets the image boot."""
    from pipeline.process import hardware

    monkeypatch.setattr(hardware, "__file__", "/app/src/pipeline/process/hardware.py")
    path = hardware.hardware_profiles_path({})
    assert path.name == "local.json"
    override = {hardware.PROFILES_ENV_VAR: "/x/p.json"}
    assert hardware.hardware_profiles_path(override) == Path("/x/p.json")


def test_an_integral_float_is_reported_like_the_app_reports_it():
    """JSON `2.0` is a float here and `2` in JavaScript; the refusal text must
    not differ by runtime (the fixture pins the accept side)."""
    profiles = parse_hardware_profiles(_fixture()["document"])
    with pytest.raises(HardwareProfileError) as err:
        check_hardware_bounds(
            profiles=profiles, profile_id="gpu-l4", cpu=4, gpu_count=2.0, memory_mb=16384.0
        )
    assert str(err.value) == "hardware.gpu_count 2 is outside profile 'gpu-l4' bounds 1–1"  # noqa: RUF001


# ---------------------------------------------------------------------------
# K-3: the profile's backend.docker block and the run-phase vocabulary
# ---------------------------------------------------------------------------

PHASE_FIXTURE = FIXTURE.parent / "process-run-phase.json"


def _one_profile(backend) -> dict:
    return {
        "version": 1,
        "profiles": [
            {
                "id": "standard", "label": "S", "description": "", "tier": "cpu",
                "accelerator": None, "cpu": {"min": 1, "max": 1, "default": 1},
                "memory_mb": {"min": 128, "max": 512, "default": 512}, "gpu_count": None,
                "max_queue_wait_seconds": 60, "image": None, "backend": backend,
            }
        ],
    }


def test_docker_backend_reads_capacity_and_device_requests():
    from pipeline.process.hardware import docker_backend

    request = {"Driver": "nvidia", "Count": -1, "Capabilities": [["gpu"]]}
    profile = parse_hardware_profiles(
        _one_profile({"docker": {"device_requests": [request], "capacity": 2}})
    ).standard
    backend = docker_backend(profile)
    assert backend.capacity == 2
    assert backend.device_requests == (request,)


@pytest.mark.parametrize("backend", [{}, {"docker": None}, {"docker": {}}, {"kubernetes": {}}])
def test_docker_backend_is_lenient_about_an_absent_block(backend):
    from pipeline.process.hardware import DockerBackend, docker_backend

    profile = parse_hardware_profiles(_one_profile(backend)).standard
    assert docker_backend(profile) == DockerBackend()
    assert docker_backend(profile).capacity is None  # unbounded


@pytest.mark.parametrize(
    "bad",
    [
        {"capacity": "two"},
        {"capacity": "2"},
        {"capacity": 0},
        {"capacity": True},
        {"capacity": 1.5},
        {"device_requests": "gpu"},
        {"device_requests": ["gpu"]},
        "docker",
    ],
)
def test_a_malformed_docker_block_makes_the_document_unusable(bad):
    """K-3 review: validated with the document, so the runner's unreadable-
    profile path requeues (infrastructure) instead of every run on the
    profile dying over an operator typo."""
    with pytest.raises(HardwareProfileError, match=r"profile 'standard': backend\.docker"):
        parse_hardware_profiles(_one_profile({"docker": bad}))


def test_an_integral_float_capacity_is_accepted():
    from pipeline.process.hardware import docker_backend

    profile = parse_hardware_profiles(_one_profile({"docker": {"capacity": 2.0}})).standard
    assert docker_backend(profile).capacity == 2
    assert isinstance(docker_backend(profile).capacity, int)


def test_docker_capacities_maps_every_profile():
    from pipeline.process.hardware import docker_capacities

    assert docker_capacities(load_hardware_profiles(LOCAL_SET)) == {
        "standard": 2,
        "cpu-large": 1,
    }


def test_the_shipped_local_set_has_a_readable_docker_block():
    from pipeline.process.hardware import docker_backend

    for profile in load_hardware_profiles(LOCAL_SET).profiles:
        assert docker_backend(profile).capacity is not None


def test_phases_match_the_fixture():
    from pipeline.process.ledger import (
        PHASE_PENDING_CAPACITY,
        PHASE_RUNNING,
        PHASE_STARTING,
        PHASES,
    )

    fixture = json.loads(PHASE_FIXTURE.read_text())
    assert list(PHASES) == fixture["phases"]
    assert (PHASE_PENDING_CAPACITY, PHASE_STARTING, PHASE_RUNNING) == PHASES


def test_capacity_detail_names_the_profile_and_the_limit():
    from pipeline.process.ledger import capacity_detail

    assert (
        capacity_detail("standard", 2)
        == "profile 'standard' is at its capacity of 2 on this host"
    )


# ---------------------------------------------------------------------------
# K-5: the profile's backend.kubernetes block (spec §3.4, plan addendum A8)
# ---------------------------------------------------------------------------

CHART_EKS_SET = (
    Path(__file__).resolve().parents[3]
    / "infra" / "helm" / "stac-higher" / "files" / "hardware-profiles" / "eks-cpu.json"
)
GPU_L4_BLOCK = {
    "queue": "process-runs",
    "node_selector": {"stac-higher.io/flavor": "gpu-l4"},
    "tolerations": [{"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"}],
    "runtime_class": None,
    "extended_resources": {"nvidia.com/gpu": "gpu_count"},
}


def test_an_absent_kubernetes_block_is_the_defaults():
    from pipeline.process.hardware import KubernetesBackend, kubernetes_backend

    assert kubernetes_backend(load_hardware_profiles(LOCAL_SET).standard) == KubernetesBackend()
    for backend in ({}, {"kubernetes": None}, {"kubernetes": {}}, {"docker": {}}):
        profile = parse_hardware_profiles(_one_profile(backend)).standard
        assert kubernetes_backend(profile) == KubernetesBackend()
    assert KubernetesBackend().queue is None


def test_the_charts_eks_profiles_parse():
    from pipeline.process.hardware import KubernetesBackend, kubernetes_backend

    profiles = load_hardware_profiles(CHART_EKS_SET)
    assert {p.id for p in profiles.profiles} >= {"standard", "cpu-large"}
    # R-8: the chart's file carries no backend.kubernetes; the chart derives it from
    # processRuns.families when it renders the document (app/src/__tests__/helm/kueue.test.ts).
    for profile in profiles.profiles:
        assert kubernetes_backend(profile) == KubernetesBackend()


def test_a_gpu_block_parses():
    from pipeline.process.hardware import kubernetes_backend

    block = kubernetes_backend(
        parse_hardware_profiles(_one_profile({"kubernetes": GPU_L4_BLOCK})).standard
    )
    assert block.queue == "process-runs"
    assert dict(block.node_selector) == {"stac-higher.io/flavor": "gpu-l4"}
    assert block.tolerations == (
        {"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"},
    )
    assert block.runtime_class is None
    assert dict(block.extended_resources) == {"nvidia.com/gpu": "gpu_count"}
    with_runtime = parse_hardware_profiles(
        _one_profile({"kubernetes": {"runtime_class": "nvidia"}})
    ).standard
    assert kubernetes_backend(with_runtime).runtime_class == "nvidia"


@pytest.mark.parametrize(
    "bad",
    [
        "kubernetes",
        {"queue": ""},
        {"queue": 3},
        {"node_selector": "gpu"},
        {"node_selector": {"a": 1}},
        {"tolerations": {"key": "x"}},
        {"tolerations": ["x"]},
        {"tolerations": [{"key": "x", "colour": "red"}]},
        {"tolerations": [{"key": "x", "operator": "Like"}]},
        {"tolerations": [{"key": "x", "effect": "Sometimes"}]},
        {"tolerations": [{"key": "x", "tolerationSeconds": "10"}]},
        {"runtime_class": 1},
        {"runtime_class": ""},
        {"extended_resources": {"nvidia.com/gpu": "cpu"}},
        {"extended_resources": ["nvidia.com/gpu"]},
    ],
)
def test_a_malformed_kubernetes_block_names_the_profile(bad):
    with pytest.raises(HardwareProfileError, match=r"profile 'standard': backend\.kubernetes"):
        parse_hardware_profiles(_one_profile({"kubernetes": bad}))


# ---------------------------------------------------------------------------
# K-10: backend.kubernetes.capacity (postgres admission mode) and the scan placement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("raw", "want"), [(None, None), (2, 2), (2.0, 2), (1, 1)])
def test_the_kubernetes_capacity_parses(raw, want):
    block = {"queue": "process-runs"} if raw is None else {"capacity": raw}
    capacity = kubernetes_backend(
        parse_hardware_profiles(_one_profile({"kubernetes": block})).standard
    ).capacity
    assert capacity == want
    assert capacity is None or type(capacity) is int
    nulled = parse_hardware_profiles(_one_profile({"kubernetes": {"capacity": None}})).standard
    assert kubernetes_backend(nulled).capacity is None


@pytest.mark.parametrize("bad", [0, -1, 1.5, "2", True])
def test_a_bad_kubernetes_capacity_names_the_profile_and_the_field(bad):
    with pytest.raises(
        HardwareProfileError, match=r"profile 'standard': backend\.kubernetes\.capacity"
    ):
        parse_hardware_profiles(_one_profile({"kubernetes": {"capacity": bad}}))


def test_kubernetes_capacities_maps_every_profile():
    from pipeline.process.hardware import kubernetes_capacities

    assert kubernetes_capacities(load_hardware_profiles(KIND_SET)) == {"standard": 1}
    # The docker block is not read: local.json carries no kubernetes capacity.
    assert kubernetes_capacities(load_hardware_profiles(LOCAL_SET)) == {
        "standard": None,
        "cpu-large": None,
    }


def test_the_scan_placement_parser_takes_only_placement_keys():
    from pipeline.process.hardware import parse_scan_placement

    placement = parse_scan_placement(
        '{"node_selector": {"stac-higher.io/flavor": "cpu-default"},'
        ' "tolerations": [{"key": "stac-higher.io/runs", "operator": "Equal",'
        ' "value": "true", "effect": "NoSchedule"}], "runtime_class": "gvisor"}'
    )
    assert dict(placement.node_selector) == {"stac-higher.io/flavor": "cpu-default"}
    assert placement.tolerations == ({
        "key": "stac-higher.io/runs", "operator": "Equal", "value": "true",
        "effect": "NoSchedule",
    },)
    assert placement.runtime_class == "gvisor"
    assert (placement.queue, placement.capacity, dict(placement.extended_resources)) == (
        None, None, {},
    )
    assert parse_scan_placement("{}") == KubernetesBackend()


def test_a_scan_placement_may_use_any_taint_key_operator_and_effect():
    """K-11 (#271): the default family may name a node pool the chart does not
    own; its placement reaches the pipeline verbatim (keys outside
    stac-higher.io, Exists without a value, every effect)."""
    from pipeline.process.hardware import parse_scan_placement

    tolerations = [
        {"key": "example.com/spot", "operator": "Exists", "effect": "NoExecute"},
        {"key": "example.com/soft", "operator": "Equal", "value": "yes",
         "effect": "PreferNoSchedule"},
    ]
    placement = parse_scan_placement(json.dumps({
        "node_selector": {"example.com/pool": "shared"},
        "tolerations": tolerations,
        "runtime_class": None,
    }))
    assert dict(placement.node_selector) == {"example.com/pool": "shared"}
    assert placement.tolerations == tuple(tolerations)
    assert placement.runtime_class is None


@pytest.mark.parametrize(
    "bad",
    [
        "not json",
        "[]",
        '{"queue": "q"}',
        '{"capacity": 1}',
        '{"extended_resources": {}}',
        '{"tolerations": [{"key": "x", "effect": "Sometimes"}]}',
    ],
)
def test_a_bad_scan_placement_is_refused(bad):
    from pipeline.process.hardware import parse_scan_placement

    with pytest.raises(HardwareProfileError, match="PROCESS_K8S_SCAN_PLACEMENT"):
        parse_scan_placement(bad)
