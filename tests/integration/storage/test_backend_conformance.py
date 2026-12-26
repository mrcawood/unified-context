"""Backend conformance contract test (SQLite reference backend)."""

from __future__ import annotations

import json
from pathlib import Path

from unified_context_core.storage.conformance import run_backend_suite


def test_sqlite_backend_conformance_contract(
    conformance_fixtures: Path, tmp_path: Path
) -> None:
    report = run_backend_suite(
        "generic-v1", backend_id="sqlite", fixtures=conformance_fixtures
    )
    assert report["suite"] == "backend"
    assert report["backend"] == "sqlite"
    assert report["contract"] == "storage-retrieval-v1"
    assert report["status"] == "PASS", report.get("failures")
    assert len(report["cases"]) == 22
    assert all(case["status"] == "PASS" for case in report["cases"])
    assert report["failures"] == []


def test_postgres_backend_conformance_contract_offline(
    conformance_fixtures: Path, tmp_path: Path
) -> None:
    report = run_backend_suite(
        "generic-v1", backend_id="postgres", fixtures=conformance_fixtures
    )
    assert report["suite"] == "backend"
    assert report["backend"] == "postgres"
    assert report["contract"] == "storage-retrieval-v1"
    assert report["execution_mode"] == "offline-in-memory-fake"
    assert report["status"] == "PASS", report.get("failures")
    assert len(report["cases"]) == 31
    assert all(case["status"] == "PASS" for case in report["cases"])
    assert report["failures"] == []
    assert "behavioral-model" in report["evidence_scope"]
    case_ids = {case["id"] for case in report["cases"]}
    for required in (
        "text_search_config_equality",
        "lexical_scorer_postgres_bm25",
        "vector_order_binding",
        "vector_contract_degradation",
        "postgres_schema_contract",
        "postgres_hnsw_index",
        "postgres_hnsw_retire",
        "postgres_legacy_migration_rejected",
        "postgres_migration_current_unsupported",
        "postgres_validate_integrity",
        "postgres_schema_drift_rejected",
        "postgres_non_public_schema_rejected",
        "postgres_fake_realism",
        "activation_rollback",
    ):
        assert required in case_ids
