"""IndexWriter/IndexReader chunk layer integration tests."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import sqlite3

import pytest

from unified_context_core.chunking import chunk_document, chunk_id
from unified_context_core.conformance.runner import _make_batch
from unified_context_core.connectors.base import FULL_SNAPSHOT
from unified_context_core.errors import CoreError
from unified_context_core.storage.conformance import _build_generation
from unified_context_core.storage.registry import builtin_registry
from unified_context_core.storage.sqlite import SQLiteIndexAdmin, SQLiteIndexReader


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


@pytest.mark.parametrize(
    "mutate",
    (
        lambda chunk: replace(chunk, chunk_id="wrong-id"),
        lambda chunk: replace(chunk, content_sha256="0" * 64),
        lambda chunk: replace(chunk, token_count=chunk.token_count + 1),
        lambda chunk: replace(chunk, text=""),
        lambda chunk: replace(chunk, ordinal=-1),
    ),
)
def test_index_writer_rejects_malformed_explicit_chunks(
    profile, documents, tmp_path: Path, mutate
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    chunk = chunk_document(documents[0], policy=profile.policy)[0]
    with pytest.raises(CoreError) as excinfo:
        _build_generation(
            profile=profile,
            work=work,
            documents=documents,
            batches=_batches(documents),
            build_id="chunk-invalid",
            backend_factory=builtin_registry().resolve("sqlite"),
            chunks=(mutate(chunk),),
        )
    assert excinfo.value.reason in {
        "CHUNK_INPUT_INVALID",
        "CHUNK_IDENTITY_DUPLICATE",
    }


def test_index_writer_rejects_ordinal_gap(
    profile, documents, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    base = chunk_document(documents[0], policy=profile.policy)[0]
    second = replace(
        base,
        ordinal=2,
        chunk_id=chunk_id(base.document_uri, 2),
    )
    with pytest.raises(CoreError) as excinfo:
        _build_generation(
            profile=profile,
            work=work,
            documents=documents,
            batches=_batches(documents),
            build_id="chunk-gap",
            backend_factory=builtin_registry().resolve("sqlite"),
            chunks=(base, second),
        )
    assert excinfo.value.reason == "CHUNK_INPUT_INVALID"


def test_reader_and_validator_reject_pre_chunk_schema(
    profile, documents, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    index_path, _plan, _metadata, _receipt = _build_generation(
        profile=profile,
        work=work,
        documents=documents,
        batches=_batches(documents),
        build_id="chunk-old-schema",
        backend_factory=builtin_registry().resolve("sqlite"),
    )
    index_path.chmod(0o600)
    connection = sqlite3.connect(index_path)
    try:
        connection.execute(
            "UPDATE index_meta SET value = '3.0.0' WHERE key = 'schema_version'"
        )
        connection.commit()
    finally:
        connection.close()
    reader = SQLiteIndexReader(index_path, policy=profile.policy)
    try:
        with pytest.raises(CoreError) as excinfo:
            reader.chunks_for_document(documents[0].uri)
        assert excinfo.value.reason == "INDEX_SCHEMA_UNSUPPORTED"
    finally:
        reader.close()
    validation = SQLiteIndexAdmin(policy=profile.policy).validate(index_path)
    assert validation.valid is False
    assert "INDEX_SCHEMA_UNSUPPORTED" in validation.errors
