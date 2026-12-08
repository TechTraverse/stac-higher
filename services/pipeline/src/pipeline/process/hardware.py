"""Hardware profiles (K-1, process-compute spec §3) — the Python half.

A deployment describes the hardware a run may ask for as named PROFILES —
a CPU/memory range, an optional accelerator with a GPU-count range, a
queue-wait promise and a base image — in one JSON document both runtimes
read. The app validates it strictly at its write gate and serves it to the
UI; this reader is LENIENT in the established direction (an image built
before a key was added must not brick), keeps ``backend`` opaque at parse
time (``docker_backend`` reads the Docker block, K-3; ``kubernetes_backend``
the Kubernetes block, K-5; its ``capacity`` is read only when Postgres
admits Kubernetes runs, K-10), and re-checks a run's
``hardware`` block against the bounds at launch, independently of the app.

**Packaging:** the deployment set reaches the image as ``COPY --from=hardware``
out of a named build context pointing at ``infra/hardware-profiles``
(compose ``additional_contexts``, CI ``build-contexts``) and the image
publishes the copy's path in ``PROCESS_HARDWARE_PROFILES_FILE``; unset (dev,
pytest) means the repo checkout's ``local.json``. One file, no vendored copy.
"""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

TIERS = ("cpu", "cpu-large", "gpu")
DEFAULT_HARDWARE_PROFILE = "standard"
#: What an absent `hardware` block means on BOTH sides — must equal the
#: shipped sets' `standard.cpu.default` (tests pin it).
DEFAULT_HARDWARE_CPU = 1.0
DEFAULT_HARDWARE_GPU_COUNT = 0
PROFILES_ENV_VAR = "PROCESS_HARDWARE_PROFILES_FILE"


def _checkout_profiles() -> Path:
    """The repo checkout's local set — the dev fallback when the env var is
    unset. Resolved LAZILY: inside the image this module sits at
    /app/src/pipeline/process with fewer than six ancestors, and computing it
    at import time raised IndexError and crash-looped the worker (K-1 landed
    note); the image always sets PROCESS_HARDWARE_PROFILES_FILE, so the
    fallback is never read there."""
    here = Path(__file__).resolve()
    root = here.parents[5] if len(here.parents) > 5 else here.parents[-1]
    return root / "infra" / "hardware-profiles" / "local.json"

_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class HardwareProfileError(ValueError):
    """A profile document the reader cannot use, or a run outside its profile's bounds."""


@dataclass(frozen=True)
class Bounds:
    min: float
    max: float
    default: float


@dataclass(frozen=True)
class DockerBackend:
    """A profile's ``backend.docker`` block (spec §3.4, K-3): the device
    requests the Docker executor sends when a run asks for GPUs, and how many
    runs on this profile one host admits at once (None = unbounded)."""

    device_requests: tuple[dict[str, Any], ...] = ()
    capacity: int | None = None


def _docker_block(raw: Any, profile_id: str) -> DockerBackend:
    """Parse ``backend.docker`` as part of the DOCUMENT (K-3 review): a bad
    block makes the profile file unusable, which the runner treats as our
    infrastructure (requeue, no attempt spent) rather than killing every run
    on the profile over an operator typo. Absent or null is the defaults;
    an integral float capacity (``2.0``) is accepted, as the bounds guards
    accept integral floats."""
    if raw is None:
        return DockerBackend()
    what = f"profile {profile_id!r}: backend.docker"
    if not isinstance(raw, dict):
        raise HardwareProfileError(f"{what} must be an object")
    requests = raw.get("device_requests")
    if requests is None:
        requests = []
    if not isinstance(requests, list) or not all(isinstance(r, dict) for r in requests):
        raise HardwareProfileError(f"{what}.device_requests must be a list of objects")
    capacity = raw.get("capacity")
    if capacity is not None:
        if not _is_whole(capacity) or capacity < 1:
            raise HardwareProfileError(f"{what}.capacity must be a positive integer or null")
        capacity = int(capacity)
    return DockerBackend(device_requests=tuple(dict(r) for r in requests), capacity=capacity)


#: K-5: the toleration keys the Kubernetes API accepts, and the values of
#: the two that are enumerations.
_TOLERATION_KEYS = frozenset({"key", "operator", "value", "effect", "tolerationSeconds"})
_TOLERATION_OPERATORS = ("Exists", "Equal")
_TOLERATION_EFFECTS = ("", "NoSchedule", "PreferNoSchedule", "NoExecute")
#: K-5 (K5-R24): what an ``extended_resources`` entry may carry. Only the GPU
#: count maps onto an extended resource today.
_EXTENDED_RESOURCE_SOURCES = ("gpu_count",)


@dataclass(frozen=True)
class KubernetesBackend:
    """A profile's ``backend.kubernetes`` block (spec §3.4, K-5): the Kueue
    LocalQueue its runs go to (None = the deployment default), the pod's
    placement, which extended resource carries the GPU count, and (K-10) how
    many runs on this profile the claim admits at once when Postgres admits
    Kubernetes runs (``PROCESS_K8S_ADMISSION=postgres``; None = unbounded, as
    ``docker.capacity``). Kueue mode never reads ``capacity``."""

    queue: str | None = None
    node_selector: Mapping[str, str] = field(default_factory=dict)
    tolerations: tuple[Mapping[str, Any], ...] = ()
    runtime_class: str | None = None
    #: resource name -> "gpu_count", e.g. {"nvidia.com/gpu": "gpu_count"}
    extended_resources: Mapping[str, str] = field(default_factory=dict)
    capacity: int | None = None


def _toleration(raw: Any, what: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise HardwareProfileError(f"{what} must be an object")
    unknown = sorted(set(raw) - _TOLERATION_KEYS)
    if unknown:
        raise HardwareProfileError(f"{what} has unknown keys {unknown}")
    for key in ("key", "value"):
        if key in raw and raw[key] is not None and not isinstance(raw[key], str):
            raise HardwareProfileError(f"{what}.{key} must be a string")
    if raw.get("operator", "Equal") not in _TOLERATION_OPERATORS:
        raise HardwareProfileError(f"{what}.operator must be one of {_TOLERATION_OPERATORS}")
    if raw.get("effect", "") not in _TOLERATION_EFFECTS:
        raise HardwareProfileError(f"{what}.effect must be one of {_TOLERATION_EFFECTS}")
    seconds = raw.get("tolerationSeconds")
    if seconds is not None and not _is_whole(seconds):
        raise HardwareProfileError(f"{what}.tolerationSeconds must be a whole number")
    return dict(raw)


def _kubernetes_block(raw: Any, profile_id: str) -> KubernetesBackend:
    """Parse ``backend.kubernetes`` with the document, as ``backend.docker``
    is (K-3 review, K-5 addendum A8): absent or null is the defaults; a block
    present but unusable makes the file unusable (the runner requeues as
    infrastructure) and names the profile."""
    if raw is None:
        return KubernetesBackend()
    what = f"profile {profile_id!r}: backend.kubernetes"
    if not isinstance(raw, dict):
        raise HardwareProfileError(f"{what} must be an object")
    queue = raw.get("queue")
    if queue is not None and (not isinstance(queue, str) or not queue.strip()):
        raise HardwareProfileError(f"{what}.queue must be a non-empty string or null")
    capacity = raw.get("capacity")
    if capacity is not None:
        if not _is_whole(capacity) or capacity < 1:
            raise HardwareProfileError(f"{what}.capacity must be a positive integer or null")
        capacity = int(capacity)
    placement = _placement(raw, what)
    extended = raw.get("extended_resources") or {}
    if not isinstance(extended, dict) or not all(
        isinstance(k, str) and k and v in _EXTENDED_RESOURCE_SOURCES
        for k, v in extended.items()
    ):
        raise HardwareProfileError(
            f"{what}.extended_resources must map resource names to "
            f"one of {_EXTENDED_RESOURCE_SOURCES}"
        )
    return KubernetesBackend(
        queue=queue,
        extended_resources=dict(extended),
        capacity=capacity,
        **placement,
    )


#: K-10 (plan D3): the keys of ``backend.kubernetes`` that place a pod, the
#: only ones ``PROCESS_K8S_SCAN_PLACEMENT`` may carry.
PLACEMENT_KEYS = ("node_selector", "tolerations", "runtime_class")


def _placement(raw: Mapping[str, Any], what: str) -> dict[str, Any]:
    """The placement keys of a ``backend.kubernetes``-shaped object, checked;
    ``what`` names the source in every error."""
    selector = raw.get("node_selector") or {}
    if not isinstance(selector, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in selector.items()
    ):
        raise HardwareProfileError(f"{what}.node_selector must map strings to strings")
    tolerations = raw.get("tolerations") or []
    if not isinstance(tolerations, list):
        raise HardwareProfileError(f"{what}.tolerations must be a list")
    runtime_class = raw.get("runtime_class")
    if runtime_class is not None and (
        not isinstance(runtime_class, str) or not runtime_class.strip()
    ):
        raise HardwareProfileError(f"{what}.runtime_class must be a non-empty string or null")
    return {
        "node_selector": dict(selector),
        "tolerations": tuple(
            _toleration(t, f"{what}.tolerations[{i}]") for i, t in enumerate(tolerations)
        ),
        "runtime_class": runtime_class,
    }


def parse_scan_placement(raw: str) -> KubernetesBackend:
    """K-10 (plan D3): ``PROCESS_K8S_SCAN_PLACEMENT``, the placement an image
    scan's Job carries when Postgres admits Kubernetes runs (with Kueue the
    flavor injects it at admission, I-195). A JSON object holding only
    :data:`PLACEMENT_KEYS`, each checked as in ``backend.kubernetes``; the
    result has no queue, capacity or extended resources."""
    what = "PROCESS_K8S_SCAN_PLACEMENT"
    try:
        doc = json.loads(raw)
    except ValueError as err:
        raise HardwareProfileError(f"{what} must be a JSON object: {err}") from err
    if not isinstance(doc, dict):
        raise HardwareProfileError(f"{what} must be a JSON object")
    unknown = sorted(set(doc) - set(PLACEMENT_KEYS))
    if unknown:
        raise HardwareProfileError(
            f"{what} may carry only {list(PLACEMENT_KEYS)}, got unknown keys {unknown}"
        )
    return KubernetesBackend(**_placement(doc, what))


@dataclass(frozen=True)
class HardwareProfile:
    id: str
    label: str
    description: str
    tier: str
    accelerator: dict[str, Any] | None
    cpu: Bounds
    memory_mb: Bounds
    gpu_count: Bounds | None
    max_queue_wait_seconds: int
    image: str | None
    #: Pipeline-only. `backend["docker"]` is parsed into `docker` with the
    #: document (K-3), `backend["kubernetes"]` into `kubernetes` (K-5).
    backend: dict[str, Any]
    docker: DockerBackend = DockerBackend()
    kubernetes: KubernetesBackend = field(default_factory=KubernetesBackend)


@dataclass(frozen=True)
class HardwareProfileSet:
    version: int
    profiles: tuple[HardwareProfile, ...]

    def get(self, profile_id: str) -> HardwareProfile | None:
        return next((p for p in self.profiles if p.id == profile_id), None)

    @property
    def standard(self) -> HardwareProfile:
        profile = self.get(DEFAULT_HARDWARE_PROFILE)
        assert profile is not None  # parse_hardware_profiles guarantees it
        return profile


def _number(raw: Any, what: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise HardwareProfileError(f"{what} must be a number, got {raw!r}")
    return float(raw)


def _bounds(raw: Any, what: str) -> Bounds:
    if not isinstance(raw, dict):
        raise HardwareProfileError(f"{what} must be an object with min/max/default, got {raw!r}")
    b = Bounds(_number(raw.get("min"), f"{what}.min"), _number(raw.get("max"), f"{what}.max"),
               _number(raw.get("default"), f"{what}.default"))
    if not (b.min <= b.default <= b.max):
        raise HardwareProfileError(f"{what} must satisfy min <= default <= max, got {raw!r}")
    return b


def _profile(raw: Any) -> HardwareProfile:
    if not isinstance(raw, dict):
        raise HardwareProfileError(f"profile must be an object, got {raw!r}")
    profile_id = raw.get("id")
    if not isinstance(profile_id, str) or not _ID_RE.match(profile_id):
        raise HardwareProfileError(f"profile id must match {_ID_RE.pattern}, got {profile_id!r}")
    what = f"profile {profile_id!r}"
    tier = raw.get("tier")
    if tier not in TIERS:
        raise HardwareProfileError(f"{what}: tier must be one of {TIERS}, got {tier!r}")
    accelerator = raw.get("accelerator")
    if accelerator is not None and not isinstance(accelerator, dict):
        raise HardwareProfileError(f"{what}: accelerator must be null or an object")
    gpu_raw = raw.get("gpu_count")
    gpu_count = None if gpu_raw is None else _bounds(gpu_raw, f"{what}.gpu_count")
    if (accelerator is None) != (gpu_count is None):
        raise HardwareProfileError(
            f"{what}: gpu_count is required with an accelerator and forbidden without one"
        )
    wait = raw.get("max_queue_wait_seconds")
    if isinstance(wait, bool) or not isinstance(wait, int) or wait < 0:
        raise HardwareProfileError(f"{what}: max_queue_wait_seconds must be a non-negative integer")
    image = raw.get("image")
    if image is not None and (not isinstance(image, str) or not image.strip()):
        raise HardwareProfileError(f"{what}: image must be null or a non-empty string")
    backend = raw.get("backend") or {}
    if not isinstance(backend, dict):
        raise HardwareProfileError(f"{what}: backend must be an object")
    return HardwareProfile(
        id=profile_id,
        label=str(raw.get("label") or profile_id),
        description=str(raw.get("description") or ""),
        tier=tier,
        accelerator=dict(accelerator) if accelerator is not None else None,
        cpu=_bounds(raw.get("cpu"), f"{what}.cpu"),
        memory_mb=_bounds(raw.get("memory_mb"), f"{what}.memory_mb"),
        gpu_count=gpu_count,
        max_queue_wait_seconds=wait,
        image=image,
        backend=dict(backend),
        docker=_docker_block(backend.get("docker"), profile_id),
        kubernetes=_kubernetes_block(backend.get("kubernetes"), profile_id),
    )


def parse_hardware_profiles(document: Any) -> HardwareProfileSet:
    """Read a profile document. Lenient: unknown keys are ignored; anything
    present but unusable, a missing `standard`, or a duplicate id raises."""
    if not isinstance(document, dict) or document.get("version") != 1:
        raise HardwareProfileError("hardware profiles: version must be 1")
    raw_profiles = document.get("profiles")
    if not isinstance(raw_profiles, list) or not raw_profiles:
        raise HardwareProfileError("hardware profiles: profiles must be a non-empty list")
    profiles = tuple(_profile(p) for p in raw_profiles)
    ids = [p.id for p in profiles]
    if len(set(ids)) != len(ids):
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        raise HardwareProfileError(f"hardware profiles: duplicate ids {dupes}")
    if DEFAULT_HARDWARE_PROFILE not in ids:
        raise HardwareProfileError(
            f"hardware profiles: exactly one profile must be {DEFAULT_HARDWARE_PROFILE!r}"
        )
    return HardwareProfileSet(version=1, profiles=profiles)


def hardware_profiles_path(env: dict[str, str] | None = None) -> Path:
    """`PROCESS_HARDWARE_PROFILES_FILE` when set (the image), else the checkout's local set."""
    override = (os.environ if env is None else env).get(PROFILES_ENV_VAR)
    if override:
        return Path(override)
    return _checkout_profiles()


def load_hardware_profiles(path: Path | None = None) -> HardwareProfileSet:
    where = path or hardware_profiles_path()
    try:
        document = json.loads(where.read_text())
    except (OSError, ValueError) as exc:
        raise HardwareProfileError(
            f"could not read the hardware profiles at {where}: {exc}"
        ) from exc
    return parse_hardware_profiles(document)


def _fmt(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


def _is_number(value: Any) -> bool:
    """A finite number that is not a bool — the app's `isNumber`. An int too
    large for a float is NOT a number here: JavaScript reads the same JSON as
    `Infinity` (and `math.isfinite` would raise OverflowError on it)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _is_whole(value: Any) -> bool:
    """A whole number — the app's `isWhole`. An integral float (`1.0`, which
    JavaScript reads as `1`) counts, so both sides agree on JSON input."""
    return _is_number(value) and float(value).is_integer()


def check_hardware_bounds(
    *, profiles: HardwareProfileSet, profile_id: str, cpu: float, gpu_count: int, memory_mb: int
) -> HardwareProfile:
    """The launch-time half of the dual enforcement (spec §4). Returns the
    resolved profile; raises with the SAME message text the app's write gate
    produces (the fixture's `bounds_cases[].reason` pins both). Each number is
    type-checked before its bounds (K-3, K-1's deferred guards): a string
    would otherwise raise TypeError, and a bool would pass as 0 or 1."""
    profile = profiles.get(profile_id)
    if profile is None:
        raise HardwareProfileError(
            f"hardware.profile {profile_id!r} is not a hardware profile of this deployment"
        )
    if not _is_number(cpu):
        raise HardwareProfileError("hardware.cpu must be a number")
    if not (profile.cpu.min <= cpu <= profile.cpu.max):
        raise HardwareProfileError(
            f"hardware.cpu {_fmt(cpu)} is outside profile {profile_id!r} bounds "
            f"{_fmt(profile.cpu.min)}–{_fmt(profile.cpu.max)}"  # noqa: RUF001 -- en dash, pinned by the fixture
        )
    if not _is_whole(gpu_count):
        raise HardwareProfileError("hardware.gpu_count must be a whole number")
    gpu_count = int(gpu_count)  # `2.0` prints as `2`, as it does in the app
    if profile.gpu_count is None:
        if gpu_count != 0:
            raise HardwareProfileError(
                f"hardware.gpu_count must be 0: profile {profile_id!r} has no accelerator"
            )
    elif not (profile.gpu_count.min <= gpu_count <= profile.gpu_count.max):
        raise HardwareProfileError(
            f"hardware.gpu_count {gpu_count} is outside profile {profile_id!r} bounds "
            f"{_fmt(profile.gpu_count.min)}–{_fmt(profile.gpu_count.max)}"  # noqa: RUF001
        )
    if not _is_whole(memory_mb):
        raise HardwareProfileError("memory_mb must be a whole number")
    memory_mb = int(memory_mb)
    if not (profile.memory_mb.min <= memory_mb <= profile.memory_mb.max):
        raise HardwareProfileError(
            f"memory_mb {memory_mb} is outside profile {profile_id!r} bounds "
            f"{_fmt(profile.memory_mb.min)}–{_fmt(profile.memory_mb.max)}"  # noqa: RUF001
        )
    return profile



def docker_backend(profile: HardwareProfile) -> DockerBackend:
    """The profile's parsed docker block (validated with the document)."""
    return profile.docker


def kubernetes_backend(profile: HardwareProfile) -> KubernetesBackend:
    """The profile's parsed kubernetes block (validated with the document)."""
    return profile.kubernetes


def docker_capacities(profiles: HardwareProfileSet) -> dict[str, int | None]:
    """profile id -> its per-host capacity (None = unbounded): what the claim
    statements admit against (K-3)."""
    return {p.id: p.docker.capacity for p in profiles.profiles}


def kubernetes_capacities(profiles: HardwareProfileSet) -> dict[str, int | None]:
    """profile id -> its ``backend.kubernetes.capacity`` (None = unbounded):
    what the claim admits Kubernetes runs against when Postgres, not Kueue,
    admits them (K-10, plan D1)."""
    return {p.id: p.kubernetes.capacity for p in profiles.profiles}
