"""Security tests for screening presets, residual scanning, and guardrails."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests._helpers import secret_provider
from unified_context_core.connectors.base import normalize_document
from unified_context_core.errors import CoreError
from unified_context_core.policy.base import RedactionContext, RedactionResult
from unified_context_core.policy.generic import GenericPolicy
from unified_context_core.policy.pack import load_policy_pack
from unified_context_core.screening import (
    SCREENING_REASON_ACK_REQUIRED,
    SCREENING_REASON_PRESET_INVALID,
)


def _token() -> str:
    return "ghp_" + "A1b2C3d4" * 4


def _api_key() -> str:
    return "sk-" + "A1b2C3d4" * 5


def _ssn() -> str:
    return "123" + "-" + "45" + "-" + "6789"


def _card() -> str:
    return "4111" + " " + "1111" + " " + "1111" + " " + "1111"


def _ctx(preset: str = "balanced", acknowledged: bool = False) -> RedactionContext:
    return RedactionContext(
        silo="silo-a",
        source_instance="kb-main",
        source_kind="kb",
        field_path="body",
        screening_preset=preset,
        permissive_acknowledged=acknowledged,
    )


class _NoopRedactionPolicy:
    """Duck-typed policy that skips redaction to prove scan remains independent."""

    def __init__(self) -> None:
        self.base = GenericPolicy()

    def __getattr__(self, name: str):
        return getattr(self.base, name)

    def redact(self, record, context):
        return RedactionResult(
            record=record,
            replacement_count=0,
            applied_rule_ids=(),
            safe=True,
        )


def _normalize(policy, secrets=None, *, body: str, **kwargs):
    return normalize_document(
        policy,
        secrets,
        silo="silo-a",
        source_kind="kb",
        source_instance="kb-main",
        native_id="synthetic-doc",
        title="Synthetic title",
        body=body,
        temporal="living",
        status="active",
        updated_at=None,
        observed_at="2026-01-01T00:00:00+00:00",
        **kwargs,
    )


def test_balanced_redacts_all_categories_and_residual_scan_is_clean() -> None:
    policy = GenericPolicy()
    token = _token()
    api = _api_key()
    body = (
        f"Keep {token} and {api} and {_ssn()} and {_card()} but redact spans."
    )
    result = policy.redact({"body": body, "nested": [{"note": token}]}, _ctx())
    rendered = json.dumps(dict(result.record), sort_keys=True)
    for fragment in (token, api, _ssn(), _card()):
        assert fragment not in rendered
    for placeholder in (
        "[REDACTED_TOKEN]",
        "[REDACTED_API_KEY]",
        "[REDACTED_SSN]",
        "[REDACTED_PAYMENT_CARD]",
    ):
        assert placeholder in rendered
    assert policy.scan(dict(result.record), None) == ()
    assert result.safe is True


def test_independent_residual_scan_fails_closed_when_redaction_bypassed() -> None:
    policy = _NoopRedactionPolicy()
    token = _token()
    for kwargs in (
        {"screening_preset": "balanced"},
        {"screening_preset": "strict"},
    ):
        with pytest.raises(CoreError) as excinfo:
            _normalize(policy, body=f"leaked {token} value", **kwargs)
        assert excinfo.value.reason == "POLICY_LEAK_DETECTED"
        assert token not in json.dumps(excinfo.value.to_dict())
        assert "ghp_" not in json.dumps(excinfo.value.to_dict())


def test_strict_normalization_excludes_restricted_and_keeps_labels_only() -> None:
    policy = GenericPolicy()
    assert (
        _normalize(
            policy,
            body=f"restricted {_ssn()} value",
            screening_preset="strict",
        )
        is None
    )
    clean = _normalize(
        policy,
        body="ordinary synthetic text",
        screening_preset="strict",
    )
    assert clean is not None
    label_only = _normalize(
        policy,
        body="password: [REDACTED_ASSIGNMENT]",
        screening_preset="strict",
    )
    assert label_only is not None
    assert label_only.body == "password: [REDACTED_ASSIGNMENT]"
    assert label_only.redaction_count == 0


def test_permissive_acknowledged_bypasses_redaction_but_known_secret_fails_closed() -> None:
    policy = GenericPolicy()
    token = _token()
    document = _normalize(
        policy,
        body=f"raw {token} retained",
        screening_preset="permissive",
        screening_permissive_acknowledged=True,
    )
    assert document is not None
    assert token in document.body
    assert document.redaction_count == 0
    assert len(document.content_sha256) == 64

    known = "known-secret-value-not-matched-by-shape-rules"
    with pytest.raises(CoreError) as excinfo:
        _normalize(
            policy,
            secret_provider(known),
            body=f"value {known} retained",
            screening_preset="permissive",
            screening_permissive_acknowledged=True,
        )
    assert excinfo.value.reason == "POLICY_LEAK_DETECTED"
    assert known not in json.dumps(excinfo.value.to_dict())


def test_permissive_and_invalid_presets_fail_closed_without_acknowledgement() -> None:
    policy = GenericPolicy()
    with pytest.raises(CoreError) as excinfo:
        _normalize(
            policy,
            body="synthetic",
            screening_preset="permissive",
            screening_permissive_acknowledged=False,
        )
    assert excinfo.value.reason == SCREENING_REASON_ACK_REQUIRED
    with pytest.raises(CoreError) as excinfo:
        _normalize(policy, body="synthetic", screening_preset="invalid")
    assert excinfo.value.reason == SCREENING_REASON_PRESET_INVALID
    with pytest.raises(CoreError) as excinfo:
        _normalize(
            policy,
            body="synthetic",
            screening_preset="balanced",
            screening_permissive_acknowledged=True,
        )
    assert excinfo.value.reason == "SCREENING_PERMISSIVE_ACK_INVALID"


def test_policy_pack_presets_apply_and_scan_residuals(
    repo_root: Path,
) -> None:
    pack = load_policy_pack(
        repo_root / "examples" / "homelab" / "policy" / "homelab-v1.json"
    )
    token = _token()
    record = {"body": f"cookie header Cookie: synthetic\nvalue {token} " + _ssn()}
    strict_result = pack.redact(record, _ctx("strict"))
    assert strict_result.excluded is True
    assert strict_result.excluded_rule_ids

    balanced_result = pack.redact(record, _ctx("balanced"))
    rendered = json.dumps(dict(balanced_result.record), sort_keys=True)
    assert "Cookie:" not in rendered
    assert token not in rendered
    assert _ssn() not in rendered
    assert "cookie_header" in balanced_result.applied_rule_ids
    assert pack.scan(dict(balanced_result.record), None) == ()

    permissive_result = pack.redact(record, _ctx("permissive", True))
    assert permissive_result.excluded is False
    assert permissive_result.replacement_count == 0
    assert token in json.dumps(dict(permissive_result.record), sort_keys=True)
    assert (
        pack.scan(
            dict(permissive_result.record),
            None,
            screening_preset="permissive",
            permissive_acknowledged=True,
        )
        == ()
    )


def test_excluded_results_are_never_safe_or_publishable(
    repo_root: Path,
) -> None:
    token = _token()
    record = {"body": f"restricted {token} value"}
    policy = GenericPolicy()
    pack = load_policy_pack(
        repo_root / "examples" / "homelab" / "policy" / "homelab-v1.json"
    )
    for policy_obj in (policy, pack):
        result = policy_obj.redact(record, _ctx("strict"))
        assert result.excluded is True
        assert result.safe is False
    forced = RedactionResult(
        record=record,
        replacement_count=0,
        applied_rule_ids=(),
        safe=True,
        excluded=True,
        exclusion_reason="screening_restricted",
    )
    assert forced.excluded is True
    assert forced.safe is False
    assert _normalize(policy, body=record["body"], screening_preset="strict") is None


def test_placeholder_marker_evasion_is_detected_and_redacted() -> None:
    policy = GenericPolicy()
    cases = (
        "password: [REDACTED_FAKE]realpassword",
        "token:[REDACTED_X]abcdefghij",
        "password: [REDACTED_ASSIGNMENT]abcdefghij",
        "secret: [REDACTED_PREFIX_TOKEN]syntheticvalue",
    )
    for text in cases:
        result = policy.redact({"body": text}, _ctx("balanced"))
        assert result.replacement_count >= 1, text
        assert result.safe is True, text
        rendered = str(result.record["body"])
        assert "[REDACTED_ASSIGNMENT]" in rendered, text
        for leaked in ("realpassword", "abcdefghij", "syntheticvalue"):
            assert leaked not in rendered, (text, leaked)
        assert policy.scan(dict(result.record), None) == ()
        assert _normalize(
            policy, body=text, screening_preset="strict"
        ) is None
    for exact in (
        "password: [REDACTED_ASSIGNMENT]",
        "token: [REDACTED_ASSIGNMENT]",
        "secret = [REDACTED_ASSIGNMENT]",
        "password: [REDACTED_PREFIX_TOKEN]",
    ):
        assert policy.redact({"body": exact}, _ctx("balanced")).replacement_count == 0
        assert policy.redact({"body": exact}, _ctx("strict")).excluded is False
        assert _normalize(policy, body=exact, screening_preset="strict") is not None
