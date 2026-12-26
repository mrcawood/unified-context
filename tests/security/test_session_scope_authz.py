"""Session scope, identity, and conflict-precedence tests."""

from __future__ import annotations

from pathlib import Path

from unified_context_core.identity import (
    DocumentURI,
    parse_uri,
    session_uri,
    turn_uri,
)
from unified_context_core.sessions import models


def test_composite_identity_and_turn_uri_round_trip() -> None:
    session = session_uri("silo-a", "session-1")
    turn = turn_uri("silo-a", "session-1", 0)
    assert parse_uri(session).silo == "silo-a"
    assert parse_uri(session).session_id == "session-1"
    parsed_turn = parse_uri(turn)
    assert parsed_turn.session_id == "session-1"
    assert parsed_turn.turn_index == 0
    assert isinstance(parse_uri("ucdoc:v1:silo-a:kb:kb-main:a"), DocumentURI)


def test_scope_filtered_before_ambiguity_and_unauthorized_non_disclosure() -> None:
    scope = models.SessionVisibilityScope(
        authorized_silos=("silo-a",),
        allow_unqualified_legacy_lookup=True,
    )
    assert scope.visible(("silo-a", "silo-b")) == ("silo-a",)
    lookup = models.resolve_session_lookup(("silo-a", "silo-b"), scope)
    assert lookup.silos == ("silo-a",)
    assert lookup.status == "FOUND"
    unauthorized = models.SessionVisibilityScope(authorized_silos=("silo-c",))
    assert unauthorized.visible(("silo-a", "silo-b")) == ()
    lookup = models.resolve_session_lookup(("silo-a", "silo-b"), unauthorized)
    assert lookup.silos == ()
    assert lookup.status == "NOT_FOUND"
    assert "silo-b" not in str(lookup)


def test_ten_vs_twelve_complete_collectors_conflict_not_order_selected() -> None:
    from unified_context_core.conformance.runner import _wp07_session_turns

    ten = _wp07_session_turns("silo-a", "same-id", 10, "ten")
    twelve = _wp07_session_turns("silo-a", "same-id", 12, "twelve")
    first = models.CollectorBatch(
        silo="silo-a",
        session_id="same-id",
        source_instance="collector-a",
        producer_id="producer-a",
        complete=True,
        turns=ten,
        observed_at="2026-01-01T00:00:00+00:00",
    )
    second = models.CollectorBatch(
        silo="silo-a",
        session_id="same-id",
        source_instance="collector-b",
        producer_id="producer-b",
        complete=True,
        turns=twelve,
        observed_at="2026-01-01T00:00:00+00:00",
    )
    for batches in ((first, second), (second, first)):
        selection = models.select_collectors(
            batches, observed_at="2026-01-01T00:00:00+00:00"
        )
        assert selection.status == models.AMBIGUOUS_SESSION_SOURCE
        assert selection.turns == ()
        assert selection.aliases == ()
        assert selection.excluded
        assert selection.conflict is not None
        assert selection.conflict.content_sha256_values == tuple(
            sorted({first.content_sha256, second.content_sha256})
        )
    # A complete collector wins over a partial collector.
    partial = models.CollectorBatch(
        silo="silo-a",
        session_id="same-id",
        source_instance="collector-c",
        producer_id="producer-c",
        complete=False,
        turns=ten[:2],
        observed_at="2026-01-01T00:00:00+00:00",
    )
    selection = models.select_collectors(
        (partial, first), observed_at="2026-01-01T00:00:00+00:00"
    )
    assert selection.status == "CANONICAL"
    assert selection.canonical_source == "collector-a"
    assert selection.turns == first.turns
