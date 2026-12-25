#!/usr/bin/env python3
"""Extract synthetic git fixtures for backend conformance testing."""
from pathlib import Path
import tarfile

ROOT = Path(__file__).resolve().parents[1]
GIT_FIXTURES = ROOT / "conformance" / "fixtures" / "git"
ARCHIVE = GIT_FIXTURES / "repos.tar.gz"

def main() -> None:
    if ARCHIVE.is_file():
        with tarfile.open(ARCHIVE, "r:gz") as tar:
            tar.extractall(GIT_FIXTURES)
        print("Conformance git fixtures extracted successfully.")
    else:
        print(f"Archive not found: {ARCHIVE}")

if __name__ == "__main__":
    main()
