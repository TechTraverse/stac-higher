"""Assemble and run one process run (spec §4/§5, ADR 0013).

This is the module that turns "a revision" into "a container that ran", and
it is where the ADR 0013 invariants are actually made true:

- The run's environment is BUILT here, from scratch. It contains the
  revision's resolved env, the run-scoped storage credentials, and the code —
  and nothing else. There is no path by which the worker's own environment
  reaches the container.
- Credentials are minted BEFORE submit and their failure aborts the run, so
  there is no window where a container exists without a bounded credential.
- Since K-4 nothing here waits: ``submit_run`` returns the handle and the
  Reconciler (``process/reconcile.py``) collects the verdict, the log
  (``collect_run_log``) and reaps after the verdict commits.

The ledger is the runner's and the Reconciler's: this module does not write
``process_runs``. Keeping the two apart is what lets the run path be tested
without a database and the ledger be tested without Docker.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from pipeline.config import Settings
from pipeline.images.policy import ImagePolicy, ImagePolicyError, load_image_policy
from pipeline.images.registry_auth import RegistryCredentialGone, resolve_registry_auth
from pipeline.images.repo import ImageRow, ImagesRepo
from pipeline.images.status import LAUNCH_STATUSES
from pipeline.process.config import NETWORK_LEVELS, USER_IMAGE_KINDS, EnvEntry, ProcessRuntime
from pipeline.process.credentials import RunCredentials, mint_run_credentials
from pipeline.process.docker_executor import CODE_ENV_VAR, encode_code
from pipeline.process.executor import Executor, RegistryAuth, RunHandle, RunRejected, RunSpec
from pipeline.process.hardware import (
    HardwareProfile,
    HardwareProfileError,
    HardwareProfileSet,
    check_hardware_bounds,
)
from pipeline.process.logs import store_run_log
from pipeline.process.runner_source import (
    BOOTSTRAP_ENTRYPOINT,
    RUNNER_ENV_VAR,
    runner_source_b64,
)

logger = logging.getLogger(__name__)

#: #228: the most inline code a run can carry, in UTF-8 bytes. The code
#: travels base64-encoded (x4/3 = 120,000) in one environment string, which
#: Linux caps at 131,072 bytes; the rest is headroom for the name and
#: padding. The app refuses a larger revision at deploy
#: (tests/contract-fixtures/process-code-limit.json); this catches revisions
#: stored before the cap existed.
MAX_CODE_BYTES = 90_000


class SecretResolutionError(Exception):
    """A ``secret_ref`` env entry could not be resolved — the run must not
    start, because user code would otherwise silently see an unset variable
    where a credential was intended."""


class NetworkCapExceeded(Exception):
    """The revision asks for more network than this deployment permits —
    configuration, so the run dies rather than retries."""


class RuntimeImageUnavailable(Exception):
    """The revision's ``runtime_image`` alias names a platform image this
    deployment has not configured — configuration, so the run dies naming
    the alias and the variable rather than launching on the wrong image."""


class ImageUnusable(Exception):
    """A revision on a user-supplied image (kinds 2-3) that must not launch
    (spec §8.4, ADR 0021). The message starts with the gate reason
    (``image_not_approved`` | ``image_digest_mismatch`` | ``image_stale`` |
    ``image_group_mismatch``), the app's deploy-gate vocabulary, and lands in
    ``process_runs.error``. The run dies; it never falls back to another
    image."""


class ImagePolicyUnavailable(Exception):
    """A kind 2/3 run needs the policy's scan window and the policy cannot be
    read: the deployment's fault, so the run is requeued, not killed."""


@dataclass(frozen=True)
class ResolvedImage:
    """What a run launches on. A platform alias resolves to a platform image;
    a user image to ``{reference}@{digest}``, never a tag (spec §8.4)."""

    image: str
    user_image: bool = False
    registry_auth: RegistryAuth | None = None


def check_user_image_launchable(
    runtime: ProcessRuntime,
    row: ImageRow | None,
    *,
    scan_window_days: int,
    now: dt.datetime,
) -> None:
    """Spec §8.4, the launch-time half of the dual enforcement (the app's
    deploy gate is the other). Same order as the gate: exists -> status ->
    reference/digest -> fresh. ``flagged`` launches (spec decision 4);
    staleness blocks even an exception (spec §4.3). An expired admin
    exception does NOT block a launch: spec §4.3 and decision 4 only make
    staleness launch-blocking, and the exception's own expiry is the app's
    deploy-gate concern (and, once C-4 lands, the daily re-evaluation tick's
    -- record_rescan leaves ``exception_expires_at`` set on an image that
    later re-passes, so treating a merely-past expiry as unlaunchable here
    would kill runs of an image whose rescan already came back clean)."""
    pinned = f"{runtime.image_reference}@{runtime.image_digest}"
    if row is None:
        raise ImageUnusable(
            f"image_not_approved: image {runtime.image_id} ({pinned}) is not in the registry"
        )
    if row.status not in LAUNCH_STATUSES:
        raise ImageUnusable(
            f"image_not_approved: {pinned} is {row.status}; a run launches only on an "
            "approved or flagged image"
        )
    if row.reference != runtime.image_reference or row.digest != runtime.image_digest:
        raise ImageUnusable(
            f"image_digest_mismatch: registry row {row.id} is {row.reference}@{row.digest}, "
            f"the revision pinned {pinned}"
        )
    cutoff = now - dt.timedelta(days=scan_window_days)
    if row.last_scanned_at is None or row.last_scanned_at < cutoff:
        when = row.last_scanned_at.isoformat() if row.last_scanned_at else "never"
        raise ImageUnusable(
            f"image_stale: {pinned} was last scanned {when}; the policy's scan window is "
            f"{scan_window_days} days (ADR 0021)"
        )


async def resolve_run_image(
    runtime: ProcessRuntime,
    settings: Settings,
    *,
    repo: ImagesRepo | None,
    policy: ImagePolicy | None,
    master_key: bytes | None,
    now: dt.datetime,
) -> ResolvedImage:
    """Spec §8.4: kind 1 -> the platform alias (unchanged); kinds 2-3 -> the
    ``container_images`` row re-checked at launch, then the pinned digest and
    its pull credential. The pull itself is the executor's (``user_image``).

    Raises :class:`RuntimeImageUnavailable` / :class:`ImageUnusable` (the run
    dies), :class:`ImagePolicyUnavailable` or
    ``registry_auth.RegistryAuthUnavailable`` (infrastructure: requeue).
    """
    if runtime.kind not in USER_IMAGE_KINDS:
        return ResolvedImage(image=resolve_runtime_image(runtime, settings))
    if repo is None:
        raise ImageUnusable(
            "image_not_approved: this worker has no image registry to check a user image against"
        )
    if policy is None:
        try:
            policy = load_image_policy()
        except ImagePolicyError as err:
            raise ImagePolicyUnavailable(str(err)) from err
    row = await repo.get_image(runtime.image_id or "")
    check_user_image_launchable(runtime, row, scan_window_days=policy.scan_window_days, now=now)
    if row is None:
        # check_user_image_launchable raises on a None row (the
        # row-not-found path) before returning here -- this is a defensive
        # backstop, not a reachable branch in normal operation, but it must
        # be an explicit raise: a bare `assert` is stripped under `python
        # -O`, which would otherwise crash on `row.reference` below with an
        # AttributeError instead of the controlled `image_not_approved`
        # path (final-review fix wave item 7).
        raise ImageUnusable(
            f"image_not_approved: image {runtime.image_id} "
            f"({runtime.image_reference}@{runtime.image_digest}) is not in the registry"
        )
    try:
        auth = await resolve_registry_auth(row, repo=repo, settings=settings, master_key=master_key)
    except RegistryCredentialGone as err:
        raise ImageUnusable(f"image_group_mismatch: {err}") from err
    return ResolvedImage(
        image=f"{row.reference}@{row.digest}", user_image=True, registry_auth=auth
    )


class HardwareProfileRejected(Exception):
    """The revision's hardware block names a profile this deployment lacks or
    numbers outside its bounds — configuration, so the run dies naming the
    bound rather than launching on hardware the operator never saw."""


def check_hardware_bounds_for(
    runtime: ProcessRuntime, profiles: HardwareProfileSet
) -> HardwareProfile:
    """K-1 spec §4: the launch-time half of the dual enforcement — the app's
    write gate ran the same check with the same messages."""
    try:
        return check_hardware_bounds(
            profiles=profiles,
            profile_id=runtime.hardware_profile,
            cpu=runtime.hardware_cpu,
            gpu_count=runtime.hardware_gpu_count,
            memory_mb=runtime.memory_mb,
        )
    except HardwareProfileError as err:
        raise HardwareProfileRejected(str(err)) from err


def resolve_runtime_image(runtime: ProcessRuntime, settings: Settings) -> str:
    """X-queue spec §8: the alias → image reference, through settings.

    ``default`` is ``PROCESS_RUNTIME_IMAGE``; ``stactools`` is
    ``PROCESS_RUNTIME_IMAGE_STACTOOLS``, which a deployment sets EMPTY to say
    it ships no such image. An alias outside ``RUNTIME_IMAGE_ALIASES`` never
    reaches here — the reader refuses it, and the run dies as an unusable
    revision — so the branch below is exhaustive by construction.
    """
    if runtime.kind in USER_IMAGE_KINDS:
        # Defence in depth: kinds 2-3 resolve through resolve_run_image, never an alias.
        raise RuntimeImageUnavailable(
            f"{runtime.kind} revisions run their own image by digest, never a platform alias"
        )
    alias = runtime.runtime_image
    if alias == "default":
        image = settings.process_runtime_image
        variable = "PROCESS_RUNTIME_IMAGE"
    elif alias == "stactools":
        image = settings.process_runtime_image_stactools
        variable = "PROCESS_RUNTIME_IMAGE_STACTOOLS"
    else:  # pragma: no cover - refused by parse_process_runtime
        raise RuntimeImageUnavailable(f"unknown runtime_image alias {alias!r}")
    if not image:
        raise RuntimeImageUnavailable(
            f"revision requests runtime_image {alias!r} but this deployment has no "
            f"image for it ({variable} is empty)"
        )
    return image


def check_network_cap(runtime: ProcessRuntime, settings: Settings) -> None:
    """GOES spec §4: a revision above ``PROCESS_NETWORK_MAX`` never launches
    at a lower level silently — it fails, naming the level and the cap. The
    pipeline enforces this independently of the app's write gate."""
    if NETWORK_LEVELS.index(runtime.network_level) > NETWORK_LEVELS.index(
        settings.process_network_max
    ):
        raise NetworkCapExceeded(
            f"revision requests network level {runtime.network_level!r} but this "
            f"deployment allows at most {settings.process_network_max!r} (PROCESS_NETWORK_MAX)"
        )


def resolve_env(
    entries: tuple[EnvEntry, ...],
    resolve_secret,
) -> dict[str, str]:
    """Turn the §5.6 env envelope into concrete variables.

    ``resolve_secret(ref) -> str`` is injected rather than imported: secret
    material must decrypt only in the worker at job time (ROADMAP §5.2), and
    passing the resolver in keeps this module free of the master key entirely
    — it can be unit-tested with a stub that never touches crypto.
    """
    resolved: dict[str, str] = {}
    for entry in entries:
        if entry.secret_ref is not None:
            try:
                resolved[entry.name] = resolve_secret(entry.secret_ref)
            except Exception as err:  # all failures here are fatal by design
                # The REF is safe to name; the value never appears in a log.
                raise SecretResolutionError(
                    f"env {entry.name}: could not resolve secret_ref "
                    f"(connection {entry.secret_ref.connection_id}, "
                    f"key {entry.secret_ref.key}): {type(err).__name__}"
                ) from err
        else:
            resolved[entry.name] = entry.value or ""
    return resolved


def build_run_spec(
    settings: Settings,
    *,
    run_id: str,
    process_id: str,
    runtime: ProcessRuntime,
    code: str | None,
    env: dict[str, str],
    credentials: RunCredentials,
    extra_env: Mapping[str, str] | None = None,
    profile: HardwareProfile | None = None,
    priority: str = "triggered",
    image: ResolvedImage | None = None,
    cpu_exempt: bool = False,
) -> RunSpec:
    """The COMPLETE environment of a run, assembled in one place.

    Order matters: platform-controlled values are applied AFTER the revision's
    own env, so a revision cannot shadow its storage credentials, its code,
    its runner or the input pointers (``STAC_HIGHER_INPUT_*``, passed as
    ``extra_env`` -- GOES spec §3.1) by declaring variables with those names.
    ``image`` is what ``resolve_run_image`` returned; without it only a
    platform alias can resolve (kinds 2-3 raise).
    """
    if code is not None and len(code.encode("utf-8")) > MAX_CODE_BYTES:
        raise RunRejected(
            f"the process code is {len(code.encode('utf-8')):,} bytes; the maximum is "
            f"{MAX_CODE_BYTES:,}. Move the bulk (data, vendored libraries) into your image or "
            "the object store and deploy a smaller revision"
        )
    resolved = image or ResolvedImage(image=resolve_runtime_image(runtime, settings))
    run_env = dict(env)
    if resolved.user_image:
        # The forced uid 10001 has no passwd entry and so no home (spec §3.2);
        # /tmp is its one writable directory. The revision may set its own.
        run_env.setdefault("HOME", "/tmp")
    run_env.update(extra_env or {})  # platform-provided input pointers
    run_env.update(credentials.as_env())
    if code is not None:
        run_env[CODE_ENV_VAR] = encode_code(code)
    entrypoint: tuple[str, ...] = ()
    cmd: tuple[str, ...] = ()
    if runtime.kind == "inline_python_on_image":
        # Spec §3.1: our runner, by value, on the user's image.
        run_env[RUNNER_ENV_VAR] = runner_source_b64()
        entrypoint = BOOTSTRAP_ENTRYPOINT
    elif runtime.kind == "container" and runtime.command:
        # Spec §3: `command` overrides Cmd, never Entrypoint or User.
        cmd = runtime.command
    run_env["STAC_HIGHER_RUN_ID"] = run_id
    run_env["STAC_HIGHER_PROCESS_ID"] = process_id

    return RunSpec(
        run_id=run_id,
        process_id=process_id,
        image=resolved.image,
        env=run_env,
        cmd=cmd,
        memory_mb=runtime.memory_mb,
        timeout_seconds=runtime.timeout_seconds,
        # Every accepted network profile level is realised as the deployment's
        # process network today: levels above `isolated` are refused by
        # `check_network_cap` until the egress proxy (GOES spec §11) exists.
        network=settings.process_network,
        network_level=runtime.network_level,
        network_hosts=runtime.network_hosts,
        cpu=runtime.hardware_cpu,
        gpu_count=runtime.hardware_gpu_count,
        profile=profile,
        priority=priority,
        user_image=resolved.user_image,
        entrypoint=entrypoint,
        registry_auth=resolved.registry_auth,
        cpu_exempt=cpu_exempt,
    )


@dataclass(frozen=True)
class SubmittedHandle:
    """What :func:`submit_run` hands back: the backend's handle and when the
    run's credentials expire (``credentials_expire_at``, K-4)."""

    handle: RunHandle
    credentials_expire_at: dt.datetime | None
    credentials_prefix: str


def submit_run(
    executor: Executor,
    settings: Settings,
    *,
    run_id: str,
    process_id: str,
    runtime: ProcessRuntime,
    code: str | None,
    env_entries: tuple[EnvEntry, ...],
    resolve_secret,
    sts_client=None,
    read_prefixes: Sequence[str] = (),
    extra_env: Mapping[str, str] | None = None,
    profile: HardwareProfile | None = None,
    priority: str = "triggered",
    image: ResolvedImage | None = None,
    cpu_exempt: bool = False,
    now: dt.datetime | None = None,
) -> SubmittedHandle:
    """Mint credentials, build the spec, submit — and return (K-4, spec §5.3).

    Credentials are minted BEFORE submit and their failure aborts the run, so
    no container exists without a bounded credential; they last the profile's
    queue wait + timeout + grace. Nothing here waits on the run: the
    Reconciler collects it. ``read_prefixes`` are the source collections'
    canonical prefixes the session policy grants read on; ``extra_env`` is
    the input env (§3.1). Blocking: call through ``asyncio.to_thread``.
    """
    env = resolve_env(env_entries, resolve_secret)
    credentials = mint_run_credentials(
        settings,
        run_id,
        runtime.timeout_seconds,
        # K-4 (spec §5.4): the run may wait this long for capacity first.
        queue_wait_seconds=profile.max_queue_wait_seconds if profile else 0,
        sts_client=sts_client,
        read_prefixes=read_prefixes,
        now=now,
    )
    spec = build_run_spec(
        settings,
        run_id=run_id,
        process_id=process_id,
        runtime=runtime,
        code=code,
        env=env,
        credentials=credentials,
        extra_env=extra_env,
        profile=profile,
        priority=priority,
        image=image,
        cpu_exempt=cpu_exempt,
    )
    handle = executor.submit(spec)
    return SubmittedHandle(
        handle=handle,
        credentials_expire_at=credentials.expires_at,
        credentials_prefix=credentials.prefix,
    )


def read_run_log(executor: Executor, settings: Settings, *, handle: RunHandle) -> bytes:
    """The run's log from the backend, at most ``process_log_max_bytes`` (plus
    one byte, so the cap can tell it was truncated). Bounded in memory (#222)
    and touches no database state, so the reconciler calls it BEFORE it takes
    the run's row lock. Blocking: call through ``asyncio.to_thread``."""
    return executor.logs(handle, settings.process_log_max_bytes)


def store_collected_log(
    settings: Settings,
    storage_client,
    payload: bytes,
    *,
    process_id: str,
    run_id: str,
) -> str | None:
    """Write an already-read log at the run's deterministic key; the key, or
    None when it could not be stored. Idempotent (same key, same bytes).
    Blocking: call through ``asyncio.to_thread``."""
    return store_run_log(
        storage_client,
        settings.staging_bucket,
        process_id,
        run_id,
        payload,
        settings.process_log_max_bytes,
    )


def collect_run_log(
    executor: Executor,
    settings: Settings,
    storage_client,
    *,
    handle: RunHandle,
    process_id: str,
    run_id: str,
) -> str | None:
    """Read the run's log from the backend and store it at its deterministic
    key; the key, or None when it could not be stored. A lost log never loses
    the verdict (§9). Re-running it after a crash overwrites the same object
    with the same bytes. UNTRUSTED content: written to storage, never logged.
    Blocking: call through ``asyncio.to_thread``."""
    payload = read_run_log(executor, settings, handle=handle)
    return store_collected_log(
        settings, storage_client, payload, process_id=process_id, run_id=run_id
    )
