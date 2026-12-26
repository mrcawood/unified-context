"""Git collection dedupe tests."""

from __future__ import annotations

from pathlib import Path

from unified_context_core.connectors.base import apply_collection_dedupe
from unified_context_core.connectors.registry import collect_source
from unified_context_core.conformance.fixtures.generator import (
    create_duplicate_commit_repos,
)
from unified_context_core.conformance.runner import load_profile
from unified_context_core.models import LimitsConfig, SourceConfig


def test_two_repositories_same_full_sha_first_survivor(tmp_path: Path) -> None:
    info = create_duplicate_commit_repos(tmp_path / "git")
    policy = load_profile("dell-v1-synthetic").policy
    source = SourceConfig(id="git-main", kind="git", root=tmp_path / "git")
    batch = collect_source(
        source,
        silo="silo-a",
        policy=policy,
        limits=LimitsConfig(),
    )
    shas = [document.native_id for document in batch.documents]
    assert shas
    assert all(len(sha) == 40 for sha in shas)
    assert len(shas) == len(info["shared_commits"])
    survivors, report = apply_collection_dedupe(batch.documents, policy)
    assert len(survivors) == len(batch.documents)
    assert report["duplicate_count"] == 0
