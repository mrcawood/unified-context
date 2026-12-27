"""Strength-based verbosity presentation tests (WP-1)."""

from __future__ import annotations

import pytest

from unified_context_core.formatting.dossier import (
    MAX_TOKENS,
    estimate_tokens,
    format_dossier,
)
from unified_context_core.formatting.presentation import (
    DEFAULT_ANCHOR_WINDOW_HITS,
    DEFAULT_VERBOSITY,
    MAX_SNIPPET_CHARS,
    VERBOSITY_MAX_HITS,
    classify_strength_band,
    excerpt_for_band,
    select_results,
    validate_verbosity,
)
from unified_context_core.policy.base import PresentationPolicy


def _hit(
    uri: str,
    *,
    strength: str = "moderate",
    tier: int = 2,
    score: float = 1.0,
    body: str = "example body",
    source: str = "kb",
    **extra: object,
) -> dict[str, object]:
    data: dict[str, object] = {
        "uri": uri,
        "title": f"Title {uri}",
        "display_path": f"path/{uri}",
        "source": source,
        "source_kind": source,
        "tier": tier,
        "score": score,
        "rrf_score": score,
        "match_strength": strength,
        "matched_terms": 1,
        "total_query_terms": 4,
        "match_ratio": 0.25,
        "temporal": "living",
        "status": "active",
        "body": body,
    }
    data.update(extra)
    return data


def test_verbosity_validation_and_limits() -> None:
    for level in range(0, 6):
        assert validate_verbosity(level) == level
    for invalid in (-1, 6, True, False, "2", 1.5, None):
        with pytest.raises(ValueError):
            validate_verbosity(invalid)
    assert PresentationPolicy().default_verbosity == DEFAULT_VERBOSITY == 2
    assert PresentationPolicy().strong_excerpt_chars <= MAX_SNIPPET_CHARS == 400
    assert VERBOSITY_MAX_HITS[2] == 5


def test_presentation_policy_rejects_out_of_contract_values() -> None:
    with pytest.raises(ValueError):
        PresentationPolicy(default_verbosity=6)
    with pytest.raises(ValueError):
        PresentationPolicy(strong_excerpt_chars=401)
    with pytest.raises(ValueError):
        PresentationPolicy(strong_excerpt_chars=100, moderate_excerpt_chars=200)


@pytest.mark.parametrize(
    ("level", "expected_shown"),
    ((0, 1), (1, 2), (2, 5), (3, 10), (4, 12), (5, 12)),
)
def test_every_verbosity_level_applies_min_of_limit_and_level_max(
    level: int, expected_shown: int
) -> None:
    hits = [_hit(f"doc-{index}", strength="weak") for index in range(12)]
    selection = select_results(
        hits,
        verbosity=level,
        caller_limit=12,
        presentation=PresentationPolicy(),
    )
    summary = selection.summary()
    expected_limit = min(12, VERBOSITY_MAX_HITS[level])
    assert selection.effective_limit == expected_limit
    assert selection.shown == expected_shown == expected_limit
    assert selection.candidate_count == 12
    assert selection.omitted == 12 - expected_shown
    assert summary["verbosity"] == level
    assert summary["max_hits"] == VERBOSITY_MAX_HITS[level]
    assert summary["caller_limit"] == 12
    if selection.omitted:
        assert f"shown {expected_shown} of 12" in selection.escalation_hint
        if level < 5:
            assert "use verbosity 5 for more" in selection.escalation_hint


def test_default_behavior_targets_at_most_five_hits() -> None:
    hits = [_hit(f"doc-{index}", strength="weak") for index in range(8)]
    selection = select_results(
        hits,
        caller_limit=10,
        presentation=PresentationPolicy(),
    )
    assert selection.verbosity == 2
    assert selection.max_hits == 5
    assert selection.effective_limit == 5
    assert selection.shown == 5
    assert selection.omitted == 3
    assert selection.escalation_hint == (
        "shown 5 of 8; 3 results omitted; use verbosity 5 for more"
    )
    # Caller limit stays a maximum.
    limited = select_results(
        hits,
        verbosity=5,
        caller_limit=3,
        presentation=PresentationPolicy(),
    )
    assert limited.effective_limit == 3
    assert limited.shown == 3


def test_strength_bands_and_bounded_snippet_sizes() -> None:
    strong_margin = _hit("strong-margin", strength="strong", score=10.0, body="B" * 900)
    assert classify_strength_band(strong_margin, next_score=1.0) == "very_strong"
    assert classify_strength_band(strong_margin, next_score=9.0) == "strong"
    assert classify_strength_band(strong_margin, next_score=None) == "very_strong"

    hits = [
        _hit(
            "exact",
            strength="strong",
            tier=1,
            score=100.0,
            body="E" * 900 + " EXACT-TAIL",
            is_identifier_hit=True,
            matched_identifier="REDACTED",
        ),
        _hit("strong", strength="strong", score=10.0, body="S" * 900 + " STRONG-TAIL"),
        _hit("moderate", strength="moderate", score=9.0, body="M" * 900 + " MOD-TAIL"),
        _hit("weak", strength="weak", score=1.0, body="W" * 900 + " WEAK-TAIL"),
    ]
    # Verbosity 4 relaxes suppression so every band is visible together.
    selection = select_results(
        hits,
        verbosity=4,
        caller_limit=10,
        presentation=PresentationPolicy(),
    )
    by_uri = {str(item["uri"]): item for item in selection.items}
    assert by_uri["exact"]["strength_band"] == "very_strong"
    assert by_uri["strong"]["strength_band"] == "strong"
    assert by_uri["moderate"]["strength_band"] == "moderate"
    assert by_uri["weak"]["strength_band"] == "weak"

    exact_excerpt = str(by_uri["exact"]["excerpt"])
    strong_excerpt = str(by_uri["strong"]["excerpt"])
    moderate_excerpt = str(by_uri["moderate"]["excerpt"])
    assert len(exact_excerpt) <= 400
    assert len(strong_excerpt) <= 400
    assert len(moderate_excerpt) <= 200
    assert len(strong_excerpt) > len(moderate_excerpt)
    assert "EXACT-TAIL" not in exact_excerpt
    assert "STRONG-TAIL" not in strong_excerpt
    assert "MOD-TAIL" not in moderate_excerpt
    assert by_uri["weak"]["excerpt"] is None
    assert by_uri["weak"]["has_excerpt"] is False
    for item in selection.items:
        assert "body" not in item
        assert "WEAK-TAIL" not in str(item)


def test_moderate_excerpt_uses_policy_cap() -> None:
    policy = PresentationPolicy(strong_excerpt_chars=300, moderate_excerpt_chars=120)
    item = _hit("moderate", strength="moderate", body="Z" * 500)
    excerpt = excerpt_for_band("moderate", item, policy)
    assert excerpt is not None
    assert len(excerpt) <= 120
    strong_excerpt = excerpt_for_band("strong", item, policy)
    assert strong_excerpt is not None
    assert len(strong_excerpt) <= 300
    assert excerpt_for_band("weak", item, policy) is None


def test_single_strong_hit_suppresses_weak_tail() -> None:
    hits = [
        _hit("strong", strength="strong", score=50.0, body="strong " * 100),
        *[
            _hit(f"weak-{index}", strength="weak", score=0.1, body="weak " * 100)
            for index in range(4)
        ],
    ]
    selection = select_results(
        hits,
        verbosity=2,
        caller_limit=10,
        presentation=PresentationPolicy(),
    )
    assert selection.shown == 1
    assert [item["uri"] for item in selection.items] == ["strong"]
    assert selection.suppressed_low_confidence == 4
    assert selection.suppression_applied is True
    assert selection.omitted == 4
    assert selection.escalation_hint == (
        "shown 1 of 5; 4 low-confidence results omitted; use verbosity 5 for more"
    )

    # A single exact/tier-1 hit behaves the same way.
    exact_hits = [
        _hit(
            "exact",
            strength="weak",
            tier=1,
            score=5.0,
            is_identifier_hit=True,
            matched_identifier="REDACTED",
        ),
        _hit("weak-1", strength="weak", score=0.1),
        _hit("weak-2", strength="weak", score=0.1),
    ]
    exact_selection = select_results(
        exact_hits,
        verbosity=2,
        caller_limit=10,
        presentation=PresentationPolicy(),
    )
    assert [item["uri"] for item in exact_selection.items] == ["exact"]
    assert exact_selection.suppressed_low_confidence == 2


def test_multiple_strong_hits_kept_and_weak_results_suppressed() -> None:
    hits = [
        _hit("strong-a", strength="strong", score=10.0),
        _hit("strong-b", strength="strong", score=9.0),
        _hit("moderate-c", strength="moderate", score=8.0),
        _hit("weak-a", strength="weak", score=0.1),
        _hit("weak-b", strength="weak", score=0.1),
    ]
    selection = select_results(
        hits,
        verbosity=2,
        caller_limit=10,
        presentation=PresentationPolicy(),
    )
    assert [item["uri"] for item in selection.items] == [
        "strong-a",
        "strong-b",
        "moderate-c",
    ]
    assert selection.shown == 3
    assert selection.suppressed_low_confidence == 2
    assert selection.omitted == 2
    assert selection.suppression_applied is True
    assert "2 low-confidence results omitted" in selection.escalation_hint


def test_no_strong_hit_returns_normal_bounded_candidate_set() -> None:
    hits = [
        _hit("moderate-1", strength="moderate", score=4.0),
        _hit("moderate-2", strength="moderate", score=3.0),
        _hit("weak-1", strength="weak", score=0.4),
        _hit("weak-2", strength="weak", score=0.3),
        _hit("weak-3", strength="weak", score=0.2),
        _hit("weak-4", strength="weak", score=0.1),
        _hit("weak-5", strength="weak", score=0.1),
    ]
    selection = select_results(
        hits,
        verbosity=2,
        caller_limit=10,
        presentation=PresentationPolicy(),
    )
    assert selection.suppressed_low_confidence == 0
    assert selection.suppression_applied is False
    assert selection.shown == 5
    assert selection.omitted == 2
    assert [item["uri"] for item in selection.items] == [
        "moderate-1",
        "moderate-2",
        "weak-1",
        "weak-2",
        "weak-3",
    ]
    by_uri = {str(item["uri"]): item for item in selection.items}
    assert by_uri["weak-1"]["excerpt"] is None
    assert by_uri["moderate-1"]["excerpt"]


def test_high_verbosity_relaxes_suppression() -> None:
    hits = [
        _hit("strong", strength="strong", score=50.0),
        *[
            _hit(f"weak-{index}", strength="weak", score=0.1)
            for index in range(4)
        ],
    ]
    suppressed = select_results(
        hits,
        verbosity=3,
        caller_limit=10,
        presentation=PresentationPolicy(),
    )
    assert suppressed.shown == 1

    relaxed = select_results(
        hits,
        verbosity=4,
        caller_limit=10,
        presentation=PresentationPolicy(),
    )
    assert relaxed.shown == 5
    assert relaxed.suppression_applied is False
    assert relaxed.suppressed_low_confidence == 0
    assert relaxed.omitted == 0
    assert relaxed.escalation_hint == ""
    weak_items = [item for item in relaxed.items if item["uri"] != "strong"]
    assert len(weak_items) == 4
    assert all(item["excerpt"] is None for item in weak_items)

    max_level = select_results(
        hits,
        verbosity=5,
        caller_limit=10,
        presentation=PresentationPolicy(),
    )
    assert max_level.shown == 5
    assert max_level.suppression_applied is False


def test_dossier_shows_uri_score_tier_excerpt_and_omission_hint() -> None:
    hits = [
        _hit(
            "ucdoc:v1:silo-a:kb:kb-main:strong.md",
            strength="strong",
            tier=1,
            score=12.5,
            is_identifier_hit=True,
            matched_identifier="REDACTED",
            body="A" * 900 + " STRONG-TAIL-MARKER",
        ),
        _hit(
            "ucdoc:v1:silo-a:kb:kb-main:weak.md",
            strength="weak",
            score=0.1,
            body="W" * 900 + " WEAK-TAIL-MARKER",
        ),
    ]
    selection = select_results(
        hits,
        verbosity=2,
        caller_limit=10,
        presentation=PresentationPolicy(),
    )
    dossier = format_dossier(
        hits,
        meta={
            "built_at": "2026-01-02T00:00:00+00:00",
            "kb_commit": "abcdef0123456789",
            "kb_sync": "in-sync",
            "document_count": 2,
        },
        max_tokens=MAX_TOKENS,
        presentation=PresentationPolicy(),
        verbosity=2,
        caller_limit=10,
        selection=selection,
    )
    assert "Freshness: Index Built 2026-01-02T00:00:00+00:00" in dossier
    assert "KB Commit: abcdef0 (in-sync)" in dossier
    assert "Hits: 1" in dossier
    assert "URI: ucdoc:v1:silo-a:kb:kb-main:strong.md" in dossier
    assert "Path: path/ucdoc:v1:silo-a:kb:kb-main:strong.md" in dossier
    assert "[tier 1, score 12.5000]" in dossier
    assert "[Exact: REDACTED]" in dossier
    assert (
        "Presentation: verbosity 2 | shown 1 of 2; "
        "1 low-confidence results omitted; use verbosity 5 for more"
    ) in dossier
    assert "STRONG-TAIL-MARKER" not in dossier
    assert "WEAK-TAIL-MARKER" not in dossier
    assert estimate_tokens(dossier) <= MAX_TOKENS

    # At high verbosity the weak hit appears as metadata only, still no body.
    relaxed = select_results(
        hits,
        verbosity=4,
        caller_limit=10,
        presentation=PresentationPolicy(),
    )
    relaxed_dossier = format_dossier(
        hits,
        meta={"built_at": "2026-01-02T00:00:00+00:00"},
        presentation=PresentationPolicy(),
        verbosity=4,
        caller_limit=10,
        selection=relaxed,
    )
    assert "URI: ucdoc:v1:silo-a:kb:kb-main:weak.md" in relaxed_dossier
    assert "metadata only" in relaxed_dossier
    assert "WEAK-TAIL-MARKER" not in relaxed_dossier
    assert "Presentation: verbosity 4 | shown 2 of 2" in relaxed_dossier


def test_dossier_prefers_updated_at_and_labels_observed_fallback() -> None:
    updated = _hit(
        "ucdoc:v1:silo-a:kb:kb-main:updated.md",
        strength="strong",
        updated_at="2026-03-04T12:00:00+00:00",
        observed_at="2026-01-02T00:00:00+00:00",
    )
    selection = select_results(
        [updated],
        verbosity=2,
        caller_limit=10,
        presentation=PresentationPolicy(),
    )
    dossier = format_dossier(
        [updated],
        meta={"built_at": "2026-01-02T00:00:00+00:00"},
        presentation=PresentationPolicy(),
        verbosity=2,
        caller_limit=10,
        selection=selection,
    )
    assert "updated 2026-03-04" in dossier
    assert "observed 2026-01-02" not in dossier

    observed = _hit(
        "ucdoc:v1:silo-a:kb:kb-main:observed.md",
        strength="strong",
        updated_at=None,
        observed_at="2026-01-02T00:00:00+00:00",
    )
    observed_selection = select_results(
        [observed],
        verbosity=2,
        caller_limit=10,
        presentation=PresentationPolicy(),
    )
    observed_dossier = format_dossier(
        [observed],
        meta={"built_at": "2026-01-02T00:00:00+00:00"},
        presentation=PresentationPolicy(),
        verbosity=2,
        caller_limit=10,
        selection=observed_selection,
    )
    assert "observed 2026-01-02" in observed_dossier
    assert "updated " not in observed_dossier


def test_default_anchor_window_finds_strong_hit_beyond_nominal_cap() -> None:
    hits = [
        _hit(f"weak-{index}", strength="weak", score=0.1 + index * 0.01)
        for index in range(6)
    ]
    hits.append(
        _hit(
            "anchor",
            strength="strong",
            tier=1,
            score=0.5,
            is_identifier_hit=True,
            matched_identifier="REDACTED",
            body="anchor body",
        )
    )
    selection = select_results(
        hits,
        verbosity=2,
        caller_limit=10,
        presentation=PresentationPolicy(),
    )
    assert DEFAULT_ANCHOR_WINDOW_HITS == 10
    assert selection.max_hits == 5
    assert selection.effective_limit == 7
    assert selection.suppression_applied is True
    assert selection.shown == 1
    assert [item["uri"] for item in selection.items] == ["anchor"]
    assert selection.items[0]["strength_band"] == "very_strong"

    # Without a strong anchor beyond the nominal cap, default stays at five.
    weak_only = hits[:6]
    bounded = select_results(
        weak_only,
        verbosity=2,
        caller_limit=10,
        presentation=PresentationPolicy(),
    )
    assert bounded.effective_limit == 5
    assert bounded.shown == 5
