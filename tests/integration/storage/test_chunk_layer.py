"""IndexWriter/IndexReader chunk layer integration tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from unified_context_core.chunking import chunk_document
from unified_context_core.conformance.runner import _make_batch
from unified_context_core.connectors.base import FULL_SNAPSHOT
from unified_context_core.errors import CoreError
from unified_context_core.storage.conformance import _build_generation
from unified_context_core.storage.registry import builtin_registry
from unified_context_core.storage.sqlite import SQLiteIndexReader


def _batches(documents):
    grouped: dict[str, list] = {}
    for document in documents:
        grouped.setdefault(document.source_instance, []).append(document)
    return tuple(
        _make_batch(source_id, FULL_SNAPSHOT, tuple(items))
        for source_id, items in sorted(grouped.items())
    )


def test_index_writer_accepts_explicit_chunks_and_exposes_reader(
    profile, documents, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    batch = _batches(documents)
    explicit = chunk_document(documents[0], policy=profile.policy)
    index_path, _plan, metadata, _receipt = _build_generation(
        profile=profile,
        work=work,
        documents=documents,
        batches=batch,
        build_id="chunk-explicit",
        backend_factory=builtin_registry().resolve("sqlite"),
        chunks=explicit,
    )
    assert metadata.chunk_count == len(explicit)
    assert metadata.chunker_version == profile.policy.chunker_version
    assert metadata.tokenizer_id == profile.policy.tokenizer_id
    reader = SQLiteIndexReader(index_path, policy=profile.policy)
    try:
        chunks = reader.chunks_for_document(documents[0].uri)
        assert chunks == explicit
        assert reader.chunks_for_document("missing") == ()
    finally:
        reader.close()


def test_index_writer_rejects_duplicate_or_orphan_chunks(
    profile, documents, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    batch = _batches(documents)
    chunks = chunk_document(documents[0], policy=profile.policy)
    with pytest.raises(CoreError) as excinfo:
        _build_generation(
            profile=profile,
            work=work,
            documents=documents,
            batches=batch,
            build_id="chunk-duplicate",
            backend_factory=builtin_registry().resolve("sqlite"),
            chunks=(chunks[0], chunks[0]),
        )
    assert excinfo.value.reason == "CHUNK_IDENTITY_DUPLICATE"
    orphan = chunk_document(documents[0], policy=profile.policy)[0]
    orphan = type(orphan)(
        chunk_id="orphan#chunk-0",
        document_uri="ucdoc:v1:silo-a:kb:kb-main:missing",
        ordinal=0,
        text=orphan.text,
        heading=orphan.heading,
        token_count=orphan.token_count,
        content_sha256=orphan.content_sha256,
    )
    with pytest.raises(CoreError) as excinfo:
        _build_generation(
            profile=profile,
            work=work,
            documents=documents,
            batches=batch,
            build_id="chunk-orphan",
            backend_factory=builtin_registry().resolve("sqlite"),
            chunks=(orphan,),
        )
    assert excinfo.value.reason == "CHUNK_PARENT_INVALID"
