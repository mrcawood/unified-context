"""Portability audit: core source stays host-agnostic and secret-free."""

from __future__ import annotations

import re
from pathlib import Path

_FORBIDDEN_LITERALS = (
    "private.example.invalid",
    "ssh://",
    "git@",
)
_CREDENTIAL_PATTERNS = (
    re.compile(r"\b(?:gh[opu]_|github_pat_)[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(
        r"-----BEGIN[ A-Z0-9_-]*PRIVATE KEY-----"
        r"[\s\S]*?-----END[ A-Z0-9_-]*PRIVATE KEY-----"
    ),
)
_SCAN_SUFFIXES = {".py", ".json", ".md", ".yaml", ".yml"}


def _scan(root: Path) -> list[tuple[str, str]]:
    findings: list[tuple[str, str]] = []
    literal_patterns = [
        re.compile(re.escape(value), re.IGNORECASE) for value in _FORBIDDEN_LITERALS
    ]
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix not in _SCAN_SUFFIXES:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for pattern in literal_patterns:
            for match in pattern.finditer(text):
                findings.append((path.as_posix(), match.group(0)))
        for pattern in _CREDENTIAL_PATTERNS:
            for match in pattern.finditer(text):
                findings.append((path.as_posix(), "credential-shape"))
    return findings


def test_no_live_endpoints_or_credentials_in_source(
    repo_root: Path,
) -> None:
    assert _scan(repo_root / "src") == []


def test_credential_shapes_are_detected(tmp_path: Path) -> None:
    synthetic = tmp_path / "src"
    synthetic.mkdir()
    token = "gh" + "p_" + "A1b2C3d4" * 4
    (synthetic / "sample.py").write_text(f"value = '{token}'\n")
    findings = _scan(synthetic)
    assert findings
    assert findings[0][1] == "credential-shape"
