"""Structure-aware document chunking for the core retrieval layer.

Chunks are deterministic and structure-aware: split on markdown headings and
fenced code blocks, packed into 200-400 token windows with roughly 15 percent
overlap, and prefixed with repo, path, title, heading, and commit metadata.
No semantic or model-based chunking is performed.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
import re
from typing import Iterable, Sequence

CHUNKER_VERSION = "chunker-v1"
DEFAULT_TOKENIZER_ID = "core-lexemes-v1"
MIN_TOKENS_FLOOR = 200
MAX_TOKENS_CEILING = 400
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


_TOKENIZERS = {DEFAULT_TOKENIZER_ID: _tokenize_text}


def count_tokens(text: str, *, tokenizer_id: str = DEFAULT_TOKENIZER_ID) -> int:
    tokenizer = _TOKENIZERS.get(tokenizer_id)
    if tokenizer is None:
        raise ValueError(f"unsupported tokenizer_id: {tokenizer_id}")
    return len(tokenizer(text))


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
        if self.tokenizer_id not in _TOKENIZERS:
            raise ValueError("unsupported tokenizer_id")
        if (
            isinstance(self.min_tokens, bool)
            or self.min_tokens < MIN_TOKENS_FLOOR
        ):
            raise ValueError("min_tokens must be >= 200")
        if isinstance(self.max_tokens, bool) or self.max_tokens < self.min_tokens:
            raise ValueError("max_tokens must be >= min_tokens")
        if self.max_tokens > MAX_TOKENS_CEILING:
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


def _truncate_value(value: object, token_limit: int) -> str:
    text = "" if value is None else str(value)
    if token_limit <= 0:
        return ""
    spans = _token_spans(text)
    if len(spans) <= token_limit:
        return text
    return text[: spans[token_limit - 1][1]]


def _tail_text(text: str, token_limit: int) -> str:
    if token_limit <= 0 or not text:
        return ""
    spans = _token_spans(text)
    if not spans:
        return ""
    start_index = max(0, len(spans) - token_limit)
    return text[spans[start_index][0] :].strip()


def _split_text_by_tokens(text: str, max_tokens: int) -> list[str]:
    if max_tokens <= 0:
        return []
    if _count_tokens(text) <= max_tokens:
        return [text.strip()] if text.strip() else []
    spans = _token_spans(text)
    if not spans:
        return [text.strip()] if text.strip() else []
    parts: list[str] = []
    start = 0
    count = 0
    for token_start, _token_end in spans:
        if count >= max_tokens:
            piece = text[start:token_start]
            if piece.strip():
                parts.append(piece)
            start = token_start
            count = 0
        count += 1
    tail = text[start:]
    if tail.strip():
        parts.append(tail)
    return parts


def _split_text_balanced(text: str, max_tokens: int) -> list[str]:
    total = _count_tokens(text)
    if total <= max_tokens:
        return _split_text_by_tokens(text, max_tokens)
    pieces_needed = max(1, math.ceil(total / max_tokens))
    target = max(1, math.ceil(total / pieces_needed))
    return _split_text_by_tokens(text, target)


def _is_fence_block(text: str) -> bool:
    lines = text.splitlines(keepends=True)
    if not lines:
        return False
    opening = _FENCE_RE.match(lines[0])
    if opening is None:
        return False
    marker = opening.group(1)
    for line in reversed(lines[1:]):
        if not line.strip():
            continue
        closing = _FENCE_RE.match(line)
        return closing is not None and closing.group(1) == marker
    return False


def _split_fence_block(text: str, max_tokens: int) -> list[str]:
    lines = text.splitlines(keepends=True)
    if len(lines) < 2:
        return _split_text_by_tokens(text, max_tokens)
    opening = lines[0]
    marker_match = _FENCE_RE.match(opening)
    if marker_match is None:
        return _split_text_by_tokens(text, max_tokens)
    marker = marker_match.group(1)
    closing_index = None
    for index in range(len(lines) - 1, 0, -1):
        if not lines[index].strip():
            continue
        match = _FENCE_RE.match(lines[index])
        if match is not None and match.group(1) == marker:
            closing_index = index
        break
    if closing_index is None:
        return _split_text_by_tokens(text, max_tokens)
    closing = lines[closing_index]
    inner = lines[1:closing_index]
    opener = opening if opening.endswith("\n") else opening + "\n"
    wrapper_tokens = _count_tokens(opener + closing)
    inner_budget = max(1, max_tokens - wrapper_tokens)
    if inner_budget <= 0:
        return _split_text_by_tokens(text, max_tokens)
    segments: list[str] = []
    for line in inner:
        if _count_tokens(line) <= inner_budget:
            segments.append(line)
        else:
            for piece in _split_text_balanced(line, inner_budget):
                segments.append(piece + ("\n" if not piece.endswith("\n") else ""))
    if not segments:
        return [text.strip()]
    total_inner = sum(_count_tokens(segment) for segment in segments)
    piece_count = max(1, math.ceil(total_inner / inner_budget))
    target = total_inner / piece_count
    pieces: list[str] = []
    current: list[str] = []
    current_tokens = 0
    for segment in segments:
        tokens = _count_tokens(segment)
        if current and (
            current_tokens + tokens > inner_budget
            or (
                len(pieces) < piece_count - 1
                and current_tokens >= target
            )
        ):
            pieces.append("".join(current))
            current = []
            current_tokens = 0
        current.append(segment)
        current_tokens += tokens
    if current:
        pieces.append("".join(current))
    wrapped: list[str] = []
    for inner_text in pieces:
        if not inner_text.endswith("\n"):
            inner_text += "\n"
        candidate = opener + inner_text + closing
        if _count_tokens(candidate) > max_tokens:
            wrapped.extend(_split_text_by_tokens(candidate, max_tokens))
        else:
            wrapped.append(candidate.strip())
    return wrapped


def _split_block(text: str, max_tokens: int) -> list[str]:
    if not text.strip():
        return []
    if _is_fence_block(text):
        return _split_fence_block(text, max_tokens)
    return _split_text_by_tokens(text, max_tokens)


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


def _sections(blocks: Iterable[tuple[str, str]]) -> list[tuple[str, list[str]]]:
    sections: list[tuple[str, list[str]]] = []
    current_heading: str | None = None
    current_texts: list[str] = []
    for heading, text in blocks:
        first_line = text.lstrip().splitlines()[0] if text.strip() else ""
        starts_heading = _HEADING_RE.match(first_line) is not None
        if current_heading is None:
            current_heading = heading
            current_texts.append(text)
            continue
        if heading == current_heading and not starts_heading:
            current_texts.append(text)
            continue
        sections.append((current_heading, current_texts))
        current_heading = heading
        current_texts = [text]
    if current_heading is not None and current_texts:
        sections.append((current_heading, current_texts))
    return sections


def _prefix(document, heading: str, budget: int) -> str:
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
    labels = ("repo", "path", "title", "heading", "commit")
    values = [repo, path, title, heading, commit]
    full = "\n".join(
        f"{label}: {value}" for label, value in zip(labels, values)
    )
    if _count_tokens(full) <= budget:
        return full
    label_tokens = sum(_count_tokens(label) for label in labels)
    available = max(0, budget - label_tokens)
    counts = [_count_tokens(value) for value in values]
    while sum(counts) > available:
        index = max(range(len(values)), key=lambda position: counts[position])
        if counts[index] <= 0:
            break
        counts[index] -= 1
    truncated = [
        _truncate_value(value, limit)
        for value, limit in zip(values, counts)
    ]
    result = "\n".join(
        f"{label}: {value}" for label, value in zip(labels, truncated)
    )
    while _count_tokens(result) > budget:
        spans = _token_spans(result)
        if not spans:
            break
        result = result[: spans[-1][0]].rstrip()
    return result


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


def _try_partition_atoms(
    atoms: Sequence[str],
    cumulative: Sequence[int],
    total: int,
    count: int,
    max_body: int,
    first_capacity: int,
) -> list[list[str]] | None:
    groups: list[list[str]] = []
    start = 0
    for group_index in range(count):
        cap = first_capacity
        if group_index == count - 1:
            if total - cumulative[start] > cap:
                return None
            groups.append(list(atoms[start:]))
            break
        remaining_groups = count - group_index - 1
        remaining_capacity = remaining_groups * first_capacity
        desired = total / count
        max_index = len(atoms) - remaining_groups
        best_index: int | None = None
        best_difference: float | None = None
        for index in range(start + 1, max_index + 1):
            group_tokens = cumulative[index] - cumulative[start]
            if group_tokens > cap:
                break
            remaining_tokens = total - cumulative[index]
            if remaining_tokens > remaining_capacity:
                continue
            difference = abs(group_tokens - desired)
            if (
                best_index is None
                or best_difference is None
                or difference < best_difference
            ):
                best_index = index
                best_difference = difference
        if best_index is None:
            return None
        groups.append(list(atoms[start:best_index]))
        start = best_index
    return groups


def _partition_atoms(
    atoms: Sequence[str], max_body: int, first_max_body: int | None = None
) -> list[list[str]]:
    if not atoms:
        return []
    cumulative = [0]
    for atom in atoms:
        cumulative.append(cumulative[-1] + _count_tokens(atom))
    total = cumulative[-1]
    first_capacity = max(first_max_body or max_body, max_body)
    if total <= first_capacity:
        return [list(atoms)]
    for count in range(2, len(atoms) + 1):
        candidate = _try_partition_atoms(
            atoms,
            cumulative,
            total,
            count,
            max_body,
            first_capacity,
        )
        if candidate is not None:
            return candidate
    return [list(atoms)]


def _compose_chunks(
    groups: Sequence[Sequence[str]],
    prefix: str,
    chunking: ChunkingPolicy,
    previous_body: str,
) -> list[tuple[str, int, str]]:
    composed: list[tuple[str, int, str]] = []
    previous = previous_body
    for group in groups:
        body_text = "".join(group).strip()
        if not body_text:
            continue
        previous_tokens = _count_tokens(previous)
        overlap_limit = min(
            chunking.overlap_tokens,
            max(0, int(round(previous_tokens * 0.15))),
        )
        overlap = _tail_text(previous, overlap_limit)
        if (
            "```" in overlap
            or "```" in body_text
            or "~~~" in overlap
            or "~~~" in body_text
        ):
            overlap = ""
        final_text = prefix + "\n" + (
            overlap + "\n" if overlap else ""
        ) + body_text
        final_text = final_text.strip()
        while _count_tokens(final_text) > chunking.max_tokens and overlap:
            overlap_limit = max(0, overlap_limit - 1)
            overlap = _tail_text(previous, overlap_limit)
            final_text = (
                prefix
                + "\n"
                + (overlap + "\n" if overlap else "")
                + body_text
            ).strip()
        composed.append((final_text, _count_tokens(final_text), body_text))
        previous = body_text
    return composed


def _adjust_groups(
    groups: list[list[str]],
    prefix: str,
    chunking: ChunkingPolicy,
    previous_body: str,
) -> list[list[str]]:
    if len(groups) <= 1:
        return groups

    def counts(candidate: list[list[str]]) -> list[int]:
        return [
            token_count
            for _text, token_count, _body in _compose_chunks(
                candidate, prefix, chunking, previous_body
            )
        ]

    def penalty(values: list[int]) -> int:
        return sum(
            max(0, chunking.min_tokens - value)
            + max(0, value - chunking.max_tokens)
            for value in values
        )

    for _ in range(120):
        current_counts = counts(groups)
        current_penalty = penalty(current_counts)
        if current_penalty == 0:
            break
        worst_index = max(
            range(len(groups)),
            key=lambda index: max(
                0, chunking.min_tokens - current_counts[index]
            )
            + max(0, current_counts[index] - chunking.max_tokens),
        )
        neighbors = sorted(
            [
                index
                for index in (worst_index - 1, worst_index + 1)
                if 0 <= index < len(groups)
            ],
            key=lambda index: current_counts[index],
            reverse=True,
        )
        improved = False
        for neighbor in neighbors:
            if len(groups[neighbor]) <= 1:
                continue
            trial = [list(group) for group in groups]
            if neighbor > worst_index:
                atom = trial[neighbor].pop(0)
                trial[worst_index].append(atom)
            else:
                atom = trial[neighbor].pop()
                trial[worst_index].insert(0, atom)
            trial_counts = counts(trial)
            if (
                all(value <= chunking.max_tokens for value in trial_counts)
                and penalty(trial_counts) < current_penalty
            ):
                groups = trial
                improved = True
                break
        if not improved:
            break
    return groups


def _repair_groups_for_bounds(
    groups: list[list[str]],
    prefix: str,
    chunking: ChunkingPolicy,
    previous_body: str,
) -> list[list[str]]:
    if len(groups) <= 1:
        return groups
    atoms = [atom for group in groups for atom in group]
    if not atoms or any(_count_tokens(atom) != 1 for atom in atoms):
        return groups
    chunk_count = len(groups)
    total_tokens = len(atoms)
    prefix_tokens = _count_tokens(prefix)
    max_body = chunking.max_tokens - prefix_tokens
    if max_body <= 0:
        return groups
    previous_tokens = _count_tokens(previous_body)
    bodies: list[int] = []
    remaining = total_tokens
    for index in range(chunk_count):
        overlap = min(
            chunking.overlap_tokens,
            max(0, int(round(previous_tokens * 0.15))),
        )
        required = max(1, chunking.min_tokens - prefix_tokens - overlap)
        required = min(required, max_body)
        min_for_rest = chunk_count - index - 1
        if required > remaining - min_for_rest:
            required = max(1, remaining - min_for_rest)
        if required > max_body or required <= 0:
            return groups
        bodies.append(required)
        remaining -= required
        previous_tokens = required
    for index in range(chunk_count - 1, -1, -1):
        if remaining <= 0:
            break
        addition = min(remaining, max_body - bodies[index])
        bodies[index] += addition
        remaining -= addition
    if remaining > 0 or sum(bodies) != total_tokens:
        return groups
    rebuilt: list[list[str]] = []
    offset = 0
    for body_tokens in bodies:
        rebuilt.append(atoms[offset : offset + body_tokens])
        offset += body_tokens
    composed = _compose_chunks(rebuilt, prefix, chunking, previous_body)
    if all(
        chunking.min_tokens <= token_count <= chunking.max_tokens
        for _text, token_count, _body in composed
    ):
        return rebuilt
    return groups


def chunk_document(
    document, *, policy: object | None = None
) -> tuple[Chunk, ...]:
    chunking = _resolve_chunking_policy(policy)
    raw_blocks = _blocks(getattr(document, "body", "") or "")
    if not raw_blocks:
        return ()
    prefix_budget = min(80, max(10, chunking.max_tokens // 4))
    max_overlap_cap = min(
        chunking.overlap_tokens,
        max(0, int(round(chunking.max_tokens * 0.15))),
    )
    chunks: list[Chunk] = []
    ordinal = 0
    previous_body = ""
    for heading, texts in _sections(raw_blocks):
        prefix = _prefix(document, heading, prefix_budget)
        prefix_tokens = _count_tokens(prefix)
        max_body = max(1, chunking.max_tokens - prefix_tokens - max_overlap_cap)
        first_max_body = max(max_body, chunking.max_tokens - prefix_tokens)
        atom_size = 1
        pieces: list[str] = []
        for text in texts:
            if _is_fence_block(text):
                pieces.extend(_split_block(text, max_body))
            else:
                pieces.extend(_split_block(text, atom_size))
        groups = _partition_atoms(pieces, max_body, first_max_body)
        groups = _adjust_groups(groups, prefix, chunking, previous_body)
        has_fence = any(_is_fence_block(text) for text in texts)
        if not has_fence and len(groups) > 1:
            preview = _compose_chunks(
                groups, prefix, chunking, previous_body
            )
            if any(
                not (
                    chunking.min_tokens <= token_count <= chunking.max_tokens
                )
                for _text, token_count, _body in preview
            ):
                groups = _repair_groups_for_bounds(
                    groups, prefix, chunking, previous_body
                )
        for final_text, token_count, body_text in _compose_chunks(
            groups, prefix, chunking, previous_body
        ):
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
            ordinal += 1
    return tuple(chunks)


def chunk_documents(
    documents: Sequence[object], *, policy: object | None = None
) -> tuple[Chunk, ...]:
    chunks: list[Chunk] = []
    for document in documents:
        chunks.extend(chunk_document(document, policy=policy))
    return tuple(chunks)


def chunk_document_uris(candidates: Iterable[object]) -> tuple[str, ...]:
    """Deduplicate chunk candidates by parent document URI, preserving order."""

    seen: set[str] = set()
    ordered: list[str] = []
    for candidate in candidates:
        uri = str(getattr(candidate, "document_uri", "") or "")
        if not uri or uri in seen:
            continue
        seen.add(uri)
        ordered.append(uri)
    return tuple(ordered)


__all__ = [
    "CHUNKER_VERSION",
    "DEFAULT_TOKENIZER_ID",
    "Chunk",
    "ChunkCandidate",
    "ChunkingPolicy",
    "chunk_document",
    "chunk_document_uris",
    "chunk_documents",
    "chunk_id",
    "count_tokens",
]
