"""Temporal/status ranking multipliers supplied by policy data."""

from __future__ import annotations

import math

from ..errors import CoreError, ErrorCode
from ..policy.base import RankingPolicy


def multiplier_for(
    temporal: str, status: str, ranking: RankingPolicy
) -> float:
    temporal_value = float(ranking.temporal_multipliers.get(temporal, 1.0))
    status_value = float(ranking.status_multipliers.get(status, 1.0))
    result = temporal_value * status_value
    if not math.isfinite(result):
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "temporal/status multiplier is not finite",
            field_name="ranking",
            reason="NON_FINITE_MULTIPLIER",
        )
    return result


def apply_temporal_status(
    score: float, temporal: str, status: str, ranking: RankingPolicy
) -> float:
    result = float(score) * multiplier_for(temporal, status, ranking)
    if not math.isfinite(result):
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "ranking produced a non-finite score",
            field_name="ranking",
            reason="NON_FINITE_SCORE",
        )
    return result


__all__ = ["apply_temporal_status", "multiplier_for"]