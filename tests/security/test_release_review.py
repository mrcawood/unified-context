"""Final adversarial review: mutation checks reject removed controls."""

from __future__ import annotations

from pathlib import Path

from unified_context_core.conformance.runner import run_retrieval_suite


def test_mutation_checks_reject_removed_controls(
    conformance_fixtures: Path,
) -> None:
    report = run_retrieval_suite(
        "generic-v1", fixtures=conformance_fixtures
    )
    assert report["status"] == "PASS", report.get("failures")
    mutations = report["mutation_checks"]
    assert mutations
    assert all(value is True for value in mutations.values()), {
        key: value for key, value in mutations.items() if value is not True
    }
    assert len(report["checks"]) >= 65
    assert len(report["mutation_checks"]) >= 30
    assert report["failures"] == []
