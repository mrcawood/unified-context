"""Unit tests for the shared screening engine and preset helpers."""

from __future__ import annotations

import json
import time

import pytest

from unified_context_core.errors import CoreError
from unified_context_core.policy.base import RedactionContext
from unified_context_core.policy.generic import GenericPolicy
from unified_context_core.screening import (
    DEFAULT_SCREENING_PRESET,
    SCREENING_REASON_ACK_INVALID,
    SCREENING_REASON_ACK_REQUIRED,
    SCREENING_REASON_PRESET_INVALID,
    ScreeningSettings,
    contains_record_sensitivity,
    contains_sensitivity,
    detect_sensitivity_rules,
    record_sensitivity_rules,
    redact_record_value,
    redact_text,
    resolve_screening_settings,
)


def _token() -> str:
    return "ghp_" + "A1b2C3d4" * 4


def _api_key() -> str:
    return "sk-" + "A1b2C3d4" * 5


def _aws_key() -> str:
    return "AKIA" + "Z" * 16


def _jwt() -> str:
    return "eyJ" + "a" * 12 + "." + "b" * 12 + "." + "c" * 4


def _private_key_header() -> str:
    return "-----BEGIN " + "PRIVATE KEY-----"


def _url_credentials() -> str:
    return (
        "https://"
        + "synthetic-user"
        + ":"
        + "synthetic-pass"
        + "@example.test/resource"
    )


def _assignment() -> str:
    return "password" + ": " + "synthetic-secret-value"


def _ssn() -> str:
    return "123" + "-" + "45" + "-" + "6789"


def _payment_card() -> str:
    return "4111" + " " + "1111" + " " + "1111" + " " + "1111"


def _ctx(preset: str = DEFAULT_SCREENING_PRESET, acknowledged: bool = False) -> RedactionContext:
    return RedactionContext(
        silo="silo-a",
        source_instance="kb-main",
        source_kind="kb",
        field_path="record",
        screening_preset=preset,
        permissive_acknowledged=acknowledged,
    )


def test_detector_categories_redact_span_with_typed_placeholders() -> None:
    cases = (
        (_private_key_header(), "private_key", "[REDACTED_PRIVATE_KEY]"),
        (_api_key(), "api_key", "[REDACTED_API_KEY]"),
        (_token(), "prefixed_token", "[REDACTED_TOKEN]"),
        (_jwt(), "jwt_token", "[REDACTED_JWT]"),
        (_url_credentials(), "url_credentials", "[REDACTED_URL_CREDS]"),
        (_aws_key(), "aws_access_key", "[REDACTED_AWS_KEY]"),
        (_assignment(), "variable_assignment_env", "[REDACTED_ASSIGNMENT]"),
        (_ssn(), "government_id_ssn", "[REDACTED_SSN]"),
        (_payment_card(), "payment_card", "[REDACTED_PAYMENT_CARD]"),
    )
    for value, rule_id, placeholder in cases:
        rules = detect_sensitivity_rules(value)
        assert rule_id in rules, (value, rules)
        redacted, count, applied = redact_text(f"before {value} after")
        assert redacted == f"before {placeholder} after"
        assert count >= 1
        assert rule_id in applied


def test_balanced_preserves_surrounding_text_and_recurses_nested_fields() -> None:
    policy = GenericPolicy()
    token = _token()
    api = _api_key()
    record = {
        "title": f"Title before {token} after",
        "nested": {
            "items": [
                {"note": f"SSN {_ssn()} stays bounded"},
                f"assignment {_assignment()} remains inline",
            ],
            token: "value under a secret-shaped key",
        },
        "metadata": {"api_key": api, "ordinary": "plain value"},
    }
    result = policy.redact(record, _ctx("balanced"))
    assert result.safe is True
    assert result.excluded is False
    assert result.replacement_count >= 4
    rendered = json.dumps(dict(result.record), sort_keys=True)
    for fragment in (token, api, _ssn(), "synthetic-secret-value"):
        assert fragment not in rendered
    for placeholder in (
        "[REDACTED_TOKEN]",
        "[REDACTED_API_KEY]",
        "[REDACTED_SSN]",
        "[REDACTED_ASSIGNMENT]",
    ):
        assert placeholder in rendered
    assert "Title before [REDACTED_TOKEN] after" in rendered
    assert "ordinary" in rendered
    assert policy.scan(dict(result.record), None) == ()


def test_balanced_does_not_treat_credential_label_alone_as_secret() -> None:
    policy = GenericPolicy()
    for text in (
        "password:",
        "password: [REDACTED_ASSIGNMENT]",
        "token:",
        "secret = [REDACTED_ASSIGNMENT]",
    ):
        assert contains_sensitivity(text) is False
        assert record_sensitivity_rules({"body": text}) == ()
        result = policy.redact({"body": text}, _ctx("balanced"))
        assert result.replacement_count == 0
        assert result.safe is True
        assert result.excluded is False
        assert policy.scan({"body": text}, None) == ()
        strict_result = policy.redact({"body": text}, _ctx("strict"))
        assert strict_result.excluded is False


def test_strict_marks_restricted_record_excluded_and_scan_stays_fail_closed() -> None:
    policy = GenericPolicy()
    record = {"body": f"value {_ssn()} in text"}
    result = policy.redact(record, _ctx("strict"))
    assert result.excluded is True
    assert result.exclusion_reason == "screening_restricted"
    assert "government_id_ssn" in result.excluded_rule_ids
    assert result.record["body"] == record["body"]
    assert [
        violation.rule_id
        for violation in policy.scan(
            record,
            None,
            screening_preset="strict",
            permissive_acknowledged=False,
        )
    ] == ["residual-secret-shape"]


def test_permissive_requires_acknowledgement_and_bypasses_shape_scan() -> None:
    policy = GenericPolicy()
    record = {"body": f"value {_token()} in text"}
    with pytest.raises(CoreError) as excinfo:
        policy.redact(record, _ctx("permissive", False))
    assert excinfo.value.reason == SCREENING_REASON_ACK_REQUIRED

    result = policy.redact(record, _ctx("permissive", True))
    assert result.excluded is False
    assert result.replacement_count == 0
    assert result.applied_rule_ids == ()
    assert result.record["body"] == record["body"]
    assert (
        policy.scan(
            record,
            None,
            screening_preset="permissive",
            permissive_acknowledged=True,
        )
        == ()
    )
    assert policy.scan(record, None)


def test_resolve_screening_settings_defaults_and_fails_closed() -> None:
    assert resolve_screening_settings({}) == ScreeningSettings()
    assert resolve_screening_settings(None).preset == "balanced"
    assert resolve_screening_settings({"screening_preset": "strict"}).preset == "strict"
    assert (
        resolve_screening_settings(
            {
                "screening_preset": "permissive",
                "screening_permissive_acknowledged": True,
            }
        ).permissive_acknowledged
        is True
    )
    with pytest.raises(CoreError) as excinfo:
        resolve_screening_settings({"screening_preset": "relaxed"})
    assert excinfo.value.reason == SCREENING_REASON_PRESET_INVALID
    with pytest.raises(CoreError) as excinfo:
        resolve_screening_settings({"screening_preset": None})
    assert excinfo.value.reason == SCREENING_REASON_PRESET_INVALID
    with pytest.raises(CoreError) as excinfo:
        resolve_screening_settings({"screening_preset": "permissive"})
    assert excinfo.value.reason == SCREENING_REASON_ACK_REQUIRED
    with pytest.raises(CoreError) as excinfo:
        resolve_screening_settings(
            {
                "screening_preset": "permissive",
                "screening_permissive_acknowledged": "true",
            }
        )
    assert excinfo.value.reason == SCREENING_REASON_ACK_INVALID
    with pytest.raises(CoreError) as excinfo:
        resolve_screening_settings(
            {
                "screening_preset": "balanced",
                "screening_permissive_acknowledged": True,
            }
        )
    assert excinfo.value.reason == SCREENING_REASON_ACK_INVALID


def test_record_helpers_detect_and_redact_strict_and_balanced_shapes() -> None:
    token = _token()
    records = [{"id": "clean", "body": "ordinary text"}, {"id": "secret", "body": token}]

    assert record_sensitivity_rules(records[0]) == ()
    assert record_sensitivity_rules(records[1]) == ("prefixed_token",)

    redacted, count, applied = redact_record_value(records[1])
    assert count == 1
    assert applied == ("prefixed_token",)
    assert token not in json.dumps(redacted)
    assert "[REDACTED_TOKEN]" in json.dumps(redacted)
    assert contains_record_sensitivity(redacted) is False


def test_github_refresh_token_prefix_is_detected_and_redacted() -> None:
    refresh = "ghr_" + "A1b2C3d4" * 3
    rules = detect_sensitivity_rules(refresh)
    assert "prefixed_token" in rules
    redacted, count, applied = redact_text(f"value {refresh} end")
    assert redacted == "value [REDACTED_TOKEN] end"
    assert count == 1
    assert applied == ("prefixed_token",)
    assert redact_text(redacted)[1:] == (0, ())


def test_assignment_regex_is_bounded_on_long_hyphenated_input() -> None:
    probe = "a-" * 20000
    started = time.monotonic()
    assert detect_sensitivity_rules(probe) == ()
    redacted, count, applied = redact_text(probe)
    elapsed = time.monotonic() - started
    assert elapsed < 2.0, elapsed
    assert redacted == probe
    assert count == 0
    assert applied == ()
    for normal in (
        "MY_APP_API_KEY=abcdefghij",
        "DB_PASSWORD: synthetic-value",
        "passwd: 12345678",
    ):
        assert detect_sensitivity_rules(normal), normal


def test_assignment_values_shorter_than_eight_chars_are_not_detected() -> None:
    for text in ("passwd: 1234567", "password: abc", "token: short"):
        assert detect_sensitivity_rules(text) == (), text
        redacted, count, _applied = redact_text(text)
        assert redacted == text
        assert count == 0
    assert detect_sensitivity_rules("passwd: 12345678")


def test_payment_card_requires_luhn_but_ssn_shape_matches() -> None:
    assert detect_sensitivity_rules("4111 1111 1111 1111") == ("payment_card",)
    assert detect_sensitivity_rules("4111 1111 1111 1112") == ()
    assert detect_sensitivity_rules("123-45-6789") == ("government_id_ssn",)
