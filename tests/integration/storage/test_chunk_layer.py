"""IndexWriter/IndexReader chunk layer integration tests."""

from __future__ import annotations

from dataclasses import replace
import hashlib
from pathlib import Path
import sqlite3

import pytest

from unified_context_core.chunking import (
    chunk_document,
    chunk_documents,
    chunk_id,
    count_tokens,
)
from unified_context_core.conformance.runner import _make_batch
from unified_context_core.connectors.base import FULL_SNAPSHOT
from unified_context_core.errors import CoreError
from unified_context_core.models import document_uri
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


def _long_documents(documents):
    base = documents[0]
    long_documents = []
    for marker in ("alpha", "beta"):
        native_id = f"chunk-long-{marker}"
        body = "# Long\n" + " ".join(
            f"{marker}word{index}" for index in range(400)
        )
        long_documents.append(
            replace(
                base,
                uri=document_uri(
                    base.silo,
                    base.source_kind,
                    base.source_instance,
                    native_id,
                ),
                native_id=native_id,
                display_path=f"chunk-long-{marker}.md",
                title=f"Long {marker}",
                body=body,
            )
        )
    return tuple(long_documents)


def test_index_writer_accepts_explicit_chunks_and_exposes_reader(
    profile, documents, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    explicit_documents = _long_documents(documents)[:1]
    batch = _batches(explicit_documents)
    explicit = chunk_documents(explicit_documents, policy=profile.policy)
    index_path, _plan, metadata, _receipt = _build_generation(
        profile=profile,
        work=work,
        documents=explicit_documents,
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
        chunks = reader.chunks_for_document(explicit_documents[0].uri)
        expected_first = tuple(
            chunk
            for chunk in explicit
            if chunk.document_uri == explicit_documents[0].uri
        )
        assert chunks == expected_first
        assert reader.chunks_for_document("missing") == ()
    finally:
        reader.close()


def test_index_writer_rejects_duplicate_or_orphan_chunks(
    profile, documents, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    explicit_documents = _long_documents(documents)[:1]
    batch = _batches(explicit_documents)
    chunks = chunk_document(explicit_documents[0], policy=profile.policy)
    with pytest.raises(CoreError) as excinfo:
        _build_generation(
            profile=profile,
            work=work,
            documents=explicit_documents,
            batches=batch,
            build_id="chunk-duplicate",
            backend_factory=builtin_registry().resolve("sqlite"),
            chunks=(chunks[0], chunks[0]),
        )
    assert excinfo.value.reason == "CHUNK_IDENTITY_DUPLICATE"
    orphan = chunks[0]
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
            documents=explicit_documents,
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
        lambda chunk: replace(chunk, ordinal=True),
    ),
)
def test_index_writer_rejects_malformed_explicit_chunks(
    profile, documents, tmp_path: Path, mutate
) -> None:
    explicit_documents = _long_documents(documents)[:1]
    all_chunks = chunk_document(explicit_documents[0], policy=profile.policy)
    mutated = tuple(
        mutate(chunk) if index == 0 else chunk
        for index, chunk in enumerate(all_chunks)
    )
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(CoreError) as excinfo:
        _build_generation(
            profile=profile,
            work=work,
            documents=explicit_documents,
            batches=_batches(explicit_documents),
            build_id="chunk-invalid",
            backend_factory=builtin_registry().resolve("sqlite"),
            chunks=mutated,
        )
    assert excinfo.value.reason == "CHUNK_INPUT_INVALID"


def test_index_writer_rejects_ordinal_gap(
    profile, documents, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    explicit_documents = _long_documents(documents)[:1]
    base = chunk_document(explicit_documents[0], policy=profile.policy)[0]
    second = replace(
        base,
        ordinal=2,
        chunk_id=chunk_id(base.document_uri, 2),
    )
    with pytest.raises(CoreError) as excinfo:
        _build_generation(
            profile=profile,
            work=work,
            documents=explicit_documents,
            batches=_batches(explicit_documents),
            build_id="chunk-gap",
            backend_factory=builtin_registry().resolve("sqlite"),
            chunks=(base, second),
        )
    assert excinfo.value.reason == "CHUNK_INPUT_INVALID"
    assert "contiguous" in str(excinfo.value)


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
    assert "INDEX_CORRUPT" not in validation.errors


def test_reader_rejects_missing_chunk_tables_with_typed_error(
    profile, documents, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    index_path, _plan, _metadata, _receipt = _build_generation(
        profile=profile,
        work=work,
        documents=documents,
        batches=_batches(documents),
        build_id="chunk-missing-tables",
        backend_factory=builtin_registry().resolve("sqlite"),
    )
    index_path.chmod(0o600)
    connection = sqlite3.connect(index_path)
    try:
        connection.execute("DROP TABLE chunk_fts")
        connection.commit()
    finally:
        connection.close()
    reader = SQLiteIndexReader(index_path, policy=profile.policy)
    try:
        with pytest.raises(CoreError) as excinfo:
            reader.chunks_for_document(documents[0].uri)
        assert excinfo.value.reason == "INDEX_CORRUPT"
    finally:
        reader.close()
    validation = SQLiteIndexAdmin(policy=profile.policy).validate(index_path)
    assert validation.valid is False
    assert "INDEX_CORRUPT" in validation.errors


def test_index_writer_rejects_empty_or_partial_chunk_coverage(
    profile, documents, tmp_path: Path
) -> None:
    explicit_documents = _long_documents(documents)
    all_chunks = chunk_documents(explicit_documents, policy=profile.policy)
    for label, chunks in (
        ("empty", ()),
        (
            "partial",
            tuple(
                chunk
                for chunk in all_chunks
                if chunk.document_uri == explicit_documents[0].uri
            ),
        ),
    ):
        work = tmp_path / f"work-{label}"
        work.mkdir()
        with pytest.raises(CoreError) as excinfo:
            _build_generation(
                profile=profile,
                work=work,
                documents=explicit_documents,
                batches=_batches(explicit_documents),
                build_id=f"chunk-{label}",
                backend_factory=builtin_registry().resolve("sqlite"),
                chunks=chunks,
            )
        assert excinfo.value.reason == "CHUNK_INPUT_INVALID"


def test_explicit_chunks_roundtrip_short_fixture_and_empty_document(
    profile, documents, tmp_path: Path
) -> None:
    work = tmp_path / "work-short"
    work.mkdir()
    generated = chunk_documents(documents, policy=profile.policy)
    _index_path, _plan, metadata, _receipt = _build_generation(
        profile=profile,
        work=work,
        documents=documents,
        batches=_batches(documents),
        build_id="chunk-short-roundtrip",
        backend_factory=builtin_registry().resolve("sqlite"),
        chunks=generated,
    )
    assert metadata.chunk_count == len(generated)
    empty_base = documents[0]
    empty_native = "chunk-empty-document"
    empty_document = replace(
        empty_base,
        uri=document_uri(
            empty_base.silo,
            empty_base.source_kind,
            empty_base.source_instance,
            empty_native,
        ),
        native_id=empty_native,
        display_path="chunk-empty.md",
        title="Empty",
        body="",
    )
    mixed = tuple(documents) + (empty_document,)
    mixed_chunks = tuple(
        chunk
        for chunk in chunk_documents(mixed, policy=profile.policy)
        if chunk.document_uri != empty_document.uri
    )
    second_work = tmp_path / "work-empty"
    second_work.mkdir()
    _index_path, _plan, metadata, _receipt = _build_generation(
        profile=profile,
        work=second_work,
        documents=mixed,
        batches=_batches(mixed),
        build_id="chunk-empty-roundtrip",
        backend_factory=builtin_registry().resolve("sqlite"),
        chunks=mixed_chunks,
    )
    assert metadata.chunk_count == len(mixed_chunks)


@pytest.mark.parametrize("mode", ("oversize", "undersize"))
def test_index_writer_rejects_explicit_chunks_outside_bounds(
    profile, documents, tmp_path: Path, mode: str
) -> None:
    explicit_documents = _long_documents(documents)[:1]
    base = chunk_document(explicit_documents[0], policy=profile.policy)[0]
    if mode == "oversize":
        text = " ".join(f"oversize{index}" for index in range(401))
    else:
        text = "tiny chunk"
    chunk = replace(
        base,
        text=text,
        token_count=count_tokens(text),
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
    )
    work = tmp_path / f"work-{mode}"
    work.mkdir()
    with pytest.raises(CoreError) as excinfo:
        _build_generation(
            profile=profile,
            work=work,
            documents=explicit_documents,
            batches=_batches(explicit_documents),
            build_id=f"chunk-{mode}",
            backend_factory=builtin_registry().resolve("sqlite"),
            chunks=(chunk,),
        )
    assert excinfo.value.reason == "CHUNK_INPUT_INVALID"
