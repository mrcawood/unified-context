"""Redaction and fail-closed secret scanning tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests._helpers import secret_provider
from unified_context_core.connectors.base import normalize_document
from unified_context_core.errors import CoreError
from unified_context_core.policy.base import RedactionContext
from unified_context_core.policy.generic import GenericPolicy


def _secret() -> str:
    return "ghp_" + "A1b2C3d4" * 4


def test_every_document_field_passes_redaction(
    policy, documents, repo_root: Path
) -> None:
    fixture = json.loads(
        (repo_root / "conformance" / "fixtures" / "policy" / "redaction-cases.json").read_text()
    )
    secret = _secret()
    fields = [str(name) for name in fixture["fields"]]
    fragments = [str(value) for value in fixture["secret_fragments"]]
    record = {name: f"{name}: {secret}" for name in fields}
    redacted = policy.redact(
        record,
        RedactionContext(
            silo="silo-a",
            source_instance="kb-main",
            source_kind="kb",
            field_path="record",
        ),
    )
    serialized = json.dumps(dict(redacted.record), sort_keys=True)
    assert all(fragment not in serialized for fragment in fragments)
    assert redacted.replacement_count >= len(fields)
    for document in documents:
        payload = json.dumps(document.to_dict(), sort_keys=True)
        assert all(fragment not in payload for fragment in fragments)


def test_exact_known_secret_residual_fails_closed() -> None:
    policy = GenericPolicy()
    known = "known-secret-value-not-matched-by-shape-rules"
    with pytest.raises(CoreError) as excinfo:
        normalize_document(
            policy,
            secret_provider(known),
            silo="silo-a",
            source_kind="kb",
            source_instance="kb-main",
            native_id="secret-doc",
            title="synthetic",
            body=f"value {known} retained",
            temporal="living",
            status="active",
            updated_at=None,
            observed_at="2026-01-01T00:00:00+00:00",
        )
    assert excinfo.value.reason == "POLICY_LEAK_DETECTED"
    assert known not in json.dumps(excinfo.value.to_dict())


def test_missing_secret_provider_fails_closed_without_content() -> None:
    policy = GenericPolicy()
    secret = _secret()
    violations = policy.scan({"body": f"unredacted {secret}"}, None)
    assert violations
    payload = json.dumps([violation.to_dict() for violation in violations])
    assert secret not in payload
    assert violations[0].rule_id == "residual-secret-shape"


def test_scan_ignores_newline_escaped_short_assignment() -> None:
    policy = GenericPolicy()
    record = {
        "turns": [
            {
                "role": "user",
                "content": "token:\nfoo\nthen\nmore\nlines",
            }
        ]
    }
    # Serializing this mapping escapes newlines into two-character runs and
    # joins the short lines into one long non-whitespace secret-shaped match.
    assert policy.scan(record, None) == ()


def test_scan_ignores_serialized_boundary_false_positive() -> None:
    policy = GenericPolicy()
    record = {
        "token_count": 12345678,
        "token_value": "ordinarytext12345",
        "metadata": {"note": "plain"},
    }
    assert policy.scan(record, None) == ()


def test_scan_still_detects_secret_shaped_values_and_keys() -> None:
    policy = GenericPolicy()
    shape = "password = supersecretvalue"
    assert [violation.rule_id for violation in policy.scan({"body": shape}, None)] == [
        "residual-secret-shape"
    ]
    assert [
        violation.rule_id
        for violation in policy.scan({"password=supersecretvalue": "plain"}, None)
    ] == ["residual-secret-shape"]
    assert [
        violation.rule_id
        for violation in policy.scan({"items": [{"note": shape}]}, None)
    ] == ["residual-secret-shape"]


def test_scan_still_detects_known_secret_in_values_and_keys() -> None:
    policy = GenericPolicy()
    known = "known-secret-value-not-matched-by-shape-rules"
    provider = secret_provider(known)
    assert [
        violation.rule_id
        for violation in policy.scan({"body": f"prefix {known} suffix"}, provider)
    ] == ["known-secret-residual"]
    assert [
        violation.rule_id for violation in policy.scan({known: "plain"}, provider)
    ] == ["known-secret-residual"]
    assert policy.scan({"body": "clean"}, provider) == ()
