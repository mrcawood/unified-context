"""Synthetic fixture generators (no real data)."""

from .generator import (
    create_duplicate_commit_repos,
    create_two_commit_repo,
    write_synthetic_corpus,
)

__all__ = [
    "create_duplicate_commit_repos",
    "create_two_commit_repo",
    "write_synthetic_corpus",
]
