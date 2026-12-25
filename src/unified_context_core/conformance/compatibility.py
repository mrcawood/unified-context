"""Frozen compatibility capture diffing for WP-04.

The WP-00 baseline is raw Dell-local evidence.  This module never rewrites
either input.  It compares the captured behavior surface, requires every
observed difference to be covered by the reviewed classification ledger,
and redacts configured roots from every excerpt it emits.
"""

from __future__ import annotations

from collections import Counter
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Mapping

from ..errors import CoreError, ErrorCode

CLASSIFICATIONS = frozenset(
    {"IDENTITY", "FRESHNESS_TRUTHFULNESS", "SECURITY", "BUG_FIX", "OPTIMIZATION"}
)
REDACTION_PLACEHOLDER = "<redacted-root>"
ABSOLUTE_PATH_PLACEHOLDER = "<redacted-path>"
DIFF_CONTRACT = "compatibility-diff-v1"
_ABSOLUTE_PATH = re.compile(
    r"(?<![A-Za-z0-9_.-])/(?:home|tmp|mnt|Users|var|etc|opt|root)"
    r"(?:/[^\s'\"`\\]*)?"
)


def _fail(message: str, *, reason: str, field_name: str | None = None) -> None:
    raise CoreError(
        ErrorCode.POLICY_VIOLATION,
        message,
        field_name=field_name,
        reason=reason,
    )


def _load_json(path: str | Path) -> Any:
    try:
        return json.loads(Path(path).read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise CoreError(
            ErrorCode.INVALID_ARGUMENT,
            "compatibility input is not readable JSON",
            field_name=str(path),
            reason="COMPATIBILITY_INPUT_INVALID",
        ) from exc


def _configured_roots(*envelopes: Mapping[str, Any]) -> tuple[str, ...]:
    roots: set[str] = set()
    for envelope in envelopes:
        configured = envelope.get("configured_roots", {})
        if isinstance(configured, Mapping):
            values = list(configured.values())
        elif isinstance(configured, list):
            values = configured
        else:
            values = []
        for value in values:
            if isinstance(value, str):
                roots.add(value)
            elif isinstance(value, (list, tuple)):
                roots.update(item for item in value if isinstance(item, str))
        workstream_root = envelope.get("workstream_root")
        if isinstance(workstream_root, str):
            roots.add(workstream_root)
    return tuple(sorted(roots, key=lambda item: (-len(item), item)))


def _redact(value: Any, roots: tuple[str, ...]) -> tuple[Any, int, int]:
    if isinstance(value, str):
        count = 0
        result = value
        for root in roots:
            if not root:
                continue
            occurrences = result.count(root)
            if occurrences:
                result = result.replace(root, REDACTION_PLACEHOLDER)
                count += occurrences
        result, absolute_count = _ABSOLUTE_PATH.subn(
            ABSOLUTE_PATH_PLACEHOLDER, result
        )
        return result, count, absolute_count
    if isinstance(value, list):
        output = []
        count = 0
        absolute_count = 0
        for item in value:
            redacted, child_count, child_absolute = _redact(item, roots)
            output.append(redacted)
            count += child_count
            absolute_count += child_absolute
        return output, count, absolute_count
    if isinstance(value, tuple):
        redacted, count, absolute_count = _redact(list(value), roots)
        return tuple(redacted), count, absolute_count
    if isinstance(value, Mapping):
        output = {}
        count = 0
        absolute_count = 0
        for key, item in value.items():
            redacted, child_count, child_absolute = _redact(item, roots)
            output[str(key)] = redacted
            count += child_count
            absolute_count += child_absolute
        return output, count, absolute_count
    return value, 0, 0


def _normalize_entry(raw: Mapping[str, Any], *, index: int) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        _fail(
            "classification ledger entry must be an object",
            reason="CLASSIFICATION_LEDGER_INVALID",
            field_name=f"entries[{index}]",
        )
    key = raw.get("diff_key", raw.get("key"))
    classification = raw.get("classification")
    if not isinstance(key, str) or not key.startswith("captures."):
        _fail(
            "classification ledger entry has an invalid diff key",
            reason="CLASSIFICATION_LEDGER_INVALID",
            field_name=f"entries[{index}].diff_key",
        )
    if classification not in CLASSIFICATIONS:
        _fail(
            "classification ledger entry has an invalid classification",
            reason="CLASSIFICATION_LEDGER_INVALID",
            field_name=f"entries[{index}].classification",
        )
    entry = {
        "diff_key": key,
        "classification": str(classification),
        "evidence": str(raw.get("evidence") or raw.get("rationale") or "reviewed classification ledger"),
        "rationale": str(raw.get("rationale") or ""),
        "optimization_id": raw.get("optimization_id"),
        "target_metric": raw.get("target_metric"),
        "expected_direction": raw.get("expected_direction"),
        "metric_status": raw.get("metric_status"),
        "expected_candidate": raw.get("expected_candidate"),
    }
    if classification == "OPTIMIZATION":
        if not isinstance(entry["optimization_id"], str) or not entry["optimization_id"]:
            _fail(
                "OPTIMIZATION entry is missing optimization_id",
                reason="OPTIMIZATION_LEDGER_INCOMPLETE",
                field_name=f"entries[{index}].optimization_id",
            )
        if not isinstance(entry["target_metric"], str) or not entry["target_metric"]:
            _fail(
                "OPTIMIZATION entry is missing target_metric",
                reason="OPTIMIZATION_LEDGER_INCOMPLETE",
                field_name=f"entries[{index}].target_metric",
            )
        if entry["expected_direction"] not in {"increase", "decrease"}:
            _fail(
                "OPTIMIZATION entry has an invalid expected_direction",
                reason="OPTIMIZATION_LEDGER_INCOMPLETE",
                field_name=f"entries[{index}].expected_direction",
            )
        if entry["metric_status"] != "PENDING_WP11":
            _fail(
                "OPTIMIZATION entry must be PENDING_WP11 at WP-04",
                reason="OPTIMIZATION_LEDGER_INCOMPLETE",
                field_name=f"entries[{index}].metric_status",
            )
    elif any(
        entry[name] is not None
        for name in ("optimization_id", "target_metric", "expected_direction", "metric_status")
    ):
        _fail(
            "only OPTIMIZATION entries may carry optimization metadata",
            reason="CLASSIFICATION_LEDGER_INVALID",
            field_name=f"entries[{index}]",
        )
    return entry


def load_classification_ledger(path: str | Path) -> dict[str, dict[str, Any]]:
    raw = _load_json(path)
    if isinstance(raw, list):
        entries = raw
        profile = None
    elif isinstance(raw, Mapping):
        profile = raw.get("profile")
        entries = raw.get("entries", raw.get("classifications"))
        if entries is None and all(
            isinstance(value, Mapping) for value in raw.values()
        ):
            # Also accept a mapping of diff key -> classification object.
            entries = [
                {"diff_key": key, **dict(value)}
                for key, value in raw.items()
                if isinstance(value, Mapping)
            ]
    else:
        entries = None
        profile = None
    if not isinstance(entries, list):
        _fail(
            "classification ledger must contain an entries array",
            reason="CLASSIFICATION_LEDGER_INVALID",
            field_name="entries",
        )
    normalized: dict[str, dict[str, Any]] = {}
    optimization_ids: set[str] = set()
    for index, raw_entry in enumerate(entries):
        entry = _normalize_entry(raw_entry, index=index)
        key = entry["diff_key"]
        if key in normalized:
            _fail(
                "classification ledger contains a duplicate diff key",
                reason="CLASSIFICATION_DUPLICATE_KEY",
                field_name=key,
            )
        optimization_id = entry.get("optimization_id")
        if isinstance(optimization_id, str):
            if optimization_id in optimization_ids:
                _fail(
                    "classification ledger contains a duplicate optimization_id",
                    reason="OPTIMIZATION_DUPLICATE_ID",
                    field_name=optimization_id,
                )
            optimization_ids.add(optimization_id)
        normalized[key] = entry
    return {"profile": profile, "entries": normalized}


def _capture_values(envelope: Mapping[str, Any]) -> dict[str, Any]:
    captures = envelope.get("captures")
    if not isinstance(captures, Mapping):
        _fail(
            "capture envelope is missing its captures object",
            reason="CAPTURE_ENVELOPE_INVALID",
            field_name="captures",
        )
    return {str(key): value for key, value in captures.items()}


def _flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, child in value.items():
            child_prefix = f"{prefix}.{key}" if prefix else str(key)
            result.update(_flatten(child, child_prefix))
        return result
    if isinstance(value, (list, tuple)):
        result = {}
        for index, child in enumerate(value):
            child_prefix = f"{prefix}[{index}]"
            result.update(_flatten(child, child_prefix))
        return result
    return {prefix: value}


def _json_sha256(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_compatibility_diff(
    *,
    baseline_path: str | Path,
    candidate_path: str | Path,
    classification_path: str | Path,
    profile: str,
) -> dict[str, Any]:
    baseline = _load_json(baseline_path)
    candidate = _load_json(candidate_path)
    if not isinstance(baseline, Mapping) or not isinstance(candidate, Mapping):
        _fail(
            "capture envelopes must be JSON objects",
            reason="CAPTURE_ENVELOPE_INVALID",
        )
    ledger = load_classification_ledger(classification_path)
    if ledger.get("profile") not in {None, profile}:
        _fail(
            "classification ledger profile does not match the requested profile",
            reason="CLASSIFICATION_PROFILE_MISMATCH",
            field_name="profile",
        )
    baseline_captures = _capture_values(baseline)
    candidate_captures = _capture_values(candidate)
    known_keys = {f"captures.{key}" for key in set(baseline_captures) | set(candidate_captures)}
    unknown_ledger_keys = sorted(set(ledger["entries"]) - known_keys)
    if unknown_ledger_keys:
        _fail(
            "classification ledger contains a key absent from both captures",
            reason="CLASSIFICATION_UNKNOWN_KEY",
            field_name=",".join(unknown_ledger_keys),
        )

    roots = _configured_roots(baseline, candidate)
    redaction_count = 0
    absolute_path_count = 0
    diffs: list[dict[str, Any]] = []
    unexplained = 0
    observed_keys: set[str] = set()
    for field in sorted(set(baseline_captures) | set(candidate_captures)):
        before = baseline_captures.get(field)
        after = candidate_captures.get(field)
        if before == after:
            continue
        key = f"captures.{field}"
        observed_keys.add(key)
        entry = ledger["entries"].get(key)
        if entry is None:
            unexplained += 1
            continue
        redacted_before, before_count, before_absolute = _redact(before, roots)
        redacted_after, after_count, after_absolute = _redact(after, roots)
        redaction_count += before_count + after_count
        absolute_path_count += before_absolute + after_absolute
        expected_candidate = entry.get("expected_candidate")
        if expected_candidate is not None and after != expected_candidate:
            _fail(
                "candidate value does not match the reviewed expected value",
                reason="COMPATIBILITY_EXPECTED_VALUE_MISMATCH",
                field_name=key,
            )
        diff: dict[str, Any] = {
            "key": key,
            "field": field,
            "classification": entry["classification"],
            "baseline": redacted_before,
            "candidate": redacted_after,
            "evidence": entry["evidence"] or "reviewed classification ledger",
        }
        if entry.get("rationale"):
            diff["rationale"] = entry["rationale"]
        if entry["classification"] == "OPTIMIZATION":
            diff.update(
                {
                    "optimization_id": entry["optimization_id"],
                    "target_metric": entry["target_metric"],
                    "expected_direction": entry["expected_direction"],
                    "metric_status": "PENDING_WP11",
                }
            )
        diffs.append(diff)

    if unexplained:
        _fail(
            "one or more compatibility diffs are not classified",
            reason="COMPATIBILITY_UNCLASSIFIED_DIFF",
            field_name=str(unexplained),
        )

    # The workstream miss is the reviewed SEC-12 boundary change.  It must be
    # present as exactly one SECURITY diff with the sanitized §10.3 value.
    workstream_diffs = [
        item for item in diffs
        if item["field"] == "workstream_miss" and item["classification"] == "SECURITY"
    ]
    if len(workstream_diffs) != 1:
        _fail(
            "expected workstream_miss SECURITY diff is missing or duplicated",
            reason="WORKSTREAM_MISS_SECURITY_DIFF",
            field_name="workstream_miss",
        )
    miss_name = candidate.get("workstream_miss_name")
    if not isinstance(miss_name, str):
        miss_name = baseline.get("workstream_miss_name")
    if not isinstance(miss_name, str):
        # The manifest name is synthetic and is also recoverable from the raw
        # baseline only for this validation; it is never emitted.
        raw = baseline_captures.get("workstream_miss")
        if isinstance(raw, str) and raw.startswith("Error: Workstream '"):
            miss_name = raw.split("'", 2)[1]
    expected_miss = f"Error: Workstream '{miss_name}' not found" if miss_name else None
    if expected_miss is None or candidate_captures.get("workstream_miss") != expected_miss:
        _fail(
            "candidate workstream miss is not the sanitized §10.3 value",
            reason="WORKSTREAM_MISS_SECURITY_DIFF",
            field_name="workstream_miss",
        )
    if workstream_diffs[0]["candidate"] != expected_miss:
        _fail(
            "workstream_miss diff candidate is not sanitized",
            reason="WORKSTREAM_MISS_SECURITY_DIFF",
            field_name="workstream_miss",
        )

    classifications = Counter(item["classification"] for item in diffs)
    report = {
        "contract": DIFF_CONTRACT,
        "profile": profile,
        "baseline": {
            "implementation": baseline.get("implementation"),
            "fixture_manifest_sha256": baseline.get("fixture_manifest_sha256"),
            "runtime": baseline.get("runtime"),
        },
        "candidate": {
            "implementation": candidate.get("implementation"),
            "fixture_manifest_sha256": candidate.get("fixture_manifest_sha256"),
            "runtime": candidate.get("runtime"),
        },
        "diffs": diffs,
        "diff_count": len(diffs),
        "unexplained_count": 0,
        "classification_counts": dict(sorted(classifications.items())),
        "redaction": {
            "placeholder": REDACTION_PLACEHOLDER,
            "absolute_path_placeholder": ABSOLUTE_PATH_PLACEHOLDER,
            "configured_root_count": len(roots),
            "count": redaction_count,
            "replacements": redaction_count,
            "absolute_path_replacements": absolute_path_count,
            "total_replacements": redaction_count + absolute_path_count,
        },
        "status": "PASS",
    }
    # Defense in depth: no configured root may appear anywhere in the report.
    for root in roots:
        for value in _flatten(report).values():
            if isinstance(value, str) and root and root in value:
                _fail(
                    "configured root escaped compatibility redaction",
                    reason="COMPATIBILITY_REDACTION_FAILED",
                    field_name="redaction",
                )
    return report


__all__ = [
    "ABSOLUTE_PATH_PLACEHOLDER",
    "CLASSIFICATIONS",
    "DIFF_CONTRACT",
    "REDACTION_PLACEHOLDER",
    "build_compatibility_diff",
    "load_classification_ledger",
]
