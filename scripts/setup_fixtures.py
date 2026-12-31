#!/usr/bin/env python3
"""Generate synthetic fixtures for conformance and adapter tests.

Creates the deterministic two-repository Git fixture tree and the synthetic
raw-export zip archive. All values are synthetic and reproducible.
"""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from unified_context_core.conformance.fixtures.generator import (  # noqa: E402
    create_duplicate_commit_repos,
    write_raw_export_zip,
)

GIT_FIXTURES = ROOT / "conformance" / "fixtures" / "git"
RAW_CHATGPT_FIXTURES = ROOT / "conformance" / "fixtures" / "raw_chatgpt"


def main() -> None:
    if not (GIT_FIXTURES / "repo-one").is_dir():
        create_duplicate_commit_repos(GIT_FIXTURES)
    write_raw_export_zip(RAW_CHATGPT_FIXTURES)
    print("Synthetic fixtures generated successfully.")


if __name__ == "__main__":
    main()
