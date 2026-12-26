"""Storage reader permission and query-parameterization tests."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from tests._helpers import run_docs


def test_reader_is_query_only_and_parameterized(
    profile, tmp_path: Path
) -> None:
    index_path, _plan, _metadata, reader, _receipt = run_docs(
        profile, tmp_path / "work"
    )
    try:
        connection = reader._require_v3()
        assert connection.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            connection.execute(
                "INSERT INTO index_meta(key, value) VALUES ('x', 'y')"
            )
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("DELETE FROM kb_docs")
        # Parameterized lookup never interprets SQL metacharacters.
        assert reader.get_document_by_uri("' OR '1'='1") is None
        assert reader.get_document_by_uri(
            "ucdoc:v1:silo-a:kb:kb-main:missing' OR 1=1 --"
        ) is None
    finally:
        reader.close()
    # Read-only open creates no sidecar files.
    assert sorted(path.name for path in index_path.parent.iterdir()) == [
        "build-manifest.json",
        "context_index.db",
    ]
