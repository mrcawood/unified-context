"""Strength-based verbosity presentation policy.

Ranking stays in the retrieval pipeline; this module only decides how many
candidates to present, how much of each body to show, and when a weak tail is
suppressed.  Full document text remains available through the fetch tools.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Mapping, Sequence

from ..policy.base import PresentationPolicy

VERBOSITY_MIN = 0
VERBOSITY_MAX = 5
DEFAULT_VERBOSITY = 2
# Levels 0-3 apply adaptive weak-tail suppression; 4-5 relax it so a caller
# can explicitly inspect the bounded candidate set.
SUPPRESSION_ACTIVE_MAX_VERBOSITY = 3
# At default verbosity, inspect up to this many ranked candidates when the
# nominal default cap would hide a strong or tier-1 anchor.  The anchor window
# never exceeds the caller's limit and does not apply to verbosity 0 or 1.
DEFAULT_ANCHOR_WINDOW_HITS = 10
# A strong hit that leads the next candidate by this score margin is treated
# as very strong (an additional presentation signal; it never changes ranking).
DOMINANT_MARGIN_RATIO = 1.25
MAX_SNIPPET_CHARS = 400
WEAK_BANDS = ("weak",)
STRONG_BANDS = ("very_strong", "strong")

# Effective result count is min(caller limit, verbosity max hits).
VERBOSITY_MAX_HITS: dict[int, int] = {
    0: 1,
    1: 2,
    2: 5,
    3: 10,
    4: 20,
    5: 50,
}

_MISSING = object()


def validate_verbosity(value: object) -> int:
    """Validate the caller-facing verbosity level (integer 0..5)."""

    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not VERBOSITY_MIN <= value <= VERBOSITY_MAX
    ):
        raise ValueError(
            f"verbosity must be an integer between {VERBOSITY_MIN} and {VERBOSITY_MAX}"
        )
    return value


def _item_field(item: object, name: str, default: object = None) -> object:
    if isinstance(item, Mapping):
        return item.get(name, default)
    value = getattr(item, name, _MISSING)
    if value is not _MISSING:
        return value
    document = getattr(item, "document", _MISSING)
    if document is not _MISSING:
        return getattr(document, name, default)
    return default


def _as_int(value: object, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _as_float(value: object, default: float = 0.0) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _score(item: object) -> float:
    score = _item_field(item, "score", None)
    if score is not None:
        return _as_float(score)
    return _as_float(_item_field(item, "rrf_score", 0.0))


def is_exact_or_tier1(item: object) -> bool:
    """True when the hit carries an exact-identifier or tier-1 signal."""

    tier = _item_field(item, "tier", None)
    if tier is not None and _as_int(tier, 2) == 1:
        return True
    if bool(_item_field(item, "is_identifier_hit", False)):
        return True
    if bool(_item_field(item, "pinned_tier1", False)):
        return True
    identifier = _item_field(item, "matched_identifier", None)
    if isinstance(identifier, str) and identifier:
        return True
    source = str(
        _item_field(item, "source", "")
        or _item_field(item, "source_kind", "")
        or ""
    )
    return source in {"identifier", "workstream"}


def _is_dominant(score: float, next_score: float | None) -> bool:
    if not math.isfinite(score) or score <= 0.0:
        return False
    if next_score is None:
        return True
    if not math.isfinite(next_score) or next_score <= 0.0:
        return True
    return score >= next_score * DOMINANT_MARGIN_RATIO


def classify_strength_band(
    item: object,
    next_score: float | None = None,
) -> str:
    """Classify a hit into very_strong, strong, moderate or weak."""

    if is_exact_or_tier1(item):
        return "very_strong"
    strength = str(_item_field(item, "match_strength", "") or "").lower()
    score = _score(item)
    if strength == "strong":
        if _is_dominant(score, next_score):
            return "very_strong"
        return "strong"
    if strength == "moderate":
        return "moderate"
    if strength == "weak":
        return "weak"
    # Older/lightweight result shapes may omit match_strength; do not invent
    # a strength promotion beyond the explicit signals above.
    ratio = _item_field(item, "match_ratio", None)
    if ratio is not None:
        early_ratio = _as_float(ratio, 0.0)
        if early_ratio >= 0.75:
            return "strong"
        if early_ratio >= 0.5:
            return "moderate"
        return "weak"
    return "moderate"


def _bounded_excerpt(text: str, cap: int) -> str | None:
    if cap <= 0:
        return None
    normalized = " ".join(text.split())
    if not normalized:
        return ""
    if len(normalized) <= cap:
        return normalized
    if cap == 1:
        return normalized[:1]
    return normalized[: cap - 1].rstrip() + "…"


def excerpt_for_band(
    band: str,
    item: object,
    presentation: PresentationPolicy,
) -> str | None:
    """Return the bounded excerpt for a hit band, or None for metadata-only."""

    if band == "very_strong" or band == "strong":
        cap = min(MAX_SNIPPET_CHARS, int(presentation.strong_excerpt_chars))
    elif band == "moderate":
        cap = min(
            MAX_SNIPPET_CHARS,
            int(presentation.moderate_excerpt_chars),
            int(presentation.strong_excerpt_chars),
        )
    else:
        return None
    body = _item_field(item, "body", None)
    if not isinstance(body, str) or not body:
        body = _item_field(item, "excerpt", "") or ""
    return _bounded_excerpt(str(body), max(0, cap))


def _presented_hit(item: object, band: str, excerpt: str | None) -> dict[str, object]:
    to_dict = getattr(item, "to_dict", None)
    if callable(to_dict):
        data = dict(to_dict())
    elif isinstance(item, Mapping):
        data = dict(item)
    else:
        data = {}
    # Search never returns full document bodies; full text is a fetch call.
    data.pop("body", None)
    data["strength_band"] = band
    data["excerpt"] = excerpt
    data["has_excerpt"] = bool(excerpt)
    return data


@dataclass(frozen=True)
class PresentationSelection:
    """Presented hits plus content-free presentation accounting."""

    items: tuple[dict[str, object], ...]
    verbosity: int
    max_hits: int
    caller_limit: int
    effective_limit: int
    candidate_count: int
    shown: int
    omitted: int
    suppressed_low_confidence: int
    suppression_applied: bool
    escalation_hint: str
    strength_bands: Mapping[str, int]

    def summary(self) -> dict[str, object]:
        return {
            "verbosity": self.verbosity,
            "max_hits": self.max_hits,
            "caller_limit": self.caller_limit,
            "effective_limit": self.effective_limit,
            "candidate_count": self.candidate_count,
            "shown": self.shown,
            "omitted": self.omitted,
            "suppressed_low_confidence": self.suppressed_low_confidence,
            "suppression_applied": self.suppression_applied,
            "escalation_hint": self.escalation_hint,
            "strength_bands": dict(self.strength_bands),
        }


def _build_escalation_hint(
    *,
    shown: int,
    total: int,
    omitted: int,
    suppressed_low_confidence: int,
    verbosity: int,
) -> str:
    if omitted <= 0:
        return ""
    parts = [f"shown {shown} of {total}"]
    if suppressed_low_confidence > 0:
        if suppressed_low_confidence == omitted:
            parts.append(
                f"{omitted} low-confidence results omitted"
            )
        else:
            parts.append(
                f"{omitted} results omitted "
                f"({suppressed_low_confidence} low-confidence suppressed)"
            )
    else:
        parts.append(f"{omitted} results omitted")
    if verbosity < VERBOSITY_MAX:
        parts.append(f"use verbosity {VERBOSITY_MAX} for more")
    return "; ".join(parts)


def select_results(
    results: Sequence[object],
    *,
    verbosity: object = DEFAULT_VERBOSITY,
    caller_limit: int | None = None,
    presentation: PresentationPolicy | None = None,
) -> PresentationSelection:
    """Apply strength-based verbosity presentation to candidate results."""

    validated_verbosity = validate_verbosity(verbosity)
    policy = presentation or PresentationPolicy()
    candidates = list(results)
    total = len(candidates)
    if caller_limit is None:
        caller_limit = total
    caller_limit = max(0, int(caller_limit))
    max_hits = VERBOSITY_MAX_HITS[validated_verbosity]
    effective_limit = min(caller_limit, max_hits)

    scores = [_score(item) for item in candidates]
    bands_all = [
        classify_strength_band(
            item,
            scores[index + 1] if index + 1 < len(candidates) else None,
        )
        for index, item in enumerate(candidates)
    ]
    if (
        validated_verbosity == DEFAULT_VERBOSITY
        and caller_limit > effective_limit
    ):
        anchor_window = min(
            caller_limit,
            len(candidates),
            max(effective_limit, DEFAULT_ANCHOR_WINDOW_HITS),
        )
        if any(
            band in STRONG_BANDS
            for band in bands_all[effective_limit:anchor_window]
        ):
            effective_limit = anchor_window
    bounded = candidates[:effective_limit]
    bounded_bands = bands_all[: len(bounded)]
    band_counts = {band: 0 for band in ("very_strong", "strong", "moderate", "weak")}
    for band in bands_all:
        band_counts[band] = band_counts.get(band, 0) + 1

    strong_indices = [
        index
        for index, band in enumerate(bounded_bands)
        if band in STRONG_BANDS
    ]
    suppression_active = validated_verbosity <= SUPPRESSION_ACTIVE_MAX_VERBOSITY
    suppressed_low_confidence = 0
    suppression_applied = False
    if suppression_active and strong_indices:
        all_other_weak = all(
            band == "weak"
            for index, band in enumerate(bounded_bands)
            if index != strong_indices[0]
        )
        if len(strong_indices) == 1 and all_other_weak:
            selected_indices = [strong_indices[0]]
        else:
            # Keep strong (and moderate) results; remove only the weak tail.
            selected_indices = [
                index
                for index, band in enumerate(bounded_bands)
                if band != "weak"
            ]
        suppressed_low_confidence = len(bounded) - len(selected_indices)
        suppression_applied = suppressed_low_confidence > 0
    else:
        selected_indices = list(range(len(bounded)))

    items: list[dict[str, object]] = []
    for index in selected_indices:
        item = bounded[index]
        band = bounded_bands[index]
        excerpt = excerpt_for_band(band, item, policy)
        items.append(_presented_hit(item, band, excerpt))

    shown = len(items)
    omitted = total - shown
    hint = _build_escalation_hint(
        shown=shown,
        total=total,
        omitted=omitted,
        suppressed_low_confidence=suppressed_low_confidence,
        verbosity=validated_verbosity,
    )
    return PresentationSelection(
        items=tuple(items),
        verbosity=validated_verbosity,
        max_hits=max_hits,
        caller_limit=caller_limit,
        effective_limit=effective_limit,
        candidate_count=total,
        shown=shown,
        omitted=omitted,
        suppressed_low_confidence=suppressed_low_confidence,
        suppression_applied=suppression_applied,
        escalation_hint=hint,
        strength_bands=band_counts,
    )


__all__ = [
    "DEFAULT_ANCHOR_WINDOW_HITS",
    "DEFAULT_VERBOSITY",
    "DOMINANT_MARGIN_RATIO",
    "MAX_SNIPPET_CHARS",
    "PresentationSelection",
    "STRONG_BANDS",
    "SUPPRESSION_ACTIVE_MAX_VERBOSITY",
    "VERBOSITY_MAX",
    "VERBOSITY_MAX_HITS",
    "VERBOSITY_MIN",
    "WEAK_BANDS",
    "classify_strength_band",
    "excerpt_for_band",
    "is_exact_or_tier1",
    "select_results",
    "validate_verbosity",
]
