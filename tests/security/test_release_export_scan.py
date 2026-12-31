"""Release-tree allowlist and private-data scanning tests."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from tests._helpers import abs_path


def _scanner(repo_root: Path):
    script = repo_root / "scripts" / "scan_sanitized.py"
    spec = importlib.util.spec_from_file_location("uc_scan_release_test", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_release_export_contains_only_allowlisted_files(
    repo_root: Path,
) -> None:
    allowed_top = {
        "README.md",
        "CONTRIBUTING.md",
        "CHANGELOG.md",
        "SECURITY.md",
        "LICENSE",
        ".pre-commit-config.yaml",
        "pyproject.toml",
        "MANIFEST.in",
        "PKG-INFO",
        "setup.cfg",
        ".gitignore",
        ".github",
        "docs",
        "contracts",
        "conformance",
        "examples",
        "artifacts",
        "scripts",
        "src",
        "tests",
    }
    forbidden_names = {
        ".env",
        "id_rsa",
        "creds.json",
        "credentials.json",
        "token",
    }
    unexpected = []
    skipped_top = {
        ".git",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".venv",
        "venv",
        "env",
        ".tox",
        ".nox",
        "node_modules",
        "__pycache__",
        "build",
        "dist",
        "wheels",
        "sdist",
        ".hypothesis",
    }
    for path in sorted(repo_root.iterdir()):
        if path.name in skipped_top or path.name.endswith(".egg-info"):
            continue
        if path.name not in allowed_top:
            unexpected.append(path.name)
    assert unexpected == []
    for path in repo_root.rglob("*"):
        if not path.is_file():
            continue
        if any(part in skipped_top or part.endswith(".egg-info") for part in path.parts):
            continue
        if path.name.endswith(".pyc") or path.name.endswith(".egg-info"):
            continue
        relative = path.relative_to(repo_root).as_posix()
        if path.name in forbidden_names:
            raise AssertionError(f"forbidden release file: {relative}")
        if path.suffix in {".pyc", ".pyo"}:
            raise AssertionError(f"compiled artifact leaked: {relative}")
    scanner = _scanner(repo_root)
    report = scanner.scan_tree(repo_root, mode="release")
    assert report["status"] == "PASS", report["findings"][:5]


def test_release_export_scan_rejects_private_data(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    scanner = _scanner(repo_root)
    safe = tmp_path / "safe"
    safe.mkdir()
    (safe / "README.md").write_text("synthetic public text\n")
    assert scanner.scan_tree(safe, mode="release")["status"] == "PASS"
    for name, content in (
        ("private.md", abs_path("home", "synthetic-private", "root", "note.md") + "\n"),
        ("token.txt", "ghp_" + "A1b2C3d4" * 4 + "\n"),
    ):
        bad = tmp_path / (
            name.removesuffix(".md").removesuffix(".txt") + "-bad"
        )
        bad.mkdir()
        (bad / name).write_text(content)
        report = scanner.scan_tree(bad, mode="release")
        assert report["status"] == "FAIL", name
        assert report["findings"], name
