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


def shadow_eligibility(
    event: Mapping[str, Any], epoch: Mapping[str, Any]
) -> tuple[bool, str | None]:
    """Compatibility alias for shared soak eligibility logic."""

    return evaluate_soak_eligibility(event, epoch)


__all__ = [
    "ELIGIBLE_GOLDEN_STATUSES",
    "GOLDEN_STATUS_RANK",
    "evaluate_soak_eligibility",
    "exclusion_category",
    "shadow_eligibility",
]
