"""Docker Engine API executor (ADR 0013 slice-1 backend, spec §4).

Talks the Engine API over HTTP to a **least-privilege socket proxy**
(`tecnativa/docker-socket-proxy` with ``CONTAINERS=1 IMAGES=1 INFO=1 POST=1
EVENTS=1`` (IMAGES since C-2, for pull-by-digest; INFO since K-3, the
read-only ``GET /info`` that says whether the daemon has an NVIDIA runtime;
EVENTS since K-4, the run watcher's read-only ``GET /events``), everything
else off — P9-A verified `exec` and `volumes` return 403 there). The pipeline never
holds the raw socket, so the proxy is the auditable seam, and
:func:`assert_safe_docker_host` refuses to start against a raw socket at all.

Two deliberate departures from the obvious implementation, both narrowing the
residual risk ADR 0013 flagged (the proxy still permits arbitrary
``HostConfig`` on create):

1. **No bind mounts, ever.** ADR 0013 sketched mounting the revision's code
   read-only, but under docker-out-of-docker a bind path is resolved by the
   DAEMON, on the host — the pipeline container's filesystem is not the
   daemon's, so the mount would either fail or, worse, silently mount some
   unrelated host path. The code travels in the environment instead
   (base64, decoded by the image's entrypoint), which means the executor
   never needs the proxy to allow mounts and a compromised executor cannot
   ask for one.
2. **`NetworkMode` is always set explicitly**, defaulting to ``none``. A
   forgotten network field would otherwise attach runs to the daemon's
   default bridge — full outbound internet — which is exactly the egress
   boundary this executor exists to hold.

No docker SDK dependency: the Engine API calls used here are a handful of
plain HTTP requests plus one event stream (``process/http_stream.py``), and
adding a client library for them would widen the dependency
surface of a security-critical component for no benefit.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import datetime as dt
import http.client
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from urllib.parse import urlparse

from pipeline.images.reference import is_image_digest, is_image_reference
from pipeline.process.executor import (
    IMAGE_ID_LABEL,
    PLATFORM_WORKDIRS,
    PROCESS_ID_LABEL,
    RESYNC,
    RUN_ID_LABEL,
    RUN_KIND_LABEL,
    RUN_UID,
    Executor,
    ExecutorError,
    ExecutorUnavailable,
    ExitStatus,
    HardwareUnavailable,
    ImageMissing,
    ImagePullFailed,
    LaunchedRun,
    RegistryAuth,
    RunEvent,
    RunHandle,
    RunRejected,
    RunSpec,
    RunStartFailed,
    RunState,
    oom_error,
)
from pipeline.process.hardware import HardwareProfileSet, docker_backend, docker_capacities
from pipeline.process.http_stream import (
    HttpStreamError,
    is_chunked,
    iter_body_lines,
    read_http_head,
)

logger = logging.getLogger(__name__)

#: Engine API version pinned in the URL path — the wire format we build
#: against, so a daemon upgrade cannot silently change field semantics.
API_VERSION = "v1.43"

#: Env var the platform runtime image's entrypoint decodes into the user's
#: module. See services/process-runtime/.
CODE_ENV_VAR = "STAC_HIGHER_PROCESS_CODE_B64"

#: The run labels (`RUN_ID_LABEL`, `PROCESS_ID_LABEL`, `RUN_KIND_LABEL`,
#: `IMAGE_ID_LABEL`) live in `executor.py` since K-5 and are re-exported
#: here, where existing callers import them.

#: K-4 (R10): every container carries its run's timeout, so ``status()`` can
#: enforce it on read and a restarted worker recomputes the verdict.
TIMEOUT_LABEL = "stac-higher.timeout-seconds"
#: K-4: memory limit in MB, so an OOM verdict names it (``oom_error``).
MEMORY_LABEL = "stac-higher.memory-mb"
#: ``cancel`` = ``POST /stop?t=10``: SIGTERM, then SIGKILL after this.
STOP_GRACE_SECONDS = 10
#: K-4: the run watcher's ``GET /events`` filter — container events of OUR
#: runs only (the run-id label), and only the ones that change a verdict.
EVENT_FILTERS = {
    "type": ["container"],
    "label": [RUN_ID_LABEL],
    "event": ["start", "die", "oom", "destroy"],
}
#: Spec §3.2 / §14 decision 1: every user image runs as the platform
#: runtime's `runner` uid, whatever its own USER says.
USER_IMAGE_USER = f"{RUN_UID}:{RUN_UID}"
#: #222: what one read of a run's log pulls off the socket. Memory for a log
#: is O(max_bytes + this), however long the log is.
LOG_READ_CHUNK = 64 * 1024
#: #222: Docker's default driver keeps a container's whole output on the host
#: disk forever; a job that prints in a loop fills it. json-file rotation at
#: the size the kubelet rotates a pod's log (10 MiB), three files kept.
LOG_CONFIG = {"Type": "json-file", "Config": {"max-size": "10m", "max-file": "3"}}
#: #222: a ceiling on processes/threads per run, so a fork bomb hits the
#: container's limit, not the host's pid table. Generous for threaded
#: numpy/GDAL/boto3 pools. (The Kubernetes Job sets none: the kubelet's
#: ``podPidsLimit`` is node config.)
PIDS_LIMIT = 1024
_CONTAINER_NAME_PREFIX = {"process": "stac-run-", "image_scan": "stac-scan-"}

#: Docker reports a SIGKILLed container as 137. It cannot distinguish OUR
#: timeout kill from any other SIGKILL, which is why ``status()`` decides
#: ``timed_out`` from the clock, not from the code.
SIGKILL_EXIT_CODE = 137
#: Docker's "never" (`StartedAt`/`FinishedAt` of a container that has not).
_ZERO_TIME = "0001-01-01T00:00:00Z"

#: The daemon's wording for an absent image on create (lower-cased for the
#: match): ``{"message":"No such image: <name>"}``.
_NO_SUCH_IMAGE = "no such image"

#: The daemon's wording when NanoCpus exceeds the host's CPUs (a 400 on
#: create): "Range of CPUs is from 0.01 to N.00, as there are only N CPUs
#: available". Lower-cased for the match.
_CPU_RANGE = "range of cpus"

#: The daemon's wording when DeviceRequests name a driver it lacks (on create
#: or on start, by daemon version): 'could not select device driver "nvidia"
#: with capabilities: [[gpu]]'. Lower-cased for the match.
_NO_DEVICE_DRIVER = "could not select device driver"

#: How a platform image is built (#108), named in the run's error.
PLATFORM_IMAGE_BUILD_HINT = (
    "build it from the repo root: docker buildx bake -f "
    "services/process-runtime/docker-bake.hcl runtime (the stactools and "
    "image-scanner images are targets of the same file)"
)


class UnsafeDockerHost(ExecutorUnavailable):
    """`DOCKER_HOST` points at a raw socket instead of the socket proxy."""


class EngineHTTPError(ExecutorUnavailable):
    """The daemon ANSWERED with an HTTP error. Distinct from unreachable:
    a 404 on an image inspect means "pull it", and a refused pull is the
    run's problem (ImagePullFailed), not the daemon's."""

    def __init__(self, message: str, *, status: int, detail: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail


#: Linux caps ONE environment string (``NAME=value`` plus its NUL) at
#: ``MAX_ARG_STRLEN``; the exec of the container's process fails past it.
MAX_ENV_STRING_BYTES = 131_072

#: Engine answers that mean "the daemon or its proxy is not there right now":
#: the only HTTP statuses that requeue without spending an attempt.
_GATEWAY_STATUSES = (502, 503, 504)

#: What the runtime says when the run's OWN command cannot be executed. The
#: image is pinned and the command is the run's, so asking again cannot help.
_OCI_COMMAND_FAILURES = (
    "executable file not found",
    "no such file or directory",
    "permission denied",
    "exec format error",
    "argument list too long",
    "not a directory",
    "is a directory",
)

#: Where the runtime reports a failure to execute the command, as opposed to
#: one setting the container up.
_OCI_EXEC_CONTEXT = (
    "unable to start container process",
    "exec:",
    "fork/exec",
    "exec format error",
)

_REASON_LIMIT = 300


def _engine_message(detail: str) -> str:
    """The daemon's ``{"message": ...}`` body as plain text, bounded."""
    text = detail
    try:
        doc = json.loads(detail)
    except ValueError:
        doc = None
    if isinstance(doc, dict) and isinstance(doc.get("message"), str):
        text = doc["message"]
    return text.strip()[:_REASON_LIMIT]


def _oci_reason(detail: str) -> str:
    """The part of an OCI runtime error the run's author can act on: what the
    runtime could not do, without its wrapper (runc/containerd) prefixes."""
    text = _engine_message(detail)
    marker = "unable to start container process: "
    if marker in text:
        text = text.split(marker, 1)[1]
    text = text.removeprefix("error during container init: ")
    if text.endswith(": unknown"):
        text = text[: -len(": unknown")]
    return text


def classify_refusal(err: EngineHTTPError, *, phase: str) -> ExecutorError | None:
    """#228: what a create/start answer means for the RUN.

    ``None`` is an outage (re-raise ``err``; the run requeues without
    spending an attempt): only a gateway failure. Everything else is a
    per-run outcome, so a run cannot be requeued for free forever.

    * 400 -- the daemon validated the config and refused it; the same config
      gets the same answer: :class:`RunRejected`, dead at once.
    * start 500 whose runtime error says the command cannot be executed:
      :class:`RunRejected` (deterministic for a pinned image and a command).
    * any other 4xx (403 policy denial, 404, 409 name conflict, 422) and any
      other 5xx (the Engine uses 500 for the run's own faults AND for daemon
      faults, and the text cannot tell which): :class:`RunStartFailed`, an
      attempt spent, dead on budget. Cannot-decide picks the branch that ends.
    """
    if err.status in _GATEWAY_STATUSES:
        return None
    # Checked before the plain 400: a current Engine answers 400 (older ones
    # 500) when the command cannot be executed, with the same runtime text.
    if phase == "start" and (err.status == 400 or err.status >= 500):
        lowered = err.detail.lower()
        # Only an error from executing the command itself. The same words
        # ("no such file or directory", "permission denied") also appear in
        # host-side failures (a mount source, a device), which may pass.
        about_exec = any(marker in lowered for marker in _OCI_EXEC_CONTEXT)
        if about_exec and any(marker in lowered for marker in _OCI_COMMAND_FAILURES):
            return RunRejected(
                f"the run's command could not be started: {_oci_reason(err.detail)}"
            )
    if err.status == 400:
        return RunRejected(
            "the container runtime rejected this run's configuration: "
            + _engine_message(err.detail)
        )
    return RunStartFailed(
        f"the container runtime refused to {phase} this run (HTTP {err.status}); "
        "the pipeline log has the runtime's answer"
    )


def encode_registry_auth(auth: RegistryAuth) -> str:
    """The Engine API's ``X-Registry-Auth`` value: base64url JSON."""
    doc = {"username": auth.username, "password": auth.password, "serveraddress": auth.server}
    return base64.urlsafe_b64encode(json.dumps(doc).encode("utf-8")).decode("ascii")


def _pull_stream_error(payload: bytes) -> str | None:
    """A pull answers 200 and reports failure INSIDE its JSON-lines progress
    stream. The first error line wins; non-JSON lines are ignored."""
    for line in payload.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        detail = event.get("errorDetail")
        if isinstance(detail, dict) and detail.get("message"):
            return str(detail["message"])[:500]
        if event.get("error"):
            return str(event["error"])[:500]
    return None


def _image_missing_message(spec: RunSpec) -> str:
    """A user image was pulled by digest a moment ago, so a 404 there means it
    vanished in between and the next attempt pulls again; only a platform
    image is something the operator has to build."""
    if spec.user_image:
        return f"image {spec.image!r} is not on the docker daemon (removed after its pull)"
    return f"image {spec.image!r} is not on the docker daemon; {PLATFORM_IMAGE_BUILD_HINT}"


def _pinned(image: str) -> tuple[str, str]:
    """Spec §8.4: a user image runs only by digest. Returns (reference,
    digest) or raises :class:`ImagePullFailed` -- before any daemon call."""
    reference, sep, digest = image.partition("@")
    if not sep or not is_image_reference(reference) or not is_image_digest(digest):
        raise ImagePullFailed(f"refusing to launch a user image not pinned by digest: {image!r}")
    return reference, digest


def _check_env_sizes(spec: RunSpec) -> None:
    """#228: one env string over the OS limit fails the container's exec at
    start; say so up front, as the run's own error."""
    for key, value in spec.env.items():
        if len(f"{key}={value}".encode()) >= MAX_ENV_STRING_BYTES:
            if key == CODE_ENV_VAR:
                raise RunRejected("the process code is larger than the platform can pass to a run")
            raise RunRejected(
                f"environment variable {key} is larger than the operating system allows "
                "for one variable (about 128 KB)"
            )


def assert_safe_docker_host(docker_host: str) -> None:
    """Startup self-check (spec §14 risk list): refuse a raw-socket
    ``DOCKER_HOST``.

    Handing the pipeline the daemon socket directly would give any code path
    in the worker unrestricted control of the host's Docker — the exact
    exposure the socket proxy exists to remove. Failing loudly at startup is
    the point: a deployment that mounts the socket "just for now" must not
    quietly work.
    """
    scheme = urlparse(docker_host).scheme
    if scheme in ("unix", "npipe", ""):
        raise UnsafeDockerHost(
            f"DOCKER_HOST={docker_host!r} is a raw daemon socket. Point it at "
            "the least-privilege socket proxy (tcp://docker-socket-proxy:2375) "
            "— ADR 0013 requires the proxy to be the only client of the socket."
        )
    if scheme not in ("tcp", "http"):
        raise UnsafeDockerHost(
            f"DOCKER_HOST={docker_host!r} has an unsupported scheme {scheme!r}"
        )


@dataclass
class DockerExecutor(Executor):
    """One container per run, limits at create time, always reaped."""

    docker_host: str
    name: str = "docker"
    #: Per-request HTTP timeout. Deliberately NOT the run budget: nothing
    #: blocks on a run (K-4), so a hung daemon surfaces promptly.
    request_timeout_seconds: int = 30
    #: K-4 A5: `submit` returns after `POST /start` succeeded, so the
    #: container is running (or already exited) — never queued for capacity.
    submitted_phase = "running"
    #: A pull streams progress, so this bounds each socket read, not the
    #: whole pull. Generous: a first pull of a large user image is slow.
    pull_timeout_seconds: int = 900
    #: K-3: the daemon's `GET /info` answer (Runtimes, NCPU), cached for the
    #: executor's life once it succeeds (None = not asked, or it failed).
    _info: dict | None = field(default=None, init=False, repr=False)
    #: K-4 test seam: "now" for the on-read deadline.
    clock: Callable[[], dt.datetime] = field(
        default=lambda: dt.datetime.now(dt.UTC), repr=False
    )

    def __post_init__(self) -> None:
        assert_safe_docker_host(self.docker_host)
        parsed = urlparse(self.docker_host)
        # tcp:// is docker's spelling of what is plain HTTP on the wire.
        self._base = f"http://{parsed.netloc}/{API_VERSION}"

    def claim_capacities(self, profiles: HardwareProfileSet) -> dict[str, int | None]:
        """The daemon has no scheduler: the claim admits Docker runs against
        the profiles' ``docker.capacity`` (K-3; K-10 plan D2)."""
        return docker_capacities(profiles)

    # -- Engine API plumbing ------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict | None = None,
        timeout: int | None = None,
        raw: bool = False,
        headers: dict[str, str] | None = None,
    ) -> bytes | dict | list:
        url = f"{self._base}{path}"
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(
                request, timeout=timeout or self.request_timeout_seconds
            ) as response:
                payload = response.read()
        except urllib.error.HTTPError as err:
            detail = err.read().decode("utf-8", "replace")[:500]
            raise EngineHTTPError(
                f"docker {method} {path} failed: {err.code} {detail}",
                status=err.code,
                detail=detail,
            ) from err
        except (urllib.error.URLError, OSError) as err:
            raise ExecutorUnavailable(
                f"docker {method} {path} unreachable at {self.docker_host}: {err}"
            ) from err
        if raw:
            return payload
        return json.loads(payload) if payload else {}

    def _ensure_image(self, image: str, auth: RegistryAuth | None) -> None:
        """Spec §8.4: a user image runs only by digest, pulled if absent.

        The inspect is by the pinned name, so "present" means THIS digest is
        on the daemon; a tag of the same repository is irrelevant.
        """
        reference, digest = _pinned(image)
        try:
            self._request("GET", f"/images/{urllib.parse.quote(image, safe='/:@')}/json")
            return
        except EngineHTTPError as err:
            if err.status == 404:
                pass
            elif err.status in (400, 422):
                # The daemon answered with something other than "not found"
                # or an infrastructure fault -- a malformed reference or
                # digest it refuses to even look up. That is the image's
                # problem, not the daemon's, so it spends a pull attempt
                # like any other ImagePullFailed rather than requeuing
                # forever as an outage.
                raise ImagePullFailed(
                    f"inspecting {image!r} failed: {err.status} {err.detail}"
                ) from err
            else:
                raise
        query = urllib.parse.urlencode({"fromImage": reference, "tag": digest})
        headers = {"X-Registry-Auth": encode_registry_auth(auth)} if auth is not None else None
        try:
            payload = self._request(
                "POST",
                f"/images/create?{query}",
                headers=headers,
                timeout=self.pull_timeout_seconds,
                raw=True,
            )
        except EngineHTTPError as err:
            raise ImagePullFailed(
                f"pulling {reference}@{digest} failed: {err.status} {err.detail}"
            ) from err
        assert isinstance(payload, bytes)
        error = _pull_stream_error(payload)
        if error:
            raise ImagePullFailed(f"pulling {reference}@{digest} failed: {error}")

    def _daemon_info(self) -> dict:
        """`GET /info` once per executor (the socket proxy allows it with
        INFO=1, read-only). A failure raises :class:`ExecutorUnavailable`
        (:class:`EngineHTTPError` when the proxy or daemon answered) and is not
        cached, so the next launch asks again."""
        if self._info is None:
            info = self._request("GET", "/info")
            self._info = info if isinstance(info, dict) else {}
        return self._info

    def gpu_runtime_available(self) -> bool:
        """Does this daemon expose an NVIDIA container runtime? Docker Desktop
        on macOS never does; a Linux host with the NVIDIA container toolkit
        does."""
        runtimes = self._daemon_info().get("Runtimes")
        return isinstance(runtimes, dict) and "nvidia" in runtimes

    @staticmethod
    def _profile_id(spec: RunSpec) -> str:
        return spec.profile.id if spec.profile is not None else "unknown"

    def _device_requests(self, spec: RunSpec) -> list[dict]:
        """K-3 (spec §8): the profile's GPU device requests with ``Count`` set
        to the run's ``gpu_count``, or :class:`HardwareUnavailable` when this
        host (or the profile's docker block) cannot honour them — before any
        image is pulled or container created."""
        profile_id = self._profile_id(spec)
        requests = docker_backend(spec.profile).device_requests if spec.profile else ()
        if not requests:
            raise HardwareUnavailable(
                f"profile {profile_id!r} asks for GPUs but has no "
                "backend.docker.device_requests for this Docker host"
            )
        try:
            available = self.gpu_runtime_available()
        except EngineHTTPError as err:
            if err.status != 403:
                raise
            # The proxy refuses /info: this deployment never enabled INFO=1,
            # so it cannot check for (or, by design, run) GPU work. Waiting
            # does not change a proxy setting.
            raise HardwareUnavailable(
                f"profile {profile_id!r} needs GPUs, and the Docker socket proxy "
                "refuses GET /info (INFO=1), so this host cannot be checked for "
                "an NVIDIA runtime"
            ) from err
        if not available:
            raise HardwareUnavailable(
                f"profile {profile_id!r} needs an NVIDIA container runtime "
                "this Docker host does not expose"
            )
        return [{**request, "Count": spec.gpu_count} for request in requests]

    def _check_cpus(self, spec: RunSpec) -> None:
        """K-3: a run asking for more CPUs than the daemon has dies naming its
        profile, before a pull or a container. Best effort: when /info cannot
        be read the check is skipped, and the daemon's own "Range of CPUs"
        refusal on create is the fallback."""
        try:
            ncpu = self._daemon_info().get("NCPU")
        except ExecutorUnavailable:
            return
        if isinstance(ncpu, int) and not isinstance(ncpu, bool) and ncpu > 0 and spec.cpu > ncpu:
            raise HardwareUnavailable(
                f"profile {self._profile_id(spec)!r} asks for {spec.cpu:g} CPUs, "
                f"more than this Docker host has ({ncpu})"
            )

    def _hardware_refusal(self, spec: RunSpec, err: EngineHTTPError) -> HardwareUnavailable | None:
        """The daemon's own refusals of the profile's hardware, on create or
        start: too many CPUs, or a device driver it does not have."""
        detail = err.detail.lower()
        if err.status == 400 and _CPU_RANGE in detail:
            return HardwareUnavailable(
                f"profile {self._profile_id(spec)!r} asks for {spec.cpu:g} CPUs, more than "
                f"this Docker host has: {err.detail}"
            )
        if _NO_DEVICE_DRIVER in detail:
            return HardwareUnavailable(
                f"profile {self._profile_id(spec)!r} needs a device driver this Docker "
                f"host does not have: {err.detail}"
            )
        return None

    # -- Executor -----------------------------------------------------------

    def submit(self, spec: RunSpec) -> RunHandle:
        # K-3 (spec §8): GPUs are device requests, and only on a host that
        # can honour them -- otherwise the run dies here, before a pull or a
        # container, naming the profile. No GPU asked, no probe.
        if spec.user_image:
            _pinned(spec.image)  # an unpinned image is refused before any daemon call
        _check_env_sizes(spec)
        cpu_capped = spec.kind == "process" and not spec.cpu_exempt
        if cpu_capped:
            self._check_cpus(spec)
        device_requests = self._device_requests(spec) if spec.gpu_count > 0 else None
        if spec.user_image:
            self._ensure_image(spec.image, spec.registry_auth)
        labels = {
            RUN_ID_LABEL: spec.run_id,
            RUN_KIND_LABEL: spec.kind,
            TIMEOUT_LABEL: str(spec.timeout_seconds),
            MEMORY_LABEL: str(spec.memory_mb),
        }
        if spec.kind == "image_scan":
            labels[IMAGE_ID_LABEL] = spec.process_id
        else:
            labels[PROCESS_ID_LABEL] = spec.process_id
        config = {
            "Image": spec.image,
            # Engine wants KEY=VALUE strings. `spec.env` is the COMPLETE
            # environment (ADR 0013) — nothing is inherited from the worker.
            "Env": [f"{k}={v}" for k, v in spec.env.items()],
            "HostConfig": {
                "Memory": spec.memory_mb * 1024 * 1024,
                # A run is batch work: no restart policy, ever. Restarting
                # user code that crashed would re-run side effects the ledger
                # already recorded as failed.
                "RestartPolicy": {"Name": "no"},
                # Explicit, always — see the module docstring.
                "NetworkMode": spec.network or "none",
                # AutoRemove is deliberately OFF: we need to read the exit
                # code and the logs AFTER exit, and ADR 0013 does not trust
                # the daemon to reap for us. `reap` is the contract.
                "AutoRemove": False,
                # Defence in depth against a container that escalates inside
                # its own namespace; costs nothing for our own image.
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges"],
                "LogConfig": {**LOG_CONFIG, "Config": dict(LOG_CONFIG["Config"])},
                "PidsLimit": PIDS_LIMIT,
            },
            # Named so an operator looking at `docker ps` can tell what a
            # stray container was, and so the reap sweep can find orphans.
            "Labels": labels,
        }
        if cpu_capped:
            # K-3: the profile's cpu becomes a limit, like memory. A scan is
            # sized by the image policy, not a profile, and an extractor run
            # on the default profile is ingest work (K-3 ruling), so both stay
            # uncapped.
            config["HostConfig"]["NanoCpus"] = round(spec.cpu * 1_000_000_000)
        if device_requests:
            config["HostConfig"]["DeviceRequests"] = device_requests
        if spec.user_image:
            # Spec §3.2: the platform's hardening, not the image's. The forced
            # uid has no home, so /tmp is its one writable directory.
            config["User"] = USER_IMAGE_USER
            config["HostConfig"]["Tmpfs"] = {
                "/tmp": f"rw,nosuid,nodev,size={spec.memory_mb}m"
            }
        else:
            # #222, as the pod does (kubernetes_manifests.build_job): a
            # platform image runs on a read-only root whose only writable
            # paths are /tmp and the image's workdir, each sized by
            # memory_mb. `exec` because an emptyDir is not noexec either, and
            # Docker's tmpfs default is. A user image keeps a writable root
            # (docs/processes.md: its own VOLUMEs and scratch space).
            scratch = f"rw,exec,nosuid,nodev,size={spec.memory_mb}m"
            tmpfs = {"/tmp": scratch}
            workdir = PLATFORM_WORKDIRS.get(spec.kind)
            if workdir:
                tmpfs[workdir] = scratch
            config["HostConfig"]["ReadonlyRootfs"] = True
            config["HostConfig"]["Tmpfs"] = tmpfs
        if spec.entrypoint:
            config["Entrypoint"] = list(spec.entrypoint)
        if spec.cmd:
            config["Cmd"] = list(spec.cmd)

        name = f"{_CONTAINER_NAME_PREFIX.get(spec.kind, 'stac-run-')}{spec.run_id}"
        try:
            created = self._request(
                "POST",
                f"/containers/create?name={urllib.parse.quote(name)}",
                body=config,
            )
        except EngineHTTPError as err:
            # #108: create does not pull, so an absent image is a 404 the
            # daemon words "No such image". That is the deployment's fault,
            # and retrying will not build it -- a per-run outcome. Every
            # other 404 (a missing network) stays an outage.
            if err.status == 404 and _NO_SUCH_IMAGE in err.detail.lower():
                raise ImageMissing(_image_missing_message(spec)) from err
            # K-3: the host cannot provide what the profile promises (too
            # many CPUs, a missing GPU driver); retrying will not change that.
            refusal = self._hardware_refusal(spec, err)
            if refusal is not None:
                raise refusal from err
            self._remove_possible_leftover(name, err)
            classified = classify_refusal(err, phase="create")
            if classified is not None:
                logger.warning(
                    "docker refused a run's create",
                    extra={"run_id": spec.run_id, "status": err.status, "detail": err.detail,
                           "classified": type(classified).__name__},
                )
                raise classified from err
            raise
        except ExecutorUnavailable as err:
            self._remove_possible_leftover(name, err)
            raise
        container_id = created.get("Id") if isinstance(created, dict) else None
        if not container_id:
            raise ExecutorUnavailable(f"docker create returned no Id: {created!r}")

        try:
            self._request("POST", f"/containers/{container_id}/start")
        except ExecutorError as err:
            # A created-but-unstarted container is exactly the orphan `reap`
            # exists for; leaving it behind would leak a container per failed
            # start -- whatever the class of the failure (#228).
            self.reap(RunHandle(id=container_id, backend=self.name))
            if not isinstance(err, EngineHTTPError):
                raise
            # Some daemons accept DeviceRequests on create and refuse the
            # driver on start (K-3).
            refusal = self._hardware_refusal(spec, err)
            if refusal is not None:
                raise refusal from err
            classified = classify_refusal(err, phase="start")
            if classified is not None:
                logger.warning(
                    "docker refused a run's start",
                    extra={"run_id": spec.run_id, "status": err.status, "detail": err.detail,
                           "classified": type(classified).__name__},
                )
                raise classified from err
            raise
        return RunHandle(id=container_id, backend=self.name)

    def _remove_possible_leftover(self, name: str, err: ExecutorUnavailable) -> None:
        """A create that timed out or answered 5xx may have made the
        container before the answer was lost. Its name is the run's alone, so
        remove it best-effort; otherwise the next attempt meets a 409."""
        if isinstance(err, EngineHTTPError) and err.status < 500:
            return  # a definite refusal: nothing was created
        with contextlib.suppress(ExecutorUnavailable):
            self._request("DELETE", f"/containers/{urllib.parse.quote(name)}?force=1&v=1")

    def status(self, handle: RunHandle) -> RunState:
        """K-4: one inspect. A 404 is ``lost`` (the daemon affirms it is
        gone); any other failure is :class:`ExecutorUnavailable`. A running
        container past ``StartedAt + timeout`` is killed here (R10)."""
        try:
            info = self._request("GET", f"/containers/{handle.id}/json")
        except EngineHTTPError as err:
            if err.status == 404:
                return RunState(
                    "lost", detail="its container is gone (removed outside the pipeline)"
                )
            raise
        if not isinstance(info, dict):
            raise ExecutorUnavailable(f"docker inspect returned {type(info).__name__}")
        state = info.get("State") or {}
        labels = (info.get("Config") or {}).get("Labels") or {}
        timeout = _int_label(labels.get(TIMEOUT_LABEL))
        started = _docker_time(state.get("StartedAt"))
        docker_status = str(state.get("Status") or "")
        if docker_status == "created":
            return RunState("starting")
        if docker_status in ("running", "paused", "restarting"):
            if timeout is not None and started is not None and (
                self.clock() - started
            ).total_seconds() >= timeout:
                # The deadline, enforced on read: kill, then report the verdict.
                with contextlib.suppress(EngineHTTPError):
                    self._request("POST", f"/containers/{handle.id}/kill")
                return RunState(
                    "exited", exit=ExitStatus(SIGKILL_EXIT_CODE, timed_out=True),
                    finished_at=self.clock(),
                )
            return RunState("running")
        # exited / dead / removing: a verdict.
        code = int(state.get("ExitCode") or 0)
        finished = _docker_time(state.get("FinishedAt"))
        timed_out = bool(
            code != 0 and timeout is not None and started is not None and finished is not None
            and (finished - started).total_seconds() >= timeout
        )
        error = None
        if state.get("OOMKilled"):
            error = oom_error(_int_label(labels.get(MEMORY_LABEL)))
        elif state.get("Error"):
            error = str(state["Error"])[:500]
        return RunState(
            "exited", exit=ExitStatus(code, timed_out=timed_out, error=error),
            finished_at=finished,
        )

    def cancel(self, handle: RunHandle) -> None:
        """K-4: SIGTERM, SIGKILL after the grace; the container is kept for
        ``logs`` and ``reap``. 304 (already stopped) and 404 are success."""
        try:
            self._request(
                "POST",
                f"/containers/{handle.id}/stop?t={STOP_GRACE_SECONDS}",
                timeout=self.request_timeout_seconds + STOP_GRACE_SECONDS,
            )
        except EngineHTTPError as err:
            if err.status not in (304, 404):
                raise

    async def watch(self) -> AsyncIterator[RunEvent]:
        """K-4: the Engine's ``/events`` stream, filtered to our run-id label,
        over a plain asyncio connection to the socket proxy (EVENTS=1).
        Yields :data:`RESYNC` once the stream is open, then one wake-up per
        event. No ``since`` bookkeeping: every (re)connect resyncs instead.
        A refused or dropped stream raises :class:`ExecutorUnavailable`."""
        parsed = urlparse(self.docker_host)
        host, port = parsed.hostname or "localhost", parsed.port or 2375
        path = (
            f"/{API_VERSION}/events?filters="
            f"{urllib.parse.quote(json.dumps(EVENT_FILTERS, separators=(',', ':')))}"
        )
        try:
            reader, writer = await asyncio.open_connection(host, port)
        except OSError as err:
            raise ExecutorUnavailable(f"docker GET /events unreachable: {err}") from err
        try:
            writer.write(
                f"GET {path} HTTP/1.1\r\nHost: docker\r\nAccept: application/json\r\n"
                "Connection: close\r\n\r\n".encode("ascii")
            )
            await writer.drain()
            try:
                status, headers = await read_http_head(reader)
            except (HttpStreamError, OSError) as err:
                raise ExecutorUnavailable(f"docker GET /events failed: {err}") from err
            if status != 200:
                raise ExecutorUnavailable(f"docker GET /events failed: {status}")
            yield RESYNC
            try:
                async for line in iter_body_lines(reader, chunked=is_chunked(headers)):
                    try:
                        event = _parse_event(json.loads(line))
                    except ValueError:
                        continue
                    if event is not None:
                        yield event
            except (HttpStreamError, OSError, asyncio.IncompleteReadError) as err:
                raise ExecutorUnavailable(f"docker /events stream broke: {err}") from err
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    def logs(self, handle: RunHandle, max_bytes: int) -> bytes:
        """The first ``max_bytes`` of the run's combined output, plus ONE more
        byte when there was more (so ``logs.cap`` can mark the truncation).

        #222: the stream is read in :data:`LOG_READ_CHUNK` pieces through an
        incremental demultiplexer and the connection is closed once enough
        arrived, so a log of any size costs O(max_bytes) memory. Not
        ``tail=``: that counts lines, bounds nothing about bytes, and would
        change which end of the log is kept (the head, as ``cap`` and
        docs/processes.md have it). The log driver's rotation
        (:data:`LOG_CONFIG`) bounds what exists on the host."""
        want = max(max_bytes, 0) + 1
        out = bytearray()
        demux = _LogDemultiplexer()
        path = f"/containers/{handle.id}/logs?stdout=1&stderr=1&timestamps=0"
        try:
            with self._open_stream(path) as stream:
                try:
                    while len(out) < want:
                        chunk = stream.read(LOG_READ_CHUNK)
                        if not chunk:
                            break
                        out += demux.feed(chunk)
                except (OSError, http.client.HTTPException) as err:
                    # Mid-log: keep what arrived, the verdict is already known.
                    logger.warning(
                        "process run logs cut short",
                        extra={"run": handle.id, "error": str(err)},
                    )
        except ExecutorUnavailable as err:
            # Losing the log must never lose the run's VERDICT — the exit
            # status is already known by the time this is called.
            logger.warning(
                "process run logs unavailable",
                extra={"run": handle.id, "error": str(err)},
            )
            return b""
        return bytes(out[:want])

    @contextlib.contextmanager
    def _open_stream(self, path: str, *, timeout: int | None = None) -> Iterator:
        """GET ``path`` and yield the response for incremental ``read(n)``s
        (urllib decodes chunked transfer for us); closing it on exit hangs up
        on a daemon still sending. Same error mapping as ``_request``."""
        request = urllib.request.Request(f"{self._base}{path}", method="GET")
        try:
            response = urllib.request.urlopen(
                request, timeout=timeout or self.request_timeout_seconds
            )
        except urllib.error.HTTPError as err:
            detail = err.read().decode("utf-8", "replace")[:500]
            raise EngineHTTPError(
                f"docker GET {path} failed: {err.code} {detail}",
                status=err.code,
                detail=detail,
            ) from err
        except (urllib.error.URLError, OSError) as err:
            raise ExecutorUnavailable(
                f"docker GET {path} unreachable at {self.docker_host}: {err}"
            ) from err
        with response:
            yield response

    def reap(self, handle: RunHandle) -> None:
        # An already-exited container is the common case, not a failure.
        with contextlib.suppress(ExecutorUnavailable):
            self._request("POST", f"/containers/{handle.id}/kill")
        try:
            self._request("DELETE", f"/containers/{handle.id}?force=1&v=1")
        except ExecutorUnavailable as err:
            # Idempotent by contract: an already-gone container is success.
            logger.warning(
                "process run reap failed",
                extra={"run": handle.id, "error": str(err)},
            )


    def list_launched(self) -> list[LaunchedRun]:
        # `all=1` because an EXITED container is the orphan we are hunting;
        # the default listing shows only running ones and would miss every
        # container a worker died before removing.
        filters = urllib.parse.quote(json.dumps({"label": [RUN_ID_LABEL]}))
        payload = self._request("GET", f"/containers/json?all=1&filters={filters}")
        entries: list[LaunchedRun] = []
        for entry in payload if isinstance(payload, list) else []:
            run_id = (entry.get("Labels") or {}).get(RUN_ID_LABEL)
            container_id = entry.get("Id")
            # The daemon filtered for us, but a container without OUR label is
            # somebody else's workload and must never be reaped on our say-so.
            if not run_id or not container_id:
                continue
            created = entry.get("Created")
            labels = entry.get("Labels") or {}
            entries.append(
                LaunchedRun(
                    handle=RunHandle(id=container_id, backend=self.name),
                    run_id=run_id,
                    created_at=(
                        dt.datetime.fromtimestamp(created, dt.UTC)
                        if isinstance(created, int | float)
                        else None
                    ),
                    kind=labels.get(RUN_KIND_LABEL) or "process",
                )
            )
        return entries


def _parse_event(obj: object) -> RunEvent | None:
    """One Engine event -> a wake-up for its run, or None for anything that
    is not a container event of ours. Carries identity only (R1)."""
    if not isinstance(obj, dict) or obj.get("Type") != "container":
        return None
    actor = obj.get("Actor")
    if not isinstance(actor, dict):
        return None
    attributes = actor.get("Attributes")
    if not isinstance(attributes, dict):
        return None
    run_id = attributes.get(RUN_ID_LABEL)
    if not isinstance(run_id, str) or not run_id:
        return None
    kind = attributes.get(RUN_KIND_LABEL)
    return RunEvent(
        run_id=run_id,
        handle_id=actor.get("ID") if isinstance(actor.get("ID"), str) else None,
        kind=kind if isinstance(kind, str) and kind else "process",
    )


def _int_label(raw: object) -> int | None:
    try:
        value = int(str(raw))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _docker_time(raw: object) -> dt.datetime | None:
    """RFC 3339 with up to nanoseconds; Docker's zero time is "never"."""
    if not isinstance(raw, str) or not raw or raw.startswith("0001-01-01"):
        return None
    text = raw.replace("Z", "+00:00")
    main, dot, rest = text.partition(".")
    if dot:
        digits = "".join(ch for ch in rest if ch.isdigit())
        tz = rest[len(digits):]
        text = f"{main}.{digits[:6].ljust(6, '0')}{tz}"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)


class _LogDemultiplexer:
    """Strip Docker's 8-byte stream framing from a non-TTY log stream,
    incrementally: feed it whatever the socket returns, get payload back.

    Without a TTY the daemon frames each chunk as
    ``[stream_byte, 0,0,0, big-endian length]`` + payload; a frame may
    straddle reads. Handing those headers to an operator as "the log" would
    put binary noise in every line, while a stream that is not framed (TTY
    mode) must not be mangled: a header whose first byte is not a stream id
    (0, 1, 2) switches to pass-through for the rest of the stream.
    """

    def __init__(self) -> None:
        self._header = bytearray()
        self._remaining = 0
        self._raw = False

    def feed(self, data: bytes) -> bytes:
        if self._raw:
            return data
        out = bytearray()
        offset = 0
        while offset < len(data):
            if self._remaining:
                take = min(self._remaining, len(data) - offset)
                out += data[offset : offset + take]
                offset += take
                self._remaining -= take
                continue
            need = 8 - len(self._header)
            self._header += data[offset : offset + need]
            offset += min(need, len(data) - offset)
            if self._header and self._header[0] not in (0, 1, 2):
                self._raw = True
                out += self._header + data[offset:]
                self._header.clear()
                return bytes(out)
            if len(self._header) == 8:
                self._remaining = int.from_bytes(self._header[4:8], "big")
                self._header.clear()
        return bytes(out)


def encode_code(code: str) -> str:
    """Base64 the revision's source for the entrypoint to decode (see the
    module docstring on why the code travels in the environment)."""
    return base64.b64encode(code.encode("utf-8")).decode("ascii")
