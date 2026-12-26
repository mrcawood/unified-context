"""No-live-change audit: core source stays portable and host-agnostic."""

from __future__ import annotations

import re
from pathlib import Path

FORBIDDEN_SOURCE_PATTERNS = (
    r"REDACTED",
    r"\btalos\b",
    r"\bdeimos\b",
    r"\bphobos\b",
    r"home\.arpa",
    r"192\.168\.",
    r"ssh://",
    r"git@",
    r"REDACTED/",
    r"/home/",
    r"~/\.ssh",
    r"~/\.config",
    r"/etc/",
)


def test_no_live_endpoints_or_credentials_in_source(
    repo_root: Path,
) -> None:
    root = repo_root / "src"
    findings = []
    patterns = [re.compile(pattern) for pattern in FORBIDDEN_SOURCE_PATTERNS]
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix not in {".py", ".json", ".md", ".yaml", ".yml"}:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for pattern in patterns:
            for match in pattern.finditer(text):
                # The generic policy documents allowed example URLs and a
                # regex fragment; no live host or private root is permitted.
                findings.append((path.as_posix(), match.group(0)))
    assert findings == []
