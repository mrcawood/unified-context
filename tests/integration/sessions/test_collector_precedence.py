"""Collector precedence and completeness conflict tests."""

from __future__ import annotations

from unified_context_core.conformance.runner import _security_session_turns
from unified_context_core.sessions import models


def test_ten_vs_twelve_complete_collectors_conflict_not_order_selected() -> None:
    ten = _security_session_turns("silo-a", "same-id", 10, "ten")
    twelve = _security_session_turns("silo-a", "same-id", 12, "twelve")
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
