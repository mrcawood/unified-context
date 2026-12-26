"""Reduction rule-pack loading and content-safe dry-run review helpers.

Reduction stays disabled by default.  The rule packs are data; a dry-run
produces a content-safe plan that an operator reviews before enabling
enforcement.  This module never reads source content from a live host.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Mapping, Sequence

from ..errors import CoreError, ErrorCode
from ..policy.reduction import (
    JsonRuleReductionPolicy,
    apply_reduction,
    assert_content_safe_plan,
)

KIND = "reduction-rules"
REVIEW_KIND = "reduction-dry-run-review"
SCHEMA_VERSION = "1.0.0"
PENDING_OPERATOR_REVIEW = "PENDING_OPERATOR_REVIEW"
REVIEWED = "REVIEWED"


def _error(message: str, field_name: str, reason: str = "REDUCTION_POLICY_INVALID") -> CoreError:
    return CoreError(
        ErrorCode.POLICY_VIOLATION,
        message,
        field_name=field_name,
        reason=reason,
    )


def load_reduction_rule_pack(path: str | Path) -> JsonRuleReductionPolicy:
    """Load a reduction rule pack JSON document as ``JsonRuleReductionPolicy``."""

    target = Path(path)
    if not target.is_file() or target.is_symlink():
        raise _error("reduction rule pack must be a regular file", "reduction.policy", "REDUCTION_POLICY_UNAVAILABLE")
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _error("reduction rule pack is not valid JSON", "reduction.policy") from exc
    if not isinstance(raw, Mapping):
        raise _error("reduction rule pack must be an object", "reduction.policy")
    if raw.get("kind") != KIND:
        raise _error("document is not a reduction rule pack", "reduction.policy.kind")
    rules = raw.get("rules")
    if not isinstance(rules, list) or not rules:
        raise _error("reduction rule pack must define rules", "reduction.policy.rules")
    for index, rule in enumerate(rules):
        if not isinstance(rule, Mapping):
            raise _error("reduction rule must be an object", f"reduction.policy.rules[{index}]")
        for required in ("artifact_class", "content_class", "risk_class", "reasons"):
            if required not in rule:
                raise _error(
                    "reduction rule is missing a class field",
                    f"reduction.policy.rules[{index}].{required}",
                )
    return JsonRuleReductionPolicy(
        policy_id=str(raw.get("policy_id", "reduction-local")),
        version=str(raw.get("version", "1.0.0")),
        rules=tuple(rules),
        default_eligible=bool(raw.get("default_eligible", True)),
        default_artifact_class=str(raw.get("default_artifact_class", "unspecified")),
        default_content_class=str(raw.get("default_content_class", "unspecified")),
        default_risk_class=str(raw.get("default_risk_class", "unspecified")),
        default_reasons=tuple(raw.get("default_reasons", ())),
    )


def run_reduction_dry_run(
    policy_path: str | Path,
    records: Sequence[Mapping[str, object]],
    *,
    max_reason_samples: int = 0,
    operator_review: str = PENDING_OPERATOR_REVIEW,
) -> dict[str, object]:
    """Run a content-safe dry-run plan for a rule pack against records."""

    policy = load_reduction_rule_pack(policy_path)
    if operator_review not in {PENDING_OPERATOR_REVIEW, REVIEWED}:
        raise ValueError("operator_review must be PENDING_OPERATOR_REVIEW or REVIEWED")
    _kept, plan = apply_reduction(
        tuple(records),
        policy,
        enabled=True,
        dry_run=True,
        operator_authorized=False,
        max_reason_samples=max_reason_samples,
    )
    payload = plan.to_dict()
    assert_content_safe_plan(payload)
    descriptor = policy.describe()
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": REVIEW_KIND,
        "policy_id": descriptor.policy_id,
        "policy_version": descriptor.version,
        "policy_fingerprint": descriptor.fingerprint,
        "enabled": True,
        "dry_run": True,
        "enforced": False,
        "operator_gate_required": True,
        "operator_review": operator_review,
        "enable_allowed": operator_review == REVIEWED,
        "content_safe": True,
        "plan": payload,
    }


def rule_pack_metadata(path: str | Path) -> dict[str, object]:
    """Return content-safe metadata and fingerprint for a rule pack."""

    target = Path(path)
    policy = load_reduction_rule_pack(target)
    raw = json.loads(target.read_text(encoding="utf-8"))
    descriptor = policy.describe()
    return {
        "policy_id": descriptor.policy_id,
        "version": descriptor.version,
        "fingerprint": descriptor.fingerprint,
        "source": raw.get("source"),
        "realm": raw.get("realm"),
        "rule_count": len(policy.rules),
        "file_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
    }


__all__ = [
    "KIND",
    "PENDING_OPERATOR_REVIEW",
    "REVIEWED",
    "REVIEW_KIND",
    "SCHEMA_VERSION",
    "load_reduction_rule_pack",
    "rule_pack_metadata",
    "run_reduction_dry_run",
]
