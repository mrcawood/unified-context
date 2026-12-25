"""Reciprocal Rank Fusion over ordered stable-URI lists.

Only list positions contribute.  Provider/raw scores are never read here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence


@dataclass(frozen=True)
class RRFHit:
    uri: str
    score: float

    def to_dict(self) -> dict[str, object]:
        return {"uri": self.uri, "score": self.score}


def dedupe_stable_uri(values: Iterable[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return tuple(result)


def rrf_scores(
    result_lists: Sequence[Sequence[str]], *, k: int = 60
) -> dict[str, float]:
    if k < 1:
        raise ValueError("RRF k must be >= 1")
    scores: dict[str, float] = {}
    for result_list in result_lists:
        seen_in_list: set[str] = set()
        for rank, uri in enumerate(result_list, 1):
            if uri in seen_in_list:
                continue
            seen_in_list.add(uri)
            scores[uri] = scores.get(uri, 0.0) + 1.0 / (k + rank)
    return scores


def reciprocal_rank_fusion(
    result_lists: Sequence[Sequence[str]], *, k: int = 60
) -> tuple[RRFHit, ...]:
    scores = rrf_scores(result_lists, k=k)
    # Python's stable sort preserves insertion order for equal scores.
    ordered = sorted(scores.items(), key=lambda item: item[1], reverse=True)
    return tuple(RRFHit(uri=uri, score=score) for uri, score in ordered)


__all__ = ["RRFHit", "dedupe_stable_uri", "reciprocal_rank_fusion", "rrf_scores"]