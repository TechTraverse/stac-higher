"""Golden-fixture contract tests (ISSUE I-53): the Python half.

The same documents are run through the Zod schemas by
``app/src/__tests__/contract-fixtures.test.ts`` — a §5.1 shape or default
drifting on either side fails one of the suites. Fixture format and the
accept/reject semantics: ``tests/contract-fixtures/README.md`` (repo root).
"""

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest

from pipeline.config import STS_MIN_DURATION_SECONDS, Settings
from pipeline.connections.adapters.s3 import parse_s3_config
from pipeline.cubes.config import (
    APPEND_STATUSES,
    APPENDED_REASONS,
    FAILED_REASONS,
    SKIP_REASONS,
    TERMINAL_STATUSES,
    parse_cube_sink_config,
)
from pipeline.delivery.config import parse_delivery_config
from pipeline.finalize.status import StatusContractError, validate_status_doc
from pipeline.flow.expectation import parse_delivery_expectation, parse_ingest_expectation
from pipeline.ingest.config import parse_ingest_config
from pipeline.notify.config import parse_webhook_config
from pipeline.process.builtin import parse_builtin_extractor, parse_builtin_extractors
from pipeline.process.config import (
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_MEMORY_MB,
    DEFAULT_TIMEOUT_SECONDS,
    parse_process_env,
    parse_process_expectation,
    parse_process_runtime,
    parse_process_trigger,
)
from pipeline.process.credentials import CredentialBudgetExceeded, mint_run_credentials
from pipeline.storage.keys import InvalidKeySegment, is_staged_href, parse_staged_href

FIXTURES = Path(__file__).resolve().parents[3] / "tests" / "contract-fixtures"


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text())


INGEST = _load("ingest-config.json")
DELIVERY = _load("delivery-config.json")
INGEST_EXPECTATION = _load("ingest-expectation.json")
DELIVERY_EXPECTATION = _load("delivery-expectation.json")
WEBHOOK = _load("webhook-channel-config.json")
STAGED_HREF = _load("staged-asset-href.json")
PUSH_STATUS = _load("push-upload-status.json")
ALERT_KINDS = _load("alert-kinds.json")
DISPATCH_DEAD_LETTERS = _load("dispatch-dead-letters.json")
PROCESS_TRIGGER = _load("process-trigger.json")
PROCESS_RUNTIME = _load("process-runtime.json")
PROCESS_ENV = _load("process-env.json")
PROCESS_EXPECTATION = _load("process-expectation.json")
S3_CONFIG = _load("s3-connection-config.json")
PROCESS_INPUT_MANIFEST = _load("process-input-manifest.json")
BUILTIN_EXTRACTORS = _load("builtin-extractors.json")
HARDWARE_PROFILES = _load("hardware-profiles.json")
IMAGE_STATUS = _load("image-status.json")
IMAGE_REFERENCE = _load("image-reference.json")
IMAGE_POLICY = _load("image-policy.json")
IMAGE_SCAN_RESULT = _load("image-scan-result.json")
IMAGE_SCAN_DIFF = _load("image-scan-diff.json")
REGISTRY_CONFIG = _load("registry-connection-config.json")
CUBE_SINK_CONFIG = _load("cube-sink-config.json")
CUBE_APPEND_STATUS = _load("cube-append-status.json")
CUBE_MAINTENANCE = _load("cube-maintenance-summary.json")


def _check(parser, case: dict[str, Any]) -> None:
    if case["pipeline"] == "accept":
        parser(case["config"])
    else:
        # Both config parsers raise their ValueError subclass for contract
        # violations; container-type coercion failures raise TypeError.
        with pytest.raises((ValueError, TypeError)):
            parser(case["config"])


@pytest.mark.parametrize("case", INGEST["cases"], ids=lambda c: c["name"])
def test_ingest_cases(case):
    _check(parse_ingest_config, case)


@pytest.mark.parametrize("case", DELIVERY["cases"], ids=lambda c: c["name"])
def test_delivery_cases(case):
    _check(parse_delivery_config, case)


@pytest.mark.parametrize("case", INGEST_EXPECTATION["cases"], ids=lambda c: c["name"])
def test_ingest_expectation_cases(case):
    _check(parse_ingest_expectation, case)


@pytest.mark.parametrize("case", DELIVERY_EXPECTATION["cases"], ids=lambda c: c["name"])
def test_delivery_expectation_cases(case):
    _check(parse_delivery_expectation, case)


@pytest.mark.parametrize("case", WEBHOOK["cases"], ids=lambda c: c["name"])
def test_webhook_channel_config_cases(case):
    _check(parse_webhook_config, case)


def test_webhook_channel_config_matches_golden():
    parsed = parse_webhook_config(WEBHOOK["minimal"])
    assert parsed.url == WEBHOOK["defaults"]["url"]
    assert parsed.secret is None


def test_ingest_expectation_matches_golden():
    minimal = INGEST_EXPECTATION["minimal"]
    golden = INGEST_EXPECTATION["defaults"]
    assert parse_ingest_expectation(minimal) == golden["expect_activity_within_seconds"]
    assert parse_ingest_expectation(None) is None


def test_delivery_expectation_matches_golden():
    minimal = DELIVERY_EXPECTATION["minimal"]
    golden = DELIVERY_EXPECTATION["defaults"]
    assert parse_delivery_expectation(minimal) == golden["deliver_within_seconds"]
    assert parse_delivery_expectation(None) is None


@pytest.mark.parametrize("case", STAGED_HREF["cases"], ids=lambda c: c["name"])
def test_staged_href_cases(case):
    """The staging:// grammar (Phase 7 §4.2, grammar-cases style): `detected`
    pins the dispatcher-style prefix check; `parse` pins the strict
    upload_id/filename extraction (null = reject)."""
    assert is_staged_href(case["href"]) == case["detected"]
    if case["parse"] is None:
        with pytest.raises(InvalidKeySegment):
            parse_staged_href(case["href"])
    else:
        parts = parse_staged_href(case["href"])
        assert parts.upload_id == case["parse"]["upload_id"]
        assert parts.filename == case["parse"]["filename"]


@pytest.mark.parametrize("case", PUSH_STATUS["cases"], ids=lambda c: c["name"])
def test_push_upload_status_cases(case):
    """The staged_uploads status contract (status-contract style): the
    pipeline is the STRICT writer — `pipeline: accept` docs are within what
    the recorder/sweeps may write; `reject` docs must fail the writer gate
    (the app's Zod reader is the deliberately-lenient side)."""
    if case["pipeline"] == "accept":
        validate_status_doc(case["doc"])
    else:
        with pytest.raises(StatusContractError):
            validate_status_doc(case["doc"])


def test_push_status_enums_match_golden():
    """The fixture's status/terminal/reason sets are the writer's, verbatim."""
    from pipeline.finalize.status import REJECTION_REASONS, STATUSES, TERMINAL_STATUSES

    assert set(PUSH_STATUS["statuses"]) == STATUSES
    assert set(PUSH_STATUS["terminal"]) == TERMINAL_STATUSES
    assert set(PUSH_STATUS["reasons"]) == REJECTION_REASONS


def test_alert_kinds_match_golden():
    """The pinned-enum fixture (P7-H): each writer-side constant equals its
    fixture list VERBATIM (order included - the fixture is canonical), and
    the writer lists partition the full enum exactly."""
    from pipeline.flow.monitor import MONITOR_KINDS
    from pipeline.images.alerts import IMAGE_ALERT_KINDS
    from pipeline.notify.repo import WEBHOOK_FAILED_KIND

    assert ALERT_KINDS["monitor_kinds"] == list(MONITOR_KINDS)
    assert ALERT_KINDS["image_kinds"] == list(IMAGE_ALERT_KINDS)
    assert ALERT_KINDS["notify_kinds"] == [WEBHOOK_FAILED_KIND]
    assert ALERT_KINDS["kinds"] == (
        ALERT_KINDS["monitor_kinds"]
        + ALERT_KINDS["image_kinds"]
        + ALERT_KINDS["declared_kinds"]
        + ALERT_KINDS["notify_kinds"]
    )
    assert len(set(ALERT_KINDS["kinds"])) == len(ALERT_KINDS["kinds"])


def test_dispatch_dead_is_a_monitor_owned_kind():
    """#252: observed from open dispatch_dead_letters rows, so the monitor
    owns it and it auto-resolves when none are left."""
    from pipeline.flow.monitor import MONITOR_KINDS

    assert "dispatch_dead" in MONITOR_KINDS
    assert "dispatch_dead" in ALERT_KINDS["monitor_kinds"]


def test_dispatch_dead_letter_vocabulary_matches_golden():
    """#252: the reasons, parts and resolutions stored in
    dispatch_dead_letters equal the fixture verbatim (the app's migration
    CHECKs pin against the same lists)."""
    from pipeline.dispatcher.repo import PARTS, REASONS, RESOLUTIONS

    assert DISPATCH_DEAD_LETTERS["style"] == "pinned-enum"
    assert DISPATCH_DEAD_LETTERS["reasons"] == list(REASONS)
    assert DISPATCH_DEAD_LETTERS["parts"] == list(PARTS)
    assert DISPATCH_DEAD_LETTERS["resolutions"] == list(RESOLUTIONS)


def test_ingest_defaults_match_golden():
    """Every §5.1 ingest default this parser applies must equal the app's."""
    golden = INGEST["defaults"]
    cfg = parse_ingest_config(INGEST["minimal"])
    assert cfg.include == tuple(golden["include"])
    assert cfg.exclude == tuple(golden["exclude"])
    assert cfg.poll_frequency_seconds == golden["poll_frequency_seconds"]
    assert cfg.storage_mode == golden["storage_mode"]
    assert cfg.grouping.rule == golden["grouping"]["rule"]
    assert cfg.grouping.timeout_seconds == golden["grouping"]["timeout_seconds"]
    assert cfg.grouping.on_timeout == golden["grouping"]["on_timeout"]
    assert cfg.grouping.item_id == golden["grouping"]["item_id"]
    assert cfg.post_ingest == golden["post_ingest"]


def test_delivery_defaults_match_golden():
    """Every §5.1 delivery default this parser applies must equal the app's."""
    golden = DELIVERY["defaults"]
    cfg = parse_delivery_config(DELIVERY["minimal"])
    assert cfg.item_filter == golden["item_filter"]
    assert cfg.asset_keys == golden["asset_keys"]
    assert cfg.payload == golden["payload"]
    assert cfg.on_update == golden["on_update"]
    assert cfg.overwrite == golden["overwrite"]
    assert cfg.max_attempts == golden["retry"]["max_attempts"]
    assert cfg.backoff == golden["retry"]["backoff"]
    assert cfg.max_concurrent_transfers == golden["max_concurrent_transfers"]


# ---------------------------------------------------------------------------
# Phase 9 / M5-0 — the process shapes (design spec §3, ROADMAP §5.6)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", PROCESS_TRIGGER["cases"], ids=lambda c: c["name"])
def test_process_trigger_cases(case):
    _check(parse_process_trigger, case)


@pytest.mark.parametrize("case", PROCESS_RUNTIME["cases"], ids=lambda c: c["name"])
def test_process_runtime_cases(case):
    """Three kinds (C-1). Whether a snapshot's image may run is a DB check in
    the app's revisions route and, from C-2, at launch, so it is never a
    parse outcome."""
    _check(parse_process_runtime, case)


@pytest.mark.parametrize("case", PROCESS_ENV["cases"], ids=lambda c: c["name"])
def test_process_env_cases(case):
    _check(parse_process_env, case)


@pytest.mark.parametrize("case", PROCESS_EXPECTATION["cases"], ids=lambda c: c["name"])
def test_process_expectation_cases(case):
    _check(parse_process_expectation, case)


def test_process_trigger_defaults_match_golden():
    """One minimal/defaults pair per union arm (the discriminated-union fixture
    style) — each field this reader defaults must equal the app's."""
    variants = PROCESS_TRIGGER["variants"]

    item_event = parse_process_trigger(variants["item_event"]["minimal"])
    assert item_event.kind == variants["item_event"]["defaults"]["kind"]
    assert item_event.item_filter == variants["item_event"]["defaults"]["item_filter"]

    cron = parse_process_trigger(variants["cron"]["minimal"])
    assert cron.kind == variants["cron"]["defaults"]["kind"]
    assert cron.schedule == variants["cron"]["defaults"]["schedule"]


def test_process_runtime_defaults_match_golden():
    for arm, variant in PROCESS_RUNTIME["variants"].items():
        golden = variant["defaults"]
        runtime = parse_process_runtime(variant["minimal"])
        assert runtime.kind == arm == golden["kind"]
        snapshot = golden.get("image")
        if snapshot is None:
            assert (runtime.image_id, runtime.image_reference, runtime.image_digest) == (
                None,
                None,
                None,
            )
        else:
            assert (runtime.image_id, runtime.image_reference, runtime.image_digest) == (
                snapshot["id"],
                snapshot["reference"],
                snapshot["digest"],
            )
        command = golden.get("command")
        assert runtime.command == (None if command is None else tuple(command))
        assert runtime.memory_mb == golden["memory_mb"]
        assert runtime.timeout_seconds == golden["timeout_seconds"]
        assert runtime.max_attempts == golden["retry"]["max_attempts"]
        assert runtime.backoff == golden["retry"]["backoff"]
        assert runtime.network_level == golden["network"]["level"]
        assert tuple(runtime.network_hosts) == tuple(golden["network"]["hosts"])
        assert runtime.runtime_image == golden["runtime_image"]
        assert runtime.hardware_profile == golden["hardware"]["profile"]
        assert runtime.hardware_cpu == golden["hardware"]["cpu"]
        assert runtime.hardware_gpu_count == golden["hardware"]["gpu_count"]

    # The module constants ARE those defaults — a drift here would let the
    # dataclass and the fixture disagree without any case failing.
    inline = PROCESS_RUNTIME["variants"]["inline_python"]["defaults"]
    assert inline["memory_mb"] == DEFAULT_MEMORY_MB
    assert inline["timeout_seconds"] == DEFAULT_TIMEOUT_SECONDS
    assert inline["retry"]["max_attempts"] == DEFAULT_MAX_ATTEMPTS


def test_process_env_defaults_match_golden():
    assert parse_process_env(PROCESS_ENV["minimal"]) == ()
    assert PROCESS_ENV["defaults"] == []
    # A null column (a revision that declared no env at all) reads as empty,
    # not as a contract violation.
    assert parse_process_env(None) == ()


def test_process_expectation_defaults_match_golden():
    golden = PROCESS_EXPECTATION["defaults"]
    assert parse_process_expectation(PROCESS_EXPECTATION["minimal"]) == golden[
        "run_within_seconds"
    ]
    # No expectation declared = no alerting, never a parse failure.
    assert parse_process_expectation(None) is None


def test_process_alert_kinds_are_monitor_owned():
    """M5-E claimed all three for the monitor. That is correct precisely
    because each is evaluated as a CONDITION observed from state — a breached
    per-source expectation, a dead run, a deferred run — so auto-resolve falls
    out of the condition's absence and no second writer is involved.

    (M5-0 parked them in `declared_kinds` rather than guessing; the partition
    test is what forced this to be a decision. The list stays as the mechanism
    for the next kind whose writer is undecided.)"""
    from pipeline.flow.monitor import MONITOR_KINDS

    for kind in ("process_stalled", "process_failed", "process_rate_limited"):
        assert kind in MONITOR_KINDS
        assert kind not in ALERT_KINDS["declared_kinds"]


def test_process_image_flagged_is_written_by_the_image_alerts_module():
    """C-4 moved the kind out of declared_kinds (container-images spec §10):
    pipeline/images/alerts.py is its single writer, and the flow monitor must
    never own it (monitor ownership would let the monitor auto-resolve it)."""
    from pipeline.flow.monitor import MONITOR_KINDS

    assert ALERT_KINDS["image_kinds"] == ["process_image_flagged"]
    assert ALERT_KINDS["declared_kinds"] == []
    assert "process_image_flagged" not in MONITOR_KINDS


@pytest.mark.parametrize("case", S3_CONFIG["cases"], ids=lambda c: c["name"])
def test_s3_config_cases(case):
    _check(parse_s3_config, case)


def test_s3_config_minimal_parses_to_defaults():
    parsed = parse_s3_config(S3_CONFIG["minimal"])
    for key, value in S3_CONFIG["defaults"].items():
        assert getattr(parsed, key) == value


def test_process_input_manifest_fixture_is_registered():
    """Producer-golden (GOES spec §3.1): the pipeline is the only writer, so
    the real assertion lives in test_process_inputs.py. This keeps the file
    loaded where the README says every fixture is loaded."""
    assert PROCESS_INPUT_MANIFEST["style"] == "producer-golden"
    assert PROCESS_INPUT_MANIFEST["version"] == 1


# ---------------------------------------------------------------------------
# X-1: the built-in extractor registry (X-queue spec §5). The `registry` style
# has no minimal/defaults pair — the document IS the golden value — so the
# cases run against a single entry and the whole file is parsed as one.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", BUILTIN_EXTRACTORS["cases"], ids=lambda c: c["name"])
def test_builtin_extractor_cases(case):
    _check(parse_builtin_extractor, case)


def test_builtin_extractor_registry_parses():
    entries = parse_builtin_extractors(BUILTIN_EXTRACTORS)
    assert BUILTIN_EXTRACTORS["style"] == "registry"
    assert [e.id for e in entries] == [
        e["id"] for e in BUILTIN_EXTRACTORS["extractors"]
    ]


# ---------------------------------------------------------------------------
# K-1: the hardware-profile document (process-compute spec §3.2/§4).
# ---------------------------------------------------------------------------


def _hardware_document(case: dict) -> dict:
    return HARDWARE_PROFILES["document"] if case["document"] == "$document" else case["document"]


@pytest.mark.parametrize("case", HARDWARE_PROFILES["cases"], ids=lambda c: c["name"])
def test_hardware_profile_document_cases(case):
    """K-1: the profile-set reader. The lenient/strict asymmetry (an extra key
    is pipeline: accept / app: reject) is the builtin-extractors direction."""
    from pipeline.process.hardware import HardwareProfileError, parse_hardware_profiles

    document = _hardware_document(case)
    if case["pipeline"] == "accept":
        parse_hardware_profiles(document)
    else:
        with pytest.raises(HardwareProfileError):
            parse_hardware_profiles(document)


# ---------------------------------------------------------------------------
# C queue, C-1: the image vocabularies and the reference/digest grammar.
# ---------------------------------------------------------------------------


def test_image_status_vocabularies_match_golden():
    from pipeline.images import status

    assert IMAGE_STATUS["image_statuses"] == list(status.IMAGE_STATUSES)
    assert IMAGE_STATUS["deploy_statuses"] == list(status.DEPLOY_STATUSES)
    assert IMAGE_STATUS["launch_statuses"] == list(status.LAUNCH_STATUSES)
    assert IMAGE_STATUS["scan_kinds"] == list(status.SCAN_KINDS)
    assert IMAGE_STATUS["scan_statuses"] == list(status.SCAN_STATUSES)
    assert IMAGE_STATUS["gate_reasons"] == list(status.GATE_REASONS)


@pytest.mark.parametrize("case", IMAGE_REFERENCE["cases"], ids=lambda c: c["name"])
def test_image_reference_grammar(case):
    from pipeline.images.reference import is_image_reference

    assert is_image_reference(case["value"]) is case["reference"]


@pytest.mark.parametrize("case", IMAGE_REFERENCE["digest_cases"], ids=lambda c: c["name"])
def test_image_digest_grammar(case):
    from pipeline.images.reference import is_image_digest

    assert is_image_digest(case["value"]) is case["digest"]


def _policy_doc(document: dict, case: dict) -> dict:
    """image-policy.json's case rule: patch, block_patch, then the removals."""
    doc = {**document, **case.get("patch", {})}
    block = {**document["block"], **case.get("block_patch", {})}
    for key in case.get("block_remove", []):
        block.pop(key, None)
    doc["block"] = block
    for key in case.get("remove", []):
        doc.pop(key, None)
    return doc


@pytest.mark.parametrize("case", IMAGE_POLICY["cases"], ids=lambda c: c["name"])
def test_image_policy_cases(case):
    from pipeline.images.policy import ImagePolicyError, parse_image_policy

    doc = _policy_doc(IMAGE_POLICY["document"], case)
    if case["pipeline"] == "accept":
        parse_image_policy(doc)
    else:
        with pytest.raises(ImagePolicyError):
            parse_image_policy(doc)


@pytest.mark.parametrize("case", IMAGE_POLICY["registry_cases"], ids=lambda c: c["name"])
def test_image_policy_registry_cases(case):
    from pipeline.images.policy import registry_allowed

    patterns = IMAGE_POLICY["document"]["allowed_registries"]
    assert registry_allowed(case["host"], patterns) is case["allowed"]


def _scan_doc(case: dict) -> dict:
    if "doc" in case:
        return case["doc"]
    doc = {**IMAGE_SCAN_RESULT["document"], **case.get("patch", {})}
    for key in case.get("remove", []):
        doc.pop(key, None)
    return doc


@pytest.mark.parametrize("case", IMAGE_SCAN_RESULT["cases"], ids=lambda c: c["name"])
def test_image_scan_result_cases(case):
    from pipeline.images.scan_result import ScanResultError, parse_scan_result

    if case["pipeline"] == "accept":
        parse_scan_result(_scan_doc(case))
    else:
        with pytest.raises(ScanResultError):
            parse_scan_result(_scan_doc(case))


@pytest.mark.parametrize("case", IMAGE_POLICY["evaluate_cases"], ids=lambda c: c["name"])
def test_image_policy_evaluate_cases(case):
    from pipeline.images.policy import evaluate, parse_image_policy
    from pipeline.images.scan_result import parse_scan_result

    policy = parse_image_policy(_policy_doc(IMAGE_POLICY["document"], case))
    result = parse_scan_result({**IMAGE_POLICY["base_result"], **case.get("result_patch", {})})
    now = dt.datetime.fromisoformat(IMAGE_POLICY["evaluate_now"])
    verdict = evaluate(result, policy, now=now)
    assert list(verdict.reasons) == case["reasons"]
    assert verdict.passed is (case["reasons"] == [])


@pytest.mark.parametrize("case", REGISTRY_CONFIG["cases"], ids=lambda c: c["name"])
def test_registry_config_cases(case):
    from pipeline.connections.registry import parse_registry_config

    _check(parse_registry_config, case)


def test_registry_config_minimal_parses_to_defaults():
    from pipeline.connections.registry import parse_registry_config

    parsed = parse_registry_config(REGISTRY_CONFIG["minimal"])
    assert parsed.host == REGISTRY_CONFIG["defaults"]["host"]


def test_image_scan_diff_producer_matches_golden():
    """The drain's diff writer reproduces the golden document (C-4, spec §8.2)."""
    from pipeline.images.diff import scan_diff
    from pipeline.images.scan_result import parse_scan_result

    given = IMAGE_SCAN_DIFF["given"]
    base = IMAGE_SCAN_RESULT["document"]
    previous = {**base, **given["previous_patch"]}
    current = parse_scan_result({**base, **given["current_patch"]})
    diff = scan_diff(
        previous,
        current,
        current_pass=given["current_pass"],
        previous_scan_id=given["previous_scan_id"],
    )
    assert diff is not None
    assert diff.as_json() == IMAGE_SCAN_DIFF["document"]


def _diff_doc(case: dict[str, Any]) -> dict[str, Any]:
    doc = {**IMAGE_SCAN_DIFF["document"], **case.get("patch", {})}
    for key in case.get("remove", []):
        doc.pop(key, None)
    return doc


@pytest.mark.parametrize("case", IMAGE_SCAN_DIFF["cases"], ids=lambda c: c["name"])
def test_image_scan_diff_cases(case):
    from pipeline.images.diff import ScanDiffError, parse_scan_diff

    if case["pipeline"] == "accept":
        parse_scan_diff(_diff_doc(case))
    else:
        with pytest.raises(ScanDiffError):
            parse_scan_diff(_diff_doc(case))


@pytest.mark.parametrize("case", CUBE_SINK_CONFIG["cases"], ids=lambda c: c["name"])
def test_cube_sink_config_cases(case):
    _check(parse_cube_sink_config, case)


def test_cube_sink_config_minimal_parses_to_defaults():
    parsed = parse_cube_sink_config(CUBE_SINK_CONFIG["minimal"])
    defaults = CUBE_SINK_CONFIG["defaults"]
    assert parsed.parser == defaults["parser"]
    assert parsed.append_dim == defaults["append_dim"]
    assert list(parsed.variables) == defaults["variables"]
    assert list(parsed.loadable_variables) == defaults["loadable_variables"]
    assert parsed.asset_key == defaults["asset_key"]
    assert parsed.on_late == defaults["on_late"]
    assert parsed.window is None and "window" not in defaults


def test_cube_append_vocabulary_matches_golden():
    from pipeline.cubes.append import REASON_CRASH_LOOP
    from pipeline.cubes.repo import REASON_NO_DATETIME
    from pipeline.cubes.write import (
        MAX_ERROR_CHARS,
        REASON_DUPLICATE,
        REASON_LATE,
        REASON_UNSUPPORTED_LAYOUT,
    )

    assert list(APPEND_STATUSES) == CUBE_APPEND_STATUS["statuses"]
    assert list(TERMINAL_STATUSES) == CUBE_APPEND_STATUS["terminal"]
    assert list(SKIP_REASONS) == CUBE_APPEND_STATUS["skip_reasons"]
    assert list(APPENDED_REASONS) == CUBE_APPEND_STATUS["appended_reasons"]
    assert list(FAILED_REASONS) == CUBE_APPEND_STATUS["failed_reasons"]
    assert CUBE_APPEND_STATUS["failed_reason_max_chars"] == MAX_ERROR_CHARS
    # The writers' constants sit in the right list (duplicate is written on appended rows).
    assert {REASON_LATE, REASON_UNSUPPORTED_LAYOUT, REASON_NO_DATETIME} <= set(SKIP_REASONS)
    assert REASON_DUPLICATE in APPENDED_REASONS and REASON_DUPLICATE not in SKIP_REASONS
    assert REASON_CRASH_LOOP in FAILED_REASONS


def test_cube_maintenance_vocabulary_matches_golden():
    from pipeline.cubes import maintain
    from pipeline.cubes.collection import MISSING_COLLECTION, PUBLISHED, SUPERSEDED, UNCHANGED

    m = CUBE_MAINTENANCE
    assert m["statuses"] == [maintain.STATUS_OK, maintain.STATUS_ATTENTION, maintain.STATUS_FAILED]
    written = sorted(v for k, v in vars(maintain).items() if k.startswith("ATTENTION_"))
    assert sorted(m["attention"]) == written  # a new reason can't land unpinned
    assert m["measure_reasons"] == list(maintain.MEASURE_REASONS)
    outcomes = [PUBLISHED, UNCHANGED, SUPERSEDED, MISSING_COLLECTION, maintain.PUBLISH_ERROR]
    assert m["publish_outcomes"] == outcomes
    assert m["size_kinds"] == [*maintain.KINDS, maintain.OTHER_KIND]
    assert m["gc_counts"] == [*maintain.GC_COUNTS, "delete_errors"]
    for doc in m["documents"].values():
        assert doc["status"] in m["statuses"] and set(doc["attention"]) <= set(m["attention"])
        assert set(doc["durations_ms"]) <= set(m["duration_phases"])


BUDGET = _load("process-credential-budget.json")


class _Sts:
    def assume_role(self, **kwargs):
        return {"Credentials": {"AccessKeyId": "A", "SecretAccessKey": "S", "SessionToken": "T"}}


@pytest.mark.parametrize("case", BUDGET["cases"], ids=lambda c: c["name"])
def test_process_credential_budget_mint_cases(case):
    cap = case["max_credential_seconds"]
    wait = case["max_queue_wait_seconds"]
    settings = Settings.from_env(
        {
            BUDGET["setting"]: "" if cap is None else str(cap),
            BUDGET["grace_setting"]: str(case["grace_seconds"]),
            "STAGING_BUCKET": "stac-higher",
        }
    )
    if case["mint_allowed"]:
        mint_run_credentials(
            settings, "run-1", case["timeout_seconds"], queue_wait_seconds=wait, sts_client=_Sts()
        )
    else:
        with pytest.raises(CredentialBudgetExceeded) as err:
            mint_run_credentials(
                settings, "run-1", case["timeout_seconds"], queue_wait_seconds=wait,
                sts_client=_Sts(),
            )
        assert err.value.code == BUDGET["mint_refusal"]["error"]
        assert str(err.value).startswith(BUDGET["mint_refusal"]["error"])


@pytest.mark.parametrize("case", BUDGET["cases"], ids=lambda c: c["name"])
def test_process_credential_budget_deploy_and_mint_agree(case):
    """K-4: both runtimes count the queue wait, so they agree on every case."""
    assert case["deploy_allowed"] == case["mint_allowed"]


def test_process_credential_budget_defaults_match_golden():
    assert Settings.from_env({}).process_credential_grace_seconds == BUDGET["grace_default_seconds"]
    assert Settings.from_env({}).process_max_credential_seconds is None  # unset_means: no limit


_SETTINGS_FIELD = {
    BUDGET["setting"]: "process_max_credential_seconds",
    BUDGET["grace_setting"]: "process_credential_grace_seconds",
}


@pytest.mark.parametrize("case", BUDGET["parse_cases"], ids=lambda c: c["name"])
def test_process_credential_budget_settings_parse_like_the_app(case):
    """#157: both settings are parsed exactly as the app parses them (trimmed,
    ``^[0-9]+$``, blank = the unset meaning), and a refusal names the variable."""
    env = {} if case["raw"] is None else {case["variable"]: case["raw"]}
    if case["result"] == "reject":
        with pytest.raises(ValueError, match=case["variable"]):
            Settings.from_env(env)
    else:
        assert getattr(Settings.from_env(env), _SETTINGS_FIELD[case["variable"]]) == case["result"]


def test_process_credential_budget_cap_floor_matches_golden():
    assert BUDGET["cap_min_seconds"] == STS_MIN_DURATION_SECONDS


def test_process_run_status_vocabulary_matches_golden():
    """K-4: migration 031's CHECK, the app's cancel verb and the ledger agree."""
    from pipeline.process import ledger

    fixture = _load("process-run-status.json")
    assert list(ledger.STATUSES) == fixture["statuses"]
    assert list(ledger.TERMINAL_STATUSES) == fixture["terminal"]
    assert list(ledger.CANCELLABLE_STATUSES) == fixture["cancellable"]
    assert fixture["cancel_channel"] == ledger.CANCEL_CHANNEL
    assert set(ledger.OPEN_STATUSES) | set(ledger.TERMINAL_STATUSES) == set(ledger.STATUSES)
    assert not set(ledger.OPEN_STATUSES) & set(ledger.TERMINAL_STATUSES)


def test_process_check_vocabulary_matches_golden():
    """#55: the drain's check statuses and result keys agree with the app."""
    from pipeline.process import checks

    fixture = _load("process-check.json")
    assert list(checks.CHECK_STATUSES) == fixture["statuses"]
    assert list(checks.CHECK_TERMINAL) == fixture["terminal"]
    assert list(checks.RESULT_KEYS) == fixture["result_keys"]
    # What the drain actually writes for a finished run, key for key.
    result = checks.run_result(run_id="r", run_status="succeeded", output_items=0, error=None)
    assert list(result) == fixture["result_keys"]
    for run_status in ("succeeded", "dead", "cancelled"):
        assert checks.check_status_for_run(run_status) in fixture["terminal"]


def test_process_executor_vocabulary_matches_golden():
    """K-5: PROCESS_EXECUTOR's values (and executor_backend's) on both sides."""
    from pipeline.config import DEFAULT_PROCESS_EXECUTOR, PROCESS_EXECUTORS

    fixture = _load("process-executor.json")
    assert tuple(fixture["backends"]) == PROCESS_EXECUTORS
    assert fixture["default"] == DEFAULT_PROCESS_EXECUTOR


# R-8 (#144): the names, labels and mirror rewrite the Kubernetes executor and
# the Helm chart must agree on (tests/contract-fixtures/process-k8s-cluster.json;
# the chart side is app/src/__tests__/helm/{runs,kueue}.test.ts).
def _k8s_cluster() -> dict[str, Any]:
    return _load("process-k8s-cluster.json")


def test_process_k8s_cluster_names_match_the_executor():
    from pipeline import config
    from pipeline.process import executor
    from pipeline.process import kubernetes_manifests as km

    fixture = _k8s_cluster()
    assert fixture["namespace"] == config.DEFAULT_PROCESS_K8S_NAMESPACE
    assert fixture["runServiceAccount"] == config.DEFAULT_PROCESS_K8S_RUN_SERVICE_ACCOUNT
    assert fixture["localQueue"] == config.DEFAULT_PROCESS_K8S_DEFAULT_QUEUE
    assert set(fixture["priorityClasses"]) == set(executor.PRIORITIES)
    assert fixture["kueueApiVersion"] == f"kueue.x-k8s.io/{km.KUEUE_API_VERSION}"
    assert fixture["defaultDenyPolicy"] == km.DEFAULT_DENY_POLICY
    # R-12: the settings' defaults are the legacy release's names.
    assert dict(config.DEFAULT_PROCESS_K8S_PRIORITY_CLASSES) == {
        p: p for p in fixture["priorityClasses"]
    }
    assert dict(config.DEFAULT_PROCESS_K8S_PRIORITY_CLASSES) == dict(km.DEFAULT_PRIORITY_CLASSES)
    assert fixture["defaultDenyPolicy"] == config.DEFAULT_PROCESS_K8S_DEFAULT_DENY_POLICY
    assert fixture["runKindLabel"] == executor.RUN_KIND_LABEL
    assert fixture["networkLevelLabel"] == km.NETWORK_LEVEL_LABEL


def test_process_k8s_cluster_policy_names_match_infra():
    """The Role and the admission policies the executor's deployment needs
    (infra/kubernetes, infra/kueue/common) carry the fixture's names."""
    import yaml

    from _admission_rules import POLICIES

    fixture = _k8s_cluster()
    repo = FIXTURES.parents[1]
    role = yaml.safe_load((repo / "infra/kubernetes/pipeline-role.yaml").read_text())
    assert fixture["pipelineRole"] == role["metadata"]["name"]
    assert tuple(fixture["admissionPolicies"]) == POLICIES


def test_process_k8s_cluster_allow_policies_select_the_run_labels():
    from pipeline.process import kubernetes_manifests as km
    from pipeline.process.executor import RunSpec

    fixture = _k8s_cluster()
    keys = (fixture["runKindLabel"], fixture["networkLevelLabel"])
    run = "00000000-0000-4000-8000-000000000001"
    process = RunSpec(run_id=run, process_id="p", image="i", network_level="isolated")
    scan = RunSpec(run_id=run, process_id="img", image="i", kind="image_scan")
    selected = [{k: km.run_labels(spec)[k] for k in keys} for spec in (process, scan)]
    assert selected == list(fixture["allowPolicies"].values())
    assert km.isolation_problem(
        {"spec": {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]}},
        fixture["namespace"],
    ) is None


def test_process_k8s_cluster_mirror_rewrite_matches_golden():
    from pipeline.config import _parse_registry_mirrors
    from pipeline.process.kubernetes_manifests import rewrite_image

    fixture = _k8s_cluster()
    mirrors = fixture["mirrors"]
    assert _parse_registry_mirrors(json.dumps(mirrors)) == mirrors
    for case in fixture["mirrorCases"]:
        assert rewrite_image(case["ref"], mirrors) == case["pulled"], case["ref"]


def test_ingest_file_status_vocabulary_matches_golden():
    """#75: migration 034's CHECK, the app's operator moves and the ledger agree."""
    from pipeline.ingest import repo

    fixture = _load("ingest-file-status.json")
    assert list(repo.STATUSES) == fixture["statuses"]
    assert fixture["alert_counted"] == [repo.STATUS_FAILED]
    moves = fixture["operator_moves"]
    assert moves["retry"] == {"from": repo.STATUS_FAILED, "to": repo.STATUS_SETTLED}
    assert moves["dismiss"] == {"from": repo.STATUS_FAILED, "to": repo.STATUS_ABANDONED}


CODE_LIMIT = _load("process-code-limit.json")


@pytest.mark.parametrize("case", CODE_LIMIT["cases"], ids=lambda c: c["name"])
def test_process_code_limit_matches_the_app(case):
    """#228: one limit, measured in UTF-8 bytes, enforced at save (Zod) and at
    run time (here) -- the second covers revisions stored before the cap."""
    from pipeline.process.config import ProcessRuntime
    from pipeline.process.credentials import RunCredentials
    from pipeline.process.executor import RunRejected
    from pipeline.process.launch import MAX_CODE_BYTES, build_run_spec

    assert CODE_LIMIT["max_code_bytes"] == MAX_CODE_BYTES
    code = case["unit"] * case["repeat"]

    def build():
        return build_run_spec(
            Settings.from_env({"STAGING_BUCKET": "b"}),
            run_id="r", process_id="p",
            runtime=ProcessRuntime(kind="inline_python"),
            code=code, env={},
            credentials=RunCredentials("A", "S", "T", "b", "p/", None, "r"),
        )

    if case["accepted"]:
        build()
    else:
        with pytest.raises(RunRejected):
            build()
