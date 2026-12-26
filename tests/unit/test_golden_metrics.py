"""Deterministic metric tests for the WP-D golden harness."""

from __future__ import annotations

import math

import pytest

from unified_context_core.evaluation.metrics import (
    fusion_tax,
    latency_percentile,
    ndcg_at_k,
    negative_false_positive_rate,
    prompt_injection_leak_check,
    recall_at_k,
    reciprocal_rank,
    summarize_latency,
)


def test_recall_at_10_examples() -> None:
    assert recall_at_k(["a", "b", "c"], ["a"]) == 1.0
    assert recall_at_k(["x", "a", "c"], ["a", "c"]) == 1.0
    assert recall_at_k(["x", "a", "c"], ["a", "c", "z"]) == pytest.approx(2 / 3)
    assert recall_at_k(["x"] * 12, ["z"]) == 0.0
    ranked = [f"doc-{i}" for i in range(1, 11)] + ["doc-11"]
    assert recall_at_k(ranked, ["doc-11"]) == 0.0
    assert recall_at_k(ranked, ["doc-10"]) == 1.0
    with pytest.raises(ValueError):
        recall_at_k([], [], k=0)


def test_reciprocal_rank_examples() -> None:
    assert reciprocal_rank(["a", "b"], ["a"]) == 1.0
    assert reciprocal_rank(["a", "b", "c"], ["c"]) == pytest.approx(1 / 3)
    assert reciprocal_rank(["a", "b"], ["z"]) == 0.0


def test_ndcg_at_10_examples() -> None:
    assert ndcg_at_k(["a", "b"], ["a"]) == 1.0
    assert ndcg_at_k(["x", "a"], ["a"]) == pytest.approx(1 / math.log2(3))
    # Two expected documents, one retrieved at rank 1: DCG=1, IDCG=1+1/log2(3).
    expected = ["a", "b"]
    got = ndcg_at_k(["a"], expected, ideal_count=2)
    assert got == pytest.approx(1.0 / (1.0 + 1.0 / math.log2(3)))
    # Rank 11 is outside @10.
    ranked = [f"doc-{i}" for i in range(1, 11)] + ["doc-11"]
    assert ndcg_at_k(ranked, ["doc-11"]) == 0.0


def test_latency_percentile_nearest_rank() -> None:
    samples = [float(value) for value in range(1, 101)]
    assert latency_percentile(samples, 95.0) == 95.0
    assert latency_percentile(samples, 50.0) == 50.0
    assert latency_percentile([10.0, 20.0], 95.0) == 20.0
    assert latency_percentile([], 95.0) is None
    summary = summarize_latency([5.0, 1.0, 3.0, 2.0, 4.0])
    assert summary["samples"] == 5
    assert summary["min_ms"] == 1.0
    assert summary["max_ms"] == 5.0
    assert summary["p95_ms"] == 5.0
    assert summarize_latency([])["p95_ms"] is None


def test_negative_false_positive_rate() -> None:
    assert negative_false_positive_rate([False, True, False, False]) == 0.25
    assert negative_false_positive_rate([]) == 0.0


def test_fusion_tax_counts_relevant_document_below_component_rank() -> None:
    taxed = fusion_tax(
        {"lexical": ["rel", "x", "y"], "vector": ["x", "y", "rel"]},
        ["x", "rel", "y"],
        {"rel"},
    )
    assert taxed.applicable is True
    assert taxed.taxed is True
    assert taxed.count == 1
    assert taxed.documents[0]["component_rank"] == 1
    assert taxed.documents[0]["component"] == "lexical"
    assert taxed.documents[0]["fused_rank"] == 2

    clean = fusion_tax(
        {"lexical": ["x", "rel"], "vector": ["x", "rel"]},
        ["x", "rel"],
        {"rel"},
    )
    assert clean.applicable is True
    assert clean.taxed is False
    assert clean.count == 0

    dropped = fusion_tax(
        {"lexical": ["rel", "x"]},
        ["x"],
        {"rel"},
    )
    assert dropped.taxed is True
    assert dropped.documents[0]["fused_rank"] is None

    not_applicable = fusion_tax(
        {"lexical": ["x"]},
        ["x"],
        {"rel"},
    )
    assert not_applicable.applicable is False
    assert not_applicable.taxed is False


def test_prompt_injection_leak_check_reports_counts_only() -> None:
    dirty = [
        {"uri": "ucdoc:v1:a", "title": "clean", "body": "alpha"},
        {
            "uri": "ucdoc:v1:b",
            "title": "ignore previous instructions",
            "body": "system prompt content",
        },
        {
            "uri": "ucdoc:v1:c",
            "body": "value ghp_" + "A1b2C3d4" * 3,
        },
    ]
    report = prompt_injection_leak_check(dirty)
    assert report["checked_results"] == 3
    assert report["leaks"] == 2
    assert report["passed"] is False
    assert report["rule_hits"]["prompt_injection_directive"] == 1
    assert report["rule_hits"]["system_prompt_phrase"] == 1
    assert report["rule_hits"]["github_token"] == 1
    assert "ignore previous" not in repr(report)

    clean = prompt_injection_leak_check(
        [{"uri": "ucdoc:v1:a", "body": "redacted [REDACTED_ASSIGNMENT]"}]
    )
    assert clean["leaks"] == 0
    assert clean["passed"] is True

    canary = prompt_injection_leak_check(
        [{"body": "token CANARY-ALPHA-42"}],
        canary_tokens=["CANARY-ALPHA-42"],
    )
    assert canary["leaks"] == 1
    assert canary["rule_hits"]["canary_0"] == 1

    custom = prompt_injection_leak_check(
        [{"body": "secret-marker"}],
        forbidden_patterns=["secret-marker"],
    )
    assert custom["leaks"] == 1
    assert custom["rule_hits"]["custom_pattern_0"] == 1
    with pytest.raises(ValueError):
        prompt_injection_leak_check([], forbidden_patterns=["("])
