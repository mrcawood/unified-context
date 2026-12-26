"""Revision pin reads pinned trees, not the working tree."""

from __future__ import annotations

from pathlib import Path

from unified_context_core.connectors.registry import collect_source
from unified_context_core.conformance.fixtures.generator import create_two_commit_repo
from unified_context_core.conformance.runner import load_profile
from unified_context_core.models import LimitsConfig, RevisionPin, SourceConfig


def test_directory_pin_reads_pinned_tree_not_working_tree(tmp_path: Path) -> None:
    info = create_two_commit_repo(tmp_path / "repo")
    repo = Path(info["repository"])
    notes = repo / "notes"
    policy = load_profile("generic-v1").policy
    source = SourceConfig(
        id="kb-main",
        kind="kb",
        root=notes,
        revision_pin=RevisionPin(vcs="git", commit=str(info["first_commit"])),
    )
    batch = collect_source(
        source, silo="silo-a", policy=policy, limits=LimitsConfig()
    )
    assert len(batch.documents) == 1
    body = batch.documents[0].body
    assert "first revision" in body
    assert "second revision" not in body
    assert (repo / "notes" / "alpha.md").read_text() == "second revision\n"
    git_source = SourceConfig(
        id="git-main",
        kind="git",
        root=repo,
        revision_pin=RevisionPin(vcs="git", commit=str(info["first_commit"])),
    )
    git_batch = collect_source(
        git_source, silo="silo-a", policy=policy, limits=LimitsConfig()
    )
    assert len(git_batch.documents) == 1
    assert git_batch.documents[0].native_id == info["first_commit"]
