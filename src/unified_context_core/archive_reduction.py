"""Shared reduced conversation-archive batch filtering.

The conversation-archive connector and the WP-H archive projection must apply
the same reduction decision inputs and emit exactly the same kept sessions.
This module holds that shared logic; both callers pass a loaded
``JsonRuleReductionPolicy`` and receive a filtered ``ConnectorBatch`` with
matching counters and stats.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Mapping, Sequence

from .policy.reduction import apply_reduction

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .connectors.base import ConnectorBatch
    from .policy.reduction import ReductionPlan

REDUCTION_POLICY_OPTION = "reduction_policy"
ARCHIVE_REDUCTION_ENFORCED = True


def archive_records(batch: "ConnectorBatch") -> list[dict[str, object]]:
    """Build reduction input records from normalized archive turns.

    Mirrors the historical ``archive_projection._conversation_records``
    shape: one record per non-tombstoned session, sorted by session id, with
    conversation text joined from the emitted (policy-redacted) turns.
    """

    grouped: dict[str, list[object]] = {}
    for turn in batch.turns:
        grouped.setdefault(str(turn.session_id), []).append(turn)
    records: list[dict[str, object]] = []
    for session_id in sorted(grouped):
        turns = sorted(
            grouped[session_id],
            key=lambda item: (
                getattr(item, "turn_index", 0),
                getattr(item, "turn_id", "") or "",
            ),
        )
        first = turns[0]
        text_parts = [
            turn.prompt if getattr(turn, "prompt", "") else turn.summary
            for turn in turns
        ]
        conversation = "\n".join(text_parts)
        records.append(
            {
                "source_kind": "session",
                "silo": str(getattr(first, "silo", "")),
                "session_id": session_id,
                "conversation": conversation,
                "turn_count": len(turns),
                "user_chars": sum(len(turn.prompt) for turn in turns),
                "has_code": 1 if "```" in conversation else 0,
            }
        )
    return records


@dataclass(frozen=True)
class ArchiveReductionOutcome:
    """Result of enforcing a reduction rule pack over an archive batch."""

    batch: "ConnectorBatch"
    records: tuple[dict[str, object], ...]
    kept_records: tuple[Mapping[str, object], ...]
    plan: "ReductionPlan"
    included_ids: tuple[str, ...]
    excluded_count: int


def filter_archive_batch(
    batch: "ConnectorBatch",
    reduction_policy: object,
    *,
    silo: str,
    source_instance: str,
    max_reason_samples: int = 0,
    records: Sequence[Mapping[str, object]] | None = None,
) -> ArchiveReductionOutcome:
    """Enforce reduction and filter archive turns/states/conflicts.

    Only sessions whose reduction decision is ``index_eligible`` remain.
    ``apply_reduction`` is called in enforcement mode with explicit operator
    authorization (the archive source option is itself the operator opt-in),
    mirroring the projection build path.  Counters and stats are adjusted to
    describe the reduced batch.
    """

    record_list = (
        list(records) if records is not None else archive_records(batch)
    )
    kept_records, applied_plan = apply_reduction(
        record_list,
        reduction_policy,
        enabled=True,
        dry_run=False,
        operator_authorized=True,
        max_reason_samples=max_reason_samples,
        silo=silo,
        source_instance=source_instance,
        source_kind="session",
    )
    included_ids = [
        str(record["session_id"])
        for record in kept_records
        if isinstance(record, Mapping)
    ]
    included_set = set(included_ids)
    included_count = len(included_set)
    filtered_turns = tuple(
        turn for turn in batch.turns if turn.session_id in included_set
    )
    filtered_states = tuple(
        state for state in batch.session_states if state.session_id in included_set
    )
    filtered_conflicts = tuple(
        conflict
        for conflict in batch.session_conflicts
        if conflict.session_id in included_set
    )
    excluded_count = len(record_list) - included_count
    counters = replace(
        batch.counters,
        scanned=len(record_list),
        indexed=len(filtered_turns),
        skipped=batch.counters.skipped + excluded_count,
    )
    filtered_state = replace(
        batch.state,
        record_count=len(filtered_turns),
        counters=counters,
    )
    stats = dict(batch.stats)
    stats.update(
        {
            "conversations": included_count,
            "turns": len(filtered_turns),
            "reduction_excluded_conversations": excluded_count,
        }
    )
    filtered_batch = replace(
        batch,
        turns=filtered_turns,
        state=filtered_state,
        session_states=filtered_states,
        session_conflicts=filtered_conflicts,
        counters=counters,
        stats=stats,
    )
    return ArchiveReductionOutcome(
        batch=filtered_batch,
        records=tuple(record_list),
        kept_records=kept_records,
        plan=applied_plan,
        included_ids=tuple(included_ids),
        excluded_count=excluded_count,
    )


__all__ = [
    "ARCHIVE_REDUCTION_ENFORCED",
    "ArchiveReductionOutcome",
    "REDUCTION_POLICY_OPTION",
    "archive_records",
    "filter_archive_batch",
]
