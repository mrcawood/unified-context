"""Shared synthetic fixtures for the committed core test suite.

All values are synthetic.  No test reads a live host, network endpoint, or
private source root.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from unified_context_core.conformance.fixtures.generator import (  # noqa: E402
    create_duplicate_commit_repos,
    write_raw_export_zip,
    write_synthetic_corpus,
)
from unified_context_core.conformance.runner import (  # noqa: E402
    collect_profile_documents,
    load_profile,
)


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return ROOT


@pytest.fixture(scope="session")
def release_artifacts_dir(repo_root: Path) -> Path:
    """Release metadata lives beside the source tree, not inside the sdist."""

    path = repo_root / "artifacts"
    if not (path / "release-manifest.json").is_file():
        pytest.skip(
            "release artifacts are not embedded in the sdist; "
            "run release tests from the repository or extracted release tree"
        )
    return path


@pytest.fixture(scope="session")
def fixture_root() -> Path:
    return ROOT / "conformance" / "fixtures"


@pytest.fixture(scope="session")
def policy():
    return load_profile("generic-v1").policy


@pytest.fixture(scope="session")
def synthetic_policy():
    return load_profile("synthetic-v1").policy


@pytest.fixture(scope="session")
def synthetic_corpus(tmp_path_factory):
    root = tmp_path_factory.mktemp("uc-corpus")
    write_synthetic_corpus(root)
    return root


@pytest.fixture(scope="session", autouse=True)
def _ensure_generated_fixtures():
    write_raw_export_zip(ROOT / "conformance" / "fixtures" / "raw_chatgpt")


@pytest.fixture(scope="session")
def conformance_fixtures(tmp_path_factory):
    import shutil

    root = tmp_path_factory.mktemp("uc-fixtures")
    shutil.copytree(ROOT / "conformance" / "fixtures", root, dirs_exist_ok=True)
    if not (root / "git" / "repo-one").is_dir():
        create_duplicate_commit_repos(root / "git")
    return root


@pytest.fixture(scope="session")
def profile():
    return load_profile("generic-v1")


@pytest.fixture(scope="session")
def documents(profile, synthetic_corpus):
    documents, _batches = collect_profile_documents(profile, synthetic_corpus)
    return documents
