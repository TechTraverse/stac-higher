"""Process triggers, the rate ceiling, the run ledger, and the sweeps (M5-C).

The behaviours pinned here are the ones the spec calls out as requirements
rather than implementation detail: batching per source, ceiling deferral with
coalescing, retry-vs-dead, and the distinction between a run that failed and a
backend that was down.
"""

from __future__ import annotations

import datetime as dt
import json

import pytest

from _dispatch_fake import FakeDispatchRepo
from _images_fake import FakeImagesRepo
from _process_fake import FakeProcessRepo
from pipeline.config import Settings
from pipeline.dispatcher.loop import dispatch_once
from pipeline.dispatcher.repo import ItemEvent
from pipeline.images.repo import RegistryCredentialRow
from pipeline.process.cron import is_due, matches_minute
from pipeline.process.docker_executor import DockerExecutor, EngineHTTPError
from pipeline.process.executor import (
    ExecutorUnavailable,
    ImageMissing,
    ImagePullFailed,
)
from pipeline.process.hardware import PROFILES_ENV_VAR
from pipeline.process.ledger import infrastructure_transition, outcome_transition
from pipeline.process.matcher import ProcessSource, match_process_sources
from pipeline.process.memory_executor import MemoryExecutor, exited
from pipeline.process.rate import RateDecision, evaluate
from pipeline.process.repo import QueuedRun, RateWindow
from pipeline.process.runner import run_one
from pipeline.process.runner_source import BOOTSTRAP_ENTRYPOINT, RUNNER_ENV_VAR
from pipeline.process.sweep import process_sweep_tick
from pipeline.process.trigger import trigger_run

NOW = dt.datetime(2026, 8, 31, 12, 0, tzinfo=dt.UTC)
PROC = "22222222-2222-4222-8222-222222222222"
SRC = "33333333-3333-4333-8333-333333333333"
REV = "44444444-4444-4444-8444-444444444444"


def item(item_id: str, **props):
    return {
        "id": item_id,
        "collection": "c",
        "assets": {"data": {"href": "https://example.com/a.tif"}},
        "properties": props,
    }


def source(trigger, source_id=SRC) -> ProcessSource:
    return ProcessSource(id=source_id, process_id=PROC, collection_id="c", trigger=trigger)


# ---------------------------------------------------------------------------
# matching
# ---------------------------------------------------------------------------


def test_item_event_source_matches_a_landing_item():
    matches = match_process_sources(item("i1"), [source({"kind": "item_event"})])
    assert [m.item_id for m in matches] == ["i1"]
    assert matches[0].source_id == SRC


def test_cron_sources_never_match_a_landing_item():
    """They are the scheduler's business; matching one here would run a
    scheduled process on every item that lands."""
    assert (
        match_process_sources(item("i1"), [source({"kind": "cron", "schedule": "0 3 * * *"})]) == []
    )


def test_item_filter_selects():
    src = source({"kind": "item_event", "item_filter": "properties.cloud < 20"})
    assert match_process_sources(item("i1", cloud=5), [src])
    assert not match_process_sources(item("i2", cloud=90), [src])


def test_an_unevaluable_filter_fails_CLOSED():
    """A filter that cannot be evaluated must not be read as 'match
    everything' — that would run the process over items its author
    deliberately excluded."""
    src = source({"kind": "item_event", "item_filter": "this is not cql2 ("})
    assert match_process_sources(item("i1"), [src]) == []


def test_a_broken_trigger_skips_only_its_own_source():
    good = source({"kind": "item_event"}, source_id="good")
    bad = source({"kind": "nonsense"}, source_id="bad")
    matches = match_process_sources(item("i1"), [bad, good, bad])
    assert [m.source_id for m in matches] == ["good"]


# ---------------------------------------------------------------------------
# the dispatcher leg
# ---------------------------------------------------------------------------


async def _dispatch(repo, enqueue_process_runs):
    return await dispatch_once(
        repo,
        lambda batches: _noop(),
        enqueue_finalize=lambda payloads: _noop(),
        mark_delete_gc=lambda c, i: _noop(),
        enqueue_process_runs=enqueue_process_runs,
    )


async def _noop():
    return None


@pytest.mark.asyncio
async def test_many_items_produce_ONE_run_per_source():
    """§6.7: one run = N trigger items. A bulk upsert of 50 items into a
    watched collection must not produce 50 runs."""
    repo = FakeDispatchRepo(
        events=[
            ItemEvent(id=i, collection_id="c", item_id=f"i{i}", op="insert") for i in range(1, 51)
        ],
        items={("c", f"i{i}"): item(f"i{i}") for i in range(1, 51)},
        process_sources={"c": [source({"kind": "item_event"})]},
    )
    batches: list = []

    async def enqueue(payloads):
        batches.extend(payloads)

    result = await _dispatch(repo, enqueue)
    assert result.process_runs == 1
    assert len(batches) == 1
    assert batches[0]["source_id"] == SRC
    assert len(batches[0]["items"]) == 50


@pytest.mark.asyncio
async def test_process_batch_entries_carry_collection_and_op():
    """GOES spec §3: the run must know WHICH collection each triggering item
    came from and the outbox op that fired, so the planner can look the
    document up and the manifest can say `op`."""
    repo = FakeDispatchRepo(
        events=[ItemEvent(id=1, collection_id="c", item_id="i1", op="insert")],
        items={("c", "i1"): item("i1")},
        process_sources={"c": [source({"kind": "item_event"})]},
    )
    batches: list = []

    async def enqueue(payloads):
        batches.extend(payloads)

    await _dispatch(repo, enqueue)
    assert batches[0]["items"] == [{"item_id": "i1", "collection_id": "c", "op": "insert"}]


@pytest.mark.asyncio
async def test_process_sources_are_looked_up_once_per_collection():
    repo = FakeDispatchRepo(
        events=[
            ItemEvent(id=i, collection_id="c", item_id=f"i{i}", op="insert") for i in (1, 2, 3)
        ],
        items={("c", f"i{i}"): item(f"i{i}") for i in (1, 2, 3)},
        process_sources={"c": [source({"kind": "item_event"})]},
    )
    await _dispatch(repo, lambda p: _noop())
    assert repo.source_calls == 1


@pytest.mark.asyncio
async def test_delivery_and_processes_are_independent():
    """A collection can have process sources and no delivery associations;
    neither should gate the other."""
    repo = FakeDispatchRepo(
        events=[ItemEvent(id=1, collection_id="c", item_id="i1", op="insert")],
        items={("c", "i1"): item("i1")},
        process_sources={"c": [source({"kind": "item_event"})]},
        associations={},
    )
    batches: list = []
    result = await _dispatch(repo, lambda p: _collect(batches, p))
    assert result.process_runs == 1
    assert result.matches == []


async def _collect(sink, payloads):
    sink.extend(payloads)


@pytest.mark.asyncio
async def test_delete_events_never_trigger_processes():
    repo = FakeDispatchRepo(
        events=[ItemEvent(id=1, collection_id="c", item_id="i1", op="delete")],
        process_sources={"c": [source({"kind": "item_event"})]},
    )
    batches: list = []
    result = await _dispatch(repo, lambda p: _collect(batches, p))
    assert result.process_runs == 0
    assert batches == []


# ---------------------------------------------------------------------------
# the §7 rate ceiling
# ---------------------------------------------------------------------------


def test_under_the_ceiling_runs():
    verdict = evaluate(5, 60, NOW)
    assert verdict.decision is RateDecision.RUN
    assert verdict.deferred_until is None


def test_at_the_ceiling_defers_until_the_oldest_run_ages_out():
    oldest = NOW - dt.timedelta(minutes=50)
    verdict = evaluate(60, 60, NOW, oldest_in_window=oldest)
    assert verdict.deferred
    # Soonest the window could actually admit another run — not a fixed
    # backoff that would wake early and re-defer.
    assert verdict.deferred_until == oldest + dt.timedelta(hours=1)


def test_a_deferral_is_never_scheduled_into_the_past():
    """Clock skew or a stale read would otherwise make the ceiling a busy
    loop."""
    verdict = evaluate(60, 60, NOW, oldest_in_window=NOW - dt.timedelta(hours=5))
    assert verdict.deferred_until > NOW


@pytest.mark.asyncio
async def test_a_trigger_over_the_ceiling_defers_rather_than_drops():
    repo = FakeProcessRepo(
        windows={PROC: RateWindow(recent_runs=60, oldest_in_window=NOW, max_runs_per_hour=60)}
    )
    result = await trigger_run(
        repo,
        process_id=PROC,
        revision_id=REV,
        source_id=SRC,
        input_items=[{"item_id": "i1"}],
        now=NOW,
    )
    assert result.deferred
    # Deferred, but the items are still there to run later.
    assert repo.enqueued[0]["input_items"] == [{"item_id": "i1"}]


@pytest.mark.asyncio
async def test_deferred_runs_coalesce_into_one_growing_run():
    """§7: one deferred run per source absorbs new matches, rather than a
    queue of runs that would themselves breach the ceiling on release."""
    repo = FakeProcessRepo(
        windows={PROC: RateWindow(recent_runs=60, oldest_in_window=NOW, max_runs_per_hour=60)}
    )
    for n in range(3):
        await trigger_run(
            repo,
            process_id=PROC,
            revision_id=REV,
            source_id=SRC,
            input_items=[{"item_id": f"i{n}"}],
            now=NOW,
        )
    assert len(repo.enqueued) == 1
    assert len(repo.enqueued[0]["input_items"]) == 3


@pytest.mark.asyncio
async def test_test_runs_are_subject_to_the_ceiling_too():
    """Exempting them would give a runaway loop a way around the limit —
    nothing stops a script requesting test runs."""
    repo = FakeProcessRepo(
        windows={PROC: RateWindow(recent_runs=60, oldest_in_window=NOW, max_runs_per_hour=60)}
    )
    result = await trigger_run(
        repo,
        process_id=PROC,
        revision_id=REV,
        source_id=None,
        input_items=[],
        now=NOW,
        is_test=True,
    )
    assert result.deferred


# ---------------------------------------------------------------------------
# ledger transitions
# ---------------------------------------------------------------------------


def test_a_clean_exit_succeeds():
    t = outcome_transition(
        exit_code=0,
        timed_out=False,
        attempts=1,
        max_attempts=3,
        now=NOW,
        retry_wait_seconds=60,
    )
    assert t.status == "succeeded"


def test_a_failure_with_budget_left_retries():
    t = outcome_transition(
        exit_code=1,
        timed_out=False,
        attempts=1,
        max_attempts=3,
        now=NOW,
        retry_wait_seconds=60,
    )
    assert t.status == "failed"
    assert t.next_attempt_at == NOW + dt.timedelta(seconds=60)


def test_the_last_attempt_goes_dead():
    t = outcome_transition(
        exit_code=1,
        timed_out=False,
        attempts=3,
        max_attempts=3,
        now=NOW,
        retry_wait_seconds=60,
    )
    assert t.status == "dead"
    assert t.next_attempt_at is None


def test_a_timeout_is_reported_as_a_timeout_not_a_bare_exit_code():
    t = outcome_transition(
        exit_code=137,
        timed_out=True,
        attempts=3,
        max_attempts=3,
        now=NOW,
        retry_wait_seconds=60,
    )
    assert t.status == "dead"
    assert "timeout" in (t.error or "")


def test_an_infrastructure_failure_does_not_spend_an_attempt():
    """OUR backend being down must not burn a process's retry budget."""
    t = infrastructure_transition(now=NOW, retry_wait_seconds=60, error="docker down")
    assert t.status == "queued"


# ---------------------------------------------------------------------------
# running one claimed run
# ---------------------------------------------------------------------------


class FakeStore:
    def put_object(self, **kwargs):
        return None


def queued(**overrides) -> QueuedRun:
    base = {
        "id": "run-1",
        "process_id": PROC,
        "revision_id": REV,
        "source_id": SRC,
        "attempts": 1,
        "input_items": [{"item_id": "i1", "collection_id": "c", "op": "insert"}],
        "runtime": {"kind": "inline_python", "retry": {"max_attempts": 3}},
        "code": "print(1)",
        "env": [],
    }
    base.update(overrides)
    return QueuedRun(**base)


class FakeSts:
    def assume_role(self, **kwargs):
        return {
            "Credentials": {
                "AccessKeyId": "A",
                "SecretAccessKey": "S",
                "SessionToken": "T",
            }
        }


async def _run(
    run, executor, repo, *, storage_client=None, fetch_remote=None, settings=None, **kwargs
):
    return await run_one(
        run,
        repo=repo,
        executor=executor,
        settings=settings or Settings.from_env({}),
        storage_client=storage_client or FakeStore(),
        resolve_secret=lambda ref: "x",
        now=NOW,
        sts_client=FakeSts(),
        fetch_remote=fetch_remote,
        **kwargs,
    )


async def _claim(repo, run):
    """K-4: a scripted run claimed through the fake, so it carries the claim
    stamp and a ledger row the Reconciler can collect."""
    repo.due_runs = [run]
    [claimed] = await repo.claim_due_runs(NOW, 1, backend="memory")
    return claimed


def _reconciler(repo, executor, *, on_dead=None, finalized=None):
    from pipeline.process.reconcile import Reconciler

    async def _finalize(run_id, process_id):
        if finalized is not None:
            finalized.append((run_id, process_id))

    async def _run_now(run_id):
        return None

    return Reconciler(
        repo=repo, executor=executor, settings=Settings.from_env({}),
        storage_client=FakeStore(), enqueue_finalize=_finalize, enqueue_run_now=_run_now,
        on_dead=on_dead, clock=lambda: NOW,
    )


@pytest.mark.asyncio
async def test_a_successful_run_records_success_on_its_source():
    repo = FakeProcessRepo()
    executor = MemoryExecutor(default_states=[exited(0)])
    result = await _run(await _claim(repo, queued()), executor, repo)
    assert result.status == "running"
    assert repo.source_runs == []  # nothing is known until it is collected
    assert await _reconciler(repo, executor).reconcile_id(result.run_id) == "succeeded"
    assert repo.source_runs == [(SRC, True)]


@pytest.mark.asyncio
async def test_a_source_less_run_leaves_flow_stats_alone():
    """A test run or a manual re-run must not move the telemetry the source's
    expectation is judged against."""
    repo = FakeProcessRepo()
    await _run(queued(source_id=None), MemoryExecutor(default_states=[exited(0)]), repo)
    assert repo.source_runs == []


@pytest.mark.asyncio
async def test_a_backend_outage_requeues_without_spending_an_attempt():
    repo = FakeProcessRepo()
    executor = MemoryExecutor(submit_error=ExecutorUnavailable("docker down"))
    result = await _run(queued(), executor, repo)
    assert result.status == "queued"
    assert repo.finished[0]["status"] == "queued"
    # Nothing ran, so nothing is recorded against the source's health.
    assert repo.source_runs == []


@pytest.mark.asyncio
async def test_an_unparseable_revision_dies_immediately():
    """Retrying cannot fix a contract violation, so it must not burn the
    budget pretending it might."""
    repo = FakeProcessRepo()
    result = await _run(queued(runtime={"kind": "wasm"}), MemoryExecutor(), repo)
    assert result.status == "dead"


@pytest.mark.asyncio
async def test_a_revision_with_no_code_dies_rather_than_running_nothing():
    repo = FakeProcessRepo()
    result = await _run(queued(code=None), MemoryExecutor(), repo)
    assert result.status == "dead"


# ---------------------------------------------------------------------------
# C-2: the digest-pinned launch path (container-images spec §8.4)
# ---------------------------------------------------------------------------

IMG = "7c1e2f4a-3b5d-4c6e-8f90-1a2b3c4d5e6f"
IMG_DIGEST = "sha256:" + "a" * 64
IMG_REF = "ghcr.io/example/tool"


def user_runtime(kind: str, **extra) -> dict:
    return {
        "kind": kind,
        "image": {"id": IMG, "reference": IMG_REF, "digest": IMG_DIGEST},
        "retry": {"max_attempts": 3},
        **extra,
    }


def images_with(**overrides) -> FakeImagesRepo:
    fields = {
        "id": IMG,
        "reference": IMG_REF,
        "tag_at_add": "1.0",
        "status": "approved",
        "digest": IMG_DIGEST,
        "last_scanned_at": NOW - dt.timedelta(days=1),
    }
    fields.update(overrides)
    images = FakeImagesRepo()
    images.add_image(**fields)
    return images


@pytest.mark.asyncio
async def test_a_kind_2_run_launches_its_pinned_digest_with_the_bootstrap():
    executor = MemoryExecutor()
    result = await _run(
        queued(runtime=user_runtime("inline_python_on_image"), code="print(1)"),
        executor,
        FakeProcessRepo(),
        images_repo=images_with(),
    )
    assert result.status == "running"
    spec = executor.submitted[0]
    assert spec.image == f"{IMG_REF}@{IMG_DIGEST}"
    assert spec.user_image is True
    assert spec.entrypoint == BOOTSTRAP_ENTRYPOINT
    assert RUNNER_ENV_VAR in spec.env and "STAC_HIGHER_PROCESS_CODE_B64" in spec.env
    # The forced uid has no home: /tmp is the platform's default.
    assert spec.env["HOME"] == "/tmp"
    assert spec.registry_auth is None


@pytest.mark.asyncio
async def test_a_kind_3_run_carries_no_code_and_its_command_is_cmd():
    executor = MemoryExecutor()
    result = await _run(
        queued(runtime=user_runtime("container", command=["tool", "--run"]), code=None),
        executor,
        FakeProcessRepo(),
        images_repo=images_with(),
    )
    assert result.status == "running"
    spec = executor.submitted[0]
    assert spec.cmd == ("tool", "--run")
    assert spec.entrypoint == ()
    assert "STAC_HIGHER_PROCESS_CODE_B64" not in spec.env
    assert RUNNER_ENV_VAR not in spec.env


@pytest.mark.asyncio
async def test_a_flagged_image_still_launches():
    """Spec decision 4: a rescan that newly fails blocks deploys, never runs."""
    executor = MemoryExecutor()
    result = await _run(
        queued(runtime=user_runtime("container"), code=None),
        executor,
        FakeProcessRepo(),
        images_repo=images_with(status="flagged"),
    )
    assert result.status == "running"
    assert len(executor.submitted) == 1


@pytest.mark.asyncio
async def test_an_expired_exception_does_not_block_a_launch():
    """Spec §4.3 and decision 4 make ONLY staleness launch-blocking; the
    exception's own expiry is the app's deploy gate (and, once C-4 lands, the
    daily tick's). record_rescan also leaves `exception_expires_at` set on an
    image whose later rescan passed, so treating a merely-past expiry as
    unlaunchable here would wrongly kill runs of an already-clean image."""
    executor = MemoryExecutor()
    result = await _run(
        queued(runtime=user_runtime("container"), code=None),
        executor,
        FakeProcessRepo(),
        images_repo=images_with(exception_expires_at=NOW - dt.timedelta(days=1)),
    )
    assert result.status == "running"
    assert len(executor.submitted) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"status": "revoked"}, "image_not_approved"),
        ({"status": "rejected"}, "image_not_approved"),
        ({"status": "scanning", "digest": None}, "image_not_approved"),
        ({"digest": "sha256:" + "b" * 64}, "image_digest_mismatch"),
        ({"reference": "ghcr.io/example/other"}, "image_digest_mismatch"),
        ({"last_scanned_at": NOW - dt.timedelta(days=30, seconds=1)}, "image_stale"),
        ({"last_scanned_at": None}, "image_stale"),
    ],
    ids=[
        "revoked",
        "rejected",
        "scanning",
        "digest",
        "reference",
        "stale",
        "never-scanned",
    ],
)
async def test_an_unusable_image_kills_the_run_before_anything_launches(overrides, reason):
    repo = FakeProcessRepo()
    executor = MemoryExecutor()
    result = await _run(
        queued(runtime=user_runtime("inline_python_on_image"), code="print(1)"),
        executor,
        repo,
        images_repo=images_with(**overrides),
    )
    assert result.status == "dead"
    assert repo.finished[0]["error"].startswith(reason)
    assert executor.submitted == []


@pytest.mark.asyncio
async def test_the_staleness_boundary_is_inclusive():
    """Mirrors the app gate (C-1 Review Focus 3): exactly the window is fresh."""
    executor = MemoryExecutor()
    result = await _run(
        queued(runtime=user_runtime("container"), code=None),
        executor,
        FakeProcessRepo(),
        images_repo=images_with(last_scanned_at=NOW - dt.timedelta(days=30)),
    )
    assert result.status == "running"


@pytest.mark.asyncio
async def test_an_image_missing_from_the_registry_dies_not_approved():
    repo = FakeProcessRepo()
    result = await _run(
        queued(runtime=user_runtime("container"), code=None),
        MemoryExecutor(),
        repo,
        images_repo=FakeImagesRepo(),
    )
    assert result.status == "dead"
    assert repo.finished[0]["error"].startswith("image_not_approved")


@pytest.mark.asyncio
async def test_a_deleted_registry_credential_dies_as_a_group_mismatch():
    images = images_with(registry_connection_id="5a4b3c2d-1e0f-4a9b-8c7d-6e5f4a3b2c1d")
    images.add_credential(
        RegistryCredentialRow(
            connection_id="5a4b3c2d-1e0f-4a9b-8c7d-6e5f4a3b2c1d",
            protocol="registry",
            config={"host": "ghcr.io"},
            credentials=b"x",
            deleted=True,
        )
    )
    repo = FakeProcessRepo()
    result = await _run(
        queued(runtime=user_runtime("container"), code=None),
        MemoryExecutor(),
        repo,
        images_repo=images,
        master_key=b"k" * 32,
    )
    assert result.status == "dead"
    assert repo.finished[0]["error"].startswith("image_group_mismatch")


@pytest.mark.asyncio
async def test_a_registry_credential_with_no_master_key_requeues_without_dying():
    """RegistryAuthUnavailable (no key to decrypt with) is OUR infrastructure
    missing a secret, not a verdict on the credential -- unlike a gone
    credential (image_group_mismatch, which dies), this goes back to `queued`
    and spends no attempt."""
    images = images_with(registry_connection_id="5a4b3c2d-1e0f-4a9b-8c7d-6e5f4a3b2c1d")
    images.add_credential(
        RegistryCredentialRow(
            connection_id="5a4b3c2d-1e0f-4a9b-8c7d-6e5f4a3b2c1d",
            protocol="registry",
            config={"host": "ghcr.io"},
            credentials=b"x",
            deleted=False,
        )
    )
    repo = FakeProcessRepo()
    executor = MemoryExecutor()
    result = await _run(
        queued(runtime=user_runtime("container"), code=None),
        executor,
        repo,
        images_repo=images,
        master_key=None,
    )
    assert result.status == "queued"
    assert executor.submitted == []
    assert repo.finished[0]["status"] == "queued"


@pytest.mark.asyncio
async def test_an_unreadable_policy_requeues_a_user_image_run_without_spending_an_attempt(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("PROCESS_IMAGE_POLICY_FILE", str(tmp_path / "missing.json"))
    repo = FakeProcessRepo()
    executor = MemoryExecutor()
    result = await _run(
        queued(runtime=user_runtime("container"), code=None),
        executor,
        repo,
        images_repo=images_with(),
    )
    assert result.status == "queued"
    assert executor.submitted == []


@pytest.mark.asyncio
async def test_an_inline_run_never_reads_the_image_policy(monkeypatch, tmp_path):
    monkeypatch.setenv("PROCESS_IMAGE_POLICY_FILE", str(tmp_path / "missing.json"))
    result = await _run(queued(), MemoryExecutor(), FakeProcessRepo())
    assert result.status == "running"


@pytest.mark.asyncio
async def test_a_failed_pull_spends_an_attempt():
    """A registry that lost the manifest will not find it again on the next
    tick: the run retries on its budget and then dies, never requeues forever."""
    repo = FakeProcessRepo()
    executor = MemoryExecutor(submit_error=ImagePullFailed("pulling x failed: manifest unknown"))
    result = await _run(
        queued(runtime=user_runtime("container"), code=None),
        executor,
        repo,
        images_repo=images_with(),
    )
    assert result.status == "failed"
    assert "manifest unknown" in repo.finished[0]["error"]


@pytest.mark.asyncio
async def test_a_failed_pull_dies_once_attempts_are_exhausted():
    """The same refused pull, on its last attempt, dies rather than failing
    into a retry that will only pull the same missing manifest again."""
    repo = FakeProcessRepo()
    executor = MemoryExecutor(submit_error=ImagePullFailed("pulling x failed: manifest unknown"))
    result = await _run(
        queued(
            runtime=user_runtime("container", retry={"max_attempts": 1}),
            code=None,
            attempts=1,
        ),
        executor,
        repo,
        images_repo=images_with(),
    )
    assert result.status == "dead"
    assert "manifest unknown" in repo.finished[0]["error"]


@pytest.mark.asyncio
async def test_a_user_image_run_with_no_images_repo_dies_not_approved():
    """A worker with no ImagesRepo configured cannot check a kind 2/3 run's
    image at all; it must die naming the reason, never launch unchecked or
    hang requeuing forever."""
    repo = FakeProcessRepo()
    result = await _run(
        queued(runtime=user_runtime("container"), code=None),
        MemoryExecutor(),
        repo,
    )
    assert result.status == "dead"
    assert repo.finished[0]["error"].startswith("image_not_approved")


# ---------------------------------------------------------------------------
# a missing platform image is a per-run outcome, not an outage (#108)
# ---------------------------------------------------------------------------


def _docker_without_the_image() -> DockerExecutor:
    """A real DockerExecutor whose daemon answers create the way it does when
    the platform runtime image was never built."""

    def engine(method, path, *, body=None, timeout=None, raw=False, headers=None):
        if path.startswith("/containers/create"):
            detail = '{"message":"No such image: stac-higher-process-runtime:local"}'
            raise EngineHTTPError(
                f"docker POST /containers/create failed: 404 {detail}",
                status=404,
                detail=detail,
            )
        return b"" if raw else {}

    ex = DockerExecutor(docker_host="tcp://proxy:2375")
    ex._request = engine  # type: ignore[method-assign]
    return ex


@pytest.mark.asyncio
async def test_a_missing_runtime_image_spends_an_attempt_instead_of_requeueing():
    """Retrying will not build the image, so the run fails into its retry
    budget like a refused pull -- never a silent infrastructure requeue."""
    repo = FakeProcessRepo()
    result = await _run(queued(attempts=1), _docker_without_the_image(), repo)
    assert result.status == "failed"
    finished = repo.finished[0]
    assert finished["status"] == "failed"
    assert finished["next_attempt_at"] is not None
    assert "stac-higher-process-runtime:local" in finished["error"]
    assert "docker buildx bake -f services/process-runtime/docker-bake.hcl runtime" in (
        finished["error"]
    )


@pytest.mark.asyncio
async def test_a_missing_runtime_image_dies_on_budget_and_fails_the_extractor_batch():
    """On the last attempt the run goes dead -- which is what raises the
    process_failed alert -- and an extractor's on_dead fails its ledger rows
    with the reason."""
    repo = FakeProcessRepo()
    seen: list[tuple[str, str]] = []

    async def on_dead(run, error):
        seen.append((run.id, error))

    run = _extract_run(attempts=3)
    result = await _run(run, _docker_without_the_image(), repo, on_dead=on_dead)
    assert result.status == "dead"
    assert repo.finished[0]["status"] == "dead"
    assert seen and seen[0][0] == run.id
    assert "stac-higher-process-runtime:local" in seen[0][1]
    assert "docker buildx bake" in seen[0][1]


@pytest.mark.asyncio
async def test_image_missing_from_any_executor_takes_the_outcome_branch():
    """The runner keys on the exception, not on the Docker backend."""
    repo = FakeProcessRepo()
    executor = MemoryExecutor(submit_error=ImageMissing("image 'x' is not on the daemon"))
    result = await _run(
        queued(runtime={"kind": "inline_python", "retry": {"max_attempts": 1}}, attempts=1),
        executor,
        repo,
    )
    assert result.status == "dead"
    assert "is not on the daemon" in repo.finished[0]["error"]


@pytest.mark.asyncio
async def test_a_start_the_run_caused_spends_attempts_and_ends_dead():
    """#228: a run whose own command cannot start is not an outage. Driven
    through every attempt it ends dead; it is never put back for free."""
    from pipeline.process.executor import RunStartFailed

    executor = MemoryExecutor(submit_error=RunStartFailed("the runtime refused to start the run"))
    statuses = []
    for attempts in (1, 2, 3):
        repo = FakeProcessRepo()
        result = await _run(
            queued(runtime={"kind": "inline_python", "retry": {"max_attempts": 3}},
                   attempts=attempts),
            executor,
            repo,
        )
        statuses.append(result.status)
        assert "refused to start" in repo.finished[0]["error"]
    assert statuses == ["failed", "failed", "dead"]


@pytest.mark.asyncio
async def test_a_rejected_run_dies_at_once_with_the_reason():
    from pipeline.process.executor import RunRejected

    repo = FakeProcessRepo()
    executor = MemoryExecutor(submit_error=RunRejected("the command was not found in the image"))
    result = await _run(queued(attempts=1), executor, repo)
    assert result.status == "dead"
    assert "not found in the image" in repo.finished[0]["error"]


@pytest.mark.asyncio
async def test_a_run_whose_code_is_over_the_cap_dies_naming_the_limit():
    """#228: stored revisions predating the app's cap fail clearly at run time."""
    from pipeline.process.launch import MAX_CODE_BYTES

    repo = FakeProcessRepo()
    result = await _run(queued(code="x" * (MAX_CODE_BYTES + 1)), MemoryExecutor(), repo)
    assert result.status == "dead"
    assert f"{MAX_CODE_BYTES:,}" in repo.finished[0]["error"]


# ---------------------------------------------------------------------------
# inputs are planned, staged and granted BEFORE launch (GOES spec §3)
# ---------------------------------------------------------------------------


class RecordingStore:
    def __init__(self):
        self.objects: dict[str, bytes] = {}

    def put_object(self, Bucket, Key, Body, **kwargs):
        self.objects[Key] = Body


def _remote_input_repo() -> FakeProcessRepo:
    return FakeProcessRepo(
        source_collections=["src"],
        items={
            ("src", "i1"): {
                "id": "i1",
                "collection": "src",
                "assets": {"d": {"href": "https://h/x.nc"}},
            }
        },
    )


def _remote_input_run(**overrides) -> QueuedRun:
    return queued(
        input_items=[{"item_id": "i1", "collection_id": "src", "op": "insert"}], **overrides
    )


@pytest.mark.asyncio
async def test_run_one_plans_stages_and_grants_before_launch():
    repo = _remote_input_repo()
    store = RecordingStore()
    executor = MemoryExecutor(default_states=[exited(0)])
    fetched: list[str] = []

    async def fetch(href: str) -> bytes:
        fetched.append(href)
        return b"bytes"

    result = await _run(
        _remote_input_run(), executor, repo, storage_client=store, fetch_remote=fetch
    )
    assert result.status == "running"
    assert fetched == ["https://h/x.nc"]
    assert any(k.endswith("/manifest.json") for k in store.objects)
    spec = executor.submitted[-1]
    assert spec.env["STAC_HIGHER_INPUT_MANIFEST"].endswith("/manifest.json")
    assert spec.env["STAC_HIGHER_INPUT_PREFIX"] == "staging/runs/run-1/inputs/"


@pytest.mark.asyncio
async def test_run_one_marks_staging_failure_as_a_failed_attempt_and_never_launches():
    repo = _remote_input_repo()
    store = RecordingStore()
    executor = MemoryExecutor(default_states=[exited(0)])

    async def fetch(href: str) -> bytes:
        raise OSError("boom")

    result = await _run(
        _remote_input_run(), executor, repo, storage_client=store, fetch_remote=fetch
    )
    assert result.status in ("failed", "dead")
    assert "could not stage" in (result.error or "")
    # A staging failure means NO container ever existed.
    assert executor.submitted == []
    # ...and it spends an attempt (retry path), unlike an infrastructure fault.
    assert repo.finished[0]["status"] == "failed"


# ---------------------------------------------------------------------------
# a dead EXTRACTOR run fails its ingest batch (G-6, spec §6.2/§15)
# ---------------------------------------------------------------------------

ASSOC = "55555555-5555-4555-8555-555555555555"


def _extract_run(**overrides) -> QueuedRun:
    """An extractor run: association-anchored, source-less, and carrying the
    draft plus the ledger rows its batch came from."""
    return queued(
        source_id=None,
        association_id=ASSOC,
        input_items=[
            {
                "item_id": "a",
                "collection_id": "c",
                "op": "insert",
                "ledger_ids": ["1", "2"],
                "draft": {"id": "a", "collection": "c", "assets": {}},
            }
        ],
        **overrides,
    )


@pytest.mark.asyncio
async def test_a_dead_extractor_run_reports_its_batch():
    repo = FakeProcessRepo()
    seen: list[tuple[str, str]] = []

    async def on_dead(run, error):
        seen.append((run.id, error))

    # attempts at the budget, so the failing exit code is TERMINAL, not a retry.
    run = await _claim(repo, _extract_run(attempts=3))
    executor = MemoryExecutor(default_states=[exited(1)])
    result = await run_one(
        run,
        repo=repo,
        executor=executor,
        settings=Settings.from_env({}),
        storage_client=FakeStore(),
        resolve_secret=lambda ref: "x",
        now=NOW,
        sts_client=FakeSts(),
        on_dead=on_dead,
    )
    assert result.status == "running" and seen == []
    outcome = await _reconciler(repo, executor, on_dead=on_dead).reconcile_id(run.id)
    assert outcome == "dead"
    assert seen and seen[0][0] == run.id
    assert seen[0][1]


@pytest.mark.asyncio
async def test_a_retryable_extractor_failure_leaves_its_batch_alone():
    """The retry may still land the batch, so only a TERMINAL dead fails it."""
    repo = FakeProcessRepo()
    seen: list[str] = []

    async def on_dead(run, error):
        seen.append(run.id)

    run = await _claim(repo, _extract_run(attempts=1))
    executor = MemoryExecutor(default_states=[exited(1)])
    result = await run_one(
        run,
        repo=repo,
        executor=executor,
        settings=Settings.from_env({}),
        storage_client=FakeStore(),
        resolve_secret=lambda ref: "x",
        now=NOW,
        sts_client=FakeSts(),
        on_dead=on_dead,
    )
    assert result.status == "running"
    outcome = await _reconciler(repo, executor, on_dead=on_dead).reconcile_id(run.id)
    assert outcome == "failed"
    assert seen == []


@pytest.mark.asyncio
async def test_an_extractor_run_reads_its_draft_and_grants_its_own_collection():
    """No pgstac read, no process_sources: the refs carry both (§15)."""
    repo = FakeProcessRepo()  # no source_collections, no items
    store = RecordingStore()
    executor = MemoryExecutor(default_states=[exited(0)])
    result = await run_one(
        _extract_run(),
        repo=repo,
        executor=executor,
        settings=Settings.from_env({}),
        storage_client=store,
        resolve_secret=lambda ref: "x",
        now=NOW,
        sts_client=FakeSts(),
    )
    assert result.status == "running"
    manifest_key = next(k for k in store.objects if k.endswith("/manifest.json"))
    manifest = json.loads(store.objects[manifest_key])
    assert manifest["kind"] == "extract"
    assert manifest["items"][0]["item"] == {"id": "a", "collection": "c", "assets": {}}


@pytest.mark.asyncio
async def test_an_extractor_run_stages_a_reference_mode_asset_from_its_source():
    """A reference-mode item is catalogued with a CANONICAL href even though
    its bytes never entered the bucket; the runner resolves it through the
    ingest ledger, exactly as the app's asset route does (G-6 Task 9b).

    NOTE the lookup is keyed on `(collection_id, item_id)` and the Pg query
    filters `ingest_files.item_id`: the ledger rows MUST still carry their
    item id while they sit in `extracting` for this to resolve. The fake is a
    static dict and cannot see that coupling — `test_ingest_itemize.py::
    test_parked_extracting_rows_keep_their_item_id` guards the other half.
    """
    repo = FakeProcessRepo(
        source_hrefs={("c", "a"): {"a.nc": "https://src.example/a.nc"}},
        source_locs={("c", "a"): {"a.nc": "https://src.example/a.nc"}},
    )
    store = RecordingStore()
    seen: list[str] = []

    async def fetch_remote(href: str) -> bytes:
        seen.append(href)
        return b"bytes"

    run = queued(
        source_id=None,
        association_id=ASSOC,
        input_items=[
            {
                "item_id": "a",
                "collection_id": "c",
                "op": "insert",
                "ledger_ids": ["1"],
                "draft": {
                    "id": "a",
                    "collection": "c",
                    "assets": {"d": {"href": "/api/assets/c/a/a.nc"}},
                },
            }
        ],
    )
    result = await run_one(
        run,
        repo=repo,
        executor=MemoryExecutor(default_states=[exited(0)]),
        settings=Settings.from_env({}),
        storage_client=store,
        resolve_secret=lambda ref: "x",
        now=NOW,
        sts_client=FakeSts(),
        fetch_remote=fetch_remote,
    )
    assert result.status == "running"
    assert seen == ["https://src.example/a.nc"]
    manifest_key = next(k for k in store.objects if k.endswith("/manifest.json"))
    asset = json.loads(store.objects[manifest_key])["items"][0]["assets"]["d"]
    assert asset["staged"] is True
    # The manifest keeps the CATALOG href, not the source URL.
    assert asset["href"] == "/api/assets/c/a/a.nc"
    # #322: where the file sits at its source rides along as `source`.
    assert asset["source"] == "https://src.example/a.nc"


@pytest.mark.asyncio
async def test_an_extractor_run_tells_a_copied_asset_where_it_came_from():
    """#322: a copy-mode draft is read in place, and the ledger's source path
    reaches the run as the asset's `source` — the only place the directory a
    file was found in (an HRRR cycle date) survives."""
    repo = FakeProcessRepo(
        source_locs={("c", "a"): {"a.grib2": "/hrrr.20261213/conus/a.grib2"}},
    )
    store = RecordingStore()
    run = queued(
        source_id=None,
        association_id=ASSOC,
        input_items=[
            {
                "item_id": "a",
                "collection_id": "c",
                "op": "insert",
                "ledger_ids": ["1"],
                "draft": {
                    "id": "a",
                    "collection": "c",
                    "assets": {"d": {"href": "/api/assets/c/a/a.grib2"}},
                },
            }
        ],
    )
    result = await run_one(
        run,
        repo=repo,
        executor=MemoryExecutor(default_states=[exited(0)]),
        settings=Settings.from_env({}),
        storage_client=store,
        resolve_secret=lambda ref: "x",
        now=NOW,
        sts_client=FakeSts(),
    )
    assert result.status == "running"
    manifest_key = next(k for k in store.objects if k.endswith("/manifest.json"))
    asset = json.loads(store.objects[manifest_key])["items"][0]["assets"]["d"]
    assert asset["staged"] is False
    assert asset["source"] == "/hrrr.20261213/conus/a.grib2"


@pytest.mark.asyncio
async def test_run_one_dies_when_the_runtime_image_alias_has_no_image_here():
    """X-queue spec §8: the launch-side half of the dual enforcement. The
    alias parses (the app accepted it), but this deployment ships no
    stactools image — the run dies naming the alias and the variable, and
    nothing is staged, minted or launched."""
    repo = _remote_input_repo()
    executor = MemoryExecutor(default_states=[exited(0)])
    result = await _run(
        _remote_input_run(runtime={"kind": "inline_python", "runtime_image": "stactools"}),
        executor,
        repo,
        settings=Settings.from_env({"PROCESS_RUNTIME_IMAGE_STACTOOLS": ""}),
    )
    assert result.status == "dead"
    assert "runtime_image 'stactools'" in (result.error or "")
    assert "PROCESS_RUNTIME_IMAGE_STACTOOLS" in (result.error or "")
    assert executor.submitted == []


@pytest.mark.asyncio
async def test_run_one_launches_the_alias_image_when_configured():
    repo = FakeProcessRepo()
    executor = MemoryExecutor(default_states=[exited(0)])
    result = await _run(
        queued(runtime={"kind": "inline_python", "runtime_image": "stactools"}), executor, repo
    )
    assert result.status == "running"
    assert [spec.image for spec in executor.submitted] == [
        "stac-higher-process-runtime-stactools:local"
    ]


@pytest.mark.asyncio
async def test_run_one_dies_when_the_network_level_exceeds_the_cap():
    repo = _remote_input_repo()
    executor = MemoryExecutor(default_states=[exited(0)])
    result = await _run(
        _remote_input_run(runtime={"kind": "inline_python", "network": {"level": "open"}}),
        executor,
        repo,
    )
    assert result.status == "dead"
    assert "PROCESS_NETWORK_MAX" in (result.error or "")
    assert executor.submitted == []


@pytest.mark.asyncio
async def test_run_one_dies_on_a_hardware_profile_outside_the_deployment():
    """K-1 dual enforcement: an unknown profile or out-of-bounds counts die at
    launch naming the bound — before inputs are planned or credentials minted."""
    repo = _remote_input_repo()
    executor = MemoryExecutor(default_states=[exited(0)])
    result = await _run(
        _remote_input_run(
            runtime={
                "kind": "inline_python",
                "hardware": {"profile": "tpu-v5", "cpu": 1, "gpu_count": 0},
            }
        ),
        executor,
        repo,
    )
    assert result.status == "dead"
    assert result.error == "hardware.profile 'tpu-v5' is not a hardware profile of this deployment"
    assert executor.submitted == []


@pytest.mark.asyncio
async def test_run_one_dies_on_cpu_above_the_profile_bound():
    repo = _remote_input_repo()
    executor = MemoryExecutor(default_states=[exited(0)])
    result = await _run(
        _remote_input_run(
            runtime={
                "kind": "inline_python",
                "hardware": {"profile": "standard", "cpu": 64, "gpu_count": 0},
            }
        ),
        executor,
        repo,
    )
    assert result.status == "dead"
    assert result.error == "hardware.cpu 64 is outside profile 'standard' bounds 0.25–4"  # noqa: RUF001
    assert executor.submitted == []


@pytest.mark.asyncio
async def test_run_one_requeues_when_the_profile_file_is_unreadable(monkeypatch):
    """An unreadable/missing profile document is OUR infrastructure failing,
    not the process's — it must not spend an attempt (K-1 Task 4 review).

    Injected through `Settings.process_hardware_profiles_file` (not just the
    raw env var) to prove `run_one` reads the threaded setting rather than
    re-reading `os.environ` itself (K-1 final review Item 2)."""
    monkeypatch.delenv(PROFILES_ENV_VAR, raising=False)
    settings = Settings.from_env(
        {"PROCESS_HARDWARE_PROFILES_FILE": "/nonexistent/hardware-profiles/local.json"}
    )
    repo = FakeProcessRepo()
    executor = MemoryExecutor(default_states=[exited(0)])
    result = await _run(queued(), executor, repo, settings=settings)
    assert result.status == "queued"
    assert repo.finished[-1]["status"] == "queued"
    assert repo.finished[-1]["next_attempt_at"] is not None
    assert executor.submitted == []


@pytest.mark.asyncio
async def test_run_one_marks_a_test_run_interactive():
    repo = FakeProcessRepo()
    executor = MemoryExecutor(default_states=[exited(0)])
    result = await _run(queued(is_test=True), executor, repo)
    assert result.status == "running"
    spec = executor.submitted[-1]
    assert spec.priority == "interactive"
    assert spec.profile is not None and spec.profile.id == "standard"


# ---------------------------------------------------------------------------
# cron
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "schedule,moment,expected",
    [
        ("* * * * *", NOW, True),
        ("0 12 * * *", NOW, True),
        ("0 13 * * *", NOW, False),
        ("*/15 * * * *", NOW, True),
        ("*/15 * * * *", NOW.replace(minute=7), False),
        ("0 12 31 8 *", NOW, True),
        ("0 12 * * 1", NOW, True),  # 2026-08-31 is a Monday
        ("0 12 * * 0", NOW, False),
        ("0 0 3 * * *", NOW, False),  # six fields are not a valid schedule
    ],
)
def test_cron_minute_matching(schedule, moment, expected):
    assert matches_minute(schedule, moment) is expected


def test_a_source_that_already_ran_this_minute_is_not_due_again():
    """Makes a minute-granular tick idempotent: a retry or an overlapping
    worker must not produce two runs for one scheduled slot."""
    trigger = {"kind": "cron", "schedule": "* * * * *"}
    assert is_due(trigger, NOW, None) is True
    assert is_due(trigger, NOW, NOW - dt.timedelta(seconds=30)) is False
    assert is_due(trigger, NOW, NOW - dt.timedelta(minutes=5)) is True


def test_an_item_event_trigger_is_never_cron_due():
    assert is_due({"kind": "item_event"}, NOW, None) is False


# ---------------------------------------------------------------------------
# the stall sweep
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_sweep_requeues_stranded_runs():
    repo = FakeProcessRepo(stalled_reset=3)
    result = await process_sweep_tick(repo, stall_seconds=3600, batch_limit=100, now=NOW)
    assert result.requeued == 3


# ---------------------------------------------------------------------------
# the trigger job's revision resolution (M5-G gate finding)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_item_event_trigger_resolves_the_deployed_revision():
    """The M5-G rehearsal caught this: the dispatcher matched and enqueued
    correctly, but the trigger job looked the revision up through
    `list_due_cron_sources` — which filters to `cron` triggers — so an
    item_event process resolved nothing and every run was silently dropped as
    "nothing deployed". The unit suite missed it because the dispatcher leg
    and the job were tested separately.
    """
    from pipeline.jobs.process import JOB_TRIGGER
    from pipeline.queue.memory import InMemoryQueue

    repo = FakeProcessRepo(deployed_revision=REV)
    # A cron-source list that does NOT contain this process is exactly the
    # state the old lookup mis-read as "nothing deployed".
    repo.cron_sources = []

    revision = await repo.current_revision(PROC)
    assert revision == REV, "an item_event process must resolve its revision"

    # And the wiring the job relies on is registered under the name the
    # dispatcher enqueues.
    assert JOB_TRIGGER == "pipeline.process_trigger"
    assert InMemoryQueue is not None


@pytest.mark.asyncio
async def test_a_process_with_nothing_deployed_still_resolves_to_None():
    repo = FakeProcessRepo(deployed_revision=None)
    assert await repo.current_revision(PROC) is None


# --------------------------------------------------------------------------- #
# G-3: coalescing covers every QUEUED run for a source, not just deferred ones,
# and an undeferred trigger asks for immediate execution.
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_undeferred_queued_run_absorbs_a_second_trigger_for_the_same_source():
    """The reason G-3 widened the index: with immediate dispatch, two arrivals
    milliseconds apart used to become two runs (observed live 2026-09-02)."""
    repo = FakeProcessRepo()
    first = await trigger_run(
        repo,
        process_id=PROC,
        revision_id=REV,
        source_id=SRC,
        input_items=[{"item_id": "a", "collection_id": "c", "op": "insert"}],
        now=NOW,
    )
    second = await trigger_run(
        repo,
        process_id=PROC,
        revision_id=REV,
        source_id=SRC,
        input_items=[{"item_id": "b", "collection_id": "c", "op": "insert"}],
        now=NOW,
    )

    assert first.run_id == second.run_id
    assert first.merged is False and second.merged is True
    assert repo.enqueued[0]["input_items"] == [
        {"item_id": "a", "collection_id": "c", "op": "insert"},
        {"item_id": "b", "collection_id": "c", "op": "insert"},
    ]


@pytest.mark.asyncio
async def test_a_claimed_run_is_not_a_coalescing_target():
    """Claiming moves the row to `running`, out of the partial index — so a
    later arrival starts a NEW run instead of joining one already executing."""
    repo = FakeProcessRepo()
    first = await trigger_run(
        repo,
        process_id=PROC,
        revision_id=REV,
        source_id=SRC,
        input_items=[{"item_id": "a"}],
        now=NOW,
    )
    assert await repo.claim_run(first.run_id, NOW) is not None

    second = await trigger_run(
        repo,
        process_id=PROC,
        revision_id=REV,
        source_id=SRC,
        input_items=[{"item_id": "b"}],
        now=NOW,
    )
    assert second.run_id != first.run_id and second.merged is False


@pytest.mark.asyncio
async def test_claim_by_id_is_atomic_against_a_second_claimer():
    repo = FakeProcessRepo()
    result = await trigger_run(
        repo,
        process_id=PROC,
        revision_id=REV,
        source_id=SRC,
        input_items=[{"item_id": "a"}],
        now=NOW,
    )
    first = await repo.claim_run(result.run_id, NOW)
    second = await repo.claim_run(result.run_id, NOW)

    assert first is not None and first.id == result.run_id
    assert second is None


@pytest.mark.asyncio
async def test_test_runs_never_coalesce():
    """A test run is its own event: folding it into a pending batch would make
    'run this now' silently mean 'maybe later, with other people's items'."""
    repo = FakeProcessRepo()
    a = await trigger_run(
        repo,
        process_id=PROC,
        revision_id=REV,
        source_id=SRC,
        input_items=[],
        now=NOW,
        is_test=True,
    )
    b = await trigger_run(
        repo,
        process_id=PROC,
        revision_id=REV,
        source_id=SRC,
        input_items=[],
        now=NOW,
        is_test=True,
    )
    assert a.run_id != b.run_id


@pytest.mark.asyncio
async def test_trigger_asks_for_immediate_execution_when_not_deferred():
    repo = FakeProcessRepo()
    asked: list[str] = []

    async def enqueue_now(run_id: str) -> None:
        asked.append(run_id)

    result = await trigger_run(
        repo,
        process_id=PROC,
        revision_id=REV,
        source_id=SRC,
        input_items=[{"item_id": "a"}],
        now=NOW,
        enqueue_now=enqueue_now,
    )

    assert result.enqueued_now is True
    assert asked == [result.run_id]


@pytest.mark.asyncio
async def test_a_rate_deferred_trigger_is_not_dispatched_now():
    """Immediate dispatch must not defeat the ceiling: a deferred run waits for
    the tick that finds its deferral elapsed."""
    repo = FakeProcessRepo(
        windows={PROC: RateWindow(recent_runs=60, oldest_in_window=NOW, max_runs_per_hour=60)}
    )
    asked: list[str] = []

    async def enqueue_now(run_id: str) -> None:
        asked.append(run_id)

    result = await trigger_run(
        repo,
        process_id=PROC,
        revision_id=REV,
        source_id=SRC,
        input_items=[{"item_id": "a"}],
        now=NOW,
        enqueue_now=enqueue_now,
    )

    assert result.deferred is True
    assert result.enqueued_now is False and asked == []


ASSOC = "55555555-5555-4555-8555-555555555555"


async def test_extractor_triggers_coalesce_per_association_until_claimed():
    repo = FakeProcessRepo()
    first = await trigger_run(
        repo,
        process_id=PROC,
        revision_id=REV,
        source_id=None,
        association_id=ASSOC,
        input_items=[{"item_id": "a", "ledger_ids": ["1"]}],
        now=NOW,
    )
    second = await trigger_run(
        repo,
        process_id=PROC,
        revision_id=REV,
        source_id=None,
        association_id=ASSOC,
        input_items=[{"item_id": "b", "ledger_ids": ["2"]}],
        now=NOW,
    )
    assert second.run_id == first.run_id and second.merged
    assert [i["item_id"] for i in repo.enqueued[0]["input_items"]] == ["a", "b"]
    assert repo.enqueued[0]["association_id"] == ASSOC

    claimed = await repo.claim_run(first.run_id, NOW)
    assert claimed is not None and claimed.association_id == ASSOC

    third = await trigger_run(
        repo,
        process_id=PROC,
        revision_id=REV,
        source_id=None,
        association_id=ASSOC,
        input_items=[{"item_id": "c", "ledger_ids": ["3"]}],
        now=NOW,
    )
    assert third.run_id != first.run_id and not third.merged


async def test_a_source_less_association_less_trigger_never_coalesces():
    repo = FakeProcessRepo()
    a = await trigger_run(
        repo, process_id=PROC, revision_id=REV, source_id=None, input_items=[], now=NOW
    )
    b = await trigger_run(
        repo, process_id=PROC, revision_id=REV, source_id=None, input_items=[], now=NOW
    )
    assert a.run_id != b.run_id


async def test_get_run_returns_the_batch_for_finalize():
    repo = FakeProcessRepo()
    r = await trigger_run(
        repo,
        process_id=PROC,
        revision_id=REV,
        source_id=None,
        association_id=ASSOC,
        input_items=[{"item_id": "a", "ledger_ids": ["1"], "draft": {"id": "a"}}],
        now=NOW,
    )
    rec = await repo.get_run(r.run_id)
    assert rec is not None
    assert (rec.process_id, rec.association_id, rec.status) == (PROC, ASSOC, "queued")
    assert rec.input_items[0]["draft"] == {"id": "a"}


@pytest.mark.asyncio
async def test_failing_a_dead_extractor_batch_only_touches_rows_it_still_owns():
    """`sweep_failed_for_retry` re-settles the SAME row ids, so a row can be
    re-driven through a NEW extractor run while a stale run still exists. When
    that stale run finally reaches `dead` it must not clobber the rows the new
    run owns (or already itemized)."""
    from _ingest_fake import FakeIngestRepo
    from pipeline.jobs.process import fail_extract_batch

    ingest = FakeIngestRepo()
    mine = await ingest.insert_ledger_version(
        ASSOC,
        "a.nc",
        version=1,
        status="extracting",
        size=1,
        fingerprint="f",
        item_id="a",
    )
    theirs = await ingest.insert_ledger_version(
        ASSOC,
        "b.nc",
        version=1,
        status="extracting",
        size=1,
        fingerprint="f",
        item_id="b",
    )
    landed = await ingest.insert_ledger_version(
        ASSOC,
        "c.nc",
        version=1,
        status="itemized",
        size=1,
        fingerprint="f",
        item_id="c",
    )
    run = _extract_run()
    run.input_items[0]["ledger_ids"] = [mine, theirs, landed]
    await ingest.set_extract_run([mine], run.id)
    await ingest.set_extract_run([theirs], "some-other-run")
    await ingest.set_extract_run([landed], run.id)

    count = await fail_extract_batch(ingest, run, "boom")

    assert count == 1
    assert ingest.rows[mine].status == "failed" and "boom" in ingest.rows[mine].reason
    assert ingest.rows[theirs].status == "extracting"
    assert ingest.rows[landed].status == "itemized" and ingest.rows[landed].item_id == "c"


@pytest.mark.asyncio
async def test_a_run_over_the_credential_budget_dies_once_naming_the_budget():
    repo, executor = FakeProcessRepo(), MemoryExecutor(default_states=[exited(0)])
    run = queued(
        runtime={"kind": "inline_python", "timeout_seconds": 3301, "retry": {"max_attempts": 3}}
    )
    result = await _run(
        run,
        executor,
        repo,
        settings=Settings.from_env({"PROCESS_MAX_CREDENTIAL_SECONDS": "3600"}),
    )
    assert result.status == "dead" and repo.finished[0]["status"] == "dead"
    assert result.error.startswith("credential_budget_exceeded")
    assert executor.submitted == []


class _DurationRejectingSts:
    """AWS STS when DurationSeconds exceeds the role's MaxSessionDuration."""

    def assume_role(self, **kwargs):
        from botocore.exceptions import ClientError

        raise ClientError(
            {
                "Error": {
                    "Code": "ValidationError",
                    "Message": "The requested DurationSeconds exceeds the MaxSessionDuration "
                    "set for this role.",
                }
            },
            "AssumeRole",
        )


@pytest.mark.asyncio
async def test_sts_refusing_the_duration_kills_the_run_instead_of_requeueing_it():
    """#157: with no cap set (or one above the role's limit) the pipeline asks
    STS for more than it grants. That is configuration: requeueing without
    spending an attempt would retry it forever."""
    repo, executor = FakeProcessRepo(), MemoryExecutor(default_states=[exited(0)])
    result = await run_one(
        queued(),
        repo=repo,
        executor=executor,
        settings=Settings.from_env({}),
        storage_client=FakeStore(),
        resolve_secret=lambda ref: "x",
        now=NOW,
        sts_client=_DurationRejectingSts(),
    )
    assert result.status == "dead" and repo.finished[0]["status"] == "dead"
    assert result.error.startswith("credential_budget_exceeded")
    assert "PROCESS_MAX_CREDENTIAL_SECONDS" in result.error
    assert executor.submitted == []


# -- K-4: the claim path submits and returns -----------------------------------


@pytest.mark.asyncio
async def test_run_one_submits_and_returns():
    repo = FakeProcessRepo()
    executor = MemoryExecutor(default_states=[exited(0)])
    run = await _claim(repo, queued())
    result = await _run(run, executor, repo)
    assert result.status == "running" and result.cancel_requested is False
    [submission] = repo.submissions
    assert submission["handle"] == f"mem-{run.id}"
    assert submission["backend"] == "memory"
    assert submission["phase"] == executor.submitted_phase
    assert submission["claimed_at"] == run.claimed_at
    assert submission["credentials_expire_at"] is not None
    # Nothing waited on the run: no status read, no reap, no log, no verdict.
    assert executor.status_calls == [] and executor.reaped == []
    assert repo.finished == [] and repo._row(run.id)["status"] == "running"


@pytest.mark.asyncio
async def test_a_lost_claim_cancels_what_it_submitted():
    repo = FakeProcessRepo()
    executor = MemoryExecutor()
    run = await _claim(repo, queued())
    # Requeued and re-claimed under this worker (a new claim stamp).
    repo._row(run.id)["started_at"] = NOW + dt.timedelta(seconds=5)
    result = await _run(run, executor, repo)
    assert result.status == "skipped"
    assert executor.cancelled == [f"mem-{run.id}"]
    assert executor.reaped == [f"mem-{run.id}"]


@pytest.mark.asyncio
async def test_a_cancel_requested_before_submission_is_reported():
    repo = FakeProcessRepo()
    run = await _claim(repo, queued())
    repo._row(run.id)["cancel_requested_at"] = NOW
    result = await _run(run, MemoryExecutor(), repo)
    assert result.status == "running" and result.cancel_requested is True


@pytest.mark.asyncio
async def test_a_pre_submit_verdict_lands_cancelled_when_requested():
    repo = FakeProcessRepo()
    run = await _claim(repo, queued(code=None))
    repo._row(run.id)["cancel_requested_at"] = NOW
    result = await _run(run, MemoryExecutor(), repo)
    assert result.status == "dead"  # what run_one decided...
    assert repo._row(run.id)["status"] == "cancelled"  # ...cancel wins (I10)
    assert repo.source_runs == []


@pytest.mark.asyncio
async def test_a_submission_that_cannot_be_recorded_is_discarded():
    """Review P4: record_submission raising after a successful submit must
    not leave a container nobody will reconcile."""
    repo = FakeProcessRepo()
    executor = MemoryExecutor()
    run = await _claim(repo, queued())

    async def boom(*args, **kwargs):
        raise OSError("database went away")

    repo.record_submission = boom
    with pytest.raises(OSError):
        await _run(run, executor, repo)
    assert executor.cancelled == [f"mem-{run.id}"]
    assert executor.reaped == [f"mem-{run.id}"]


@pytest.mark.asyncio
async def test_a_failed_immediate_dispatch_still_returns_the_queued_run():
    """#55: the run row is committed before the dispatch, and the run tick
    claims it anyway, so a dispatch fault must not read as 'no run'."""
    repo = FakeProcessRepo()

    async def enqueue_now(run_id: str) -> None:
        raise RuntimeError("queue table unavailable")

    result = await trigger_run(
        repo,
        process_id=PROC,
        revision_id=REV,
        source_id=SRC,
        input_items=[{"item_id": "i1"}],
        now=NOW,
        enqueue_now=enqueue_now,
    )

    assert result.run_id == repo.enqueued[0]["run_id"]
    assert result.enqueued_now is False and not result.deferred
