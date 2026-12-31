"""Golden-set structure, split, and provenance validation tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.golden_support import golden_payload
from unified_context_core.errors import CoreError
from unified_context_core.evaluation.golden import (
    COMPARABLE_COUNT,
    NEW_CAPABILITY_COUNT,
    GoldenValidationError,
    load_golden,
    validate_golden,
)


def _committed(repo_root: Path) -> dict:
    return json.loads(
        (repo_root / "examples" / "validation" / "golden.example.json").read_text()
    )


def test_committed_golden_set_is_valid_50_plus_10(repo_root: Path) -> None:
    payload = _committed(repo_root)
    assert validate_golden(payload) == []
    loaded = load_golden(repo_root / "examples" / "validation" / "golden.example.json")
    summary = loaded.summary()
    assert summary["status"] == "SEED"
    assert summary["split"] == {
        "comparable": COMPARABLE_COUNT,
        "new_capability": NEW_CAPABILITY_COUNT,
    }
    assert summary["declared_split"] == summary["split"]
    assert summary["categories"] == {
        "archive": 5,
        "negative": 6,
        "positive": 44,
        "session": 5,
    }
    assert summary["new_capability_pending_bindings"] == 10
    assert summary["prompt_injection_queries"] == 4
    criteria = summary["criteria"]
    assert criteria["comparable"]["p95_ms"] == {"lexical": 300, "hybrid": 900}
    assert criteria["comparable"]["recall_at_10"] == "incumbent_minus_0.02"
    assert criteria["comparable"]["ndcg_at_10"] == "0.95x_incumbent"
    assert criteria["new_capability"]["reference"] == "absolute_no_incumbent_parity"
    assert "session-fixtures" in criteria["new_capability"]["gate_after"]
    assert summary["provenance"]["metrics_claim"]
    assert summary["provenance"]["seed_origin"]
    ids = [query["id"] for query in payload["queries"]]
    assert len(ids) == 60
    assert len(set(ids)) == 60
    for query in payload["queries"]:
        assert query["provenance"]["source"]
        assert query["query_text"].strip()
    new_capability = [
        query for query in payload["queries"] if query["split"] == "new_capability"
    ]
    assert sum(1 for query in new_capability if query["category"] == "session") == 5
    assert sum(1 for query in new_capability if query["category"] == "archive") == 5
    for query in new_capability:
        assert query["pending_binding"] is True
        assert "session-fixtures" in query["gate_after"]
        assert query["intended_expectation"]


def test_golden_validator_accepts_synthetic_payload() -> None:
    assert validate_golden(golden_payload()) == []


def test_golden_validator_rejects_split_count_mismatch() -> None:
    payload = golden_payload()
    payload["queries"] = [
        query for query in payload["queries"] if query["id"] != "test-pos-01"
    ]
    errors = validate_golden(payload)
    assert any("comparable split must contain exactly 50" in error for error in errors)
    assert any("split.comparable must be 50" in error for error in errors) is False
    payload = golden_payload()
    payload["split"]["comparable"] = 49
    assert any("split.comparable must be 50" in error for error in validate_golden(payload))


def test_golden_validator_rejects_duplicate_and_missing_provenance() -> None:
    payload = golden_payload()
    payload["queries"][1]["id"] = payload["queries"][0]["id"]
    errors = validate_golden(payload)
    assert any("duplicate id" in error for error in errors)
    payload = golden_payload()
    del payload["queries"][0]["provenance"]
    errors = validate_golden(payload)
    assert any("provenance.source is required" in error for error in errors)


def test_golden_validator_rejects_positive_without_expected_and_negative_with_expected() -> None:
    payload = golden_payload()
    payload["queries"][0]["expected"] = {}
    errors = validate_golden(payload)
    assert any("positive query requires expected criteria" in error for error in errors)
    payload = golden_payload()
    negative = next(
        query
        for query in payload["queries"]
        if query["category"] == "negative"
    )
    negative["expected"] = {"paths": ["docs/decisions.md"]}
    errors = validate_golden(payload)
    assert any("negative query must not declare expected hits" in error for error in errors)


def test_golden_validator_requires_pending_binding_intent_and_gate() -> None:
    payload = golden_payload()
    query = next(
        query
        for query in payload["queries"]
        if query["split"] == "new_capability"
    )
    del query["intended_expectation"]
    query["gate_after"] = ["archive-projection"]
    errors = validate_golden(payload)
    assert any("intended_expectation is required" in error for error in errors)
    assert any("gate_after must include session-fixtures" in error for error in errors)


def test_golden_validator_rejects_unbound_without_pending_flag() -> None:
    payload = golden_payload()
    query = next(
        query
        for query in payload["queries"]
        if query["split"] == "new_capability"
    )
    query["pending_binding"] = False
    errors = validate_golden(payload)
    assert any("pending_binding=true" in error for error in errors)


def test_golden_validator_accepts_bound_new_capability_query() -> None:
    payload = golden_payload()
    query = next(
        query
        for query in payload["queries"]
        if query["split"] == "new_capability"
    )
    query["pending_binding"] = False
    query["expected"] = {"session_ids": ["sess-fixture-1"]}
    assert validate_golden(payload) == []


def test_golden_validator_rejects_invalid_prompt_pattern() -> None:
    payload = golden_payload()
    payload["prompt_injection"]["forbidden_patterns"] = ["("]
    errors = validate_golden(payload)
    assert any("not a valid regex" in error for error in errors)


def test_golden_validator_requires_session_and_archive_mix() -> None:
    payload = golden_payload()
    for query in payload["queries"]:
        if query["category"] == "archive":
            query["category"] = "session"
    errors = validate_golden(payload)
    assert any("both session and archive" in error for error in errors)


def test_golden_validator_rejects_result_like_and_unknown_fields() -> None:
    payload = golden_payload()
    payload["results"] = {"recall_at_10": 1.0}
    errors = validate_golden(payload)
    assert any("result-like top-level field" in error for error in errors)

    payload = golden_payload()
    payload["extra_top"] = "x"
    errors = validate_golden(payload)
    assert any("unknown top-level field: extra_top" in error for error in errors)

    payload = golden_payload()
    payload["queries"][0]["metrics"] = {"ndcg_at_10": 1.0}
    errors = validate_golden(payload)
    assert any("result-like query field" in error for error in errors)

    payload = golden_payload()
    payload["queries"][0]["expected"]["unknown_family"] = ["x"]
    errors = validate_golden(payload)
    assert any("expected has unknown field: unknown_family" in error for error in errors)

    payload = golden_payload()
    del payload["provenance"]["metrics_claim"]
    errors = validate_golden(payload)
    assert any("provenance.metrics_claim is required" in error for error in errors)

    payload = golden_payload()
    payload["provenance"]["results"] = {"recall_at_10": 1.0}
    errors = validate_golden(payload)
    assert any("result-like provenance field" in error for error in errors)

    payload = golden_payload()
    payload["provenance"]["mystery"] = "x"
    errors = validate_golden(payload)
    assert any("provenance has unknown field: mystery" in error for error in errors)

    payload = golden_payload()
    payload["queries"][0]["provenance"]["measured"] = "x"
    errors = validate_golden(payload)
    assert any("provenance has unknown field: measured" in error for error in errors)


def test_committed_golden_documents_seed_granularity_limits(repo_root: Path) -> None:
    payload = _committed(repo_root)
    provenance = payload["provenance"]
    assert provenance["seed_origin"]
    assert provenance["production_grounding_status"]
    assert provenance["metrics_claim"]


def test_load_golden_errors(tmp_path: Path) -> None:
    with pytest.raises(CoreError) as excinfo:
        load_golden(tmp_path / "missing.json")
    assert excinfo.value.reason == "GOLDEN_NOT_FOUND"
    bad = tmp_path / "bad.json"
    bad.write_text("{not-json")
    with pytest.raises(CoreError) as excinfo:
        load_golden(bad)
    assert excinfo.value.reason == "GOLDEN_UNREADABLE"
    payload = golden_payload()
    payload["queries"][0]["id"] = "bad id!"
    bad.write_text(json.dumps(payload))
    with pytest.raises(GoldenValidationError) as excinfo:
        load_golden(bad)
    assert excinfo.value.errors
