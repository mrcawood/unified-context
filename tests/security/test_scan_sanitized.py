"""Sanitized-source scanner tests."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from tests._helpers import abs_path


def _load(repo_root: Path):
    script = repo_root / "scripts" / "scan_sanitized.py"
    spec = importlib.util.spec_from_file_location("uc_scan_sanitized_test", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_scan_sanitized(repo_root: Path, tmp_path: Path) -> None:
    scanner = _load(repo_root)
    source = repo_root / "src"
    report = scanner.scan_tree(source, mode="source-tree")
    assert report["status"] == "PASS", report["findings"][:5]
    assert report["reduction_metadata_values_valid"] is True
    assert report["dell_raw_baseline_excluded"] is True
    assert report["network_used"] is False
    # A private root or credential shape is detected.
    private = tmp_path / "src"
    private.mkdir()
    (private / "sample.py").write_text(abs_path("home", "synthetic-private", "root") + "\n")
    bad = scanner.scan_tree(private, mode="source-tree")
    assert bad["status"] == "FAIL"
    assert bad["findings"]


def test_scan_sanitized_repo_tree_passes(repo_root: Path) -> None:
    scanner = _load(repo_root)
    report = scanner.scan_tree(repo_root, mode="handover")
    assert report["status"] == "PASS", report["findings"][:5]
