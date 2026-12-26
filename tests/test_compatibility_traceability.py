"""Compatibility capture and classification-ledger traceability tests."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from unified_context_core.conformance.compatibility import (
    CLASSIFICATIONS,
    DIFF_CONTRACT,
    build_compatibility_diff,
    load_classification_ledger,
)
from unified_context_core.errors import CoreError
from tests._helpers import abs_path

RAW_GOLDEN_SHA256 = (
    "3d115e82fd23e6b072f0ceebd6e549c9d43a761a8cf67c05474783d43fc56ece"
)


def _envelope(captures: dict, **extra) -> dict:
    payload = {
        "implementation": "synthetic",
        "fixture_manifest_sha256": "0" * 64,
        "runtime": {"python": "3.14.9"},
        "configured_roots": {"kb": abs_path("home", "synthetic-private", "root")},
        "captures": captures,
        "workstream_miss_name": "missing-name",
    }
    payload.update(extra)
    return payload


def test_capture_plugin_exposes_wp00_contract(tmp_path: Path) -> None:
    assert DIFF_CONTRACT == "compatibility-diff-v1"
    assert CLASSIFICATIONS == {
        "IDENTITY",
        "FRESHNESS_TRUTHFULNESS",
        "SECURITY",
        "BUG_FIX",
        "OPTIMIZATION",
    }
    # The capture envelope contract is enforced fail-closed.
    with pytest.raises(CoreError) as excinfo:
        build_compatibility_diff(
            baseline_path="/dev/null",
            candidate_path="/dev/null",
            classification_path="/dev/null",
            profile="generic-v1",
        )
    assert excinfo.value.reason == "COMPATIBILITY_INPUT_INVALID"
    root = abs_path("home", "synthetic-private", "root")
    baseline = _envelope(
        {"workstream_miss": f"Error: Workstream '{root}' not found"}
    )
    candidate = _envelope(
        {"workstream_miss": "Error: Workstream 'missing-name' not found"}
    )
    baseline_path = tmp_path / "baseline.json"
    candidate_path = tmp_path / "candidate.json"
    ledger_path = tmp_path / "ledger.json"
    baseline_path.write_text(json.dumps(baseline))
    candidate_path.write_text(json.dumps(candidate))
    ledger_path.write_text(
        json.dumps(
            {
                "profile": "generic-v1",
                "entries": [
                    {
                        "diff_key": "captures.workstream_miss",
                        "classification": "SECURITY",
                        "evidence": "sanitized miss message",
                    }
                ],
            }
        )
    )
    report = build_compatibility_diff(
        baseline_path=baseline_path,
        candidate_path=candidate_path,
        classification_path=ledger_path,
        profile="generic-v1",
    )
    assert report["contract"] == DIFF_CONTRACT
    assert report["status"] == "PASS"
    assert report["diff_count"] == 1
    assert report["classification_counts"] == {"SECURITY": 1}
    assert set(baseline) >= {
        "implementation",
        "fixture_manifest_sha256",
        "runtime",
        "captures",
    }
    assert "configured_roots" in baseline


def test_wp00_raw_baseline_hash_is_unchanged(repo_root: Path) -> None:
    golden = repo_root / "conformance" / "fixtures" / "retrieval" / "formatter-goldens.json"
    assert hashlib.sha256(golden.read_bytes()).hexdigest() == RAW_GOLDEN_SHA256
    data = json.loads(golden.read_text())
    assert data["cases"]
    assert any(case.get("profile") == "dell-v1-synthetic" for case in data["cases"])


def test_reviewed_ledger_has_deterministic_unique_keys(tmp_path: Path) -> None:
    valid = {
        "profile": "generic-v1",
        "entries": [
            {
                "diff_key": "captures.workstream_miss",
                "classification": "SECURITY",
                "evidence": "reviewed",
            }
        ],
    }
    path = tmp_path / "ledger.json"
    path.write_text(json.dumps(valid))
    first = load_classification_ledger(path)
    second = load_classification_ledger(path)
    assert first == second
    assert list(first["entries"]) == ["captures.workstream_miss"]
    duplicate = {
        "profile": "generic-v1",
        "entries": [
            valid["entries"][0],
            {**valid["entries"][0], "evidence": "duplicate"},
        ],
    }
    path.write_text(json.dumps(duplicate))
    with pytest.raises(CoreError) as excinfo:
        load_classification_ledger(path)
    assert excinfo.value.reason == "CLASSIFICATION_DUPLICATE_KEY"
    invalid = {
        "entries": [
            {"diff_key": "captures.x", "classification": "NOT_A_CLASS"}
        ]
    }
    path.write_text(json.dumps(invalid))
    with pytest.raises(CoreError) as excinfo:
        load_classification_ledger(path)
    assert excinfo.value.reason == "CLASSIFICATION_LEDGER_INVALID"


def test_compatibility_diff_redacts_and_classifies(tmp_path: Path) -> None:
    root = abs_path("home", "synthetic-private", "root")
    baseline = _envelope(
        {
            "workstream_miss": f"Error: Workstream '{root}' not found",
            "root_value": f"{root}/baseline.md",
        }
    )
    candidate = _envelope(
        {
            "workstream_miss": "Error: Workstream 'missing-name' not found",
            "root_value": f"{root}/candidate.md",
        }
    )
    ledger = {
        "profile": "generic-v1",
        "entries": [
            {
                "diff_key": "captures.workstream_miss",
                "classification": "SECURITY",
                "evidence": "sanitized miss message",
            },
            {
                "diff_key": "captures.root_value",
                "classification": "IDENTITY",
                "evidence": "path redaction",
            },
        ],
    }
    baseline_path = tmp_path / "baseline.json"
    candidate_path = tmp_path / "candidate.json"
    ledger_path = tmp_path / "ledger.json"
    baseline_path.write_text(json.dumps(baseline))
    candidate_path.write_text(json.dumps(candidate))
    ledger_path.write_text(json.dumps(ledger))
    report = build_compatibility_diff(
        baseline_path=baseline_path,
        candidate_path=candidate_path,
        classification_path=ledger_path,
        profile="generic-v1",
    )
    assert report["status"] == "PASS"
    assert report["diff_count"] == 2
    assert report["classification_counts"] == {"IDENTITY": 1, "SECURITY": 1}
    serialized = json.dumps(report, sort_keys=True)
    assert root not in serialized
    assert "workstream_miss" in serialized
    # An unclassified diff fails closed.
    candidate["captures"]["extra"] = "unclassified"
    candidate_path.write_text(json.dumps(candidate))
    with pytest.raises(CoreError) as excinfo:
        build_compatibility_diff(
            baseline_path=baseline_path,
            candidate_path=candidate_path,
            classification_path=ledger_path,
            profile="generic-v1",
        )
    assert excinfo.value.reason == "COMPATIBILITY_UNCLASSIFIED_DIFF"
