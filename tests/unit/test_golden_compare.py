"""Parity threshold, dual-run, and recorded-ranking tests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from unified_context_core.evaluation.golden import load_golden
from unified_context_core.evaluation.harness import score_recorded_rankings
from unified_context_core.evaluation.parity import (
    append_dual_run_record,
    dual_run_status,
    evaluate_parity,
    load_dual_run_log,
)


def _report(
    *,
    recall: float | None = 0.8,
    ndcg: float | None = 0.9,
    negative_rate: float | None = 0.1,
    negative_count: int = 6,
    leaks: int | None = 0,
    p95: float | None = 120.0,
    mode: str = "lexical",
    scale_label: str = "derived",
    scale_satisfied: bool = True,
    index_chunks: int = 65000,
    target_chunks: int = 65000,
    new_status: str = "NOT_RUN_PENDING_SESSION_FIXTURES",
    new_recall: float | None = None,
    new_executed: int = 10,
    new_declared: int = 10,
    new_categories: dict | None = None,
    golden_id: str = "example-golden-v1",
    golden_status: str = "PROVISIONAL",
    degraded_queries: int = 0,
    source: str | None = "incumbent-readonly-capture",
    capture: dict | None = None,
    gate: dict | None = None,
) -> dict:
    comparable = {
        "status": "OK",
        "declared_count": 50,
        "executed_count": 50,
        "positive_count": 44,
        "negative_count": negative_count,
        "recall_at_10": recall,
        "mrr": recall,
        "ndcg_at_10": ndcg,
        "negative_false_positives": (
            round((negative_rate or 0.0) * negative_count)
            if negative_rate is not None
            else None
        ),
        "negative_false_positive_rate": negative_rate,
        "latency_p95_ms": p95,
        "fusion_tax_queries": 0,
        "fusion_tax_rate": 0.0,
        "degraded_queries": degraded_queries,
    }
    report: dict = {
        "schema_version": "1.0.0",
        "harness": "golden-harness-v1",
        "golden_id": golden_id,
        "golden_status": golden_status,
        "mode": mode,
        "split": {"comparable": 50, "new_capability": 10},
        "index": {"build_id": "synthetic-build", "chunk_count": index_chunks},
        "scale": {
            "label": scale_label,
            "index_chunks": index_chunks,
            "target_chunks": target_chunks,
            "scale_satisfied": scale_satisfied,
        },
        "summary": {
            "executed_queries": 50,
            "comparable": comparable,
            "new_capability": {
                "status": new_status,
                "declared_count": new_declared,
                "executed_count": new_executed,
                "positive_count": new_executed,
                "recall_at_10": new_recall,
                "latency_p95_ms": p95,
                "negative_false_positive_rate": 0.0,
                "negative_count": 0,
                "executed_category_counts": (
                    new_categories
                    if new_categories is not None
                    else {"archive": 5, "session": 5}
                ),
            },
            "prompt_injection": {"leaks": leaks},
        },
        "gate": gate
        if gate is not None
        else {
            "status": "PASS",
            "checks": {"hybrid_vector_leg": {"status": "PASS"}},
        },
    }
    if source is not None:
        report["source"] = source
        report["capture"] = capture or {
            "kind": "recorded_rankings",
            "source": source,
            "content_free": True,
        }
    return report


def test_parity_thresholds_pass_at_boundaries() -> None:
    baseline = _report(recall=0.80, ndcg=0.90, negative_rate=0.10, p95=200.0)
    candidate = _report(
        recall=0.78,
        ndcg=0.855,
        negative_rate=0.10,
        p95=300.0,
    )
    report = evaluate_parity(baseline, candidate, route="lexical")
    assert report["status"] == "PASS"
    assert report["checks"]["recall_at_10"]["required_min"] == pytest.approx(0.78)
    assert report["checks"]["ndcg_at_10"]["required_min"] == pytest.approx(0.855)
    assert report["checks"]["new_capability_absolute"]["status"] == "NOT_RUN"
    assert "new_capability_absolute:PENDING_SESSION_FIXTURES" in report["reasons"]


@pytest.mark.parametrize(
    ("overrides", "failed_check"),
    (
        ({"recall": 0.779}, "recall_at_10"),
        ({"ndcg": 0.854}, "ndcg_at_10"),
        ({"negative_rate": 0.20}, "negative_false_positive_rate"),
        ({"leaks": 1}, "prompt_injection_zero_leaks"),
        ({"p95": 301.0}, "latency_p95_budget"),
        ({"scale_satisfied": False}, "scale_satisfied"),
    ),
)
def test_parity_threshold_failures(overrides: dict, failed_check: str) -> None:
    baseline = _report(recall=0.80, ndcg=0.90, negative_rate=0.10, p95=200.0)
    kwargs = {
        "recall": 0.80,
        "ndcg": 0.90,
        "negative_rate": 0.10,
        "p95": 120.0,
    }
    kwargs.update(overrides)
    candidate = _report(**kwargs)
    report = evaluate_parity(baseline, candidate, route="lexical")
    assert report["status"] == "FAIL"
    assert report["checks"][failed_check]["status"] == "FAIL"
    assert failed_check in report["reasons"]


def test_hybrid_budget_is_900_ms() -> None:
    baseline = _report(recall=0.8, ndcg=0.9, p95=2000.0)
    candidate = _report(recall=0.8, ndcg=0.9, p95=850.0, mode="hybrid")
    report = evaluate_parity(baseline, candidate)
    assert report["route"] == "hybrid"
    assert report["checks"]["latency_p95_budget"]["budget_ms"] == 900.0
    assert report["checks"]["latency_p95_budget"]["status"] == "PASS"
    candidate = _report(recall=0.8, ndcg=0.9, p95=901.0, mode="hybrid")
    report = evaluate_parity(baseline, candidate)
    assert report["checks"]["latency_p95_budget"]["status"] == "FAIL"


def test_synthetic_scale_is_not_a_production_claim() -> None:
    baseline = _report(recall=0.8, ndcg=0.9, p95=200.0)
    candidate = _report(
        recall=0.8,
        ndcg=0.9,
        p95=50.0,
        scale_label="synthetic",
        index_chunks=7,
        target_chunks=0,
        scale_satisfied=True,
    )
    report = evaluate_parity(baseline, candidate, route="lexical")
    assert report["checks"]["scale_satisfied"]["status"] == "NOT_RUN"
    assert report["status"] == "NOT_RUN"


def test_new_capability_absolute_criteria() -> None:
    baseline = _report(recall=0.8, ndcg=0.9, p95=200.0)
    passing = _report(
        recall=0.8,
        ndcg=0.9,
        p95=120.0,
        new_status="OK",
        new_recall=0.90,
    )
    report = evaluate_parity(baseline, passing, route="lexical")
    assert report["checks"]["new_capability_absolute"]["status"] == "PASS"
    assert report["status"] == "PASS"

    failing = _report(
        recall=0.8,
        ndcg=0.9,
        p95=120.0,
        new_status="OK",
        new_recall=0.89,
    )
    report = evaluate_parity(baseline, failing, route="lexical")
    assert report["checks"]["new_capability_absolute"]["status"] == "FAIL"
    assert report["status"] == "FAIL"

    partial = _report(
        recall=0.8,
        ndcg=0.9,
        p95=120.0,
        new_status="OK",
        new_recall=1.0,
        new_executed=1,
        new_categories={"session": 1},
    )
    report = evaluate_parity(baseline, partial, route="lexical")
    assert report["checks"]["new_capability_absolute"]["status"] == "NOT_RUN"
    assert (
        report["checks"]["new_capability_absolute"]["reason"]
        == "PARTIAL_NEW_CAPABILITY_EXECUTION"
    )

    one_category = _report(
        recall=0.8,
        ndcg=0.9,
        p95=120.0,
        new_status="OK",
        new_recall=1.0,
        new_executed=10,
        new_categories={"session": 10},
    )
    report = evaluate_parity(baseline, one_category, route="lexical")
    assert report["checks"]["new_capability_absolute"]["status"] == "NOT_RUN"


def test_parity_rejects_degraded_hybrid_and_nonpass_candidate_gate() -> None:
    baseline = _report(recall=0.8, ndcg=0.9, p95=200.0, mode="hybrid")
    degraded_gate = {
        "status": "NOT_RUN",
        "checks": {
            "hybrid_vector_leg": {
                "status": "NOT_RUN",
                "reason": "VECTOR_UNAVAILABLE",
            }
        },
    }
    candidate = _report(
        recall=0.8,
        ndcg=0.9,
        p95=120.0,
        mode="hybrid",
        degraded_queries=20,
        gate=degraded_gate,
    )
    report = evaluate_parity(baseline, candidate, route="hybrid")
    assert report["status"] != "PASS"
    assert report["checks"]["candidate_gate"]["status"] == "NOT_RUN"
    assert report["checks"]["hybrid_vector_leg"]["status"] == "NOT_RUN"
    assert report["checks"]["hybrid_vector_leg"]["vector_reason"] == "VECTOR_UNAVAILABLE"

    inconsistent = _report(
        recall=0.8,
        ndcg=0.9,
        p95=120.0,
        mode="hybrid",
        degraded_queries=5,
    )
    report = evaluate_parity(baseline, inconsistent, route="hybrid")
    assert report["checks"]["hybrid_vector_leg"]["status"] == "FAIL"
    assert report["status"] == "FAIL"

    failed_gate = _report(
        recall=0.8,
        ndcg=0.9,
        p95=120.0,
        mode="hybrid",
        gate={
            "status": "FAIL",
            "checks": {"hybrid_vector_leg": {"status": "PASS"}},
        },
    )
    report = evaluate_parity(baseline, failed_gate, route="hybrid")
    assert report["checks"]["candidate_gate"]["status"] == "FAIL"
    assert report["status"] == "FAIL"


def test_parity_rejects_seed_golden_and_unverified_baseline() -> None:
    baseline = _report(recall=0.8, ndcg=0.9, p95=200.0, mode="lexical")
    seed_candidate = _report(
        recall=0.8,
        ndcg=0.9,
        p95=120.0,
        mode="lexical",
        golden_status="SEED",
    )
    seed_baseline = _report(
        recall=0.8,
        ndcg=0.9,
        p95=200.0,
        mode="lexical",
        golden_status="SEED",
    )
    report = evaluate_parity(seed_baseline, seed_candidate, route="lexical")
    assert report["status"] == "NOT_RUN"
    assert report["checks"]["golden_status_acceptance"]["status"] == "NOT_RUN"
    assert "SEED" in report["checks"]["golden_status_acceptance"]["reason"]

    no_source = _report(recall=0.8, ndcg=0.9, p95=200.0, source=None)
    candidate = _report(recall=0.8, ndcg=0.9, p95=120.0)
    report = evaluate_parity(no_source, candidate, route="lexical")
    assert report["checks"]["baseline_provenance"]["status"] == "NOT_RUN"
    assert report["status"] == "NOT_RUN"

    spoofed = _report(
        recall=0.8,
        ndcg=0.9,
        p95=200.0,
        capture={"kind": "harness_run", "source": "not-a-capture"},
    )
    report = evaluate_parity(spoofed, candidate, route="lexical")
    assert report["checks"]["baseline_provenance"]["status"] == "FAIL"
    assert report["status"] == "FAIL"

    hybrid_candidate = _report(recall=0.8, ndcg=0.9, p95=120.0, mode="hybrid")
    report = evaluate_parity(baseline, hybrid_candidate, route="hybrid")
    assert report["checks"]["baseline_mode"]["status"] == "FAIL"
    assert report["status"] == "FAIL"

    short_candidate = _report(recall=0.8, ndcg=0.9, p95=120.0)
    short_candidate["summary"]["comparable"]["executed_count"] = 49
    report = evaluate_parity(baseline, short_candidate, route="lexical")
    assert report["checks"]["executed_50_comparable"]["status"] == "FAIL"
    assert report["status"] == "FAIL"

    mode_mismatch = _report(recall=0.8, ndcg=0.9, p95=120.0, mode="hybrid")
    report = evaluate_parity(baseline, mode_mismatch, route="lexical")
    assert report["checks"]["candidate_mode"]["status"] == "FAIL"
    assert report["status"] == "FAIL"


def test_parity_requires_baseline_and_candidate_negatives() -> None:
    baseline = _report(recall=0.8, ndcg=0.9, negative_rate=None, negative_count=0)
    candidate = _report(recall=0.8, ndcg=0.9, negative_rate=None, negative_count=0)
    report = evaluate_parity(baseline, candidate, route="lexical")
    assert report["checks"]["negative_false_positive_rate"]["status"] == "NOT_RUN"
    assert report["status"] == "NOT_RUN"


def _ledger_record(timestamp: datetime, queries: int, **overrides: object) -> dict:
    record = {
        "timestamp": timestamp.isoformat(),
        "queries_executed": queries,
        "gate_status": "PASS",
        "scale": {"label": "derived", "scale_satisfied": True},
    }
    record.update(overrides)
    return record


def test_dual_run_14_days_or_200_queries() -> None:
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    daily = [
        _ledger_record(start + timedelta(days=offset), 10) for offset in range(14)
    ]
    status = dual_run_status(daily)
    assert status["span_days"] == 14
    assert status["distinct_days"] == 14
    assert status["queries_executed"] == 140
    assert status["days_satisfied"] is True
    assert status["queries_satisfied"] is False
    assert status["dual_run_ready"] is True
    assert status["shadow_days_satisfied"] is True

    intensive = [_ledger_record(start, 200)]
    status = dual_run_status(intensive)
    assert status["days_satisfied"] is False
    assert status["queries_satisfied"] is True
    assert status["dual_run_ready"] is True
    assert status["shadow_days_satisfied"] is False

    short = [
        _ledger_record(start, 50),
        _ledger_record(start + timedelta(days=1), 50),
    ]
    status = dual_run_status(short)
    assert status["dual_run_ready"] is False

    # A sparse 14-day span between two runs is not 14 shadow days.
    sparse = [
        _ledger_record(start, 1),
        _ledger_record(start + timedelta(days=13), 1),
    ]
    status = dual_run_status(sparse)
    assert status["distinct_days"] == 2
    assert status["span_days"] == 14
    assert status["days_satisfied"] is False
    assert status["dual_run_ready"] is False
    assert status["shadow_days_satisfied"] is False


def test_dual_run_excludes_synthetic_failed_and_unknown_scale_records() -> None:
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    records = []
    for offset in range(14):
        records.append(
            _ledger_record(
                start + timedelta(days=offset),
                20,
                scale={"label": "synthetic", "scale_satisfied": True},
            )
        )
    status = dual_run_status(records)
    assert status["eligible_runs"] == 0
    assert status["queries_executed"] == 0
    assert status["days_satisfied"] is False
    assert status["excluded_reasons"]["synthetic_scale"] == 14

    failed = [_ledger_record(start + timedelta(days=i), 200, gate_status="FAIL") for i in range(14)]
    status = dual_run_status(failed)
    assert status["eligible_runs"] == 0
    assert status["queries_satisfied"] is False
    assert status["excluded_reasons"]["gate_not_pass"] == 14

    unknown_scale = [
        {
            "timestamp": (start + timedelta(days=i)).isoformat(),
            "queries_executed": 50,
            "gate_status": "PASS",
        }
        for i in range(14)
    ]
    status = dual_run_status(unknown_scale)
    assert status["eligible_runs"] == 0
    assert status["dual_run_ready"] is False
    assert status["excluded_reasons"]["unknown_scale"] == 14

    mixed = [
        _ledger_record(start, 20),
        _ledger_record(
            start + timedelta(days=1),
            200,
            scale={"label": "synthetic", "scale_satisfied": True},
        ),
    ]
    status = dual_run_status(mixed)
    assert status["eligible_runs"] == 1
    assert status["excluded_runs"] == 1
    assert status["queries_executed"] == 20


def test_append_and_load_dual_run_record(tmp_path: Path) -> None:
    log = tmp_path / "evidence" / "dual-run.jsonl"
    report = _report(recall=0.8, ndcg=0.9, p95=120.0)
    report["generated_at"] = "2026-12-02T04:00:00+00:00"
    record = append_dual_run_record(log, report)
    assert record["queries_executed"] == 50
    assert record["comparable_executed"] == 50
    assert record["gate_status"] == "PASS"
    assert record["scale"]["label"] == "derived"
    assert record["scale"]["scale_satisfied"] is True
    assert record["index"]["build_id"] == "synthetic-build"
    assert record["index"]["chunk_count"] == 65000
    loaded = load_dual_run_log(log)
    assert len(loaded) == 1
    assert loaded[0]["golden_id"] == "example-golden-v1"
    assert dual_run_status(loaded)["queries_executed"] == 50
    assert load_dual_run_log(tmp_path / "absent.jsonl") == []


def test_score_recorded_rankings_matches_expected(repo_root: Path) -> None:
    golden = load_golden(repo_root / "examples" / "validation" / "golden.example.json")
    rankings: dict[str, list[dict[str, str]]] = {}
    latencies: dict[str, float] = {}
    for query in golden.queries:
        if query["split"] != "comparable":
            continue
        latencies[query["id"]] = 12.5
        if query["category"] == "negative":
            rankings[query["id"]] = []
            continue
        expected = query["expected"]
        hits: list[dict[str, str]] = []
        for value in expected.get("uris", []):
            hits.append({"uri": value})
        for value in expected.get("native_ids", []):
            hits.append({"uri": f"recorded-{query['id']}-native", "native_id": value})
        for value in expected.get("paths", []):
            hits.append({"uri": f"recorded-{query['id']}-path", "display_path": value})
        for value in expected.get("source_kinds", []):
            hits.append(
                {
                    "uri": f"recorded-{query['id']}-kind",
                    "source_kind": value,
                }
            )
        for value in expected.get("markers", []):
            hits.append(
                {"uri": f"marker-{query['id']}-{len(hits)}", "snippet": value}
            )
        rankings[query["id"]] = hits
    payload = {
        "schema_version": "1.0.0",
        "source": "synthetic-incumbent-capture",
        "mode": "hybrid",
        "index": {"chunk_count": 65000},
        "rankings": rankings,
        "latency_ms": latencies,
    }
    report = score_recorded_rankings(
        golden,
        payload,
        mode="hybrid",
        scale_label="production",
        production_chunks=65000,
    )
    summary = report["summary"]["comparable"]
    assert summary["executed_count"] == 50
    assert summary["positive_count"] == 44
    assert summary["negative_count"] == 6
    assert summary["recall_at_10"] == 1.0
    assert summary["mrr"] == 1.0
    assert summary["ndcg_at_10"] == 1.0
    assert summary["negative_false_positive_rate"] == 0.0
    assert summary["latency_p95_ms"] == 12.5
    assert report["summary"]["new_capability"]["status"] == (
        "NOT_RUN_NEW_CAPABILITY_NOT_COMPARABLE"
    )
    assert report["summary"]["prompt_injection"]["leaks"] is None
    assert report["gate"]["status"] == "NOT_RUN"
    assert report["scale"]["scale_satisfied"] is True
