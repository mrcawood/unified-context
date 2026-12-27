"""Offline unit tests for scripts/measure_retrieval_efficiency.py helpers."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "measure_retrieval_efficiency.py"


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "measure_retrieval_efficiency", SCRIPT
    )
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


measure = _load_script()


def _record(
    query_id: str,
    *,
    category: str = "positive",
    verbosity: int = 2,
    status: str = "OK",
    chars: int = 100,
    est_tokens: int = 25,
    hits: int = 2,
    unique: int = 2,
    weak: int | None = 1,
    moderate: int | None = 0,
    strong: int | None = 1,
    omitted: int | None = None,
    latency: float = 10.0,
    duplicate: bool = False,
    criteria_total: int = 1,
    criteria_matched: int = 1,
    retention: float | None = 1.0,
    retained: bool | None = True,
    negative_false_positive: bool | None = None,
) -> dict[str, object]:
    return {
        "query_id": query_id,
        "category": category,
        "scope": "candidate",
        "surface": "search_homelab_kb",
        "verbosity_requested": verbosity,
        "status": status,
        "chars": chars if status == "OK" else None,
        "est_tokens": est_tokens if status == "OK" else None,
        "returned_hits": hits if status == "OK" else None,
        "unique_documents": unique if status == "OK" else None,
        "weak_count": weak if status == "OK" else None,
        "moderate_count": moderate if status == "OK" else None,
        "strong_count": strong if status == "OK" else None,
        "omitted_count": omitted if status == "OK" else None,
        "latency_ms": latency if status == "OK" else None,
        "duplicate_payload": (
            {
                "duplicate_detected": duplicate,
                "duplicate_body_chars": 22 if duplicate else 0,
            }
            if status == "OK"
            else None
        ),
        "expected_criteria_total": criteria_total if status == "OK" else 0,
        "expected_criteria_matched": criteria_matched if status == "OK" else 0,
        "expected_retention": retention if status == "OK" else None,
        "expected_retained": retained if status == "OK" else None,
        "negative_false_positive": negative_false_positive if status == "OK" else None,
    }


def test_token_estimate_uses_chars_divided_by_four() -> None:
    assert measure.estimate_tokens_from_chars(0) == 0
    assert measure.estimate_tokens_from_chars(4) == 1
    assert measure.estimate_tokens_from_chars(12) == 3
    assert measure.estimate_tokens_from_chars(2000) == 500
    assert measure.estimate_tokens("abcd") == 1
    with pytest.raises(TypeError):
        measure.estimate_tokens_from_chars("4")  # type: ignore[arg-type]


def test_verbosity_argument_compatibility_and_planning() -> None:
    assert measure.parse_verbosity_levels("2,5") == (2, 5)
    assert measure.parse_verbosity_levels("5,2,5") == (5, 2)
    assert measure.parse_verbosity_levels(None) == (2, 5)
    for bad in ("-1", "6", "", "two", "2,x"):
        with pytest.raises(ValueError):
            measure.parse_verbosity_levels(bad)
    with pytest.raises(ValueError):
        measure.validate_verbosity_level(True)

    assert measure.schema_supports_verbosity(
        {"type": "object", "properties": {"query": {}, "verbosity": {"type": "integer"}}}
    )
    assert measure.schema_supports_verbosity(
        {"inputSchema": {"properties": {"verbosity": {}}}}
    )
    assert not measure.schema_supports_verbosity({"properties": {"query": {}}})
    assert not measure.schema_supports_verbosity(None)

    def with_verbosity(query: str, limit: int = 10, verbosity: int = 2) -> None:
        del query, limit, verbosity

    def without_verbosity(query: str, limit: int = 10) -> None:
        del query, limit

    def kwargs_only(query: str, **kwargs: object) -> None:
        del query, kwargs

    assert measure.callable_accepts_verbosity(with_verbosity)
    assert measure.callable_accepts_verbosity(kwargs_only)
    assert not measure.callable_accepts_verbosity(without_verbosity)

    explicit = measure.resolve_verbosity_invocation(5, supported=True)
    assert explicit["mode"] == "explicit"
    assert explicit["effective"] == 5
    assert explicit["should_call"] is True

    implicit = measure.resolve_verbosity_invocation(2, supported=False)
    assert implicit["mode"] == "default_implicit"
    assert implicit["effective"] == 2
    assert implicit["should_call"] is True
    assert implicit["status"] == "DEFAULT_IMPLICIT"

    unsupported = measure.resolve_verbosity_invocation(5, supported=False)
    assert unsupported["mode"] == "unavailable"
    assert unsupported["should_call"] is False
    assert unsupported["status"] == "SKIPPED_VERBOSITY_UNSUPPORTED"

    assert measure.build_tool_arguments("search_context", "query", 10, explicit) == {
        "query": "query",
        "limit": 10,
        "verbosity": 5,
    }
    assert measure.build_tool_arguments("search_context", "query", 10, implicit) == {
        "query": "query",
        "limit": 10,
    }

    surfaces = {
        "search_context": {"available": True, "verbosity_supported": False},
        "context_search_v1": {"available": True, "verbosity_supported": False},
    }
    strict = measure._surface_plan(
        "candidate",
        surfaces,
        requested_surfaces=["search_context", "context_search_v1"],
        verbosity_levels=(2, 5),
        strict_verbosity=True,
    )
    assert strict["unsupported"] == {
        "search_context": [5],
        "context_search_v1": [5],
    }
    assert strict["surfaces"]["search_context"]["levels"]["2"]["should_call"] is True
    assert strict["surfaces"]["search_context"]["levels"]["5"]["should_call"] is False

    fallback = measure._surface_plan(
        "candidate",
        surfaces,
        requested_surfaces=["search_context"],
        verbosity_levels=(2, 5),
        strict_verbosity=False,
    )
    assert fallback["unsupported"] == {}
    assert fallback["surfaces"]["search_context"]["levels"]["5"]["status"] == (
        "SKIPPED_VERBOSITY_UNSUPPORTED"
    )


def test_duplicate_payload_detection() -> None:
    duplicate_hits = [
        {"uri": "ucdoc:v1:a", "body": "hello world"},
        {"uri": "ucdoc:v1:b", "body": "other"},
    ]
    payload = {
        "data": {
            "hits": duplicate_hits,
            "results": [dict(item) for item in duplicate_hits],
        }
    }
    detected = measure.detect_duplicate_payload(payload)
    assert detected["both_lists_present"] is True
    assert detected["hits_results_same_count"] is True
    assert detected["hits_results_same_identities"] is True
    assert detected["hits_results_same_bodies"] is True
    assert detected["hits_results_duplicate"] is True
    assert detected["duplicate_detected"] is True
    assert detected["duplicate_body_fields"] == ["body"]
    assert detected["duplicate_body_entries"] == 2
    assert detected["duplicate_body_chars"] == len("hello world") + len("other")

    unique = {
        "data": {
            "hits": [{"uri": "ucdoc:v1:a", "body": "alpha"}],
            "results": [{"uri": "ucdoc:v1:a", "snippet": "beta"}],
        }
    }
    clean = measure.detect_duplicate_payload(unique)
    assert clean["hits_results_same_bodies"] is False
    assert clean["hits_results_duplicate"] is False
    assert clean["duplicate_detected"] is False

    repeated_within_hits = {
        "data": {
            "hits": [
                {"uri": "ucdoc:v1:a", "body": "same"},
                {"uri": "ucdoc:v1:b", "body": "same"},
            ]
        }
    }
    repeated = measure.detect_duplicate_payload(repeated_within_hits)
    assert repeated["both_lists_present"] is False
    assert repeated["duplicate_detected"] is True
    assert repeated["duplicate_body_chars"] == len("same")

    assert measure.detect_duplicate_payload({"data": {}})["duplicate_detected"] is False


def test_omitted_count_detection_from_text_and_payload() -> None:
    assert measure.extract_omitted_count("> Omitted: 3 results") == 3
    assert measure.extract_omitted_count("5 hits omitted") == 5
    assert measure.extract_omitted_count("( +4 more )") == 4
    assert measure.extract_omitted_count("no hint here") is None
    assert measure.extract_omitted_count({"data": {"omitted_count": 7}}) == 7
    assert measure.extract_omitted_count({"data": {"presentation": {"suppressed": 2}}}) == 2
    assert measure.extract_omitted_count({"data": {"omitted": ["a", "b"]}}) == 2


def test_dossier_result_shape() -> None:
    text = """# Context Dossier
> Freshness: Index Built 2026-01-01T00:00:00Z | KB Commit: abcdefg (live) | Corpus: 10 docs | Hits: 2

## Tier 2: Search Matches
- **Title One** [Match: Strong (2/2 terms)] [static/current] (kb) `Path: homelab/foo.md`: first excerpt
- **Title Two** [Match: Weak (1/3 terms)] [static/current] (kb) `Path: homelab/bar.md`: second excerpt

> Omitted: 3 results
"""
    shape = measure.parse_dossier(text)
    assert shape["returned_hits"] == 2
    assert shape["declared_hits"] == 2
    assert shape["unique_documents"] == 2
    assert shape["strong_count"] == 1
    assert shape["weak_count"] == 1
    assert shape["moderate_count"] == 0
    assert shape["omitted_count"] == 3
    assert shape["hits"][0]["display_path"] == "homelab/foo.md"
    assert shape["duplicate_payload"]["duplicate_detected"] is False

    no_strength = measure.parse_dossier(
        "- **Title** (kb) `Path: homelab/foo.md`: excerpt\n"
    )
    assert no_strength["weak_count"] is None
    assert no_strength["moderate_count"] is None
    assert no_strength["strong_count"] is None


def test_structured_result_shape_and_measure() -> None:
    hits = [
        {
            "uri": "ucdoc:v1:homelab:kb:homelab/foo.md",
            "native_id": "homelab/foo.md",
            "display_path": "homelab/foo.md",
            "title": "Foo",
            "body": "x" * 100,
            "match_strength": "strong",
        },
        {
            "uri": "ucdoc:v1:homelab:kb:homelab/bar.md",
            "native_id": "homelab/bar.md",
            "display_path": "homelab/bar.md",
            "title": "Bar",
            "snippet": "y" * 20,
            "match_strength": "weak",
        },
    ]
    payload = {
        "ok": True,
        "data": {
            "hits": hits,
            "results": [dict(item) for item in hits],
            "dossier": "dossier text",
            "omitted_count": 4,
        },
    }
    text = json.dumps(payload)
    measured = measure.measure_result_shape(text)
    assert measured["payload_kind"] == "structured"
    assert measured["parse_ok"] is True
    assert measured["chars"] == len(text)
    assert measured["est_tokens"] == round(len(text) / 4)
    assert measured["returned_hits"] == 2
    assert measured["unique_documents"] == 2
    assert measured["strong_count"] == 1
    assert measured["weak_count"] == 1
    assert measured["moderate_count"] == 0
    assert measured["omitted_count"] == 4
    assert measured["duplicate_payload"]["hits_results_duplicate"] is True
    assert measured["dossier_chars"] == len("dossier text")

    error = measure.measure_result_shape(
        json.dumps({"ok": False, "error": {"code": "INVALID_ARGUMENT"}})
    )
    assert error["parse_ok"] is False
    assert error["error_code"] == "INVALID_ARGUMENT"
    assert measure.measure_result_shape("Error: TIMEOUT: operation timed out")["parse_ok"] is False


def test_golden_retention_matching() -> None:
    query = {
        "id": "q1",
        "category": "positive",
        "expected": {"native_ids": ["homelab/foo.md"], "paths": ["homelab/bar.md"]},
    }
    retention = measure.evaluate_golden_retention(
        query,
        [
            {"display_path": "wiki/homelab/foo.md"},
            {"path": "homelab/bar.md"},
        ],
    )
    assert retention["expected_criteria_total"] == 2
    assert retention["expected_criteria_matched"] == 2
    assert retention["expected_retention"] == 1.0
    assert retention["expected_retained"] is True
    assert retention["missing_expected"] == []

    partial = measure.evaluate_golden_retention(
        query, [{"display_path": "wiki/homelab/foo.md"}]
    )
    assert partial["expected_criteria_matched"] == 1
    assert partial["expected_retention"] == 0.5
    assert partial["expected_retained"] is False
    assert partial["missing_expected"] == ["paths:homelab/bar.md"]

    negative = measure.evaluate_golden_retention(
        {"id": "neg-01", "category": "negative"}, [{"uri": "x"}]
    )
    assert negative["negative_false_positive"] is True
    assert negative["expected_retention"] is None
    assert negative["expected_retained"] is None

    marker = measure.evaluate_golden_retention(
        {"id": "q2", "category": "positive", "expected": {"markers": ["canary"]}},
        [{"title": "The Canary Test"}],
    )
    assert marker["expected_retained"] is True


def test_result_shape_aggregation_and_default_retention() -> None:
    records = [
        _record(
            "q1",
            chars=100,
            est_tokens=25,
            hits=2,
            unique=2,
            weak=1,
            strong=1,
            omitted=3,
            latency=10.0,
        ),
        _record(
            "q2",
            chars=200,
            est_tokens=50,
            hits=4,
            unique=3,
            weak=2,
            moderate=1,
            strong=1,
            latency=20.0,
            duplicate=True,
            criteria_total=2,
            criteria_matched=1,
            retention=0.5,
            retained=False,
        ),
        _record(
            "neg-01",
            category="negative",
            chars=50,
            est_tokens=13,
            hits=0,
            unique=0,
            weak=0,
            moderate=0,
            strong=0,
            latency=5.0,
            criteria_total=0,
            criteria_matched=0,
            retention=None,
            retained=None,
            negative_false_positive=False,
        ),
        _record(
            "q1",
            verbosity=5,
            chars=400,
            est_tokens=100,
            hits=5,
            unique=4,
            weak=3,
            moderate=1,
            strong=1,
            latency=30.0,
        ),
        _record(
            "q2",
            verbosity=5,
            status="SKIPPED_VERBOSITY_UNSUPPORTED",
        ),
    ]
    aggregates = measure.aggregate_records(records)
    surface = aggregates["candidate"]["search_homelab_kb"]
    default = surface["2"]
    assert default["total_records"] == 3
    assert default["executed_count"] == 3
    assert default["status_counts"] == {"OK": 3}
    assert default["chars"]["mean"] == 116.667
    assert default["chars"]["p95"] == 200.0
    assert default["est_tokens"]["total"] == 88.0
    assert default["returned_hits"]["total"] == 6.0
    assert default["unique_documents"]["total"] == 5.0
    assert default["omitted_count"] == {
        "present_queries": 1,
        "total": 3,
        "mean_present": 3.0,
        "max": 3,
    }
    assert default["weak_count"]["total"] == 3
    assert default["moderate_count"]["total"] == 1
    assert default["strong_count"]["total"] == 2
    assert default["duplicate_payload"]["queries_with_duplicate"] == 1
    assert default["duplicate_payload"]["duplicate_query_ids"] == ["q2"]
    assert default["duplicate_payload"]["duplicate_body_chars_total"] == 22
    assert default["retention"]["positive_queries_evaluated"] == 2
    assert default["retention"]["criteria_total"] == 3
    assert default["retention"]["criteria_matched"] == 2
    assert default["retention"]["retention_rate"] == 0.666667
    assert default["retention"]["full_retention_queries"] == 1
    assert default["retention"]["failed_query_ids"] == ["q2"]
    assert default["retention"]["negative_false_positives"] == 0

    high = surface["5"]
    assert high["total_records"] == 2
    assert high["executed_count"] == 1
    assert high["status_counts"] == {
        "OK": 1,
        "SKIPPED_VERBOSITY_UNSUPPORTED": 1,
    }
    assert high["chars"]["mean"] == 400.0

    retained = measure.default_verbosity_retention(aggregates)
    assert retained["verbosity"] == 2
    assert retained["scopes"]["candidate"]["search_homelab_kb"]["retention"][
        "retention_rate"
    ] == 0.666667


def test_comparison_ratios_and_url_sanitization() -> None:
    aggregates = measure.aggregate_records(
        [
            _record("q1", chars=100, est_tokens=25, hits=2),
            {
                **_record("q1", chars=200, est_tokens=50, hits=4),
                "scope": "incumbent",
                "surface": "search_homelab_kb",
            },
        ]
    )
    comparisons = measure.build_comparisons(aggregates)
    assert len(comparisons) == 1
    comparison = comparisons[0]
    assert comparison["candidate_surface"] == "search_homelab_kb"
    assert comparison["mean_chars_ratio"] == 0.5
    assert comparison["mean_est_tokens_ratio"] == 0.5
    assert comparison["mean_returned_hits_ratio"] == 0.5

    scheme = "https" + ":" + "//"
    credentialed = (
        scheme
        + "user"
        + ":"
        + "pass"
        + "@"
        + "example.com:8080/mcp?token=secret#frag"
    )
    assert measure.sanitize_url(credentialed) == scheme + "example.com:8080/mcp"
    assert "secret" not in (
        measure.sanitize_url(scheme + "example.com/mcp?token=secret") or ""
    )
    assert measure.sanitize_url(None) is None


def test_repo_golden_has_fifty_comparable_queries() -> None:
    metadata, queries = measure._load_comparable_queries(
        str(ROOT / "examples" / "homelab" / "golden" / "homelab-golden-v1.json")
    )
    assert metadata["comparable_queries"] == 50
    assert len(queries) == 50
    assert all(query["split"] == "comparable" for query in queries)
