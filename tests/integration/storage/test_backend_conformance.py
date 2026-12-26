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
    assert len(report["cases"]) == 19
    assert all(case["status"] == "PASS" for case in report["cases"])
    assert report["failures"] == []
