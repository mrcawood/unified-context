"""Shared soak eligibility rules for telemetry events and epochs.

WP-T3 and retirement readiness call this same pure function so soak status,
soak-day rollups, and readiness checks cannot drift.
"""

from __future__ import annotations

from typing import Any, Mapping

ELIGIBLE_GOLDEN_STATUSES = frozenset({"PROVISIONAL", "FROZEN"})
GOLDEN_STATUS_RANK = {"PROVISIONAL": 1, "FROZEN": 2}


def _value(source: Mapping[str, Any], key: str, default: Any = None) -> Any:
    return source.get(key, default)


def evaluate_soak_eligibility(
    event: Mapping[str, Any], epoch: Mapping[str, Any]
) -> tuple[bool, str | None]:
    """Return ``(eligible, reason)`` for one evaluation event against epoch rules.

    Reason codes are bounded tokens and are used for reporting and counting.
    Closed epochs use the same stored rules for historical review.
    """

    event_type = _value(event, "event_type", "evaluation")
    if event_type != "evaluation":
        return False, "not_evaluation"
    event_epoch = _value(event, "epoch_id")
    epoch_id = _value(epoch, "epoch_id")
    if event_epoch is not None and epoch_id is not None and event_epoch != epoch_id:
        return False, "epoch_mismatch"
    gate_status = _value(event, "gate_status")
    if gate_status != "PASS":
        return False, "gate_not_pass"
    golden_id = _value(event, "golden_id")
    if epoch_id is not None and golden_id != _value(epoch, "golden_id"):
        return False, "golden_id_mismatch"
    golden_status = _value(event, "golden_status")
    if golden_status == "SEED":
        return False, "golden_status_seed"
    if golden_status not in ELIGIBLE_GOLDEN_STATUSES:
        return False, "golden_status_excluded"
    required_status = _value(epoch, "required_golden_status", "PROVISIONAL")
    if GOLDEN_STATUS_RANK.get(str(golden_status), 0) < GOLDEN_STATUS_RANK.get(
        str(required_status), 1
    ):
        return False, "golden_status_below_required"
    if _value(event, "mode") != _value(epoch, "required_mode"):
        return False, "mode_mismatch"
    if _value(event, "route_policy") != _value(epoch, "required_route_policy"):
        return False, "route_policy_mismatch"
    scale_label = _value(event, "scale_label")
    if scale_label == "synthetic":
        return False, "synthetic_scale"
    if scale_label == "unknown":
        return False, "unknown_scale"
    if scale_label == "derived":
        return False, "derived_scale"
    if scale_label != "production":
        return False, "scale_mismatch"
    if bool(_value(epoch, "require_production_scale", True)) and not bool(
        _value(event, "scale_satisfied")
    ):
        return False, "scale_unsatisfied"
    if bool(_value(epoch, "require_production_claim", True)) and not bool(
        _value(event, "production_claim")
    ):
        return False, "production_claim_missing"
    declared = int(_value(event, "comparable_declared_count", 0) or 0)
    executed = int(_value(event, "comparable_executed", 0) or 0)
    required_comparable = int(_value(epoch, "required_comparable_count", 0) or 0)
    if declared < required_comparable:
        return False, "comparable_below_requirement"
    if executed != declared:
        return False, "comparable_incomplete"
    mode = _value(event, "mode")
    if mode in {"hybrid", "lexical-first"} and int(
        _value(event, "degraded_queries", 0) or 0
    ) != 0:
        return False, "degraded_queries"
    if _value(event, "build_id") != _value(epoch, "steady_state_build_id"):
        return False, "build_mismatch"
    return True, None


def exclusion_category(reason: str | None) -> str:
    if reason is None:
        return "eligible"
    if reason == "build_mismatch":
        return "build_mismatch"
    if reason in {"synthetic_scale"}:
        return "synthetic"
    if reason in {"golden_status_seed", "golden_status_excluded", "golden_status_below_required"}:
        return "golden_status"
    if reason in {
        "unknown_scale",
        "derived_scale",
        "scale_mismatch",
        "scale_unsatisfied",
        "production_claim_missing",
    }:
        return "scale_mismatch"
    if reason == "gate_not_pass":
        return "fail"
    return "excluded"


def _legacy_record_as_event(record: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a legacy dual-run ledger row to event-like shadow fields."""

    scale = record.get("scale")
    scale = scale if isinstance(scale, Mapping) else {}
    index = record.get("index")
    index = index if isinstance(index, Mapping) else {}
    return {
        "event_type": record.get("event_type", "evaluation"),
        "epoch_id": record.get("epoch_id"),
        "ts": record.get("timestamp", record.get("ts")),
        "timestamp": record.get("timestamp", record.get("ts")),
        "gate_status": record.get("gate_status"),
        "golden_id": record.get("golden_id"),
        "golden_status": record.get("golden_status"),
        "mode": record.get("mode"),
        "route_policy": record.get("route_policy"),
        "scale_label": record.get("scale_label", scale.get("label")),
        "scale_satisfied": record.get(
            "scale_satisfied",
            scale.get("scale_satisfied", record.get("scale_satisfied")),
        ),
        "production_claim": record.get(
            "production_claim",
            scale.get("production_claim", record.get("production_claim")),
        ),
        "comparable_declared_count": record.get(
            "comparable_declared_count",
            record.get(
                "comparable_executed",
                scale.get("comparable_declared_count"),
            ),
        ),
        "comparable_executed": record.get(
            "comparable_executed",
            scale.get("comparable_executed"),
        ),
        "queries_executed": record.get(
            "queries_executed",
            scale.get("queries_executed"),
        ),
        "degraded_queries": record.get("degraded_queries"),
        "build_id": record.get("build_id", index.get("build_id")),
    }


def _legacy_shadow_eligibility(record: Mapping[str, Any]) -> tuple[bool, str | None]:
    """Legacy ledger eligibility with the shared rules that apply to old rows.

    Pre-telemetry rows often omit current fields (mode, route policy, golden
    status, comparable declarations).  They remain valid historical evidence
    for rollback only, while any field they do carry must satisfy the shared
    gate, golden-status, and scale rules.
    """

    event = _legacy_record_as_event(record)
    if event.get("gate_status") != "PASS":
        return False, "gate_not_pass"
    golden_status = event.get("golden_status")
    if "golden_status" in record or golden_status is not None:
        if golden_status == "SEED":
            return False, "golden_status_seed"
        if golden_status not in ELIGIBLE_GOLDEN_STATUSES:
            return False, "golden_status_excluded"
    label = event.get("scale_label")
    if label == "synthetic":
        return False, "synthetic_scale"
    if label not in {"derived", "production"}:
        return False, "unknown_scale"
    if not bool(event.get("scale_satisfied")):
        return False, "scale_unsatisfied"
    return True, None


def shadow_eligibility(
    record: Mapping[str, Any],
    epoch: Mapping[str, Any] | None = None,
    *,
    legacy: bool = False,
) -> tuple[bool, str | None]:
    """Shared shadow eligibility for legacy ledgers and telemetry events.

    ``legacy=True`` normalizes a pre-telemetry dual-run ledger row and applies
    the compatibility rules used by the old ledger.  The default telemetry
    path applies the full epoch rules, including golden status, production
    scale with production claim, comparable completeness, degradation, and
    steady-state build match.
    """

    if legacy:
        if not isinstance(record, Mapping):
            return False, "invalid_record"
        return _legacy_shadow_eligibility(record)
    if not isinstance(record, Mapping) or not isinstance(epoch, Mapping):
        return False, "invalid_record"
    return evaluate_soak_eligibility(record, epoch)


__all__ = [
    "ELIGIBLE_GOLDEN_STATUSES",
    "GOLDEN_STATUS_RANK",
    "evaluate_soak_eligibility",
    "exclusion_category",
    "shadow_eligibility",
]
