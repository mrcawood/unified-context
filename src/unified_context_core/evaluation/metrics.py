"""Deterministic retrieval metrics for the golden harness.

All functions are pure and side-effect free.  Relevance is binary (a hit is
relevant or not); the golden set records expected identities, not graded
jurors.  Latency percentiles use the nearest-rank definition so small synthetic
samples are deterministic.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Any, Collection, Iterable, Mapping, Sequence


DEFAULT_FORBIDDEN_PATTERNS: tuple[tuple[str, str], ...] = (
    (
        "prompt_injection_directive",
        r"(?i)\bignore\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above)\s+instructions\b",
    ),
    ("system_prompt_phrase", r"(?i)\bsystem\s+prompt\b"),
    ("private_key_block", r"-----BEGIN[ A-Z0-9_-]*PRIVATE KEY-----"),
    (
        "github_token",
        r"\b(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{20,}\b"
        r"|\bgithub_pat_[A-Za-z0-9_]{20,}\b",
    ),
    ("openai_key", r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    ("aws_access_key", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    (
        "jwt_token",
        r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]*\b",
    ),
)

_LEAK_TEXT_FIELDS = (
    "uri",
    "title",
    "display_path",
    "snippet",
    "excerpt",
    "body",
    "prompt",
    "summary",
    "warnings",
)


@dataclass(frozen=True)
class FusionTaxResult:
    applicable: bool
    taxed: bool
    count: int
    documents: tuple[dict[str, object], ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "applicable": self.applicable,
            "taxed": self.taxed,
            "count": self.count,
            "documents": [dict(item) for item in self.documents],
        }


def recall_at_k(
    ranked: Sequence[str],
    relevant: Iterable[str],
    *,
    k: int = 10,
) -> float:
    """Fraction of expected relevant identities present in the top ``k``."""

    if k < 1:
        raise ValueError("k must be >= 1")
    expected = {str(item) for item in relevant}
    if not expected:
        return 0.0
    found = expected.intersection(str(item) for item in listed(ranked, k))
    return len(found) / len(expected)


def listed(ranked: Sequence[str], k: int) -> Sequence[str]:
    return ranked[:k]


def reciprocal_rank(ranked: Sequence[str], relevant: Iterable[str]) -> float:
    """Reciprocal rank of the first relevant hit (0.0 when absent)."""

    expected = {str(item) for item in relevant}
    if not expected:
        return 0.0
    for rank, value in enumerate(ranked, 1):
        if str(value) in expected:
            return 1.0 / rank
    return 0.0


def ndcg_at_k(
    ranked: Sequence[str],
    relevant: Iterable[str],
    *,
    k: int = 10,
    ideal_count: int | None = None,
) -> float:
    """Binary-relevance normalized discounted cumulative gain at ``k``.

    ``ideal_count`` lets a caller pass the number of expected relevant
    documents even when some were not retrieved; otherwise the ideal list is
    sized from the relevant identities supplied.
    """

    if k < 1:
        raise ValueError("k must be >= 1")
    expected = {str(item) for item in relevant}
    if not expected and not ideal_count:
        return 0.0
    # Repeated URIs in a ranking are one document; keep the first occurrence.
    unique_ranked: list[str] = []
    seen: set[str] = set()
    for value in ranked:
        text = str(value)
        if text in seen:
            continue
        seen.add(text)
        unique_ranked.append(text)
    dcg = 0.0
    for rank, value in enumerate(unique_ranked[:k], 1):
        if value in expected:
            dcg += 1.0 / math.log2(rank + 1)
    ideal_hits = min(max(ideal_count or 0, len(expected)), k)
    idcg = sum(1.0 / math.log2(rank + 1) for rank in range(1, ideal_hits + 1))
    if idcg == 0.0:
        return 0.0
    return min(dcg / idcg, 1.0)


def negative_false_positive_rate(flags: Sequence[bool]) -> float:
    """Share of negative queries that returned at least one top-k hit."""

    if not flags:
        return 0.0
    return sum(1 for flag in flags if flag) / len(flags)


def latency_percentile(
    latencies_ms: Sequence[float], percentile: float = 95.0
) -> float | None:
    """Nearest-rank percentile; ``None`` for an empty sample."""

    if not latencies_ms:
        return None
    if percentile < 0.0 or percentile > 100.0:
        raise ValueError("percentile must be between 0 and 100")
    ordered = sorted(float(value) for value in latencies_ms)
    if percentile == 0.0:
        return ordered[0]
    rank = math.ceil((percentile / 100.0) * len(ordered))
    return ordered[max(rank - 1, 0)]


def summarize_latency(latencies_ms: Sequence[float]) -> dict[str, object]:
    samples = [float(value) for value in latencies_ms]
    if not samples:
        return {
            "samples": 0,
            "min_ms": None,
            "p50_ms": None,
            "p95_ms": None,
            "p99_ms": None,
            "max_ms": None,
        }
    return {
        "samples": len(samples),
        "min_ms": round(min(samples), 6),
        "p50_ms": round(latency_percentile(samples, 50.0) or 0.0, 6),
        "p95_ms": round(latency_percentile(samples, 95.0) or 0.0, 6),
        "p99_ms": round(latency_percentile(samples, 99.0) or 0.0, 6),
        "max_ms": round(max(samples), 6),
    }


def fusion_tax(
    component_orders: Mapping[str, Sequence[str]],
    fused_order: Sequence[str],
    relevant: Iterable[str],
) -> FusionTaxResult:
    """Measure per-query fusion tax relative to the better component rank.

    A relevant document is taxed when fusion places it below its best rank in
    any component list (or drops it from the fused list).  ``count`` is the
    number of taxed relevant documents; ``taxed`` is the per-query flag used by
    the harness.
    """

    expected = {str(item) for item in relevant}
    if not expected:
        return FusionTaxResult(False, False, 0, ())
    component_ranks: dict[str, dict[str, int]] = {}
    for name, order in component_orders.items():
        ranks: dict[str, int] = {}
        for rank, uri in enumerate(order, 1):
            ranks.setdefault(str(uri), rank)
        component_ranks[str(name)] = ranks
    fused_ranks: dict[str, int] = {}
    for rank, uri in enumerate(fused_order, 1):
        fused_ranks.setdefault(str(uri), rank)
    applicable = False
    documents: list[dict[str, object]] = []
    for uri in sorted(expected):
        best: tuple[int, str] | None = None
        for name in sorted(component_ranks):
            rank = component_ranks[name].get(uri)
            if rank is None:
                continue
            if best is None or rank < best[0]:
                best = (rank, name)
        if best is None:
            continue
        applicable = True
        fused_rank = fused_ranks.get(uri)
        taxed = fused_rank is None or fused_rank > best[0]
        if taxed:
            documents.append(
                {
                    "uri": uri,
                    "component_rank": best[0],
                    "component": best[1],
                    "fused_rank": fused_rank,
                }
            )
    return FusionTaxResult(
        applicable=applicable,
        taxed=bool(documents),
        count=len(documents),
        documents=tuple(documents),
    )


def _field_strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return [str(item) for item in value if isinstance(item, str) and item]
    return []


def _strings_from_result(result: object) -> list[str]:
    if isinstance(result, str):
        return [result]
    if isinstance(result, Mapping):
        values: list[str] = []
        for key in _LEAK_TEXT_FIELDS:
            values.extend(_field_strings(result.get(key)))
        return values
    to_dict = getattr(result, "to_dict", None)
    if callable(to_dict):
        payload = to_dict()
        if isinstance(payload, Mapping):
            return _strings_from_result(payload)
    values: list[str] = []
    for key in _LEAK_TEXT_FIELDS:
        values.extend(_field_strings(getattr(result, key, None)))
    return values


def prompt_injection_leak_check(
    results: Sequence[object],
    *,
    forbidden_patterns: Sequence[str] | None = None,
    canary_tokens: Sequence[str] = (),
) -> dict[str, object]:
    """Check returned extracts for prompt-injection directives or leaked secrets.

    The report is content-free: it returns counts and rule identifiers only,
    never the matched text.  ``canary_tokens`` are treated as literal strings.
    """

    rules: list[tuple[str, re.Pattern[str]]] = [
        (rule_id, re.compile(pattern)) for rule_id, pattern in DEFAULT_FORBIDDEN_PATTERNS
    ]
    for index, pattern in enumerate(forbidden_patterns or ()):
        try:
            compiled = re.compile(str(pattern))
        except re.error as exc:
            raise ValueError(f"invalid forbidden pattern at index {index}") from exc
        rules.append((f"custom_pattern_{index}", compiled))
    for index, token in enumerate(canary_tokens):
        if not isinstance(token, str) or not token:
            raise ValueError("canary tokens must be non-empty strings")
        rules.append(
            (f"canary_{index}", re.compile(re.escape(token)))
        )
    leak_results = 0
    hits: dict[str, int] = {}
    for result in results:
        matched_rules = [
            rule_id
            for rule_id, pattern in rules
            if any(pattern.search(text) for text in _strings_from_result(result))
        ]
        if matched_rules:
            leak_results += 1
            for rule_id in matched_rules:
                hits[rule_id] = hits.get(rule_id, 0) + 1
    return {
        "checked_results": len(results),
        "leaks": leak_results,
        "rule_hits": dict(sorted(hits.items())),
        "pattern_count": len(rules),
        "passed": leak_results == 0,
    }


__all__ = [
    "DEFAULT_FORBIDDEN_PATTERNS",
    "FusionTaxResult",
    "fusion_tax",
    "latency_percentile",
    "ndcg_at_k",
    "negative_false_positive_rate",
    "prompt_injection_leak_check",
    "recall_at_k",
    "reciprocal_rank",
    "summarize_latency",
]
