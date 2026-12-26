"""Structure-aware document chunking for the core retrieval layer.

Chunks are deterministic and structure-aware: split on markdown headings and
fenced code blocks, packed into 200-400 token windows with roughly 15 percent
overlap, and prefixed with repo, path, title, heading, and commit metadata.
No semantic or model-based chunking is performed.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
from typing import Iterable, Sequence

CHUNKER_VERSION = "chunker-v1"
DEFAULT_TOKENIZER_ID = "core-lexemes-v1"
_HEADING_RE = re.compile(r"^#{1,6}\s+(.*)$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_VERSION_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_LEXEME_RE = re.compile(r"[A-Za-z0-9_./:-]+", re.UNICODE)
_STRIP_CHARS = ":;,.!?()[]{}"


def _tokenize_text(text: str) -> tuple[str, ...]:
    return tuple(
        token.strip(_STRIP_CHARS).lower()
        for token in _LEXEME_RE.findall(text)
        if token.strip(_STRIP_CHARS)
    )


@dataclass(frozen=True)
class ChunkingPolicy:
    chunker_version: str = CHUNKER_VERSION
    tokenizer_id: str = DEFAULT_TOKENIZER_ID
    min_tokens: int = 200
    max_tokens: int = 400
    overlap_tokens: int = 60

    def __post_init__(self) -> None:
        if not isinstance(self.chunker_version, str) or _VERSION_RE.fullmatch(
            self.chunker_version
        ) is None:
            raise ValueError("chunker_version must be a version token")
        if not isinstance(self.tokenizer_id, str) or _VERSION_RE.fullmatch(
            self.tokenizer_id
        ) is None:
            raise ValueError("tokenizer_id must be a version token")
        if isinstance(self.min_tokens, bool) or self.min_tokens < 1:
            raise ValueError("min_tokens must be >= 1")
        if isinstance(self.max_tokens, bool) or self.max_tokens < self.min_tokens:
            raise ValueError("max_tokens must be >= min_tokens")
        if self.max_tokens > 400:
            raise ValueError("max_tokens must be <= 400")
        if isinstance(self.overlap_tokens, bool) or self.overlap_tokens < 0:
            raise ValueError("overlap_tokens must be >= 0")
        if self.overlap_tokens >= self.min_tokens:
            raise ValueError("overlap_tokens must be < min_tokens")

    def to_dict(self) -> dict[str, object]:
        return {
            "chunker_version": self.chunker_version,
            "tokenizer_id": self.tokenizer_id,
            "min_tokens": self.min_tokens,
            "max_tokens": self.max_tokens,
            "overlap_tokens": self.overlap_tokens,
        }


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    document_uri: str
    ordinal: int
    text: str
    heading: str
    token_count: int
    content_sha256: str

    def to_dict(self) -> dict[str, object]:
        return {
            "chunk_id": self.chunk_id,
            "document_uri": self.document_uri,
            "ordinal": self.ordinal,
            "text": self.text,
            "heading": self.heading,
            "token_count": self.token_count,
            "content_sha256": self.content_sha256,
        }


@dataclass(frozen=True)
class ChunkCandidate:
    chunk_id: str
    document_uri: str
    ordinal: int
    features: object


def chunk_id(document_uri: str, ordinal: int) -> str:
    if not isinstance(document_uri, str) or not document_uri:
        raise ValueError("document_uri must be non-empty")
    if isinstance(ordinal, bool) or ordinal < 0:
        raise ValueError("ordinal must be >= 0")
    return f"{document_uri}#chunk-{ordinal}"


def _count_tokens(text: str) -> int:
    return len(_tokenize_text(text))


def _token_spans(text: str) -> list[tuple[int, int]]:
    """Return character spans for the core tokenizer's tokens."""

    spans: list[tuple[int, int]] = []
    for match in re.finditer(r"[A-Za-z0-9_./:-]+", text):
        raw = match.group(0)
        stripped = raw.strip(":;,.!?()[]{}")
        if not stripped:
            continue
        start = match.start() + raw.find(stripped)
        spans.append((start, start + len(stripped)))
    return spans


def _tail_text(text: str, token_limit: int) -> str:
    if token_limit <= 0 or not text:
        return ""
    spans = _token_spans(text)
    if not spans:
        return ""
    start_index = max(0, len(spans) - token_limit)
    return text[spans[start_index][0] :].strip()


def _split_by_tokens(text: str, max_tokens: int) -> list[str]:
    spans = _token_spans(text)
    if len(spans) <= max_tokens or max_tokens <= 0:
        return [text] if text.strip() else []
    parts: list[str] = []
    start = 0
    for index in range(max_tokens, len(spans), max_tokens):
        boundary = spans[index][0]
        piece = text[start:boundary].strip()
        if piece:
            parts.append(piece)
        start = boundary
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _blocks(body: str) -> list[tuple[str, str]]:
    """Split markdown into (heading, block_text) structure-aware blocks."""

    blocks: list[tuple[str, str]] = []
    heading = "document"
    buffer: list[str] = []
    in_fence = False
    fence_marker = ""
    for line in body.splitlines(keepends=True):
        fence = _FENCE_RE.match(line)
        if in_fence:
            buffer.append(line)
            if fence is not None and fence.group(1) == fence_marker:
                in_fence = False
                blocks.append((heading, "".join(buffer)))
                buffer = []
            continue
        if fence is not None:
            if buffer:
                blocks.append((heading, "".join(buffer)))
                buffer = []
            in_fence = True
            fence_marker = fence.group(1)
            buffer.append(line)
            continue
        heading_match = _HEADING_RE.match(line.strip())
        if heading_match is not None:
            if buffer:
                blocks.append((heading, "".join(buffer)))
                buffer = []
            heading = heading_match.group(1).strip() or "document"
            buffer.append(line)
            continue
        if not line.strip():
            if buffer:
                blocks.append((heading, "".join(buffer)))
                buffer = []
            continue
        buffer.append(line)
    if buffer:
        blocks.append((heading, "".join(buffer)))
    if not blocks:
        blocks.append((heading, body))
    return [(heading_value, text) for heading_value, text in blocks if text.strip()]


def _prefix(document, heading: str) -> str:
    metadata = getattr(document, "metadata", {}) or {}
    repo = (
        metadata.get("repository")
        or metadata.get("repo")
        or getattr(document, "source_instance", "")
        or "unknown"
    )
    path = (
        getattr(document, "display_path", "")
        or metadata.get("path")
        or getattr(document, "native_id", "")
        or "unknown"
    )
    title = getattr(document, "title", "") or "unknown"
    commit = (
        metadata.get("commit_sha")
        or metadata.get("commit")
        or metadata.get("git_commit")
        or metadata.get("revision")
        or "unknown"
    )
    return (
        f"repo: {repo}\n"
        f"path: {path}\n"
        f"title: {title}\n"
        f"heading: {heading}\n"
        f"commit: {commit}"
    )


def _resolve_chunking_policy(policy: object | None) -> ChunkingPolicy:
    if policy is None:
        return ChunkingPolicy()
    if isinstance(policy, ChunkingPolicy):
        return policy
    getter = getattr(policy, "chunking_profile", None)
    if callable(getter):
        value = getter()
        if isinstance(value, ChunkingPolicy):
            return value
    return ChunkingPolicy()


def chunk_document(
    document, *, policy: object | None = None
) -> tuple[Chunk, ...]:
    chunking = _resolve_chunking_policy(policy)
    raw_blocks = _blocks(getattr(document, "body", "") or "")
    max_prefix = max(
        (_count_tokens(_prefix(document, heading)) for heading, _ in raw_blocks),
        default=0,
    )
    body_budget = max(
        1, chunking.max_tokens - chunking.overlap_tokens - max_prefix
    )
    split_blocks: list[tuple[str, str]] = []
    for heading, text in raw_blocks:
        for piece in _split_by_tokens(text, body_budget):
            split_blocks.append((heading, piece))
    packed: list[tuple[str, str]] = []
    current_heading = ""
    current_parts: list[str] = []
    current_tokens = 0
    for heading, text in split_blocks:
        tokens = _count_tokens(text)
        if current_parts and current_tokens + tokens > body_budget:
            packed.append((current_heading, "".join(current_parts)))
            current_parts = []
            current_tokens = 0
            current_heading = ""
        if not current_parts:
            current_heading = heading
        current_parts.append(text)
        current_tokens += tokens
    if current_parts:
        packed.append((current_heading, "".join(current_parts)))
    chunks: list[Chunk] = []
    previous_body = ""
    for ordinal, (heading, body_text) in enumerate(packed):
        overlap = _tail_text(previous_body, chunking.overlap_tokens)
        prefix = _prefix(document, heading)
        final_text = prefix + "\n" + (overlap + "\n" if overlap else "") + body_text
        final_text = final_text.strip()
        token_count = _count_tokens(final_text)
        chunks.append(
            Chunk(
                chunk_id=chunk_id(str(getattr(document, "uri", "")), ordinal),
                document_uri=str(getattr(document, "uri", "")),
                ordinal=ordinal,
                text=final_text,
                heading=heading,
                token_count=token_count,
                content_sha256=hashlib.sha256(final_text.encode()).hexdigest(),
            )
        )
        previous_body = body_text
    return tuple(chunks)


def chunk_documents(
    documents: Sequence[object], *, policy: object | None = None
) -> tuple[Chunk, ...]:
    chunks: list[Chunk] = []
    for document in documents:
        chunks.extend(chunk_document(document, policy=policy))
    return tuple(chunks)


__all__ = [
    "CHUNKER_VERSION",
    "DEFAULT_TOKENIZER_ID",
    "Chunk",
    "ChunkCandidate",
    "ChunkingPolicy",
    "chunk_document",
    "chunk_documents",
    "chunk_id",
]
