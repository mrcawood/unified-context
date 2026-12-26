"""Core chunk layer tests: identity, structure, overlap, metadata, policy."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from unified_context_core.chunking import (
    ChunkingPolicy,
    chunk_document,
    chunk_id,
)
from unified_context_core.policy.generic import GenericPolicy


def _document() -> SimpleNamespace:
    section = " ".join(f"token{index}" for index in range(240))
    code = "```python\n" + "\n".join(
        f"value_{index} = {index}" for index in range(12)
    ) + "\n```"
    body = (
        "# Section One\n" + section + "\n\n"
        "# Section Two\n" + section + "\n\n"
        "# Section Three\n" + section + "\n\n" + code + "\n"
    )
    return SimpleNamespace(
        uri="ucdoc:v1:silo-a:kb:kb-main:chunk-test",
        body=body,
        metadata={"repository": "repo", "commit_sha": "a" * 40},
        source_instance="kb-main",
        display_path="chunk-test.md",
        native_id="chunk-test",
        title="Chunk Test",
    )


def test_chunk_policy_validation_and_fingerprint() -> None:
    policy = GenericPolicy()
    assert policy.chunking_profile() == ChunkingPolicy()
    assert policy.chunking_profile().chunker_version == "chunker-v1"
    assert policy.chunking_profile().tokenizer_id == policy.tokenizer_id
    with pytest.raises(ValueError):
        ChunkingPolicy(max_tokens=401)
    with pytest.raises(ValueError):
        ChunkingPolicy(min_tokens=100, overlap_tokens=100)
    with pytest.raises(ValueError):
        ChunkingPolicy(chunker_version="Bad Version")
    assert (
        replace(policy, chunker_version="chunker-v2").describe().fingerprint
        != policy.describe().fingerprint
    )
    assert (
        replace(policy, chunk_max_tokens=300).describe().fingerprint
        != policy.describe().fingerprint
    )


def test_chunk_identity_structure_overlap_and_prefix() -> None:
    document = _document()
    chunks = chunk_document(document, policy=GenericPolicy())
    assert len(chunks) >= 3
    assert tuple(chunk.ordinal for chunk in chunks) == tuple(range(len(chunks)))
    assert tuple(chunk.chunk_id for chunk in chunks) == tuple(
        chunk_id(document.uri, index) for index in range(len(chunks))
    )
    assert len({chunk.heading for chunk in chunks}) >= 3
    for chunk in chunks:
        assert chunk.document_uri == document.uri
        assert 200 <= chunk.token_count <= 400
        assert "repo: repo" in chunk.text
        assert "path: chunk-test.md" in chunk.text
        assert "title: Chunk Test" in chunk.text
        assert "commit: " + "a" * 40 in chunk.text
        assert "heading: " in chunk.text
        assert chunk.text.count("```") % 2 == 0
    for previous, current in zip(chunks, chunks[1:]):
        last_token = previous.text.split()[-1].strip(":;,.!?()[]{}").lower()
        assert last_token in current.text.lower()
    assert chunk_document(document, policy=GenericPolicy()) == chunks


def test_chunking_is_deterministic_and_heading_aware() -> None:
    document = _document()
    chunks = chunk_document(document, policy=GenericPolicy())
    headings = [chunk.heading for chunk in chunks]
    assert "Section One" in headings
    assert "Section Two" in headings
    assert "Section Three" in headings
    # No model or semantic extension is part of the policy surface.
    assert "semantic" not in ChunkingPolicy().to_dict()
    assert "embedder" not in ChunkingPolicy().to_dict()
