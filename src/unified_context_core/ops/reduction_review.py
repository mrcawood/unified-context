"""Reduction rule-pack loading and content-safe dry-run review helpers.

Reduction stays disabled by default.  The rule packs are data; a dry-run
produces a content-safe plan that an operator reviews before enabling
enforcement.  This module never reads source content from a live host.
"""

from __future__ import annotations

import hashlib
import json
import os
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
        policy_document=raw,
    )


def _validate_live_dry_run(value: str | None) -> str:
    if not isinstance(value, str) or not value or len(value) > 64:
        raise ValueError("live_dry_run must be a bounded non-empty string")
    return value


def run_reduction_dry_run(
    policy_path: str | Path,
    records: Sequence[Mapping[str, object]],
    *,
    max_reason_samples: int = 0,
    operator_review: str = PENDING_OPERATOR_REVIEW,
    synthetic_only: bool = False,
    live_dry_run: str | None = None,
) -> dict[str, object]:
    """Run a content-safe dry-run plan for a rule pack against records."""

    policy = load_reduction_rule_pack(policy_path)
    if operator_review not in {PENDING_OPERATOR_REVIEW, REVIEWED}:
        raise ValueError("operator_review must be PENDING_OPERATOR_REVIEW or REVIEWED")
    if not isinstance(synthetic_only, bool):
        raise ValueError("synthetic_only must be boolean")
    resolved_live = (
        _validate_live_dry_run(live_dry_run)
        if live_dry_run is not None
        else ("NOT_RUN" if synthetic_only else "RUN")
    )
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
    plan_payload = dict(payload)
    plan_payload.pop("enabled", None)
    plan_payload["configured_enabled"] = False
    plan_payload["plan_enabled"] = True
    plan_payload["operator_gate_required"] = True
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": REVIEW_KIND,
        "policy_id": descriptor.policy_id,
        "policy_version": descriptor.version,
        "policy_fingerprint": descriptor.fingerprint,
        "configured_enabled": False,
        "plan_enabled": True,
        "dry_run": True,
        "enforced": False,
        "operator_gate_required": True,
        "operator_review": operator_review,
        "enable_allowed": operator_review == REVIEWED,
        "synthetic_only": synthetic_only,
        "live_dry_run": resolved_live,
        "content_safe": True,
        "plan": plan_payload,
    }


def record_reduction_review(
    report: Mapping[str, object],
    output_path: str | Path,
    *,
    operator: str,
    operator_review: str,
    note: str = "",
    timestamp: str | None = None,
    synthetic_only: bool | None = None,
    live_dry_run: str | None = None,
) -> dict[str, object]:
    """Persist a content-safe operator review decision for a dry-run report.

    Recording a review is metadata only; it never enables reduction or mutates
    a live config/index.  Input provenance (synthetic vs live dry-run) is
    carried from the report and can be overridden by an explicit flag; it is
    never hardcoded to synthetic.
    """

    if report.get("kind") != REVIEW_KIND:
        raise ValueError("report is not a reduction dry-run review")
    if operator_review not in {PENDING_OPERATOR_REVIEW, REVIEWED}:
        raise ValueError("operator_review must be PENDING_OPERATOR_REVIEW or REVIEWED")
    if not isinstance(operator, str) or not operator.strip():
        raise ValueError("operator is required")
    if not isinstance(note, str) or len(note) > 512:
        raise ValueError("note must be a bounded string")
    if synthetic_only is not None and not isinstance(synthetic_only, bool):
        raise ValueError("synthetic_only must be boolean or null")
    if operator_review == REVIEWED and not report.get("content_safe"):
        raise ValueError("reviewed report must be content-safe")
    report_synthetic = report.get("synthetic_only")
    report_live = report.get("live_dry_run")
    if synthetic_only is not None:
        resolved_synthetic = synthetic_only
    elif isinstance(report_synthetic, bool):
        resolved_synthetic = report_synthetic
    elif isinstance(report_live, str) and report_live:
        resolved_synthetic = report_live == "NOT_RUN"
    else:
        resolved_synthetic = False
    if live_dry_run is not None:
        resolved_live = _validate_live_dry_run(live_dry_run)
    elif isinstance(report_live, str) and report_live:
        resolved_live = _validate_live_dry_run(report_live)
    else:
        resolved_live = "NOT_RUN" if resolved_synthetic else "RUN"
    plan = report.get("plan")
    counts: dict[str, object] = {}
    if isinstance(plan, Mapping):
        counts = {
            "total_records": plan.get("total_records"),
            "eligible_records": plan.get("eligible_records"),
            "excluded_records": plan.get("excluded_records"),
            "reason_counts": plan.get("reason_counts"),
        }
    assert_content_safe_plan(
        {key: value for key, value in counts.items() if value is not None}
    )
    artifact: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "kind": "reduction-review-record",
        "policy_id": report.get("policy_id"),
        "policy_version": report.get("policy_version"),
        "policy_fingerprint": report.get("policy_fingerprint"),
        "operator": operator.strip(),
        "operator_review": operator_review,
        "note": note,
        "recorded_at": timestamp or __import__("datetime").datetime.now(
            __import__("datetime").timezone.utc
        ).replace(microsecond=0).isoformat(),
        "counts": counts,
        "synthetic_only": resolved_synthetic,
        "live_dry_run": resolved_live,
    }
    target = Path(output_path)
    if target.is_symlink():
        raise ValueError("review output must not be a symlink")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    with open(temp, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(artifact, sort_keys=True, indent=2) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(temp, 0o600)
    os.replace(temp, target)
    return artifact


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
    "record_reduction_review",
    "rule_pack_metadata",
    "run_reduction_dry_run",
]
