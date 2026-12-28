"""Optional reduction/eligibility policy SPI.

Reduction is disabled by default.  A dry-run plan is content-safe and an
operator gate is required before enforcement.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import re
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from ..errors import CoreError, ErrorCode
from ..models import ReductionDecision
from .base import PolicyDescriptor

TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
REDUCTION_RULES_KIND = "reduction-rules"
MAX_REASONS = 16
_CONDITION_OPS = frozenset(
    {
        "equals",
        "not_equals",
        "contains_any",
        "contains_all",
        "in",
        "not_in",
        "gte",
        "lte",
        "gt",
        "lt",
        "exists",
        "regex",
        "regex_any",
        "always",
    }
)


def _validate_conditions(rule: Mapping[str, object]) -> None:
    match_mode = rule.get("match", "all")
    if match_mode not in {"all", "any"}:
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "reduction rule match mode must be all or any",
            field_name="reduction.rules.match",
            reason="REDUCTION_METADATA_INVALID",
        )
    conditions = rule.get("conditions", ())
    if not isinstance(conditions, (list, tuple)):
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "reduction rule conditions must be an array",
            field_name="reduction.rules.conditions",
            reason="REDUCTION_METADATA_INVALID",
        )
    for condition in conditions:
        if not isinstance(condition, Mapping):
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "reduction condition must be an object",
                field_name="reduction.rules.conditions",
                reason="REDUCTION_METADATA_INVALID",
            )
        if not isinstance(condition.get("field"), str) or not condition["field"]:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "reduction condition field is invalid",
                field_name="reduction.rules.conditions.field",
                reason="REDUCTION_METADATA_INVALID",
            )
        op = condition.get("op")
        if op not in _CONDITION_OPS:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "reduction condition operator is unsupported",
                field_name="reduction.rules.conditions.op",
                reason="REDUCTION_METADATA_INVALID",
            )
        value = condition.get("value")
        if op in {"contains_any", "contains_all", "in", "not_in", "regex_any"}:
            if not isinstance(value, (list, tuple)) or not all(
                isinstance(item, str) for item in value
            ):
                raise CoreError(
                    ErrorCode.POLICY_VIOLATION,
                    "reduction condition value must be an array of strings",
                    field_name="reduction.rules.conditions.value",
                    reason="REDUCTION_METADATA_INVALID",
                )
            if op == "regex_any":
                for pattern in value:
                    try:
                        re.compile(pattern)
                    except re.error as exc:
                        raise CoreError(
                            ErrorCode.POLICY_VIOLATION,
                            "reduction condition regex is invalid",
                            field_name="reduction.rules.conditions.value",
                            reason="REDUCTION_METADATA_INVALID",
                        ) from exc
        elif op == "regex":
            if not isinstance(value, str):
                raise CoreError(
                    ErrorCode.POLICY_VIOLATION,
                    "reduction condition regex must be a string",
                    field_name="reduction.rules.conditions.value",
                    reason="REDUCTION_METADATA_INVALID",
                )
            try:
                re.compile(value)
            except re.error as exc:
                raise CoreError(
                    ErrorCode.POLICY_VIOLATION,
                    "reduction condition regex is invalid",
                    field_name="reduction.rules.conditions.value",
                    reason="REDUCTION_METADATA_INVALID",
                ) from exc
        elif op in {"gte", "lte", "gt", "lt"}:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise CoreError(
                    ErrorCode.POLICY_VIOLATION,
                    "reduction condition threshold must be numeric",
                    field_name="reduction.rules.conditions.value",
                    reason="REDUCTION_METADATA_INVALID",
                )
        elif isinstance(value, (Mapping, list, tuple)):
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "reduction condition value is invalid",
                field_name="reduction.rules.conditions.value",
                reason="REDUCTION_METADATA_INVALID",
            )


def _condition_matches(record: Mapping[str, object], condition: Mapping[str, object]) -> bool:
    op = str(condition.get("op"))
    field_name = str(condition.get("field"))
    actual = record.get(field_name)
    expected = condition.get("value")
    if op == "always":
        return True
    if op == "exists":
        return (actual is not None) == bool(expected)
    if op == "equals":
        return actual == expected
    if op == "not_equals":
        return actual != expected
    if op == "in":
        return actual in expected  # type: ignore[operator]
    if op == "not_in":
        return actual not in expected  # type: ignore[operator]
    if op in {"contains_any", "contains_all"}:
        if actual is None:
            return False
        text = str(actual)
        if not isinstance(expected, (list, tuple)):
            return False
        lowered = text.lower()
        checks = [str(item).lower() in lowered for item in expected]
        return any(checks) if op == "contains_any" else all(checks)
    if op in {"gte", "lte", "gt", "lt"}:
        if isinstance(actual, bool) or not isinstance(actual, (int, float)):
            return False
        if isinstance(expected, bool) or not isinstance(expected, (int, float)):
            return False
        if op == "gte":
            return actual >= expected
        if op == "lte":
            return actual <= expected
        if op == "gt":
            return actual > expected
        return actual < expected
    if op == "regex":
        if not isinstance(actual, str) or not isinstance(expected, str):
            return False
        return re.search(expected, actual) is not None
    if op == "regex_any":
        if not isinstance(expected, (list, tuple)):
            return False
        texts = [str(actual)] if actual is not None else []
        return any(
            re.search(str(pattern), text) is not None
            for pattern in expected
            for text in texts
        )
    return False


def _rule_matches(rule: Mapping[str, object], record: Mapping[str, object]) -> bool:
    if "conditions" in rule:
        conditions = rule.get("conditions", ())
        if not isinstance(conditions, (list, tuple)) or not conditions:
            return False
        results = [
            _condition_matches(record, condition)
            for condition in conditions
            if isinstance(condition, Mapping)
        ]
        if rule.get("match", "all") == "any":
            return any(results)
        return all(results)
    field_name = str(rule.get("field", "uri"))
    return record.get(field_name) == rule.get("equals")


def _token(value: object, field_name: str) -> str:
    if not isinstance(value, str) or TOKEN_RE.fullmatch(value) is None:
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "reduction metadata must use stable policy tokens",
            field_name=field_name,
            reason="REDUCTION_METADATA_INVALID",
        )
    return value


def validate_reduction_decision(decision: ReductionDecision) -> ReductionDecision:
    _token(decision.artifact_class, "reduction.artifact_class")
    _token(decision.content_class, "reduction.content_class")
    _token(decision.risk_class, "reduction.risk_class")
    if len(decision.reasons) > MAX_REASONS:
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "reduction reason cardinality exceeds 16",
            field_name="reduction.reasons",
            reason="REDUCTION_REASON_LIMIT",
        )
    for reason in decision.reasons:
        _token(reason, "reduction.reasons")
    return decision


@dataclass(frozen=True)
class ReductionContext:
    silo: str
    source_instance: str
    source_kind: str
    dry_run: bool = True


@dataclass(frozen=True)
class DisabledReductionPolicy:
    """No-op reduction policy used when the feature is disabled."""

    policy_id: str = "reduction-disabled"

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

    def decide(
        self, record: Mapping[str, object], context: ReductionContext
    ) -> ReductionDecision:
        return ReductionDecision(
            index_eligible=True,
            artifact_class="unspecified",
            content_class="unspecified",
            risk_class="unspecified",
            reasons=(),
            policy_id=self.policy_id,
            policy_version="1.0.0",
            policy_fingerprint=self.describe().fingerprint,
        )


@dataclass(frozen=True)
class JsonRuleReductionPolicy:
    """Small deterministic rule engine for synthetic policy documents.

    A rule matches when ``record[field] == equals``.  Rules are evaluated in
    order; the first match wins.  Rule values are policy data, not raw record
    content, and are validated before any plan is emitted.
    """

    policy_id: str
    version: str
    rules: tuple[Mapping[str, object], ...] = ()
    default_eligible: bool = True
    default_artifact_class: str = "unspecified"
    default_content_class: str = "unspecified"
    default_risk_class: str = "unspecified"
    default_reasons: tuple[str, ...] = ()
    # Full policy document as loaded (thresholds, risk_patterns, tier/indexing
    # tables, metadata).  The rule engine only evaluates ``rules``/defaults,
    # but the fingerprint commits to every policy field so edits to any
    # configured section change the descriptor fingerprint.
    policy_document: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "rules", tuple(self.rules))
        object.__setattr__(self, "policy_document", dict(self.policy_document))
        _token(self.default_artifact_class, "reduction.artifact_class")
        _token(self.default_content_class, "reduction.content_class")
        _token(self.default_risk_class, "reduction.risk_class")
        if len(self.default_reasons) > MAX_REASONS:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "reduction reason cardinality exceeds 16",
                field_name="reduction.reasons",
                reason="REDUCTION_REASON_LIMIT",
            )
        for reason in self.default_reasons:
            _token(reason, "reduction.reasons")
        for rule in self.rules:
            for key in ("artifact_class", "content_class", "risk_class"):
                _token(rule.get(key), f"reduction.{key}")
            reasons = tuple(rule.get("reasons", ()))  # type: ignore[arg-type]
            if len(reasons) > MAX_REASONS:
                raise CoreError(
                    ErrorCode.POLICY_VIOLATION,
                    "reduction reason cardinality exceeds 16",
                    field_name="reduction.reasons",
                    reason="REDUCTION_REASON_LIMIT",
                )
            for reason in reasons:
                _token(reason, "reduction.reasons")
            _validate_conditions(rule)

    def describe(self) -> PolicyDescriptor:
        payload = {
            "policy_id": self.policy_id,
            "version": self.version,
            "rules": [dict(rule) for rule in self.rules],
            "default_eligible": self.default_eligible,
            "default_artifact_class": self.default_artifact_class,
            "default_content_class": self.default_content_class,
            "default_risk_class": self.default_risk_class,
            "default_reasons": list(self.default_reasons),
            "policy_document": self.policy_document,
        }
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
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

    def decide(
        self, record: Mapping[str, object], context: ReductionContext
    ) -> ReductionDecision:
        for rule in self.rules:
            if _rule_matches(rule, record):
                return validate_reduction_decision(
                    ReductionDecision(
                        index_eligible=bool(rule.get("index_eligible", True)),
                        artifact_class=str(rule.get("artifact_class")),
                        content_class=str(rule.get("content_class")),
                        risk_class=str(rule.get("risk_class")),
                        reasons=tuple(rule.get("reasons", ())),  # type: ignore[arg-type]
                        policy_id=self.policy_id,
                        policy_version=self.version,
                        policy_fingerprint=self.describe().fingerprint,
                    )
                )
        return validate_reduction_decision(
            ReductionDecision(
                index_eligible=self.default_eligible,
                artifact_class=self.default_artifact_class,
                content_class=self.default_content_class,
                risk_class=self.default_risk_class,
                reasons=self.default_reasons,
                policy_id=self.policy_id,
                policy_version=self.version,
                policy_fingerprint=self.describe().fingerprint,
            )
        )


@dataclass(frozen=True)
class ReductionPlan:
    enabled: bool
    dry_run: bool
    operator_gate_required: bool
    enforced: bool
    policy_fingerprint: str | None
    total_records: int
    eligible_records: int
    excluded_records: int
    class_counts: Mapping[str, Mapping[str, int]]
    reason_counts: Mapping[str, int]
    reason_samples: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "enabled": self.enabled,
            "dry_run": self.dry_run,
            "operator_gate_required": self.operator_gate_required,
            "enforced": self.enforced,
            "policy_fingerprint": self.policy_fingerprint,
            "total_records": self.total_records,
            "eligible_records": self.eligible_records,
            "excluded_records": self.excluded_records,
            "class_counts": {
                key: dict(value) for key, value in self.class_counts.items()
            },
            "reason_counts": dict(self.reason_counts),
            "reason_samples": list(self.reason_samples),
        }


def _counts(values: list[str]) -> dict[str, int]:
    result: dict[str, int] = {}
    for value in values:
        result[value] = result.get(value, 0) + 1
    return dict(sorted(result.items()))


def build_reduction_plan(
    decisions: tuple[ReductionDecision, ...] | list[ReductionDecision],
    *,
    enabled: bool,
    dry_run: bool,
    enforced: bool,
    max_reason_samples: int = 0,
) -> ReductionPlan:
    if max_reason_samples < 0 or max_reason_samples > 16:
        raise ValueError("max_reason_samples must be in [0,16]")
    for decision in decisions:
        validate_reduction_decision(decision)
    reasons = [reason for decision in decisions for reason in decision.reasons]
    sample = tuple(sorted(set(reasons))[:max_reason_samples])
    return ReductionPlan(
        enabled=enabled,
        dry_run=dry_run,
        operator_gate_required=not enforced,
        enforced=enforced,
        policy_fingerprint=decisions[0].policy_fingerprint if decisions else None,
        total_records=len(decisions),
        eligible_records=sum(1 for decision in decisions if decision.index_eligible),
        excluded_records=sum(
            1 for decision in decisions if not decision.index_eligible
        ),
        class_counts={
            "artifact_class": _counts(
                [decision.artifact_class for decision in decisions]
            ),
            "content_class": _counts(
                [decision.content_class for decision in decisions]
            ),
            "risk_class": _counts([decision.risk_class for decision in decisions]),
        },
        reason_counts=_counts(reasons),
        reason_samples=sample,
    )


def load_reduction_rule_pack(path: str | Path) -> JsonRuleReductionPolicy:
    """Load a reduction rule pack JSON document as ``JsonRuleReductionPolicy``.

    Fails closed: missing/symlinked files, invalid JSON, non-pack documents,
    malformed rules, and invalid rule metadata all raise ``CoreError``.
    """

    def _invalid(
        message: str,
        field_name: str,
        reason: str = "REDUCTION_POLICY_INVALID",
    ) -> CoreError:
        return CoreError(
            ErrorCode.POLICY_VIOLATION,
            message,
            field_name=field_name,
            reason=reason,
        )

    target = Path(path)
    if not target.is_file() or target.is_symlink():
        raise _invalid(
            "reduction rule pack must be a regular file",
            "reduction.policy",
            "REDUCTION_POLICY_UNAVAILABLE",
        )
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _invalid("reduction rule pack is not valid JSON", "reduction.policy") from exc
    if not isinstance(raw, Mapping):
        raise _invalid("reduction rule pack must be an object", "reduction.policy")
    if raw.get("kind") != REDUCTION_RULES_KIND:
        raise _invalid("document is not a reduction rule pack", "reduction.policy.kind")
    rules = raw.get("rules")
    if not isinstance(rules, list) or not rules:
        raise _invalid("reduction rule pack must define rules", "reduction.policy.rules")
    for index, rule in enumerate(rules):
        if not isinstance(rule, Mapping):
            raise _invalid(
                "reduction rule must be an object", f"reduction.policy.rules[{index}]"
            )
        for required in ("artifact_class", "content_class", "risk_class", "reasons"):
            if required not in rule:
                raise _invalid(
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


def apply_reduction(
    records: tuple[Mapping[str, object], ...] | list[Mapping[str, object]],
    policy: object,
    *,
    enabled: bool,
    dry_run: bool = True,
    operator_authorized: bool = False,
    max_reason_samples: int = 0,
    silo: str = "silo-a",
    source_instance: str = "source",
    source_kind: str = "kb",
) -> tuple[tuple[Mapping[str, object], ...], ReductionPlan]:
    """Apply reduction, enforcing the operator gate before exclusion."""

    if not enabled:
        plan = build_reduction_plan(
            (),
            enabled=False,
            dry_run=dry_run,
            enforced=False,
            max_reason_samples=max_reason_samples,
        )
        return tuple(records), plan
    context = ReductionContext(
        silo=silo,
        source_instance=source_instance,
        source_kind=source_kind,
        dry_run=dry_run,
    )
    decide = getattr(policy, "decide", None)
    if not callable(decide):
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "reduction policy is not callable",
            field_name="reduction",
            reason="REDUCTION_POLICY_INVALID",
        )
    decisions = tuple(decide(record, context) for record in records)
    if not dry_run and not operator_authorized:
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "reduction enforcement requires explicit operator authorization",
            field_name="reduction.dry_run",
            reason="REDUCTION_OPERATOR_GATE_REQUIRED",
        )
    enforced = not dry_run and operator_authorized
    plan = build_reduction_plan(
        decisions,
        enabled=True,
        dry_run=dry_run,
        enforced=enforced,
        max_reason_samples=max_reason_samples,
    )
    if not enforced:
        return tuple(records), plan
    eligible = {
        id(record)
        for record, decision in zip(records, decisions)
        if decision.index_eligible
    }
    return tuple(record for record in records if id(record) in eligible), plan


def assert_content_safe_plan(value: object, key: str | None = None) -> None:
    """Assert plan output contains no content/raw-query fields or bad tokens."""

    if isinstance(value, Mapping):
        for child_key, child in value.items():
            if child_key in {"body", "prompt", "query", "content", "text"}:
                raise AssertionError(f"content-bearing plan field: {child_key}")
            assert_content_safe_plan(child, child_key)
    elif isinstance(value, (list, tuple)):
        if key == "reasons" and len(value) > MAX_REASONS:
            raise AssertionError("more than 16 reasons")
        for child in value:
            assert_content_safe_plan(child, key)
    elif isinstance(value, str) and key in {
        "artifact_class",
        "content_class",
        "risk_class",
        "reasons",
    }:
        if TOKEN_RE.fullmatch(value) is None:
            raise AssertionError(f"invalid reduction token: {key}")


__all__ = [
    "DisabledReductionPolicy",
    "JsonRuleReductionPolicy",
    "MAX_REASONS",
    "ReductionContext",
    "ReductionPlan",
    "TOKEN_RE",
    "apply_reduction",
    "assert_content_safe_plan",
    "build_reduction_plan",
    "load_reduction_rule_pack",
    "REDUCTION_RULES_KIND",
    "validate_reduction_decision",
]
