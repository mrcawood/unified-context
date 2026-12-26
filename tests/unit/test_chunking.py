"""Core chunk layer tests: identity, structure, overlap, metadata, policy."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from unified_context_core.chunking import (
    ChunkCandidate,
    ChunkingPolicy,
    chunk_document,
    chunk_document_uris,
    chunk_id,
    count_tokens,
)
from unified_context_core.policy.generic import GenericPolicy


def _document(body: str | None = None, **overrides) -> SimpleNamespace:
    section = " ".join(f"token{index}" for index in range(240))
    code = "```python\n" + "\n".join(
        f"value_{index} = {index}" for index in range(12)
    ) + "\n```"
    if body is None:
        body = (
            "# Section One\n" + section + "\n\n"
            "# Section Two\n" + section + "\n\n"
            "# Section Three\n" + section + "\n\n" + code + "\n"
        )
    values = dict(
        uri="ucdoc:v1:silo-a:kb:kb-main:chunk-test",
        body=body,
        metadata={"repository": "repo", "commit_sha": "a" * 40},
        source_instance="kb-main",
        display_path="chunk-test.md",
        native_id="chunk-test",
        title="Chunk Test",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def test_chunk_policy_validation_and_fingerprint() -> None:
    policy = GenericPolicy()
    assert policy.chunking_profile() == ChunkingPolicy()
    assert policy.chunking_profile().chunker_version == "chunker-v1"
    assert policy.chunking_profile().tokenizer_id == policy.tokenizer_id
    assert set(ChunkingPolicy.__dataclass_fields__) == {
        "chunker_version",
        "tokenizer_id",
        "min_tokens",
        "max_tokens",
        "overlap_tokens",
    }
    with pytest.raises(ValueError):
        ChunkingPolicy(max_tokens=401)
    with pytest.raises(ValueError):
        ChunkingPolicy(min_tokens=100)
    with pytest.raises(ValueError):
        ChunkingPolicy(min_tokens=100, overlap_tokens=100)
    with pytest.raises(ValueError):
        ChunkingPolicy(chunker_version="Bad Version")
    with pytest.raises(ValueError):
        ChunkingPolicy(tokenizer_id="unknown-tokenizer")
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
    assert chunk_document(document, policy=GenericPolicy()) == chunks


def test_long_prefix_never_breaks_max_tokens() -> None:
    long_value = " ".join(f"fieldtoken{index}" for index in range(300))
    document = _document(
        body="# Long\n" + " ".join(f"bodytoken{index}" for index in range(600)),
        metadata={"repository": long_value, "commit_sha": "b" * 40},
        display_path=long_value,
        title=long_value,
    )
    chunks = chunk_document(document, policy=GenericPolicy())
    assert chunks
    for chunk in chunks:
        assert chunk.token_count <= 400
        assert "repo:" in chunk.text
        assert "path:" in chunk.text
        assert "title:" in chunk.text
        assert "heading:" in chunk.text
        assert "commit:" in chunk.text


def test_min_tokens_changes_packing() -> None:
    body = "# Long\n" + " ".join(
        f"word{index}" for index in range(850)
    )
    document = _document(body=body)
    default = chunk_document(document, policy=ChunkingPolicy(min_tokens=200))
    higher = chunk_document(document, policy=ChunkingPolicy(min_tokens=300))
    assert default
    assert higher
    assert [chunk.text for chunk in default] != [chunk.text for chunk in higher]
    assert all(200 <= chunk.token_count <= 400 for chunk in default)
    assert all(300 <= chunk.token_count <= 400 for chunk in higher)


def test_min_tokens_floor_residue_sizes() -> None:
    for size in (390, 570, 630, 810):
        body = "# One\n" + " ".join(
            f"residue{size}_{index}" for index in range(size)
        )
        document = _document(body=body)
        chunks = chunk_document(document, policy=ChunkingPolicy(min_tokens=200))
        assert len(chunks) >= 2
        assert all(200 <= chunk.token_count <= 400 for chunk in chunks), (
            size,
            [chunk.token_count for chunk in chunks],
        )
    body = (
        "# A\n" + " ".join(f"a{index}" for index in range(200)) + "\n\n"
        "# B\n" + " ".join(f"b{index}" for index in range(390))
    )
    chunks = chunk_document(_document(body=body), policy=ChunkingPolicy(min_tokens=200))
    assert all(200 <= chunk.token_count <= 400 for chunk in chunks), [
        chunk.token_count for chunk in chunks
    ]


def test_min_tokens_floor_non_default_policy_bounds() -> None:
    for size in (660, 700, 970, 786, 790):
        body = "# One\n" + " ".join(
            f"nondefault{size}_{index}" for index in range(size)
        )
        chunks = chunk_document(
            _document(body=body),
            policy=ChunkingPolicy(min_tokens=300, max_tokens=400),
        )
        assert all(300 <= chunk.token_count <= 400 for chunk in chunks), (
            size,
            [chunk.token_count for chunk in chunks],
        )
    for size in (490, 500):
        body = "# One\n" + " ".join(
            f"lowmax{size}_{index}" for index in range(size)
        )
        chunks = chunk_document(
            _document(body=body),
            policy=ChunkingPolicy(min_tokens=200, max_tokens=300),
        )
        assert all(200 <= chunk.token_count <= 300 for chunk in chunks), (
            size,
            [chunk.token_count for chunk in chunks],
        )


def test_chunking_module_has_no_model_or_embedding_imports() -> None:
    import unified_context_core.chunking as chunking_module

    source = Path(chunking_module.__file__).read_text()
    for forbidden in (
        "sentence_transformers",
        "transformers",
        "openai",
        "embedding(",
        "embed_documents",
        "model.encode",
    ):
        assert forbidden not in source


def test_short_document_fitting_max_tokens_is_not_split() -> None:
    body = "# One\n" + " ".join(f"short{index}" for index in range(331))
    document = _document(body=body)
    chunks = chunk_document(document, policy=ChunkingPolicy())
    assert len(chunks) == 1
    assert 200 <= chunks[0].token_count <= 400


def test_huge_fence_splits_on_lines_and_keeps_balanced_fences() -> None:
    code = "```python\n" + "\n".join(
        f"value_{index} = {index}" for index in range(200)
    ) + "\n```"
    document = _document(body="# Code\n" + code + "\n")
    chunks = chunk_document(document, policy=GenericPolicy())
    assert len(chunks) >= 2
    for chunk in chunks:
        assert chunk.token_count <= 400
        assert chunk.text.count("```") % 2 == 0
        for line in chunk.text.splitlines():
            if line.startswith("value_"):
                assert " = " in line and line.split(" = ")[1].strip().isdigit()
    joined = "\n".join(chunk.text for chunk in chunks)
    assert "value_0 = 0" in joined
    assert "value_199 = 199" in joined


def test_huge_single_line_fence_stays_balanced() -> None:
    line = " ".join(f"code{index}" for index in range(400))
    code = "```python\n" + line + "\n```"
    document = _document(body="# Code\n" + code + "\n")
    chunks = chunk_document(document, policy=GenericPolicy())
    assert len(chunks) >= 2
    for chunk in chunks:
        assert 200 <= chunk.token_count <= 400
        assert chunk.text.count("```") % 2 == 0


def test_duplicate_heading_labels_are_not_merged() -> None:
    one = " ".join(f"one{index}" for index in range(150))
    two = " ".join(f"two{index}" for index in range(150))
    body = f"# Same\n{one}\n\n## Same\n{two}\n\n# Title\n{one}\n\n# Title\n{two}\n"
    document = _document(body=body)
    chunks = chunk_document(document, policy=GenericPolicy())
    assert len(chunks) == 4
    assert [chunk.heading for chunk in chunks] == ["Same", "Same", "Title", "Title"]
    first_lines = [chunk.text.splitlines() for chunk in chunks]
    assert "## Same" in first_lines[1]
    assert "# Same" not in first_lines[1]
    assert "one149" in chunks[2].text and "two0" not in chunks[2].text
    assert "two149" in chunks[3].text and "one0" not in chunks[3].text


def test_headings_are_never_merged() -> None:
    one = " ".join(f"one{index}" for index in range(150))
    two = " ".join(f"two{index}" for index in range(150))
    document = _document(body=f"# One\n{one}\n\n# Two\n{two}\n")
    chunks = chunk_document(document, policy=GenericPolicy())
    assert [chunk.heading for chunk in chunks] == ["One", "Two"]
    assert "# Two" not in chunks[0].text
    assert "# Two" in chunks[1].text
    assert "two149" in chunks[1].text


def test_chunk_document_uris_deduplicates_by_parent_document() -> None:
    candidates = (
        ChunkCandidate("doc-a#chunk-0", "doc-a", 0, None),
        ChunkCandidate("doc-b#chunk-0", "doc-b", 0, None),
        ChunkCandidate("doc-a#chunk-1", "doc-a", 1, None),
    )
    assert chunk_document_uris(candidates) == ("doc-a", "doc-b")
    assert count_tokens("one two") == 2
