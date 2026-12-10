"""Process executor boundary (M5-B, ADR 0013).

These tests are about the INVARIANTS, not about Docker. The real
DockerExecutor's HTTP layer is stubbed; what is asserted is the security
posture the ADR requires: no raw socket, an explicit network, complete-and-
only-intended environment, enforced limits, and reaping on every path.
"""

from __future__ import annotations

import datetime as dt
import json

import pytest
from botocore.exceptions import ClientError

from pipeline.config import Settings
from pipeline.images.policy import load_image_policy
from pipeline.process.config import (
    NETWORK_LEVELS,
    EnvEntry,
    ProcessConfigError,
    ProcessRuntime,
    SecretRef,
    parse_process_runtime,
)
from pipeline.process.credentials import (
    CredentialBudgetExceeded,
    CredentialDurationRejected,
    RunCredentials,
    RunCredentialsError,
    arn_partition,
    mint_prefix_credentials,
    mint_run_credentials,
    session_policy,
)
from pipeline.process.docker_executor import (
    CODE_ENV_VAR,
    SIGKILL_EXIT_CODE,
    DockerExecutor,
    EngineHTTPError,
    UnsafeDockerHost,
    _LogDemultiplexer,
    assert_safe_docker_host,
    encode_code,
)
from pipeline.process.executor import (
    ExecutorUnavailable,
    ExitStatus,
    ImageMissing,
    RunHandle,
    RunRejected,
    RunSpec,
    RunStartFailed,
)
from pipeline.process.inputs import input_env
from pipeline.process.launch import (
    ImageUnusable,
    NetworkCapExceeded,
    RuntimeImageUnavailable,
    SecretResolutionError,
    build_run_spec,
    check_network_cap,
    collect_run_log,
    resolve_env,
    resolve_run_image,
    resolve_runtime_image,
    submit_run,
)
from pipeline.process.logs import TRUNCATION_MARKER, cap, store_run_log
from pipeline.process.memory_executor import MemoryExecutor, exited
from pipeline.storage.keys import (
    InvalidKeySegment,
    run_input_asset_key,
    run_input_manifest_key,
    run_inputs_prefix,
    run_log_key,
    run_staging_prefix,
)

RUN = "11111111-1111-4111-8111-111111111111"
PROC = "22222222-2222-4222-8222-222222222222"


def settings(**overrides) -> Settings:
    return Settings.from_env(
        {"STAGING_BUCKET": "stac-higher", **{k: str(v) for k, v in overrides.items()}}
    )


# ---------------------------------------------------------------------------
# the startup self-check
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "host",
    [
        "unix:///var/run/docker.sock",
        "/var/run/docker.sock",
        "npipe:////./pipe/docker_engine",
    ],
)
def test_raw_docker_socket_is_refused(host):
    """A raw socket is unrestricted control of the host daemon, held by the
    same process that holds the DB URL and the master key. Failing at startup
    is the point: mounting the socket 'just for now' must not quietly work."""
    with pytest.raises(UnsafeDockerHost):
        assert_safe_docker_host(host)


def test_socket_proxy_host_is_accepted():
    # Returns None; the assertion that matters is that it does not raise.
    assert_safe_docker_host("tcp://docker-socket-proxy:2375")


def test_executor_refuses_to_construct_against_a_raw_socket():
    with pytest.raises(UnsafeDockerHost):
        DockerExecutor(docker_host="unix:///var/run/docker.sock")


# ---------------------------------------------------------------------------
# DockerExecutor create-time posture
# ---------------------------------------------------------------------------


class FakeApi:
    """Records Engine API calls and replays scripted responses."""

    def __init__(self, responses=None):
        self.calls: list[tuple[str, str, dict | None]] = []
        self.headers: list[dict | None] = []
        self.responses = responses or {}

    def __call__(self, method, path, *, body=None, timeout=None, raw=False, headers=None):
        self.calls.append((method, path, body))
        self.headers.append(headers)
        for key, value in self.responses.items():
            if key in path:
                if isinstance(value, Exception):
                    raise value
                return value
        return b"" if raw else {}

    def created_config(self) -> dict:
        return next(b for m, p, b in self.calls if "create" in p)


def executor_with(api) -> DockerExecutor:
    ex = DockerExecutor(docker_host="tcp://proxy:2375")
    ex._request = api  # type: ignore[method-assign]
    return ex


def test_submit_sets_limits_network_and_never_mounts():
    api = FakeApi({"create": {"Id": "c1"}})
    ex = executor_with(api)
    spec = build_run_spec(
        settings(),
        run_id=RUN,
        process_id=PROC,
        runtime=ProcessRuntime(kind="inline_python", memory_mb=256, timeout_seconds=60),
        code="print(1)",
        env={"USER_VAR": "x"},
        credentials=RunCredentials(
            "AK", "SK", "TOK", "stac-higher", run_staging_prefix(RUN), None, "us-east-1"
        ),
    )
    ex.submit(spec)

    host = api.created_config()["HostConfig"]
    assert host["Memory"] == 256 * 1024 * 1024
    # Explicit always — a missing NetworkMode would attach the run to the
    # daemon's default bridge, i.e. full outbound internet.
    assert host["NetworkMode"] == "none"
    assert host["RestartPolicy"] == {"Name": "no"}
    assert host["CapDrop"] == ["ALL"]
    assert "no-new-privileges" in host["SecurityOpt"]
    # AutoRemove is off: we read the exit code and logs AFTER exit, and the
    # ADR does not trust the daemon to reap.
    assert host["AutoRemove"] is False
    # The residual risk the socket proxy leaves open is bind mounts; our
    # executor must never ask for one.
    assert "Binds" not in host and "Mounts" not in host


def test_a_failed_start_reaps_the_created_container():
    """Otherwise every failed start leaks a container."""
    api = FakeApi({"create": {"Id": "c1"}, "start": ExecutorUnavailable("daemon said no")})
    ex = executor_with(api)
    with pytest.raises(ExecutorUnavailable):
        ex.submit(
            build_run_spec(
                settings(),
                run_id=RUN,
                process_id=PROC,
                runtime=ProcessRuntime(kind="inline_python"),
                code="x",
                env={},
                credentials=RunCredentials(
                    "AK", "SK", "TOK", "b", run_staging_prefix(RUN), None, "r"
                ),
            )
        )
    assert any(m == "DELETE" for m, _p, _b in api.calls)


NO_SUCH_IMAGE = '{"message":"No such image: stac-higher-process-runtime:local"}'


def _create_404(detail: str) -> EngineHTTPError:
    return EngineHTTPError(
        f"docker POST /containers/create failed: 404 {detail}", status=404, detail=detail
    )


def _platform_spec(**overrides) -> RunSpec:
    base = {"run_id": RUN, "process_id": PROC, "image": "stac-higher-process-runtime:local"}
    base.update(overrides)
    return RunSpec(**base)


def test_a_create_404_no_such_image_is_image_missing_not_an_outage():
    """#108: an outage requeues without spending an attempt, so a missing
    image reported as one would requeue forever. It names the image and how
    to build it."""
    api = FakeApi({"create": _create_404(NO_SUCH_IMAGE)})
    with pytest.raises(ImageMissing) as err:
        executor_with(api).submit(_platform_spec())
    assert not isinstance(err.value, ExecutorUnavailable)
    message = str(err.value)
    assert "stac-higher-process-runtime:local" in message
    assert "docker buildx bake -f services/process-runtime/docker-bake.hcl runtime" in message
    # Nothing was created, so nothing is started.
    assert not any("/start" in p for _m, p, _b in api.calls)


def test_a_user_image_missing_on_create_carries_no_build_hint():
    """A user image was just pulled by digest (the inspect here says present);
    the platform cannot build it, and the next attempt pulls again."""
    pinned = "ghcr.io/example/tool@sha256:" + "a" * 64
    api = FakeApi({"/images/": {"Id": "x"}, "create": _create_404(f"No such image: {pinned}")})
    with pytest.raises(ImageMissing) as err:
        executor_with(api).submit(_platform_spec(image=pinned, user_image=True))
    assert pinned in str(err.value)
    assert "buildx" not in str(err.value)


def _http(status: int, detail: str = "") -> EngineHTTPError:
    return EngineHTTPError(f"docker POST failed: {status} {detail}", status=status, detail=detail)


OCI_NOT_FOUND = (
    '{"message":"failed to create task for container: OCI runtime create failed: runc '
    "create failed: unable to start container process: exec: \\\"nope\\\": executable file "
    'not found in $PATH: unknown"}'
)
OCI_OTHER = '{"message":"OCI runtime create failed: cannot allocate memory: unknown"}'


@pytest.mark.parametrize(
    "error",
    [
        ExecutorUnavailable("docker POST /containers/create unreachable"),
        _http(502, "bad gateway"),
        _http(503, "unavailable"),
        _http(504, "timeout"),
    ],
)
def test_only_connection_level_and_gateway_failures_on_create_stay_an_outage(error):
    api = FakeApi({"create": error})
    with pytest.raises(ExecutorUnavailable) as err:
        executor_with(api).submit(_platform_spec())
    assert not isinstance(err.value, (ImageMissing, RunStartFailed, RunRejected))


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        # Bad parameter: the same config gets the same answer.
        (_http(400, '{"message":"invalid reference format"}'), RunRejected),
        # The proxy's policy denied the call: not the run's fault, not going away.
        (_http(403, "denied by policy"), RunStartFailed),
        (_http(404, '{"message":"network stac-higher-runs not found"}'), RunStartFailed),
        (_http(409, "Conflict. The container name is already in use"), RunStartFailed),
        (_http(500, "No such image: x"), RunStartFailed),
        (_http(500, "boom"), RunStartFailed),
    ],
)
def test_a_create_refusal_is_a_per_run_outcome_not_an_outage(error, expected):
    api = FakeApi({"create": error})
    with pytest.raises(expected) as err:
        executor_with(api).submit(_platform_spec())
    assert not isinstance(err.value, ExecutorUnavailable)
    assert not any("/start" in p for _m, p, _b in api.calls)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (_http(400, "bad hostconfig"), RunRejected),
        (_http(500, OCI_NOT_FOUND), RunRejected),
        (_http(500, "OCI runtime create failed: exec: \"x\": permission denied: unknown"),
         RunRejected),
        (_http(500, "fork/exec /bin/x: argument list too long"), RunRejected),
        (_http(500, "exec format error"), RunRejected),
        (_http(500, OCI_OTHER), RunStartFailed),
        (_http(500, "containerd died"), RunStartFailed),
        # The same words about the host, not the command: may pass, so it
        # spends an attempt instead of ending the run at once.
        (_http(500, "error while creating mount source path '/x': no such file or directory"),
         RunStartFailed),
        (_http(500, "error gathering device information: permission denied"), RunStartFailed),
        (_http(403, "denied by policy"), RunStartFailed),
        (_http(404, "No such container"), RunStartFailed),
        (_http(409, "already started"), RunStartFailed),
    ],
)
def test_a_start_refusal_is_classified_and_the_container_is_removed(error, expected):
    api = FakeApi({"create": {"Id": "c1"}, "/start": error})
    with pytest.raises(expected) as err:
        executor_with(api).submit(_platform_spec())
    assert not isinstance(err.value, ExecutorUnavailable)
    assert ("DELETE", "/containers/c1?force=1&v=1", None) in api.calls


@pytest.mark.parametrize("status", [502, 503, 504])
def test_a_gateway_failure_on_start_is_an_outage_and_still_reaps(status):
    api = FakeApi({"create": {"Id": "c1"}, "/start": _http(status, "gateway")})
    with pytest.raises(ExecutorUnavailable):
        executor_with(api).submit(_platform_spec())
    assert ("DELETE", "/containers/c1?force=1&v=1", None) in api.calls


def test_a_missing_command_message_names_the_problem_without_runtime_internals():
    api = FakeApi({"create": {"Id": "c1"}, "/start": _http(500, OCI_NOT_FOUND)})
    with pytest.raises(RunRejected) as err:
        executor_with(api).submit(_platform_spec())
    message = str(err.value)
    assert "executable file not found" in message
    assert "runc" not in message and "containerd" not in message


def test_an_ambiguous_create_failure_removes_a_container_it_may_have_left():
    """A create that timed out or answered 5xx may have made the container;
    its name is the run's alone, so the next attempt would otherwise 409."""
    api = FakeApi({"create": ExecutorUnavailable("timed out")})
    with pytest.raises(ExecutorUnavailable):
        executor_with(api).submit(_platform_spec())
    assert any(m == "DELETE" and "stac-run-" in p for m, p, _b in api.calls)


def test_an_environment_string_over_the_os_limit_is_rejected_before_any_daemon_call():
    api = FakeApi({"create": {"Id": "c1"}})
    with pytest.raises(RunRejected):
        executor_with(api).submit(_platform_spec(env={"BIG": "x" * 131_072}))
    assert api.calls == []


def test_a_daemon_no_such_image_body_reaches_the_match_through_the_http_layer(monkeypatch):
    """The match reads EngineHTTPError.detail; pin that _request fills it
    from the daemon's real response body."""
    import io
    import urllib.error
    import urllib.request

    def daemon(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url, 404, "Not Found", {}, io.BytesIO(NO_SUCH_IMAGE.encode())
        )

    monkeypatch.setattr(urllib.request, "urlopen", daemon)
    with pytest.raises(ImageMissing):
        DockerExecutor(docker_host="tcp://proxy:2375").submit(_platform_spec())


T0 = dt.datetime(2026, 11, 25, 12, 0, tzinfo=dt.UTC)


def _inspect(status, *, exit_code=0, started=T0, finished=None, oom=False, error="",
             timeout=60, memory=256):
    labels = {"stac-higher.run-id": RUN}
    if timeout is not None:
        labels["stac-higher.timeout-seconds"] = str(timeout)
    if memory is not None:
        labels["stac-higher.memory-mb"] = str(memory)
    return {
        "State": {
            "Status": status, "ExitCode": exit_code, "OOMKilled": oom, "Error": error,
            "StartedAt": started.isoformat().replace("+00:00", ".123456789Z")
            if started else "0001-01-01T00:00:00Z",
            "FinishedAt": finished.isoformat().replace("+00:00", "Z")
            if finished else "0001-01-01T00:00:00Z",
        },
        "Config": {"Labels": labels},
    }


def _at(api, now):
    ex = executor_with(api)
    ex.clock = lambda: now
    return ex


def test_submit_labels_the_timeout():
    api = FakeApi({"create": {"Id": "c1"}})
    executor_with(api).submit(_platform_spec(timeout_seconds=120, memory_mb=300))
    labels = api.created_config()["Labels"]
    assert labels["stac-higher.timeout-seconds"] == "120"
    assert labels["stac-higher.memory-mb"] == "300"


def test_docker_reports_a_submitted_run_as_running():
    """Addendum A5: submit returns after a successful start."""
    assert DockerExecutor.submitted_phase == "running"


def test_status_maps_created_running_exited():
    ex = _at(FakeApi({"/json": _inspect("created", started=None)}), T0)
    assert ex.status(RunHandle(id="c1")).phase == "starting"
    ex = _at(FakeApi({"/json": _inspect("running")}), T0 + dt.timedelta(seconds=5))
    assert ex.status(RunHandle(id="c1")).phase == "running"
    done = _inspect("exited", exit_code=2, finished=T0 + dt.timedelta(seconds=3))
    state = _at(FakeApi({"/json": done}), T0).status(RunHandle(id="c1"))
    assert (state.phase, state.exit) == ("exited", ExitStatus(2))


def test_status_of_a_gone_container_is_lost():
    gone = EngineHTTPError("docker GET failed: 404", status=404, detail="No such container")
    state = executor_with(FakeApi({"/json": gone})).status(RunHandle(id="c1"))
    assert state.phase == "lost" and state.detail


def test_status_of_an_unreachable_daemon_raises():
    down = ExecutorUnavailable("docker GET unreachable")
    with pytest.raises(ExecutorUnavailable):
        executor_with(FakeApi({"/json": down})).status(RunHandle(id="c1"))
    refused = EngineHTTPError("docker GET failed: 500", status=500, detail="boom")
    with pytest.raises(ExecutorUnavailable):
        executor_with(FakeApi({"/json": refused})).status(RunHandle(id="c1"))


def test_status_kills_a_run_past_its_deadline():
    api = FakeApi({"/json": _inspect("running", timeout=60)})
    state = _at(api, T0 + dt.timedelta(seconds=61)).status(RunHandle(id="c1"))
    assert state.phase == "exited"
    assert state.exit == ExitStatus(SIGKILL_EXIT_CODE, timed_out=True)
    assert [p for m, p, _b in api.calls if m == "POST"] == ["/containers/c1/kill"]


def test_a_run_inside_its_budget_is_not_killed():
    api = FakeApi({"/json": _inspect("running", timeout=60)})
    assert _at(api, T0 + dt.timedelta(seconds=59)).status(RunHandle(id="c1")).phase == "running"
    assert not any(m == "POST" for m, _p, _b in api.calls)
    # A container submitted before K-4 has no timeout label: no deadline.
    api = FakeApi({"/json": _inspect("running", timeout=None)})
    assert _at(api, T0 + dt.timedelta(days=9)).status(RunHandle(id="c1")).phase == "running"


def test_an_exited_run_past_its_deadline_is_timed_out_after_a_restart():
    late = _inspect("exited", exit_code=137, finished=T0 + dt.timedelta(seconds=61))
    assert _at(FakeApi({"/json": late}), T0).status(RunHandle(id="c1")).exit.timed_out
    early = _inspect("exited", exit_code=1, finished=T0 + dt.timedelta(seconds=10))
    assert not _at(FakeApi({"/json": early}), T0).status(RunHandle(id="c1")).exit.timed_out


def test_status_names_an_oom_kill():
    from pipeline.process.executor import oom_error

    oom = _inspect("exited", exit_code=137, oom=True, finished=T0 + dt.timedelta(seconds=2))
    state = _at(FakeApi({"/json": oom}), T0).status(RunHandle(id="c1"))
    assert state.exit.error == oom_error(256)
    assert "memory limit" in state.exit.error


def test_cancel_stops_with_a_grace_and_is_idempotent():
    api = FakeApi()
    executor_with(api).cancel(RunHandle(id="c1"))
    assert api.calls[0][:2] == ("POST", "/containers/c1/stop?t=10")
    for code in (304, 404):
        done = EngineHTTPError(f"docker POST failed: {code}", status=code, detail="")
        executor_with(FakeApi({"/stop": done})).cancel(RunHandle(id="c1"))
    with pytest.raises(ExecutorUnavailable):
        executor_with(FakeApi({"/stop": ExecutorUnavailable("down")})).cancel(RunHandle(id="c1"))


def test_reap_is_idempotent_for_an_already_gone_container():
    api = FakeApi(
        {
            "kill": ExecutorUnavailable("no such container"),
            "c1?force": ExecutorUnavailable("no such container"),
        }
    )
    executor_with(api).reap(RunHandle(id="c1"))  # must not raise


def test_log_framing_is_stripped_but_unframed_output_is_left_alone():
    framed = b"\x01\x00\x00\x00\x00\x00\x00\x05hello"
    assert _LogDemultiplexer().feed(framed) == b"hello"
    assert _LogDemultiplexer().feed(b"plain text") == b"plain text"


# ---------------------------------------------------------------------------
# the environment is complete AND minimal
# ---------------------------------------------------------------------------


def test_run_env_contains_only_intended_values():
    """ADR 0013's central invariant: user code never sees the platform's DB,
    master key, or object-store keys."""
    creds = RunCredentials(
        "AK", "SK", "TOK", "stac-higher", run_staging_prefix(RUN), None, "us-east-1"
    )
    spec = build_run_spec(
        settings(),
        run_id=RUN,
        process_id=PROC,
        runtime=ProcessRuntime(kind="inline_python"),
        code="print(1)",
        env={"TILE_SIZE": "512"},
        credentials=creds,
    )
    assert spec.env["TILE_SIZE"] == "512"
    assert spec.env["AWS_SESSION_TOKEN"] == "TOK"
    assert spec.env[CODE_ENV_VAR] == encode_code("print(1)")
    for forbidden in (
        "DATABASE_URL",
        "CREDENTIALS_MASTER_KEY",
        "STAGING_S3_ACCESS_KEY_ID",
        "STAGING_S3_SECRET_ACCESS_KEY",
    ):
        assert forbidden not in spec.env


def test_a_revision_cannot_shadow_its_own_credentials_or_code():
    """Platform values are applied last, so a hostile revision declaring
    AWS_SESSION_TOKEN cannot swap in one of its own."""
    spec = build_run_spec(
        settings(),
        run_id=RUN,
        process_id=PROC,
        runtime=ProcessRuntime(kind="inline_python"),
        code="real",
        env={"AWS_SESSION_TOKEN": "attacker", CODE_ENV_VAR: encode_code("evil")},
        credentials=RunCredentials("AK", "SK", "REAL", "b", run_staging_prefix(RUN), None, "r"),
    )
    assert spec.env["AWS_SESSION_TOKEN"] == "REAL"
    assert spec.env[CODE_ENV_VAR] == encode_code("real")


def test_a_user_image_is_never_resolved_by_alias():
    """Kinds 2-3 run by digest (C-2), never through the platform alias map.
    build_run_spec must refuse rather than quietly run the platform image."""
    runtime = parse_process_runtime(
        {
            "kind": "container",
            "image": {
                "id": "7c1e2f4a-3b5d-4c6e-8f90-1a2b3c4d5e6f",
                "reference": "ghcr.io/example/tool",
                "digest": "sha256:" + "a" * 64,
            },
        }
    )
    assert runtime.runtime_image is None
    with pytest.raises(RuntimeImageUnavailable, match="by digest"):
        build_run_spec(
            settings(),
            run_id=RUN,
            process_id=PROC,
            runtime=runtime,
            code="print(1)",
            env={},
            credentials=RunCredentials(
                "AK", "SK", "TOK", "b", run_staging_prefix(RUN), None, "r"
            ),
        )


def test_secret_refs_resolve_through_the_injected_resolver():
    entries = (
        EnvEntry(name="PLAIN", value="1"),
        EnvEntry(name="TOKEN", secret_ref=SecretRef(connection_id=PROC, key="password")),
    )
    env = resolve_env(entries, lambda ref: f"secret-for-{ref.key}")
    assert env == {"PLAIN": "1", "TOKEN": "secret-for-password"}


def test_an_unresolvable_secret_aborts_the_run_without_leaking_the_value():
    entries = (EnvEntry(name="TOKEN", secret_ref=SecretRef(connection_id=PROC, key="password")),)

    def boom(_ref):
        raise ValueError("super-secret-plaintext")

    with pytest.raises(SecretResolutionError) as err:
        resolve_env(entries, boom)
    # The ref is safe to name; the underlying value never is.
    assert "password" in str(err.value)
    assert "super-secret-plaintext" not in str(err.value)


# ---------------------------------------------------------------------------
# run-scoped credentials
# ---------------------------------------------------------------------------


def test_session_policy_is_bounded_to_the_run_prefix():
    prefix = run_staging_prefix(RUN)
    policy = session_policy("stac-higher", prefix)
    objects, listing = policy["Statement"]
    assert objects["Resource"] == [f"arn:aws:s3:::stac-higher/{prefix}*"]
    # ListBucket is evaluated on the bucket, so it must be CONDITIONED on the
    # prefix or a run could enumerate the whole bucket.
    assert listing["Resource"] == ["arn:aws:s3:::stac-higher"]
    assert listing["Condition"]["StringLike"]["s3:prefix"] == [f"{prefix}*"]
    # Nothing grants access outside the prefix.
    assert not any(
        r.endswith("/*") and prefix not in r for st in policy["Statement"] for r in st["Resource"]
    )


def test_session_policy_grants_read_only_on_source_collection_prefixes():
    """GOES spec §3.2: platform-held inputs are not copied — the run reads
    them in place, so the policy grants GetObject on each SOURCE collection's
    canonical prefix and nothing wider."""
    policy = session_policy(
        "stac-higher", f"staging/runs/{RUN}/", ["assets/goes/", "assets/other/"]
    )
    sids = {s["Sid"]: s for s in policy["Statement"]}
    read = sids["SourceCollectionsRead"]
    assert read["Action"] == ["s3:GetObject"]
    assert read["Resource"] == [
        "arn:aws:s3:::stac-higher/assets/goes/*",
        "arn:aws:s3:::stac-higher/assets/other/*",
    ]
    # The bucket-level ListBucket condition now names the read prefixes too.
    prefixes = sids["RunPrefixList"]["Condition"]["StringLike"]["s3:prefix"]
    assert f"staging/runs/{RUN}/*" in prefixes
    assert "assets/goes/*" in prefixes and "assets/other/*" in prefixes
    # Nothing grants Put/Delete outside the run prefix.
    for st in policy["Statement"]:
        if st["Sid"] != "RunPrefixObjects":
            assert "s3:PutObject" not in st["Action"] and "s3:DeleteObject" not in st["Action"]


def test_session_policy_without_read_prefixes_is_unchanged():
    policy = session_policy("b", "staging/runs/x/")
    assert [s["Sid"] for s in policy["Statement"]] == ["RunPrefixObjects", "RunPrefixList"]


def _policy_resources(policy: dict) -> list[str]:
    return [r for st in policy["Statement"] for r in st["Resource"]]


def test_session_policy_names_the_given_partition():
    """#158: an ``arn:aws:s3:::`` resource matches nothing in GovCloud, so a
    policy built for ``aws-us-gov`` must name that partition on every
    statement -- or the scoped credentials grant nothing at all."""
    policy = session_policy(
        "stac-higher", "staging/runs/x/", ["assets/goes/"], partition="aws-us-gov"
    )
    resources = _policy_resources(policy)
    assert resources and all(r.startswith("arn:aws-us-gov:s3:::stac-higher") for r in resources)


@pytest.mark.parametrize(
    ("arn", "partition"),
    [
        ("arn:aws:iam::000000000000:role/stac-higher-process-run", "aws"),
        ("arn:aws-us-gov:iam::123456789012:role/stac-higher-process-run", "aws-us-gov"),
        ("arn:aws-cn:iam::123456789012:role/r", "aws-cn"),
        # Not an ARN at all (MinIO ignores RoleArn; real STS rejects it before
        # any policy is evaluated) -- the commercial partition, as before #158.
        ("", "aws"),
        ("stac-higher-process-run", "aws"),
        ("arn::iam::0:role/r", "aws"),
        ("arn:aws*:iam::0:role/r", "aws"),
    ],
)
def test_arn_partition(arn, partition):
    assert arn_partition(arn) == partition


def test_mint_derives_the_policy_partition_from_the_role_arn():
    """The role the run assumes lives in the same partition as the bucket it
    scopes -- STS cannot assume across partitions -- so its ARN, already in
    hand, names the partition with no extra STS call at mint."""
    sts = FakeSts(
        {"Credentials": {"AccessKeyId": "A", "SecretAccessKey": "S", "SessionToken": "T"}}
    )
    gov = settings(
        PROCESS_STS_ROLE_ARN="arn:aws-us-gov:iam::123456789012:role/stac-higher-process-run"
    )
    mint_run_credentials(gov, RUN, 60, sts_client=sts, read_prefixes=["assets/goes/"])
    resources = _policy_resources(json.loads(sts.kwargs["Policy"]))
    assert resources and all(r.startswith("arn:aws-us-gov:s3:::") for r in resources)


def test_mint_with_the_default_role_keeps_the_commercial_partition():
    """MinIO/local: the default role ARN is commercial, so the policy is
    byte-for-byte what it was before #158."""
    sts = FakeSts(
        {"Credentials": {"AccessKeyId": "A", "SecretAccessKey": "S", "SessionToken": "T"}}
    )
    mint_run_credentials(settings(), RUN, 60, sts_client=sts)
    assert json.loads(sts.kwargs["Policy"]) == session_policy(
        "stac-higher", run_staging_prefix(RUN)
    )
    assert all(
        r.startswith("arn:aws:s3:::") for r in _policy_resources(json.loads(sts.kwargs["Policy"]))
    )


def test_too_many_read_prefixes_refuses_to_mint():
    class Sts:
        def assume_role(self, **kw):  # pragma: no cover - never reached
            raise AssertionError("must not be called")

    with pytest.raises(RunCredentialsError, match="read prefixes"):
        mint_run_credentials(
            settings(),
            RUN,
            60,
            sts_client=Sts(),
            read_prefixes=[f"assets/c{i}/" for i in range(9)],
        )


def test_mint_passes_read_prefixes_into_the_policy():
    seen = {}

    class Sts:
        def assume_role(self, **kw):
            seen.update(kw)
            return {
                "Credentials": {"AccessKeyId": "a", "SecretAccessKey": "s", "SessionToken": "t"}
            }

    mint_run_credentials(settings(), RUN, 60, sts_client=Sts(), read_prefixes=["assets/goes/"])
    assert "assets/goes/*" in seen["Policy"]


class FakeSts:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.kwargs = None

    def assume_role(self, **kwargs):
        self.kwargs = kwargs
        if self.error:
            raise self.error
        return self.response


def test_credentials_are_minted_for_the_run_prefix_with_a_bounded_lifetime():
    sts = FakeSts(
        {"Credentials": {"AccessKeyId": "A", "SecretAccessKey": "S", "SessionToken": "T"}}
    )
    creds = mint_run_credentials(settings(), RUN, 900, sts_client=sts)
    assert creds.prefix == run_staging_prefix(RUN)
    # timeout + grace, so a run using its full budget can finish an upload.
    assert sts.kwargs["DurationSeconds"] == 900 + 300
    assert RUN in sts.kwargs["RoleSessionName"]
    policy = json.loads(sts.kwargs["Policy"])
    assert creds.prefix in policy["Statement"][0]["Resource"][0]


def test_sts_failure_never_falls_back_to_platform_keys():
    """The tempting fallback would make the boundary a lie in exactly the
    environment where it is first exercised (spec §5)."""
    sts = FakeSts(error=RuntimeError("no STS here"))
    with pytest.raises(RunCredentialsError) as err:
        mint_run_credentials(settings(), RUN, 60, sts_client=sts)
    assert "NOT a fallback" in str(err.value)


def test_incomplete_sts_response_refuses_to_start_the_run():
    sts = FakeSts({"Credentials": {"AccessKeyId": "A", "SecretAccessKey": "S"}})
    with pytest.raises(RunCredentialsError) as err:
        mint_run_credentials(settings(), RUN, 60, sts_client=sts)
    assert "SessionToken" in str(err.value)


# ---------------------------------------------------------------------------
# logs + keys
# ---------------------------------------------------------------------------


def test_log_cap_includes_the_marker_so_the_ceiling_is_real():
    capped = cap(b"x" * 5000, 200)
    assert len(capped) == 200
    assert capped.endswith(TRUNCATION_MARKER)


def test_short_logs_are_untouched():
    assert cap(b"hello", 1024) == b"hello"


class FakeStore:
    def __init__(self, fail=False):
        self.fail = fail
        self.written: list[tuple[str, bytes]] = []

    def put_object(self, **kwargs):
        if self.fail:
            raise RuntimeError("bucket gone")
        self.written.append((kwargs["Key"], kwargs["Body"]))


def test_store_run_log_returns_the_key_for_log_ref():
    store = FakeStore()
    key = store_run_log(store, "b", PROC, RUN, b"out", 1024)
    assert key == run_log_key(PROC, RUN) == f"logs/runs/{PROC}/{RUN}.log"
    assert store.written[0][1] == b"out"


def test_a_failed_log_write_does_not_fail_the_run():
    assert store_run_log(FakeStore(fail=True), "b", PROC, RUN, b"out", 1024) is None


@pytest.mark.parametrize("bad", ["../escape", "a/b", "", "."])
def test_run_keys_reject_traversal(bad):
    with pytest.raises(InvalidKeySegment):
        run_staging_prefix(bad)
    with pytest.raises(InvalidKeySegment):
        run_log_key(PROC, bad)


# ---------------------------------------------------------------------------
# the full launch path
# ---------------------------------------------------------------------------


def test_submit_run_submits_and_returns_without_waiting_or_reaping():
    """K-4: the claim path submits and returns; the Reconciler collects."""
    executor = MemoryExecutor(default_states=[exited(exit_code=1)], log_output=b"traceback")
    t = dt.datetime(2026, 11, 25, 12, 0, tzinfo=dt.UTC)
    submitted = submit_run(
        executor,
        settings(),
        run_id=RUN,
        process_id=PROC,
        runtime=ProcessRuntime(kind="inline_python", timeout_seconds=60),
        code="raise SystemExit(1)",
        env_entries=(),
        resolve_secret=lambda ref: "",
        sts_client=FakeSts(_OK_STS),
        now=t,
    )
    assert submitted.handle.id == f"mem-{RUN}"
    assert submitted.credentials_prefix == run_staging_prefix(RUN)
    assert submitted.credentials_expire_at == t + dt.timedelta(seconds=900)
    assert executor.status_calls == [] and executor.reaped == []


def test_submit_run_mints_for_the_profiles_queue_wait():
    from pipeline.process.hardware import load_hardware_profiles

    profile = load_hardware_profiles().get("standard")
    sts = FakeSts(_OK_STS)
    submit_run(
        MemoryExecutor(), settings(), run_id=RUN, process_id=PROC,
        runtime=ProcessRuntime(kind="inline_python", timeout_seconds=600), code="pass",
        env_entries=(), resolve_secret=lambda ref: "", sts_client=sts, profile=profile,
    )
    assert sts.kwargs["DurationSeconds"] == profile.max_queue_wait_seconds + 600 + 300


def test_collect_run_log_stores_the_log_at_its_deterministic_key():
    executor = MemoryExecutor(log_output=b"traceback")
    store = FakeStore()
    handle = executor.submit(RunSpec(run_id=RUN, process_id=PROC, image="img"))
    key = collect_run_log(
        executor, settings(), store, handle=handle, process_id=PROC, run_id=RUN
    )
    assert key == run_log_key(PROC, RUN)
    # Twice is harmless: the same object, the same bytes (a crash replay).
    assert collect_run_log(
        executor, settings(), store, handle=handle, process_id=PROC, run_id=RUN
    ) == key


def test_submit_run_never_submits_when_credentials_fail():
    """There must be no window in which a container exists without a bounded
    credential."""
    executor = MemoryExecutor()
    with pytest.raises(RunCredentialsError):
        submit_run(
            executor,
            settings(),
            run_id=RUN,
            process_id=PROC,
            runtime=ProcessRuntime(kind="inline_python"),
            code="print(1)",
            env_entries=(),
            resolve_secret=lambda ref: "",
            sts_client=FakeSts(error=RuntimeError("no sts")),
        )
    assert executor.submitted == []


# ---------------------------------------------------------------------------
# the run's inputs area (GOES spec §3)
# ---------------------------------------------------------------------------


def test_input_keys_nest_under_the_run_prefix():
    assert run_inputs_prefix(RUN) == f"staging/runs/{RUN}/inputs/"
    assert run_input_manifest_key(RUN, "b1") == f"staging/runs/{RUN}/inputs/b1/manifest.json"
    assert (
        run_input_asset_key(RUN, "b1", "item-1", "OR_ABI.nc")
        == f"staging/runs/{RUN}/inputs/b1/item-1/OR_ABI.nc"
    )


def test_input_asset_key_sanitizes_the_filename_and_refuses_bad_ids():
    assert run_input_asset_key(RUN, "b1", "i", "../x y.nc").endswith("/i/x_y.nc")
    with pytest.raises(InvalidKeySegment):
        run_input_asset_key(RUN, "b1", "a/b", "f.nc")
    with pytest.raises(InvalidKeySegment):
        run_input_manifest_key(RUN, "b 1")


# ---------------------------------------------------------------------------
# network profile (GOES spec §4)
# ---------------------------------------------------------------------------


def test_runtime_network_defaults_to_isolated():
    rt = parse_process_runtime({"kind": "inline_python"})
    assert rt.network_level == "isolated" and rt.network_hosts == ()


def test_runtime_network_hosts_level_requires_hosts_and_vice_versa():
    rt = parse_process_runtime(
        {"kind": "inline_python", "network": {"level": "hosts", "hosts": ["api.example.com"]}}
    )
    assert rt.network_hosts == ("api.example.com",)
    with pytest.raises(ProcessConfigError):
        parse_process_runtime({"kind": "inline_python", "network": {"level": "hosts", "hosts": []}})
    with pytest.raises(ProcessConfigError):
        parse_process_runtime(
            {"kind": "inline_python", "network": {"level": "open", "hosts": ["x.y"]}}
        )
    with pytest.raises(ProcessConfigError):
        parse_process_runtime({"kind": "inline_python", "network": {"level": "lan"}})
    with pytest.raises(ProcessConfigError):
        parse_process_runtime(
            {"kind": "inline_python", "network": {"level": "hosts", "hosts": ["https://x.y"]}}
        )


def test_network_levels_are_ordered_lowest_first():
    assert NETWORK_LEVELS == ("isolated", "inputs", "hosts", "open")


def test_network_cap_refuses_a_level_above_the_deployment_maximum():
    rt = parse_process_runtime({"kind": "inline_python", "network": {"level": "open"}})
    with pytest.raises(NetworkCapExceeded, match="PROCESS_NETWORK_MAX"):
        check_network_cap(rt, settings())  # default cap: isolated
    check_network_cap(rt, settings(PROCESS_NETWORK_MAX="open"))
    check_network_cap(parse_process_runtime({"kind": "inline_python"}), settings())


def test_invalid_network_max_env_is_rejected_at_startup():
    with pytest.raises(ValueError, match="PROCESS_NETWORK_MAX"):
        settings(PROCESS_NETWORK_MAX="everything")


# ---------------------------------------------------------------------------
# hardware block (K-1, process-compute spec §4)
# ---------------------------------------------------------------------------


def test_runtime_hardware_absent_reads_as_standard():
    rt = parse_process_runtime({"kind": "inline_python"})
    assert (rt.hardware_profile, rt.hardware_cpu, rt.hardware_gpu_count) == ("standard", 1.0, 0)


def test_runtime_hardware_is_flattened():
    rt = parse_process_runtime(
        {"kind": "inline_python", "hardware": {"profile": "gpu-l4", "cpu": 2.5, "gpu_count": 1}}
    )
    assert (rt.hardware_profile, rt.hardware_cpu, rt.hardware_gpu_count) == ("gpu-l4", 2.5, 1)


def test_runtime_hardware_rejects_a_boolean_cpu():
    with pytest.raises(ProcessConfigError, match=r"hardware\.cpu"):
        parse_process_runtime(
            {"kind": "inline_python", "hardware": {"profile": "standard", "cpu": True}}
        )


def test_run_spec_carries_hardware_and_priority_with_safe_defaults():
    from pipeline.process.executor import PRIORITIES, RunSpec

    spec = RunSpec(run_id="r1", process_id="p1", image="img")
    assert (spec.cpu, spec.gpu_count, spec.profile, spec.priority) == (1.0, 0, None, "triggered")
    assert PRIORITIES == ("interactive", "triggered")


def test_build_run_spec_carries_the_resolved_profile_and_priority():
    from pipeline.process.hardware import load_hardware_profiles
    from pipeline.process.launch import build_run_spec

    profiles = load_hardware_profiles()
    rt = parse_process_runtime(
        {"kind": "inline_python", "hardware": {"profile": "cpu-large", "cpu": 3, "gpu_count": 0}}
    )
    creds = RunCredentials("AK", "SK", "TOK", "b", run_staging_prefix(RUN), None, "r")
    spec = build_run_spec(
        settings(),
        run_id="r1",
        process_id="p1",
        runtime=rt,
        code="print(1)",
        env={},
        credentials=creds,
        profile=profiles.get("cpu-large"),
        priority="interactive",
    )
    assert spec.cpu == 3.0 and spec.gpu_count == 0
    assert spec.profile is not None and spec.profile.id == "cpu-large"
    assert spec.priority == "interactive"
    # No executor change this slice: memory/timeout/network are what they were.
    assert spec.memory_mb == rt.memory_mb


# ---------------------------------------------------------------------------
# inputs reach the run (GOES spec §3)
# ---------------------------------------------------------------------------


def test_run_env_includes_the_input_variables_and_platform_values_still_win():
    creds = RunCredentials("a", "s", "t", "stac-higher", f"staging/runs/{RUN}/", None, "us-east-1")
    spec = build_run_spec(
        settings(),
        run_id=RUN,
        process_id=PROC,
        runtime=ProcessRuntime(kind="inline_python"),
        code="print(1)",
        env={"STAC_HIGHER_INPUT_MANIFEST": "spoofed", "MINE": "1"},
        credentials=creds,
        extra_env=input_env(RUN, f"staging/runs/{RUN}/inputs/b/manifest.json"),
    )
    assert spec.env["STAC_HIGHER_INPUT_PREFIX"] == f"staging/runs/{RUN}/inputs/"
    assert spec.env["STAC_HIGHER_INPUT_MANIFEST"] == f"staging/runs/{RUN}/inputs/b/manifest.json"
    assert spec.env["MINE"] == "1"


def test_submit_run_mints_with_read_prefixes():
    sts = FakeSts(
        {"Credentials": {"AccessKeyId": "a", "SecretAccessKey": "s", "SessionToken": "t"}}
    )
    submit_run(
        MemoryExecutor(),
        settings(),
        run_id=RUN,
        process_id=PROC,
        runtime=ProcessRuntime(kind="inline_python"),
        code="pass",
        env_entries=(),
        resolve_secret=lambda ref: "",
        sts_client=sts,
        read_prefixes=["assets/goes/"],
    )
    assert "assets/goes/*" in sts.kwargs["Policy"]


# ---------------------------------------------------------------------------
# runtime image aliases (X-queue spec §8)
# ---------------------------------------------------------------------------


def test_runtime_image_alias_defaults_and_is_an_enum():
    from pipeline.process.config import RUNTIME_IMAGE_ALIASES

    assert RUNTIME_IMAGE_ALIASES == ("default", "stactools")
    assert parse_process_runtime({"kind": "inline_python"}).runtime_image == "default"
    assert parse_process_runtime(
        {"kind": "inline_python", "runtime_image": None}
    ).runtime_image == ("default")
    stactools = parse_process_runtime({"kind": "inline_python", "runtime_image": "stactools"})
    assert stactools.runtime_image == "stactools" and stactools.image_id is None
    with pytest.raises(ProcessConfigError, match=r"runtime\.runtime_image"):
        parse_process_runtime({"kind": "inline_python", "runtime_image": "cuda"})
    with pytest.raises(ProcessConfigError, match=r"runtime\.runtime_image"):
        parse_process_runtime({"kind": "inline_python", "runtime_image": "ghcr.io/x/y:1"})


def test_runtime_image_alias_resolves_through_settings():
    default = parse_process_runtime({"kind": "inline_python"})
    variant = parse_process_runtime({"kind": "inline_python", "runtime_image": "stactools"})
    assert resolve_runtime_image(default, settings()) == "stac-higher-process-runtime:local"
    assert (
        resolve_runtime_image(variant, settings()) == "stac-higher-process-runtime-stactools:local"
    )
    custom = settings(PROCESS_RUNTIME_IMAGE_STACTOOLS="ghcr.io/org/rt-stactools:1.2")
    assert resolve_runtime_image(variant, custom) == "ghcr.io/org/rt-stactools:1.2"
    assert resolve_runtime_image(default, custom) == "stac-higher-process-runtime:local"


def test_runtime_image_alias_without_an_image_here_is_refused_by_name():
    variant = parse_process_runtime({"kind": "inline_python", "runtime_image": "stactools"})
    none_here = settings(PROCESS_RUNTIME_IMAGE_STACTOOLS="")
    with pytest.raises(RuntimeImageUnavailable, match="PROCESS_RUNTIME_IMAGE_STACTOOLS"):
        resolve_runtime_image(variant, none_here)
    # The default alias is unaffected by the variant being absent.
    assert resolve_runtime_image(parse_process_runtime({"kind": "inline_python"}), none_here)
    # And whitespace is "empty" too — a stray space must not become an image name.
    with pytest.raises(RuntimeImageUnavailable):
        resolve_runtime_image(variant, settings(PROCESS_RUNTIME_IMAGE_STACTOOLS="  "))


def test_run_spec_carries_the_alias_image():
    creds = RunCredentials("AK", "SK", "TOK", "b", run_staging_prefix(RUN), None, "r")
    spec = build_run_spec(
        settings(),
        run_id=RUN,
        process_id=PROC,
        runtime=parse_process_runtime({"kind": "inline_python", "runtime_image": "stactools"}),
        code="from stac_higher_stactools import run\nrun('stactools-goes')",
        env={},
        credentials=creds,
    )
    assert spec.image == "stac-higher-process-runtime-stactools:local"


def test_three_runtime_kinds_parse_their_snapshot_and_command():
    from pipeline.process.config import MAX_COMMAND_ENTRIES, RUNTIME_KINDS, USER_IMAGE_KINDS

    assert RUNTIME_KINDS == ("inline_python", "inline_python_on_image", "container")
    assert frozenset({"inline_python_on_image", "container"}) == USER_IMAGE_KINDS
    assert MAX_COMMAND_ENTRIES == 64
    snap = {
        "id": "7c1e2f4a-3b5d-4c6e-8f90-1a2b3c4d5e6f",
        "reference": "ghcr.io/example/tool",
        "digest": "sha256:" + "a" * 64,
    }
    rt = parse_process_runtime({"kind": "container", "image": snap, "command": ["tool", "--run"]})
    assert (rt.image_id, rt.image_reference, rt.image_digest) == (
        snap["id"],
        snap["reference"],
        snap["digest"],
    )
    assert rt.command == ("tool", "--run")
    # command is kind-3 only: on kind 2 it is an unknown key, ignored.
    assert parse_process_runtime(
        {"kind": "inline_python_on_image", "image": snap, "command": ["x"]}
    ).command is None
    with pytest.raises(ProcessConfigError, match=r"runtime\.image must be null"):
        parse_process_runtime({"kind": "inline_python", "image": snap})
    with pytest.raises(ProcessConfigError, match=r"runtime\.runtime_image must be null"):
        parse_process_runtime({"kind": "container", "image": snap, "runtime_image": "default"})


# ---------------------------------------------------------------------------
# C-2: the run spec of a user image
# ---------------------------------------------------------------------------


def test_a_revision_may_set_its_own_home_on_a_user_image():
    from pipeline.process.launch import ResolvedImage

    runtime = parse_process_runtime(
        {
            "kind": "container",
            "image": {
                "id": "7c1e2f4a-3b5d-4c6e-8f90-1a2b3c4d5e6f",
                "reference": "ghcr.io/example/tool",
                "digest": "sha256:" + "a" * 64,
            },
        }
    )
    spec = build_run_spec(
        settings(),
        run_id=RUN,
        process_id=PROC,
        runtime=runtime,
        code=None,
        env={"HOME": "/work"},
        credentials=RunCredentials("AK", "SK", "TOK", "b", run_staging_prefix(RUN), None, "r"),
        image=ResolvedImage(image="ghcr.io/example/tool@sha256:" + "a" * 64, user_image=True),
    )
    assert spec.env["HOME"] == "/work"
    assert spec.user_image is True
    assert CODE_ENV_VAR not in spec.env


def test_a_platform_image_gets_no_home_default():
    spec = build_run_spec(
        settings(),
        run_id=RUN,
        process_id=PROC,
        runtime=ProcessRuntime(kind="inline_python"),
        code="print(1)",
        env={},
        credentials=RunCredentials("AK", "SK", "TOK", "b", run_staging_prefix(RUN), None, "r"),
    )
    assert "HOME" not in spec.env
    assert spec.user_image is False and spec.entrypoint == ()


@pytest.mark.asyncio
async def test_resolve_run_image_raises_cleanly_if_the_row_check_is_bypassed(monkeypatch):
    """Item 7: `check_user_image_launchable` already raises `ImageUnusable`
    on a None row (the row-not-found path) before `resolve_run_image` ever
    reaches its old `assert row is not None`. That assert was purely
    defensive -- and a bare assert in control flow is stripped under
    `python -O`, which would then crash on `row.reference` with an
    AttributeError instead of the controlled `image_not_approved` path. The
    guard can never actually let a None row through in normal operation, so
    it is neutralised here to prove the replacement raise, not the assert,
    is what now stands between a None row and that attribute access."""
    import datetime as local_dt

    import pipeline.process.launch as launch_module
    from _images_fake import FakeImagesRepo

    monkeypatch.setattr(launch_module, "check_user_image_launchable", lambda *a, **k: None)
    runtime = parse_process_runtime(
        {
            "kind": "container",
            "image": {
                "id": "7c1e2f4a-3b5d-4c6e-8f90-1a2b3c4d5e6f",
                "reference": "ghcr.io/example/tool",
                "digest": "sha256:" + "a" * 64,
            },
        }
    )
    with pytest.raises(ImageUnusable, match="image_not_approved"):
        await resolve_run_image(
            runtime,
            settings(),
            repo=FakeImagesRepo(),
            policy=load_image_policy(),
            master_key=None,
            now=local_dt.datetime.now(local_dt.UTC),
        )


_OK_STS = {"Credentials": {"AccessKeyId": "A", "SecretAccessKey": "S", "SessionToken": "T"}}


def test_mint_refuses_above_the_cap_and_never_calls_sts():
    sts = FakeSts(_OK_STS)
    with pytest.raises(CredentialBudgetExceeded) as err:
        mint_run_credentials(
            settings(PROCESS_MAX_CREDENTIAL_SECONDS=3600), RUN, 3301, sts_client=sts
        )
    assert (err.value.requested_seconds, err.value.max_seconds) == (3601, 3600)
    message = str(err.value)
    assert "3601 s" in message and "PROCESS_MAX_CREDENTIAL_SECONDS is 3600 s" in message
    assert sts.kwargs is None  # FakeSts records kwargs only when assume_role is called


def test_mint_at_the_cap_is_allowed():
    sts = FakeSts(_OK_STS)
    mint_run_credentials(settings(PROCESS_MAX_CREDENTIAL_SECONDS=3600), RUN, 3300, sts_client=sts)
    assert sts.kwargs["DurationSeconds"] == 3600


def test_scans_are_bounded_by_the_same_cap():
    with pytest.raises(CredentialBudgetExceeded):
        mint_prefix_credentials(
            settings(PROCESS_MAX_CREDENTIAL_SECONDS=900),
            session_name="stac-scan-x",
            prefix="scans/i/s/",
            timeout_seconds=900,
            sts_client=FakeSts({}),
        )


def test_the_budget_refusal_is_not_an_infrastructure_error():
    assert not issubclass(CredentialBudgetExceeded, RunCredentialsError)


def _sts_error(code: str, message: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, "AssumeRole")


# #157: what AWS STS answers when DurationSeconds is longer than the role (or
# role chaining) allows, or outside the API's own bounds.
_DURATION_REJECTIONS = [
    "The requested DurationSeconds exceeds the MaxSessionDuration set for this role.",
    "The requested DurationSeconds exceeds the 1 hour session limit for roles assumed "
    "by role chaining.",
    "1 validation error detected: Value '50000' at 'durationSeconds' failed to satisfy "
    "constraint: Member must have value less than or equal to 43200",
]


@pytest.mark.parametrize("message", _DURATION_REJECTIONS)
def test_sts_rejecting_the_duration_is_configuration_not_infrastructure(message):
    """An unset or too-high cap on AWS would otherwise requeue the run forever
    without spending an attempt (#157)."""
    sts = FakeSts(error=_sts_error("ValidationError", message))
    keyed = settings(STAGING_S3_ACCESS_KEY_ID="AK", STAGING_S3_SECRET_ACCESS_KEY="SK-secret")
    with pytest.raises(CredentialDurationRejected) as err:
        mint_run_credentials(keyed, RUN, 3600, sts_client=sts)
    assert isinstance(err.value, CredentialBudgetExceeded)  # the runner finishes it dead
    assert not isinstance(err.value, RunCredentialsError)
    assert err.value.requested_seconds == 3900
    text = str(err.value)
    assert text.startswith(CredentialBudgetExceeded.code)
    assert "3900 s" in text and "timeout 3600 s + grace 300 s" in text
    # Says what to change...
    assert "PROCESS_MAX_CREDENTIAL_SECONDS" in text and "MaxSessionDuration" in text
    # ...without the session policy or any credential material.
    assert '"Statement"' not in text and "s3:PutObject" not in text
    assert "SK-secret" not in text


def test_a_duration_rejection_carries_at_most_a_bounded_slice_of_sts_text():
    sts = FakeSts(error=_sts_error("ValidationError", "DurationSeconds " + "x" * 5000))
    with pytest.raises(CredentialDurationRejected) as err:
        mint_run_credentials(settings(), RUN, 60, sts_client=sts)
    assert len(str(err.value)) < 1000


@pytest.mark.parametrize(
    "error",
    [
        # A validation failure about something else stays our infrastructure.
        _sts_error(
            "ValidationError",
            "1 validation error detected: Value at 'policy' failed to satisfy constraint: "
            "Member must have length less than or equal to 2048",
        ),
        # Only the ValidationError code counts, whatever the text says.
        _sts_error("AccessDenied", "not authorized to perform sts:AssumeRole (DurationSeconds)"),
        _sts_error("RegionDisabledException", "STS is not activated in this region"),
        RuntimeError("DurationSeconds"),
    ],
    ids=["other-validation", "access-denied", "region-disabled", "not-a-client-error"],
)
def test_other_sts_failures_keep_their_infrastructure_classification(error):
    with pytest.raises(RunCredentialsError):
        mint_run_credentials(settings(), RUN, 60, sts_client=FakeSts(error=error))


# ---------------------------------------------------------------------------
# K-3: the profile reaches the daemon — NanoCpus, DeviceRequests, the probe
# ---------------------------------------------------------------------------

_GPU_REQUEST = {"Driver": "nvidia", "Count": -1, "Capabilities": [["gpu"]]}


def _k3_profiles():
    from pipeline.process.hardware import parse_hardware_profiles

    return parse_hardware_profiles(
        {
            "version": 1,
            "profiles": [
                {
                    "id": "standard", "label": "S", "description": "", "tier": "cpu",
                    "accelerator": None, "cpu": {"min": 0.25, "max": 4, "default": 1},
                    "memory_mb": {"min": 128, "max": 16384, "default": 512}, "gpu_count": None,
                    "max_queue_wait_seconds": 60, "image": None,
                    "backend": {"docker": {"capacity": 2}},
                },
                {
                    "id": "gpu-l4", "label": "L4", "description": "", "tier": "gpu",
                    "accelerator": {"vendor": "nvidia", "model": "l4", "memory_gb": 24},
                    "cpu": {"min": 2, "max": 8, "default": 4},
                    "memory_mb": {"min": 8192, "max": 32768, "default": 16384},
                    "gpu_count": {"min": 1, "max": 2, "default": 1},
                    "max_queue_wait_seconds": 7200, "image": "cuda",
                    "backend": {"docker": {"device_requests": [_GPU_REQUEST], "capacity": 1}},
                },
            ],
        }
    )


def _spec(profile="standard", profile_obj=None, **overrides) -> RunSpec:
    base = dict(
        run_id=RUN, process_id=PROC, image="img", env={}, memory_mb=256, timeout_seconds=60,
        cpu=1.0, gpu_count=0,
        profile=profile_obj if profile_obj is not None else _k3_profiles().get(profile),
    )
    base.update(overrides)
    return RunSpec(**base)


def _info_calls(api) -> int:
    return sum(1 for _, p, _ in api.calls if p == "/info")


def test_submit_sets_nanocpus_from_cpu():
    api = FakeApi({"create": {"Id": "c1"}})
    executor_with(api).submit(_spec(cpu=1.5))
    host = api.created_config()["HostConfig"]
    assert host["NanoCpus"] == 1_500_000_000
    assert "DeviceRequests" not in host
    assert _info_calls(api) == 1  # the NCPU check; the answer is cached


def test_a_fractional_cpu_rounds_to_whole_nanocpus():
    api = FakeApi({"create": {"Id": "c1"}})
    executor_with(api).submit(_spec(cpu=0.25))
    assert api.created_config()["HostConfig"]["NanoCpus"] == 250_000_000


def test_an_image_scan_is_not_cpu_limited_by_a_profile():
    import dataclasses

    """A scan's sizing is the image policy's (memory + timeout), not a
    hardware profile's: its RunSpec carries the default cpu, which must not
    silently cap the scanner at one core."""
    api = FakeApi({"create": {"Id": "c1"}})
    spec = _spec(kind="image_scan")
    executor_with(api).submit(dataclasses.replace(spec, profile=None))
    assert "NanoCpus" not in api.created_config()["HostConfig"]


def test_a_cpu_exempt_run_is_not_cpu_capped():
    """K-3 ruling: an extractor run on the default profile (`cpu_exempt`) is
    ingest work and stays uncapped, as it was before K-3."""
    api = FakeApi({"create": {"Id": "c1"}})
    executor_with(api).submit(_spec(cpu=1, cpu_exempt=True))
    assert "NanoCpus" not in api.created_config()["HostConfig"]
    assert _info_calls(api) == 0  # no cap, so no NCPU check


def test_submit_sends_device_requests_when_the_host_has_an_nvidia_runtime():
    api = FakeApi({"create": {"Id": "c1"}, "/info": {"Runtimes": {"nvidia": {}, "runc": {}}}})
    executor_with(api).submit(_spec(profile="gpu-l4", cpu=4, gpu_count=2))
    host = api.created_config()["HostConfig"]
    assert host["DeviceRequests"] == [{"Driver": "nvidia", "Count": 2, "Capabilities": [["gpu"]]}]
    assert host["NanoCpus"] == 4_000_000_000
    # The profile document is not mutated by the Count override.
    assert _k3_profiles().get("gpu-l4").backend["docker"]["device_requests"][0]["Count"] == -1


def test_submit_refuses_gpus_on_a_host_without_the_runtime():
    from pipeline.process.executor import HardwareUnavailable

    api = FakeApi({"create": {"Id": "c1"}, "/info": {"Runtimes": {"runc": {}}}})
    with pytest.raises(
        HardwareUnavailable, match="profile 'gpu-l4' needs an NVIDIA container runtime"
    ):
        executor_with(api).submit(_spec(profile="gpu-l4", cpu=4, gpu_count=1))
    assert not any("create" in p for _, p, _ in api.calls)  # nothing was created


def test_a_gpu_profile_without_device_requests_is_refused_not_launched_gpu_less():
    import dataclasses

    from pipeline.process.executor import HardwareUnavailable
    from pipeline.process.hardware import DockerBackend

    gpu = _k3_profiles().get("gpu-l4")
    bare = dataclasses.replace(gpu, docker=DockerBackend(capacity=1))
    api = FakeApi({"create": {"Id": "c1"}, "/info": {"Runtimes": {"nvidia": {}}}})
    with pytest.raises(HardwareUnavailable, match=r"no backend\.docker\.device_requests"):
        executor_with(api).submit(_spec(profile="gpu-l4", cpu=4, gpu_count=1, profile_obj=bare))
    assert not any("create" in p for _, p, _ in api.calls)


def test_the_runtime_probe_is_cached_per_executor():
    api = FakeApi({"create": {"Id": "c1"}, "/info": {"Runtimes": {"nvidia": {}}}})
    ex = executor_with(api)
    ex.submit(_spec(profile="gpu-l4", cpu=4, gpu_count=1))
    ex.submit(_spec(profile="gpu-l4", cpu=4, gpu_count=1))
    assert _info_calls(api) == 1


def test_an_unreachable_info_endpoint_is_an_executor_fault_not_a_dead_run():
    from pipeline.process.executor import HardwareUnavailable

    api = FakeApi(
        {"create": {"Id": "c1"}, "/info": ExecutorUnavailable("docker GET /info failed: 403")}
    )
    ex = executor_with(api)
    with pytest.raises(ExecutorUnavailable) as err:
        ex.submit(_spec(profile="gpu-l4", cpu=4, gpu_count=1))
    assert not isinstance(err.value, HardwareUnavailable)
    # A failed probe is not cached as "no GPU": the next launch asks again.
    api.responses["/info"] = {"Runtimes": {"nvidia": {}}}
    calls = _info_calls(api)
    ex.submit(_spec(profile="gpu-l4", cpu=4, gpu_count=1))
    assert _info_calls(api) == calls + 1
    assert "DeviceRequests" in api.created_config()["HostConfig"]


def test_more_cpus_than_the_host_has_is_hardware_unavailable():
    """The daemon refuses NanoCpus above its CPU count with a 400 ("Range of
    CPUs is from 0.01 to 4.00, as there are only 4 CPUs available"). That is
    the host not providing what the profile promises — a dead run naming the
    profile, never an endless requeue as an outage."""
    from pipeline.process.executor import HardwareUnavailable

    refusal = EngineHTTPError(
        "docker POST /containers/create failed: 400",
        status=400,
        detail=(
            '{"message":"Range of CPUs is from 0.01 to 4.00,'
            ' as there are only 4 CPUs available"}'
        ),
    )
    api = FakeApi({"create": refusal})
    with pytest.raises(HardwareUnavailable, match="profile 'standard' asks for 4 CPUs"):
        executor_with(api).submit(_spec(cpu=4))


def test_a_403_from_info_kills_a_gpu_run_instead_of_requeueing_forever():
    """K-3 review: a proxy without INFO=1 answers 403. Waiting will not
    change a proxy setting, so a GPU run dies naming the profile."""
    from pipeline.process.executor import HardwareUnavailable

    refused = EngineHTTPError("docker GET /info failed: 403", status=403, detail="Forbidden")
    api = FakeApi({"create": {"Id": "c1"}, "/info": refused})
    with pytest.raises(HardwareUnavailable, match=r"refuses GET /info \(INFO=1\)"):
        executor_with(api).submit(_spec(profile="gpu-l4", cpu=4, gpu_count=1))
    assert not any("create" in p for _, p, _ in api.calls)


def test_a_403_from_info_does_not_stop_a_cpu_run():
    refused = EngineHTTPError("docker GET /info failed: 403", status=403, detail="Forbidden")
    api = FakeApi({"create": {"Id": "c1"}, "/info": refused})
    executor_with(api).submit(_spec(cpu=2))
    assert api.created_config()["HostConfig"]["NanoCpus"] == 2_000_000_000


@pytest.mark.parametrize("stage", ["create", "start"])
def test_a_missing_device_driver_is_hardware_unavailable(stage):
    """The daemon refuses DeviceRequests for a driver it lacks, on create or
    on start by version; that requeued forever as an outage before."""
    from pipeline.process.executor import HardwareUnavailable

    refusal = EngineHTTPError(
        f"docker POST {stage} failed: 500",
        status=500,
        detail=(
            '{"message":"could not select device driver \\"nvidia\\"'
            ' with capabilities: [[gpu]]"}'
        ),
    )
    responses = {"/info": {"Runtimes": {"nvidia": {}}}}
    if stage == "create":
        responses["create"] = refusal
    else:
        responses["create"] = {"Id": "c1"}
        responses["/start"] = refusal
    api = FakeApi(responses)
    with pytest.raises(HardwareUnavailable, match="needs a device driver"):
        executor_with(api).submit(_spec(profile="gpu-l4", cpu=4, gpu_count=1))
    if stage == "start":
        # The created container is reaped, not leaked.
        assert any(m == "DELETE" and "c1" in p for m, p, _ in api.calls)


def test_more_cpus_than_the_daemon_reports_is_refused_before_create():
    from pipeline.process.executor import HardwareUnavailable

    api = FakeApi({"create": {"Id": "c1"}, "/info": {"NCPU": 2}})
    with pytest.raises(
        HardwareUnavailable, match=r"asks for 4 CPUs, more than this Docker host has \(2\)"
    ):
        executor_with(api).submit(_spec(cpu=4))
    assert not any("create" in p for _, p, _ in api.calls)


def test_cpus_within_the_daemon_count_launch():
    api = FakeApi({"create": {"Id": "c1"}, "/info": {"NCPU": 4}})
    executor_with(api).submit(_spec(cpu=4))
    assert api.created_config()["HostConfig"]["NanoCpus"] == 4_000_000_000


# -- K-4: credentials outlive the queue wait (spec §5.4, plan R7/R8) ----------


def test_mint_adds_the_queue_wait_to_the_duration():
    sts = FakeSts(_OK_STS)
    mint_run_credentials(settings(), RUN, 900, queue_wait_seconds=600, sts_client=sts)
    assert sts.kwargs["DurationSeconds"] == 600 + 900 + 300


def test_mint_reports_a_lower_bound_expiry():
    t = dt.datetime(2026, 11, 25, 12, 0, tzinfo=dt.UTC)
    creds = mint_run_credentials(
        settings(), RUN, 900, queue_wait_seconds=600, sts_client=FakeSts(_OK_STS), now=t
    )
    assert creds.expires_at == t + dt.timedelta(seconds=1800)
    # Never part of the run's environment (ADR 0013's env contract).
    assert not any("EXPIR" in name for name in creds.as_env())


def test_the_refusal_names_the_queue_wait():
    with pytest.raises(CredentialBudgetExceeded) as err:
        mint_run_credentials(
            settings(PROCESS_MAX_CREDENTIAL_SECONDS=3600), RUN, 2701, queue_wait_seconds=600,
            sts_client=FakeSts(_OK_STS),
        )
    message = str(err.value)
    assert message.startswith("credential_budget_exceeded")
    assert "max_queue_wait 600 s + timeout 2701 s + grace 300 s" in message
    assert err.value.queue_wait_seconds == 600


def test_a_negative_queue_wait_is_refused():
    with pytest.raises(ValueError):
        mint_run_credentials(settings(), RUN, 900, queue_wait_seconds=-1,
                             sts_client=FakeSts(_OK_STS))


def test_a_scan_mints_without_a_queue_wait():
    from pipeline.images.scan_launch import execute_scan
    from pipeline.process.memory_executor import MemoryExecutor
    from test_image_scan_launch import APPROVED, POLICY, SCAN, FakeStore

    sts = FakeSts(_OK_STS)
    execute_scan(
        MemoryExecutor(), settings(), POLICY, FakeStore(), scan_id=SCAN, image=APPROVED,
        kind="admission", registry_auth=None, sts_client=sts,
    )
    assert sts.kwargs["DurationSeconds"] == max(900, POLICY.scan_timeout_seconds + 300)


def test_status_reports_when_the_run_exited():
    """Review P2: finished_at is FinishedAt, or the on-read kill's own time."""
    done = _inspect("exited", exit_code=1, finished=T0 + dt.timedelta(seconds=3))
    state = _at(FakeApi({"/json": done}), T0).status(RunHandle(id="c1"))
    assert state.finished_at == T0 + dt.timedelta(seconds=3)
    late = T0 + dt.timedelta(seconds=61)
    killed = _at(FakeApi({"/json": _inspect("running", timeout=60)}), late)
    assert killed.status(RunHandle(id="c1")).finished_at == late


def test_the_spec_carries_the_revisions_network_level_and_hosts():
    """K-5 (addendum A18): the Kubernetes executor labels and enforces the
    level, so the spec must carry it (Docker keeps reading `network`)."""
    creds = RunCredentials(
        "AK", "SK", "TOK", "stac-higher", run_staging_prefix(RUN), None, "us-east-1"
    )
    runtime = parse_process_runtime(
        {"kind": "inline_python", "network": {"level": "hosts", "hosts": ["a.example"]}}
    )
    spec = build_run_spec(
        settings(), run_id=RUN, process_id=PROC, runtime=runtime, code="print(1)", env={},
        credentials=creds,
    )
    assert (spec.network_level, spec.network_hosts) == ("hosts", ("a.example",))
    plain = build_run_spec(
        settings(), run_id=RUN, process_id=PROC, runtime=ProcessRuntime(kind="inline_python"),
        code="print(1)", env={}, credentials=creds,
    )
    assert (plain.network_level, plain.network_hosts) == ("isolated", ())


# What Docker Engine really answers at start (captured 2026-12-10): HTTP 400,
# not 500, with runc's chain in front of the reason.
_REAL = (
    "failed to create task for container: failed to create shim task: OCI runtime create "
    "failed: runc create failed: unable to start container process: error during container "
    "init: exec: "
)


@pytest.mark.parametrize(
    ("tail", "reason"),
    [
        ('"/nonexistent": stat /nonexistent: no such file or directory',
         'exec: "/nonexistent": stat /nonexistent: no such file or directory'),
        ('"nope": executable file not found in $PATH',
         'exec: "nope": executable file not found in $PATH'),
        ('"/etc/hostname": permission denied', 'exec: "/etc/hostname": permission denied'),
    ],
)
def test_the_real_engine_answer_for_an_unrunnable_command_names_the_command(tail, reason):
    from pipeline.process.docker_executor import EngineHTTPError, classify_refusal

    err = EngineHTTPError("start", status=400, detail=json.dumps({"message": _REAL + tail}))
    classified = classify_refusal(err, phase="start")
    assert isinstance(classified, RunRejected)
    assert str(classified) == f"the run's command could not be started: {reason}"


def test_a_plain_400_at_start_is_still_a_rejected_configuration():
    from pipeline.process.docker_executor import EngineHTTPError, classify_refusal

    err = EngineHTTPError(
        "create", status=400, detail=json.dumps({"message": "Minimum memory limit allowed is 6MB"})
    )
    classified = classify_refusal(err, phase="create")
    assert isinstance(classified, RunRejected)
    assert "rejected this run's configuration: Minimum memory limit" in str(classified)
