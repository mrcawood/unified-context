"""Optional authority/epistemic annotation policy.

Authority is disabled by default.  Ranking weights are bounded finite values
in ``[0.0, 10.0]`` and the final multiplied score is validated.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import math
from typing import Mapping

from ..errors import CoreError, ErrorCode
from ..models import AuthorityAnnotation
from .base import PolicyDescriptor


def _policy_violation(message: str, field_name: str = "authority") -> CoreError:
    return CoreError(
        ErrorCode.POLICY_VIOLATION,
        message,
        field_name=field_name,
        reason="AUTHORITY_POLICY_INVALID",
    )


def make_authority_annotation(
    *,
    authority_tier: str | None = None,
    epistemic_status: str | None = None,
    warning_code: str | None = None,
    ranking_weight: float = 1.0,
    presentation_label: str | None = None,
) -> AuthorityAnnotation:
    try:
        return AuthorityAnnotation(
            authority_tier=authority_tier,
            epistemic_status=epistemic_status,
            warning_code=warning_code,
            ranking_weight=ranking_weight,
            presentation_label=presentation_label,
        )
    except (TypeError, ValueError) as exc:
        raise _policy_violation(str(exc), "authority.ranking_weight") from exc


def validate_ranking_weight(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _policy_violation("authority ranking weight must be a number")
    weight = float(value)
    if not math.isfinite(weight) or not 0.0 <= weight <= 10.0:
        raise _policy_violation(
            "authority ranking weight must be finite and in [0.0, 10.0]"
        )
    return weight


def apply_authority_weight(
    score: float,
    annotation: AuthorityAnnotation | None,
    *,
    enabled: bool = True,
) -> float:
    if not enabled or annotation is None:
        return score
    weight = validate_ranking_weight(annotation.ranking_weight)
    result = float(score) * weight
    if not math.isfinite(result):
        raise _policy_violation("authority produced a non-finite final score")
    return result


def ensure_finite_score(score: float) -> float:
    result = float(score)
    if not math.isfinite(result):
        raise _policy_violation("ranking produced a non-finite final score")
    return result


@dataclass(frozen=True)
class AuthorityContext:
    silo: str
    source_instance: str
    source_kind: str


@dataclass(frozen=True)
class DisabledAuthorityPolicy:
    policy_id: str = "authority-disabled"

    def describe(self) -> PolicyDescriptor:
        digest = hashlib.sha256(self.policy_id.encode()).hexdigest()
        return PolicyDescriptor(
            policy_id=self.policy_id,
            version="1.0.0",
            schema_version="1.0.0",
            fingerprint=digest,
            parser_version="1.0.0",
            redactor_version="1.0.0",
            denylist_fingerprint=hashlib.sha256(b"").hexdigest(),
        )

    def annotate(
        self, record: Mapping[str, object], context: AuthorityContext
    ) -> AuthorityAnnotation:
        return AuthorityAnnotation()


@dataclass(frozen=True)
class StaticAuthorityPolicy:
    policy_id: str
    version: str = "1.0.0"
    annotations: Mapping[str, AuthorityAnnotation] = field(default_factory=dict)
    default: AuthorityAnnotation = field(default_factory=AuthorityAnnotation)

    def describe(self) -> PolicyDescriptor:
        payload = {
            "policy_id": self.policy_id,
            "version": self.version,
            "annotations": {
                key: value.to_dict() for key, value in self.annotations.items()
            },
            "default": self.default.to_dict(),
        }
        digest = hashlib.sha256(
            __import__("json").dumps(payload, sort_keys=True).encode()
        ).hexdigest()
        return PolicyDescriptor(
            policy_id=self.policy_id,
            version=self.version,
            schema_version="1.0.0",
            fingerprint=digest,
            parser_version="1.0.0",
            redactor_version="1.0.0",
            denylist_fingerprint=hashlib.sha256(b"").hexdigest(),
        )

    def annotate(
        self, record: Mapping[str, object], context: AuthorityContext
    ) -> AuthorityAnnotation:
        uri = record.get("uri")
        return self.annotations.get(str(uri), self.default)


__all__ = [
    "AuthorityContext",
    "DisabledAuthorityPolicy",
    "StaticAuthorityPolicy",
    "apply_authority_weight",
    "ensure_finite_score",
    "make_authority_annotation",
    "validate_ranking_weight",
]
