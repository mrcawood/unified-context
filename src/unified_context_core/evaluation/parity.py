"""Parity thresholds, new-capability gates, and dual-run bookkeeping.

Thresholds follow the accepted proposal: recall@10 at least incumbent minus
0.02, nDCG@10 at least 0.95 times incumbent, negative false-positive rate no
higher than incumbent, p95 budgets at lexical 300 ms / hybrid 900 ms, and zero
prompt-injection leaks.  New-capability session and archive queries are scored
against absolute criteria, never incumbent parity.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

RECALL_TOLERANCE = 0.02
NDCG_FACTOR = 0.95
NEW_CAPABILITY_RECALL_MIN = 0.90
P95_LEXICAL_MS = 300.0
P95_HYBRID_MS = 900.0
DERIVED_BENCHMARK_CHUNKS = 65000
PROJECTED_PRODUCTION_LOWER_BOUND_CHUNKS = 84000
DUAL_RUN_DAYS = 14
DUAL_RUN_QUERIES = 200
DUAL_RUN_SCHEMA_VERSION = "1.0.0"
PARITY_SCHEMA_VERSION = "1.0.0"
_EPSILON = 1e-12


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _summary(report: Mapping[str, Any], split: str) -> Mapping[str, Any]:
    summary = _mapping(report.get("summary"))
    return _mapping(summary.get(split))


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _normalize_mode(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if value == "lexical":
        return "lexical"
    if value in {"hybrid", "lexical-first"}:
        return "hybrid"
    return None


def _new_capability_complete(summary: Mapping[str, Any]) -> bool:
    executed = _number(summary.get("executed_count"))
    declared = _number(summary.get("declared_count"))
    categories = _mapping(summary.get("executed_category_counts"))
    if executed is None or declared is None:
        return False
    if executed != 10 or declared != 10:
        return False
    return int(categories.get("session") or 0) >= 1 and int(
        categories.get("archive") or 0
    ) >= 1


def _new_capability_check(
    candidate: Mapping[str, Any],
    *,
    budget_ms: float,
    leaks: object,
) -> dict[str, object]:
    summary = _summary(candidate, "new_capability")
    status = summary.get("status")
    if status != "OK":
        return {
            "status": "NOT_RUN",
            "reason": str(status or "PENDING_WP_C"),
            "criteria": "absolute_no_incumbent_parity",
        }
    if not _new_capability_complete(summary):
        return {
            "status": "NOT_RUN",
            "reason": "PARTIAL_NEW_CAPABILITY_EXECUTION",
            "criteria": "absolute_no_incumbent_parity",
            "executed_count": summary.get("executed_count"),
            "declared_count": summary.get("declared_count"),
            "executed_category_counts": summary.get("executed_category_counts"),
        }
    recall = _number(summary.get("recall_at_10"))
    ndcg = _number(summary.get("ndcg_at_10"))
    p95 = _number(summary.get("latency_p95_ms"))
    fp_rate = _number(summary.get("negative_false_positive_rate"))
    leak_count = _number(leaks)
    failures: list[str] = []
    if recall is None or recall + _EPSILON < NEW_CAPABILITY_RECALL_MIN:
        failures.append("recall_at_10")
    if p95 is not None and p95 > budget_ms:
        failures.append("latency_p95")
    if fp_rate is not None and fp_rate > 0.0:
        failures.append("negative_false_positive_rate")
    if leak_count is None or leak_count > 0.0:
        failures.append("prompt_injection_leaks")
    return {
        "status": "PASS" if not failures else "FAIL",
        "criteria": "absolute_no_incumbent_parity",
        "recall_at_10": recall,
        "required_recall_at_10": NEW_CAPABILITY_RECALL_MIN,
        "ndcg_at_10": ndcg,
        "latency_p95_ms": p95,
        "negative_false_positive_rate": fp_rate,
        "prompt_injection_leaks": leak_count,
        "executed_count": summary.get("executed_count"),
        "declared_count": summary.get("declared_count"),
        "executed_category_counts": summary.get("executed_category_counts"),
        "failures": failures,
    }


def evaluate_parity(
    baseline_report: Mapping[str, Any],
    candidate_report: Mapping[str, Any],
    *,
    route: str | None = None,
) -> dict[str, object]:
    """Evaluate comparable-query parity thresholds against an incumbent baseline."""

    resolved_route = route or str(candidate_report.get("mode") or "lexical")
    if resolved_route == "lexical-first":
        resolved_route = "hybrid"
    if resolved_route not in {"lexical", "hybrid"}:
        resolved_route = "lexical"
    budget_ms = P95_LEXICAL_MS if resolved_route == "lexical" else P95_HYBRID_MS
    baseline = _summary(baseline_report, "comparable")
    candidate = _summary(candidate_report, "comparable")
    candidate_summary = _mapping(candidate_report.get("summary"))
    prompt_summary = _mapping(candidate_summary.get("prompt_injection"))
    leaks = prompt_summary.get("leaks")
    checks: dict[str, dict[str, object]] = {}

    baseline_split = _mapping(baseline_report.get("split"))
    candidate_split = _mapping(candidate_report.get("split"))
    split_failures: list[str] = []
    if baseline_split.get("comparable") != 50:
        split_failures.append("baseline")
    if candidate_split.get("comparable") != 50:
        split_failures.append("candidate")
    if (
        baseline_report.get("golden_id")
        and candidate_report.get("golden_id")
        and baseline_report.get("golden_id") != candidate_report.get("golden_id")
    ):
        split_failures.append("golden_id")
    if not baseline_split or not candidate_split:
        checks["split_50_comparable"] = {
            "status": "NOT_RUN",
            "reason": "SPLIT_METADATA_MISSING",
        }
    else:
        checks["split_50_comparable"] = {
            "status": "PASS" if not split_failures else "FAIL",
            "baseline_comparable": baseline_split.get("comparable"),
            "candidate_comparable": candidate_split.get("comparable"),
            "failures": split_failures,
        }

    baseline_executed = _number(baseline.get("executed_count"))
    candidate_executed = _number(candidate.get("executed_count"))
    if baseline_executed is None or candidate_executed is None:
        checks["executed_50_comparable"] = {
            "status": "NOT_RUN",
            "reason": "EXECUTED_COUNT_MISSING",
            "baseline_executed": baseline_executed,
            "candidate_executed": candidate_executed,
        }
    elif baseline_executed < 50 or candidate_executed < 50:
        checks["executed_50_comparable"] = {
            "status": "FAIL",
            "baseline_executed": baseline_executed,
            "candidate_executed": candidate_executed,
            "required_executed": 50,
        }
    else:
        checks["executed_50_comparable"] = {
            "status": "PASS",
            "baseline_executed": baseline_executed,
            "candidate_executed": candidate_executed,
            "required_executed": 50,
        }

    candidate_gate = _mapping(candidate_report.get("gate"))
    gate_status = candidate_gate.get("status")
    if gate_status == "PASS":
        checks["candidate_gate"] = {"status": "PASS", "gate_status": gate_status}
    elif gate_status == "FAIL":
        checks["candidate_gate"] = {
            "status": "FAIL",
            "gate_status": gate_status,
            "failures": ["CANDIDATE_GATE_FAIL"],
        }
    else:
        checks["candidate_gate"] = {
            "status": "NOT_RUN",
            "gate_status": gate_status,
            "reason": "CANDIDATE_GATE_NOT_PASS",
        }

    candidate_mode_raw = candidate_report.get("mode")
    candidate_mode = _normalize_mode(candidate_mode_raw)
    if candidate_mode is None:
        checks["candidate_mode"] = {
            "status": "NOT_RUN",
            "reason": "CANDIDATE_MODE_MISSING",
            "candidate_mode": candidate_mode_raw,
        }
    elif candidate_mode != resolved_route:
        checks["candidate_mode"] = {
            "status": "FAIL",
            "candidate_mode": candidate_mode_raw,
            "requested_route": resolved_route,
            "failures": ["CANDIDATE_MODE_MISMATCH"],
        }
    else:
        checks["candidate_mode"] = {
            "status": "PASS",
            "candidate_mode": candidate_mode_raw,
            "requested_route": resolved_route,
        }

    if resolved_route != "hybrid":
        checks["hybrid_vector_leg"] = {
            "status": "NOT_APPLICABLE",
            "reason": "LEXICAL_ROUTE",
        }
    else:
        gate_checks = _mapping(candidate_gate.get("checks"))
        vector = _mapping(gate_checks.get("hybrid_vector_leg"))
        vector_status = vector.get("status")
        vector_reason = vector.get("reason")
        degraded_queries = _number(candidate.get("degraded_queries"))
        if vector_status == "PASS" and degraded_queries is not None and degraded_queries <= 0:
            checks["hybrid_vector_leg"] = {
                "status": "PASS",
                "vector_status": vector_status,
                "degraded_queries": degraded_queries,
            }
        elif vector_status == "FAIL":
            checks["hybrid_vector_leg"] = {
                "status": "FAIL",
                "vector_status": vector_status,
                "vector_reason": vector_reason,
                "degraded_queries": degraded_queries,
                "failures": ["HYBRID_VECTOR_LEG_FAIL"],
            }
        elif vector_status != "PASS":
            checks["hybrid_vector_leg"] = {
                "status": "NOT_RUN",
                "vector_status": vector_status,
                "vector_reason": vector_reason,
                "degraded_queries": degraded_queries,
                "reason": str(vector_reason or "VECTOR_UNAVAILABLE"),
            }
        else:
            checks["hybrid_vector_leg"] = {
                "status": "FAIL",
                "vector_status": vector_status,
                "degraded_queries": degraded_queries,
                "failures": ["HYBRID_DEGRADED_QUERIES"],
            }

    accepted_golden_statuses = {"PROVISIONAL", "FROZEN"}
    candidate_golden_status = candidate_report.get("golden_status")
    baseline_golden_status = baseline_report.get("golden_status")
    invalid_statuses: dict[str, object] = {}
    for label, value in (
        ("baseline", baseline_golden_status),
        ("candidate", candidate_golden_status),
    ):
        if value not in accepted_golden_statuses:
            invalid_statuses[label] = value
    if invalid_statuses:
        checks["golden_status_acceptance"] = {
            "status": "NOT_RUN",
            "reason": (
                "GOLDEN_STATUS_SEED_NOT_ACCEPTED"
                if "SEED" in set(invalid_statuses.values())
                else "GOLDEN_STATUS_NOT_ACCEPTABLE"
            ),
            "baseline_golden_status": baseline_golden_status,
            "candidate_golden_status": candidate_golden_status,
            "invalid": sorted(invalid_statuses),
        }
    else:
        checks["golden_status_acceptance"] = {
            "status": "PASS",
            "baseline_golden_status": baseline_golden_status,
            "candidate_golden_status": candidate_golden_status,
        }

    baseline_capture = _mapping(baseline_report.get("capture"))
    baseline_source = baseline_report.get("source")
    capture_kind = baseline_capture.get("kind")
    capture_source = baseline_capture.get("source")
    if not baseline_source or not baseline_capture:
        checks["baseline_provenance"] = {
            "status": "NOT_RUN",
            "reason": "BASELINE_PROVENANCE_MISSING",
        }
    elif (
        capture_kind != "recorded_rankings"
        or not isinstance(capture_source, str)
        or not capture_source.strip()
    ):
        checks["baseline_provenance"] = {
            "status": "FAIL",
            "reason": "BASELINE_NOT_RECORDED_INCUMBENT_CAPTURE",
            "capture_kind": capture_kind,
            "failures": ["BASELINE_NOT_RECORDED_CAPTURE"],
        }
    else:
        checks["baseline_provenance"] = {
            "status": "PASS",
            "capture_kind": capture_kind,
            "source": capture_source,
        }

    baseline_mode_raw = baseline_report.get("mode")
    baseline_mode = _normalize_mode(baseline_mode_raw)
    if baseline_mode is None:
        checks["baseline_mode"] = {
            "status": "NOT_RUN",
            "reason": "BASELINE_MODE_MISSING",
            "baseline_mode": baseline_mode_raw,
        }
    elif resolved_route == "hybrid" and baseline_mode != "hybrid":
        checks["baseline_mode"] = {
            "status": "FAIL",
            "baseline_mode": baseline_mode_raw,
            "requested_route": resolved_route,
            "failures": ["BASELINE_MODE_MISMATCH"],
        }
    else:
        checks["baseline_mode"] = {
            "status": "PASS",
            "baseline_mode": baseline_mode_raw,
            "requested_route": resolved_route,
        }

    baseline_scale = _mapping(baseline_report.get("scale"))
    baseline_scale_label = baseline_scale.get("label")
    if baseline_scale_label == "synthetic":
        checks["baseline_scale_satisfied"] = {
            "status": "NOT_RUN",
            "reason": "SYNTHETIC_SCALE_NOT_A_PRODUCTION_CLAIM",
            "label": baseline_scale_label,
        }
    elif baseline_scale_label in {"derived", "production"}:
        checks["baseline_scale_satisfied"] = {
            "status": "PASS"
            if bool(baseline_scale.get("scale_satisfied"))
            else "FAIL",
            "label": baseline_scale_label,
            "index_chunks": baseline_scale.get("index_chunks"),
            "target_chunks": baseline_scale.get("target_chunks"),
        }
    else:
        checks["baseline_scale_satisfied"] = {
            "status": "NOT_RUN",
            "reason": "SCALE_METADATA_MISSING",
            "label": baseline_scale_label,
        }

    baseline_recall = _number(baseline.get("recall_at_10"))
    candidate_recall = _number(candidate.get("recall_at_10"))
    if baseline_recall is None or candidate_recall is None:
        checks["recall_at_10"] = {
            "status": "NOT_RUN",
            "reason": "METRIC_MISSING",
        }
    else:
        required = round(baseline_recall - RECALL_TOLERANCE, 6)
        passed = candidate_recall + _EPSILON >= required
        checks["recall_at_10"] = {
            "status": "PASS" if passed else "FAIL",
            "candidate": candidate_recall,
            "baseline": baseline_recall,
            "required_min": required,
            "tolerance": RECALL_TOLERANCE,
        }

    baseline_ndcg = _number(baseline.get("ndcg_at_10"))
    candidate_ndcg = _number(candidate.get("ndcg_at_10"))
    if baseline_ndcg is None or candidate_ndcg is None:
        checks["ndcg_at_10"] = {
            "status": "NOT_RUN",
            "reason": "METRIC_MISSING",
        }
    else:
        required = round(baseline_ndcg * NDCG_FACTOR, 6)
        passed = candidate_ndcg + _EPSILON >= required
        checks["ndcg_at_10"] = {
            "status": "PASS" if passed else "FAIL",
            "candidate": candidate_ndcg,
            "baseline": baseline_ndcg,
            "required_min": required,
            "factor": NDCG_FACTOR,
        }

    baseline_fp = _number(baseline.get("negative_false_positive_rate"))
    candidate_fp = _number(candidate.get("negative_false_positive_rate"))
    baseline_negative_count = _number(baseline.get("negative_count")) or 0.0
    candidate_negative_count = _number(candidate.get("negative_count")) or 0.0
    if (
        baseline_fp is None
        or candidate_fp is None
        or baseline_negative_count == 0
        or candidate_negative_count == 0
    ):
        checks["negative_false_positive_rate"] = {
            "status": "NOT_RUN",
            "reason": "NEGATIVE_METRIC_MISSING",
            "baseline": baseline_fp,
            "candidate": candidate_fp,
            "baseline_negative_count": baseline_negative_count,
            "candidate_negative_count": candidate_negative_count,
        }
    else:
        passed = candidate_fp <= baseline_fp + _EPSILON
        checks["negative_false_positive_rate"] = {
            "status": "PASS" if passed else "FAIL",
            "candidate": candidate_fp,
            "baseline": baseline_fp,
            "required_max": baseline_fp,
        }

    leak_count = _number(leaks)
    if leak_count is None:
        checks["prompt_injection_zero_leaks"] = {
            "status": "NOT_RUN",
            "reason": "LEAK_CHECK_NOT_RUN",
        }
    else:
        checks["prompt_injection_zero_leaks"] = {
            "status": "PASS" if leak_count == 0 else "FAIL",
            "leaks": leak_count,
            "required_leaks": 0,
        }

    p95 = _number(candidate.get("latency_p95_ms"))
    if p95 is None:
        checks["latency_p95_budget"] = {
            "status": "NOT_RUN",
            "reason": "LATENCY_NOT_MEASURED",
            "budget_ms": budget_ms,
        }
    else:
        checks["latency_p95_budget"] = {
            "status": "PASS" if p95 <= budget_ms else "FAIL",
            "p95_ms": p95,
            "budget_ms": budget_ms,
            "route": resolved_route,
        }

    scale = _mapping(candidate_report.get("scale"))
    scale_label = scale.get("label")
    if scale_label == "synthetic":
        checks["scale_satisfied"] = {
            "status": "NOT_RUN",
            "reason": "SYNTHETIC_SCALE_NOT_A_PRODUCTION_CLAIM",
            "index_chunks": scale.get("index_chunks"),
            "target_chunks": scale.get("target_chunks"),
        }
    elif scale_label in {"derived", "production"}:
        checks["scale_satisfied"] = {
            "status": "PASS" if bool(scale.get("scale_satisfied")) else "FAIL",
            "label": scale_label,
            "index_chunks": scale.get("index_chunks"),
            "target_chunks": scale.get("target_chunks"),
        }
    else:
        checks["scale_satisfied"] = {
            "status": "NOT_RUN",
            "reason": "SCALE_METADATA_MISSING",
        }

    checks["new_capability_absolute"] = _new_capability_check(
        candidate_report,
        budget_ms=budget_ms,
        leaks=leaks,
    )

    required = [
        "split_50_comparable",
        "executed_50_comparable",
        "candidate_gate",
        "candidate_mode",
        "golden_status_acceptance",
        "baseline_provenance",
        "baseline_mode",
        "baseline_scale_satisfied",
        "recall_at_10",
        "ndcg_at_10",
        "negative_false_positive_rate",
        "prompt_injection_zero_leaks",
        "latency_p95_budget",
        "scale_satisfied",
    ]
    if resolved_route == "hybrid":
        required.append("hybrid_vector_leg")
    reasons: list[str] = []
    failed = [name for name, check in checks.items() if check.get("status") == "FAIL"]
    if failed:
        status = "FAIL"
        reasons.extend(failed)
    else:
        not_run_required = [
            name for name in required if checks[name].get("status") == "NOT_RUN"
        ]
        if not_run_required:
            status = "NOT_RUN"
            reasons.extend(not_run_required)
        else:
            status = "PASS"
        if checks["new_capability_absolute"].get("status") == "NOT_RUN":
            reasons.append("new_capability_absolute:PENDING_WP_C")
    return {
        "schema_version": PARITY_SCHEMA_VERSION,
        "comparison": "incumbent-parity-v1",
        "route": resolved_route,
        "golden_id": candidate_report.get("golden_id")
        or baseline_report.get("golden_id"),
        "thresholds": {
            "recall_at_10_min": "incumbent_minus_0.02",
            "ndcg_at_10_min": "0.95x_incumbent",
            "negative_false_positive_rate_max": "incumbent_or_lower",
            "prompt_injection_leaks_max": 0,
            "p95_budget_ms": budget_ms,
            "new_capability_recall_at_10_min": NEW_CAPABILITY_RECALL_MIN,
            "new_capability_reference": "absolute_no_incumbent_parity",
            "scales": ["derived_65000_chunks", "remeasured_production_scale"],
        },
        "candidate": {
            key: candidate.get(key)
            for key in (
                "recall_at_10",
                "mrr",
                "ndcg_at_10",
                "negative_false_positive_rate",
                "negative_count",
                "negative_false_positives",
                "latency_p95_ms",
                "fusion_tax_queries",
                "fusion_tax_rate",
            )
        },
        "baseline": {
            key: baseline.get(key)
            for key in (
                "recall_at_10",
                "mrr",
                "ndcg_at_10",
                "negative_false_positive_rate",
                "negative_count",
                "negative_false_positives",
                "latency_p95_ms",
            )
        },
        "checks": checks,
        "status": status,
        "reasons": reasons,
    }


def append_dual_run_record(
    path: str | Path,
    report: Mapping[str, Any],
) -> dict[str, object]:
    """Append one content-safe dual-run summary line to a JSONL ledger."""

    summary = _mapping(report.get("summary"))
    comparable = _mapping(summary.get("comparable"))
    gate = _mapping(report.get("gate"))
    scale = _mapping(report.get("scale"))
    index = _mapping(report.get("index"))
    raw_queries = summary.get("executed_queries")
    if isinstance(raw_queries, bool) or not isinstance(raw_queries, int):
        raw_queries = comparable.get("executed_count")
    queries_executed = (
        int(raw_queries)
        if isinstance(raw_queries, int) and not isinstance(raw_queries, bool)
        else 0
    )
    record: dict[str, object] = {
        "schema_version": DUAL_RUN_SCHEMA_VERSION,
        "timestamp": report.get("generated_at")
        or datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "golden_id": report.get("golden_id"),
        "golden_status": report.get("golden_status"),
        "mode": report.get("mode"),
        "route_policy": report.get("route_policy"),
        "queries_executed": queries_executed,
        "comparable_executed": int(comparable.get("executed_count") or 0),
        "gate_status": gate.get("status"),
        "scale": {
            "label": scale.get("label"),
            "index_chunks": scale.get("index_chunks"),
            "target_chunks": scale.get("target_chunks"),
            "scale_satisfied": scale.get("scale_satisfied"),
            "production_claim": scale.get("production_claim"),
        },
        "index": {
            "build_id": index.get("build_id"),
            "document_count": index.get("document_count"),
            "chunk_count": index.get("chunk_count"),
            "chunker_version": index.get("chunker_version"),
            "tokenizer_id": index.get("tokenizer_id"),
            "policy_fingerprint": index.get("policy_fingerprint"),
        },
    }
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")
    return record


def load_dual_run_log(path: str | Path) -> list[dict[str, object]]:
    target = Path(path)
    if not target.is_file():
        return []
    records: list[dict[str, object]] = []
    for line in target.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        payload = json.loads(line)
        if isinstance(payload, Mapping):
            records.append(dict(payload))
    return records


def _parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _record_eligibility(record: Mapping[str, Any]) -> tuple[bool, str | None]:
    gate_status = record.get("gate_status")
    if gate_status != "PASS":
        return False, "gate_not_pass"
    scale = _mapping(record.get("scale"))
    label = scale.get("label")
    if label == "synthetic":
        return False, "synthetic_scale"
    if label not in {"derived", "production"}:
        return False, "unknown_scale"
    if not bool(scale.get("scale_satisfied")):
        return False, "scale_unsatisfied"
    return True, None


def dual_run_status(records: Sequence[Mapping[str, Any]]) -> dict[str, object]:
    """Summarize a dual-run ledger against the 14-day / 200-query threshold.

    Only records from passing runs at a satisfied derived or production scale
    count toward readiness.  Shadow retirement requires 14 distinct calendar
    days, not a sparse span between two runs.
    """

    dates: set[str] = set()
    parsed_times: list[datetime] = []
    total_queries = 0
    total_runs = 0
    eligible_runs = 0
    excluded_reasons: dict[str, int] = {}
    for record in records:
        total_runs += 1
        eligible, reason = _record_eligibility(record)
        if not eligible:
            key = str(reason or "unknown")
            excluded_reasons[key] = excluded_reasons.get(key, 0) + 1
            continue
        eligible_runs += 1
        parsed = _parse_timestamp(record.get("timestamp"))
        if parsed is not None:
            parsed_times.append(parsed)
            dates.add(parsed.date().isoformat())
        queries = record.get("queries_executed")
        if isinstance(queries, int) and not isinstance(queries, bool) and queries > 0:
            total_queries += queries
    if parsed_times:
        span = (max(parsed_times).date() - min(parsed_times).date()).days + 1
        first = min(parsed_times).replace(microsecond=0).isoformat()
        last = max(parsed_times).replace(microsecond=0).isoformat()
    else:
        span = 0
        first = None
        last = None
    days_satisfied = len(dates) >= DUAL_RUN_DAYS
    queries_satisfied = total_queries >= DUAL_RUN_QUERIES
    return {
        "schema_version": DUAL_RUN_SCHEMA_VERSION,
        "runs": total_runs,
        "eligible_runs": eligible_runs,
        "excluded_runs": total_runs - eligible_runs,
        "excluded_reasons": dict(sorted(excluded_reasons.items())),
        "first_run": first,
        "last_run": last,
        "distinct_days": len(dates),
        "span_days": span,
        "queries_executed": total_queries,
        "required_days": DUAL_RUN_DAYS,
        "required_queries": DUAL_RUN_QUERIES,
        "days_satisfied": days_satisfied,
        "queries_satisfied": queries_satisfied,
        "wp_d_dual_run_ready": days_satisfied or queries_satisfied,
        "retirement_shadow_days_satisfied": days_satisfied,
    }


__all__ = [
    "DERIVED_BENCHMARK_CHUNKS",
    "DUAL_RUN_DAYS",
    "DUAL_RUN_QUERIES",
    "NDCG_FACTOR",
    "NEW_CAPABILITY_RECALL_MIN",
    "PARITY_SCHEMA_VERSION",
    "P95_HYBRID_MS",
    "P95_LEXICAL_MS",
    "PROJECTED_PRODUCTION_LOWER_BOUND_CHUNKS",
    "RECALL_TOLERANCE",
    "append_dual_run_record",
    "dual_run_status",
    "evaluate_parity",
    "load_dual_run_log",
]
