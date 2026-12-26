"""Staging/replica equivalence evidence test (WP-11 shape)."""

from __future__ import annotations

import shutil
from pathlib import Path

from tests._helpers import build_index
from unified_context_core.storage.sqlite import (
    SQLiteIndexAdmin,
    SQLiteIndexReader,
)
from unified_context_core.retrieval.pipeline import RetrievalPipeline


def test_staged_replica_matches_primary_index(
    profile, documents, tmp_path: Path
) -> None:
    primary_work = tmp_path / "primary"
    index_path, _plan, metadata, reader, _receipt = build_index(
        profile, documents, primary_work, build_id="staging"
    )
    reader.close()
    replica_dir = tmp_path / "replica"
    shutil.copytree(index_path.parent, replica_dir)
    import os

    os.chmod(replica_dir, 0o700)
    replica_path = replica_dir / "context_index.db"
    assert replica_path.is_file()
    admin = SQLiteIndexAdmin(policy=profile.policy)
    validation = admin.validate(replica_path)
    assert validation.valid
    assert validation.document_count == metadata.document_count
    replica_reader = SQLiteIndexReader(replica_path, policy=profile.policy)
    primary_reader = SQLiteIndexReader(index_path, policy=profile.policy)
    try:
        assert [doc.uri for doc in primary_reader.all_documents()] == [
            doc.uri for doc in replica_reader.all_documents()
        ]
        for query in ("synthetic retrieval", "portable lexical contract phrase"):
            primary = RetrievalPipeline(
                policy=profile.policy, repository=primary_reader
            ).search(query, 5)
            replica = RetrievalPipeline(
                policy=profile.policy, repository=replica_reader
            ).search(query, 5)
            assert [hit.uri for hit in primary.results] == [
                hit.uri for hit in replica.results
            ]
    finally:
        primary_reader.close()
        replica_reader.close()
