"""Strict telemetry schema and content-free validation tests."""

from __future__ import annotations

import uuid

import pytest

from unified_context_core.telemetry.errors import TelemetryValidationError
from unified_context_core.telemetry.schema import (
    TELEMETRY_SCHEMA_VERSION,
    make_event,
    normalize_query_text,
    validate_eval_queries,
    validate_eval_query,
    validate_event,
)


def _retrieval(**overrides):
    fields = {
        "tool": "search_context",
        "outcome": "ok",
        "route": "hybrid",
        "route_policy": "lexical_first_hybrid_conceptual",
        "verbosity": 2,
        "limit": 5,
        "latency_ms": 12.5,
        "cache_state": "miss",
        "degraded": False,
        "result_count": 3,
        "strength_summary": {"strong": 1, "moderate": 2},
        "source_instance_count": 2,
    }
    fields.update(overrides)
    return make_event("retrieval", **fields)


def _evaluation(**overrides):
    fields = {
        "build_id": "build-a",
        "run_id": "run-1",
        "golden_id": "golden-a",
        "golden_status": "PROVISIONAL",
        "mode": "hybrid",
        "route_policy": "lexical_first_hybrid_conceptual",
        "scale_label": "production",
        "production_claim": True,
        "target_chunks": 100,
        "actual_chunks": 100,
        "scale_satisfied": True,
        "comparable_declared_count": 50,
        "comparable_executed": 50,
        "queries_executed": 60,
        "degraded_queries": 0,
        "gate_status": "PASS",
        "gate_checks": {"latency_budget": "PASS", "scale_satisfied": True},
        "recall_at_10": 0.9,
        "ndcg_at_10": 0.8,
        "precision_at_10": 0.7,
        "latency_p95_ms": 120.0,
        "leak_count": 0,
        "negative_false_positive_rate": 0.0,
    }
    fields.update(overrides)
    return make_event("evaluation", **fields)


def test_valid_events_are_normalized_with_envelope() -> None:
    retrieval = _retrieval()
    assert retrieval["schema_version"] == TELEMETRY_SCHEMA_VERSION
    assert retrieval["event_type"] == "retrieval"
    assert retrieval["status"] == "ok"
    assert retrieval["key_id"] is None
    assert retrieval["epoch_id"] is None
    assert uuid.UUID(retrieval["event_id"])
    assert retrieval["ts"].endswith("+00:00")
    index = make_event(
        "index",
        build_id="build-a",
        action="activate",
        cycle_id="cycle-1",
        duration_ms=42.0,
        document_count=10,
        chunk_count=20,
        source_count=2,
        activated=True,
    )
    assert index["activated"] is True
    assert index["action"] == "activate"
    ops = make_event(
        "ops",
        action="backup",
        status="ok",
        duration_ms=100.0,
        artifact_fingerprint="a" * 64,
    )
    assert ops["artifact_fingerprint"] == "a" * 64
    evaluation = _evaluation()
    assert evaluation["status"] == "pass"
    assert evaluation["gate_checks"]["latency_budget"] == "PASS"
    assert evaluation["gate_checks"]["scale_satisfied"] == "PASS"


@pytest.mark.parametrize(
    "forbidden_key",
    [
        "query",
        "query_text",
        "prompt",
        "body",
        "top_uris",
        "uri",
        "path",
        "title",
        "snippet",
        "note",
        "error_message",
        "message",
        "secret",
    ],
)
def test_unknown_and_content_fields_are_rejected(forbidden_key: str) -> None:
    payload = _retrieval()
    payload[forbidden_key] = "raw content"
    with pytest.raises(TelemetryValidationError):
        validate_event(payload)


@pytest.mark.parametrize(
    "field,value",
    [
        ("tool", "/" + "private/path/file.txt"),
        ("client", "http://example.test/secret"),
        ("route_policy", "~" + "/" + "private" + "/config"),
        ("tool", "two words"),
        ("tool", "x" * 129),
        ("client", "ghp_" + "A" * 20),
        ("tool", "sk-" + "a" * 20),
        ("tool", "Bearer abcdefghijkl"),
    ],
)
def test_paths_uris_free_text_overlong_and_secret_shapes_rejected(
    field: str, value: str
) -> None:
    with pytest.raises(TelemetryValidationError):
        _retrieval(**{field: value})


def test_bounded_enums_and_error_codes_enforced() -> None:
    with pytest.raises(TelemetryValidationError):
        _retrieval(status="weird")
    with pytest.raises(TelemetryValidationError):
        _retrieval(route="semantic")
    with pytest.raises(TelemetryValidationError):
        _retrieval(cache_state="warm")
    with pytest.raises(TelemetryValidationError):
        _retrieval(outcome="finished")
    with pytest.raises(TelemetryValidationError):
        _retrieval(error_code="EXCEPTION: raw detail")
    with pytest.raises(TelemetryValidationError):
        _evaluation(gate_status="MAYBE")
    with pytest.raises(TelemetryValidationError):
        _evaluation(golden_status="DRAFT")
    with pytest.raises(TelemetryValidationError):
        _evaluation(scale_label="huge")
    with pytest.raises(TelemetryValidationError):
        _evaluation(mode="semantic")
    with pytest.raises(TelemetryValidationError):
        _evaluation(gate_checks={"raw text": "PASS"})
    with pytest.raises(TelemetryValidationError):
        _evaluation(recall_at_10=1.5)
    with pytest.raises(TelemetryValidationError):
        _evaluation(negative_false_positive_rate=-0.1)
    with pytest.raises(TelemetryValidationError):
        make_event("retrieval", tool="search", latency_ms=float("nan"))
    assert _retrieval(error_code="INVALID_ARGUMENT")["error_code"] == "INVALID_ARGUMENT"


def test_timestamp_schema_version_and_event_id_validation() -> None:
    payload = _retrieval()
    payload["ts"] = "2026-12-28T10:00:00"
    with pytest.raises(TelemetryValidationError):
        validate_event(payload)
    payload["ts"] = "2026-12-28T10:00:00+02:00"
    with pytest.raises(TelemetryValidationError):
        validate_event(payload)
    payload["ts"] = "2026-12-28T10:00:00Z"
    assert validate_event(payload)["ts"].endswith("+00:00")
    payload["schema_version"] = "9.9.9"
    with pytest.raises(TelemetryValidationError):
        validate_event(payload)
    payload["schema_version"] = TELEMETRY_SCHEMA_VERSION
    payload["event_id"] = "not-a-uuid"
    with pytest.raises(TelemetryValidationError):
        validate_event(payload)


def test_complex_field_bounds_and_types() -> None:
    with pytest.raises(TelemetryValidationError):
        _retrieval(verbosity=9)
    with pytest.raises(TelemetryValidationError):
        _retrieval(limit=-1)
    with pytest.raises(TelemetryValidationError):
        _retrieval(result_count=-1)
    with pytest.raises(TelemetryValidationError):
        _retrieval(strength_summary={"unknown_band": 1})
    with pytest.raises(TelemetryValidationError):
        _retrieval(strength_summary={"strong": -1})
    with pytest.raises(TelemetryValidationError):
        _retrieval(degraded="false")
    with pytest.raises(TelemetryValidationError):
        _evaluation(gate_checks={"latency_budget": "MAYBE"})
    with pytest.raises(TelemetryValidationError):
        _evaluation(gate_checks={f"k{i}": "PASS" for i in range(17)})
    with pytest.raises(TelemetryValidationError):
        _evaluation(comparable_executed=True)
    with pytest.raises(TelemetryValidationError):
        _evaluation(comparable_declared_count=-1)


def test_fingerprint_requires_key_id_and_key_id_requires_fingerprint() -> None:
    fingerprint = "a" * 64
    event = _retrieval(query_fingerprint=fingerprint, key_id="key-1")
    assert event["query_fingerprint"] == fingerprint
    assert event["key_id"] == "key-1"
    with pytest.raises(TelemetryValidationError):
        _retrieval(query_fingerprint=fingerprint)
    with pytest.raises(TelemetryValidationError):
        _retrieval(key_id="key-1")
    with pytest.raises(TelemetryValidationError):
        _retrieval(query_fingerprint="not-hex", key_id="key-1")
    with pytest.raises(TelemetryValidationError):
        make_event(
            "index", action="build_start", key_id="key-1"
        )


def test_eval_query_validation_rejects_raw_fields_and_unknown_codes() -> None:
    row = {
        "query_id": "q-1",
        "status": "OK",
        "route_reason_code": "conceptual_query",
        "warning_codes": ["LEXICAL_ONLY", "warning.session_demoted"],
        "matched_expected": 1,
        "first_relevant_rank": 1,
        "recall_at_10": 1.0,
        "ndcg_at_10": 1.0,
        "latency_ms": 5.0,
    }
    normalized = validate_eval_query(row)
    assert normalized["warning_codes"] == ["LEXICAL_ONLY", "warning.session_demoted"]
    for forbidden in (
        "top_uris",
        "route_reason",
        "warnings",
        "failure_reason",
        "query_text",
        "uri",
        "path",
    ):
        bad = dict(row)
        bad[forbidden] = "raw"
        with pytest.raises(TelemetryValidationError):
            validate_eval_query(bad)
    with pytest.raises(TelemetryValidationError):
        validate_eval_query({**row, "warning_codes": ["RAW FREE TEXT"]})
    with pytest.raises(TelemetryValidationError):
        validate_eval_query({**row, "warning_codes": ["UNKNOWN_CODE"]})
    with pytest.raises(TelemetryValidationError):
        validate_eval_query({**row, "route_reason_code": "free text"})
    with pytest.raises(TelemetryValidationError):
        validate_eval_query({**row, "status": "MAYBE"})
    with pytest.raises(TelemetryValidationError):
        validate_eval_queries([row, dict(row)])


def test_query_normalization_is_deterministic() -> None:
    assert normalize_query_text("  Alpha   BETA\tgamma ") == "alpha beta gamma"
    assert normalize_query_text("ＡＢＣ") == "abc"
