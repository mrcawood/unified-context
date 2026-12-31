"""Bounded pinned revision reads."""

from __future__ import annotations

from pathlib import Path

import pytest

from unified_context_core.connectors.git import GitPinnedTree
from unified_context_core.conformance.fixtures.generator import create_two_commit_repo
from unified_context_core.errors import CoreError


def test_pinned_reads_are_bounded(tmp_path: Path) -> None:
    info = create_two_commit_repo(tmp_path / "repo")
    repo = Path(info["repository"])
    tree = GitPinnedTree.from_directory(repo, str(info["first_commit"]))
    files = tree.relative_files()
    assert "notes/alpha.md" in files
    assert tree.read_bytes("notes/alpha.md", max_bytes=1024) == b"first revision\n"
    with pytest.raises(CoreError):
        tree.read_bytes("notes/alpha.md", max_bytes=1)
    with pytest.raises(CoreError):
        tree.read_bytes("../outside.md", max_bytes=1024)
