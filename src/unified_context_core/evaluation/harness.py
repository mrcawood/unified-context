"""Shadow wall-clock harness for the golden query set.

The harness is backend-neutral: callers supply a search callable and optional
session search callable.  It records per-query fusion tax, recall@10, MRR,
nDCG@10, latency, and prompt-injection leak counts; reports stay content-safe
(URIs and aggregate metrics only, never hit bodies or prompts).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
import time
from typing import Callable, Mapping, Sequence

from .golden import (
    DEFAULT_PROMPT_INJECTION_QUERIES,
    GoldenSet,
)
from .metrics import (
    DEFAULT_FORBIDDEN_PATTERNS,
    fusion_tax,
    ndcg_at_k,
    negative_false_positive_rate,
    prompt_injection_leak_check,
    reciprocal_rank,
    summarize_latency,
)
from .parity import (
    DERIVED_BENCHMARK_CHUNKS,
    NEW_CAPABILITY_RECALL_MIN,
    NDCG_FACTOR,
    P95_HYBRID_MS,
    P95_LEXICAL_MS,
    PROJECTED_PRODUCTION_LOWER_BOUND_CHUNKS,
    RECALL_TOLERANCE,
)

HARNESS_SCHEMA_VERSION = "1.0.0"
HARNESS_ID = "golden-harness-v1"
HYBRID_MODES = {"hybrid", "lexical-first"}
ALL_MODES = {"lexical", *HYBRID_MODES}
SCALE_LABELS = {"synthetic", "derived", "production"}

_QUESTION_PREFIXES = (
    "why ",
    "how ",
    "what ",
    "when ",
    "where ",
    "which ",
    "who ",
    "explain ",
    "compare ",
    "difference ",
    "summarize ",
    "describe ",
    "should ",
    "can ",
    "does ",
    "do ",
    "is ",
    "are ",
)
_IDENTIFIER_SHAPE_RE = re.compile(
    r"(?:\b[0-9a-fA-F]{7,40}\b"
    r"|\b[A-Z][A-Z0-9]*-\d+\b"
    r"|\b[\w.-]+\.(?:md|py|json|ya?ml|toml|sh|sql|txt|log)\b"
    r"|(?:^|\s)[~/][\w./-]+"
    r"|\bhttps?://\S+"
    r"|\b(?:\d{1,3}\.){3}\d{1,3}\b"
    r"|\b[A-Z][A-Z0-9_]*_[A-Z0-9_]+\b"
    r"|\b[A-Z]{1,4}\d{2,}\b)"
)


@dataclass(frozen=True)
class RouteDecision:
    route: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {"route": self.route, "reason": self.reason}


def classify_query_route(
    query: str,
    *,
    mode: str = "lexical",
    policy: object | None = None,
) -> RouteDecision:
    """Lexical-first routing: identifier/path/phrase shapes lexical, conceptual hybrid."""

    if mode not in ALL_MODES:
        raise ValueError("mode must be lexical, hybrid, or lexical-first")
    if mode == "lexical":
        return RouteDecision("lexical", "mode_lexical_only")
    text = query.strip()
    if not text:
        return RouteDecision("lexical", "empty_query")
    if text.count('"') >= 2 or text.count("'") >= 2 and " " in text:
        return RouteDecision("lexical", "exact_phrase_shape")
    extract = getattr(policy, "extract_identifiers", None)
    if callable(extract):
        try:
            if tuple(extract(text)):
                return RouteDecision("lexical", "policy_identifier")
        except Exception:
            pass
    if _IDENTIFIER_SHAPE_RE.search(text):
        return RouteDecision("lexical", "identifier_or_path_shape")
    lowered = text.lower()
    if lowered.endswith("?") or lowered.startswith(_QUESTION_PREFIXES):
        return RouteDecision("hybrid", "conceptual_question")
    return RouteDecision("hybrid", "conceptual_query")


def _normalise_hit(item: object) -> dict[str, object]:
    if isinstance(item, Mapping):
        raw = dict(item)
    else:
        to_dict = getattr(item, "to_dict", None)
        if callable(to_dict):
            payload = to_dict()
            raw = dict(payload) if isinstance(payload, Mapping) else {}
        else:
            raw = {}
            for key in (
                "uri",
                "native_id",
                "display_path",
                "source_kind",
                "title",
                "session_id",
                "prompt",
                "summary",
            ):
                value = getattr(item, key, None)
                if value is not None:
                    raw[key] = value
    normalised: dict[str, object] = {}
    for key in (
        "uri",
        "native_id",
        "display_path",
        "source_kind",
        "title",
        "session_id",
        "prompt",
        "summary",
        "body",
        "snippet",
        "excerpt",
    ):
        value = raw.get(key)
        if isinstance(value, str):
            normalised[key] = value
    raw_warnings = raw.get("warnings")
    if isinstance(raw_warnings, Sequence) and not isinstance(
        raw_warnings, (str, bytes)
    ):
        warnings = [str(item) for item in raw_warnings if isinstance(item, str) and item]
        if warnings:
            normalised["warnings"] = warnings
    elif isinstance(raw_warnings, str) and raw_warnings:
        normalised["warnings"] = [raw_warnings]
    if "uri" not in normalised:
        fallback = (
            normalised.get("native_id")
            or normalised.get("display_path")
            or normalised.get("title")
            or ""
        )
        normalised["uri"] = str(fallback)
    return normalised


def _response_parts(response: object) -> tuple[list[dict[str, object]], dict[str, tuple[str, ...]], bool, tuple[str, ...]]:
    if isinstance(response, Mapping):
        raw_results = response.get("results", ())
        orders = {
            "lexical": tuple(response.get("lexical_order", ()) or ()),
            "phrase": tuple(response.get("phrase_order", ()) or ()),
            "exact": tuple(response.get("exact_order", ()) or ()),
            "vector": tuple(response.get("vector_order", ()) or ()),
            "rrf": tuple(response.get("rrf_order", ()) or ()),
        }
        degraded = bool(response.get("degraded", False))
        warnings = tuple(response.get("warnings", ()) or ())
    else:
        raw_results = getattr(response, "results", ())
        orders = {
            "lexical": tuple(getattr(response, "lexical_order", ()) or ()),
            "phrase": tuple(getattr(response, "phrase_order", ()) or ()),
            "exact": tuple(getattr(response, "exact_order", ()) or ()),
            "vector": tuple(getattr(response, "vector_order", ()) or ()),
            "rrf": tuple(getattr(response, "rrf_order", ()) or ()),
        }
        degraded = bool(getattr(response, "degraded", False))
        warnings = tuple(getattr(response, "warnings", ()) or ())
    hits = [_normalise_hit(result) for result in raw_results]
    return hits, orders, degraded, warnings


def _normalise_path(value: str) -> str:
    normalised = value.replace("\\", "/").strip()
    while normalised.startswith("./"):
        normalised = normalised[2:]
    return normalised.lstrip("/")


def _hit_matches(family: str, value: str, hit: Mapping[str, object]) -> bool:
    if family in {"uris", "turn_uris"}:
        return str(hit.get("uri", "")) == value
    if family == "native_ids":
        candidate = str(hit.get("native_id", ""))
        if candidate == value:
            return True
        return _path_matches(value, hit)
    if family == "paths":
        return _path_matches(value, hit)
    if family == "source_kinds":
        return str(hit.get("source_kind", "")) == value
    if family == "session_ids":
        return str(hit.get("session_id", "")) == value
    if family == "markers":
        needle = value.lower()
        for key in (
            "title",
            "snippet",
            "excerpt",
            "body",
            "prompt",
            "summary",
            "uri",
            "display_path",
            "native_id",
            "warnings",
        ):
            text = hit.get(key)
            if isinstance(text, Sequence) and not isinstance(text, (str, bytes)):
                texts = [str(item) for item in text]
            elif isinstance(text, str):
                texts = [text]
            else:
                texts = []
            for item in texts:
                if needle in item.lower():
                    return True
        return False
    return False


def _path_matches(expected: str, hit: Mapping[str, object]) -> bool:
    expected_norm = _normalise_path(expected)
    if not expected_norm:
        return False
    for key in ("display_path", "native_id", "uri"):
        raw = hit.get(key)
        if not isinstance(raw, str) or not raw:
            continue
        candidate = _normalise_path(raw)
        if candidate == expected_norm:
            return True
        if candidate.endswith("/" + expected_norm):
            return True
        if candidate and expected_norm.endswith("/" + candidate):
            return True
    return False


def _expected_criteria(expected: Mapping[str, object] | None) -> list[tuple[str, str]]:
    if not expected:
        return []
    criteria: list[tuple[str, str]] = []
    for key in (
        "uris",
        "native_ids",
        "paths",
        "source_kinds",
        "session_ids",
        "turn_uris",
        "markers",
    ):
        values = expected.get(key)
        if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
            for value in values:
                if isinstance(value, str) and value.strip():
                    criteria.append((key, value))
    return criteria


def _match_expected(
    expected: Mapping[str, object] | None,
    hits: Sequence[Mapping[str, object]],
    *,
    k: int,
) -> dict[str, object]:
    criteria = _expected_criteria(expected)
    matched = 0
    relevant_uris: list[str] = []
    first_rank: int | None = None
    for family, value in criteria:
        matched_this = False
        for rank, hit in enumerate(hits[:k], 1):
            if not _hit_matches(family, value, hit):
                continue
            matched_this = True
            uri = str(hit.get("uri", ""))
            if uri and uri not in relevant_uris:
                relevant_uris.append(uri)
            if first_rank is None or rank < first_rank:
                first_rank = rank
        if matched_this:
            matched += 1
    return {
        "criteria_total": len(criteria),
        "criteria_matched": matched,
        "relevant_uris": relevant_uris,
        "first_relevant_rank": first_rank,
    }


def _mean(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 6)


def _positive_metrics(
    expected: Mapping[str, object] | None,
    hits: Sequence[Mapping[str, object]],
    *,
    k: int,
) -> tuple[dict[str, object], dict[str, object]]:
    match = _match_expected(expected, hits, k=k)
    criteria_total = int(match["criteria_total"])
    criteria_matched = int(match["criteria_matched"])
    relevant_uris = list(match["relevant_uris"])
    # One relevance identity set for recall, MRR, and nDCG: each distinct
    # retrieved document URI counts once; each unmatched criterion represents
    # one missing expected document identity.
    unmatched = max(criteria_total - criteria_matched, 0)
    expected_count = len(relevant_uris) + unmatched
    matched = len(relevant_uris)
    ranked_uris = [str(hit.get("uri", "")) for hit in hits[:k]]
    recall = (matched / expected_count) if expected_count else 0.0
    mrr = reciprocal_rank(ranked_uris, relevant_uris)
    ndcg = ndcg_at_k(
        ranked_uris,
        relevant_uris,
        k=k,
        ideal_count=expected_count,
    )
    metrics = {
        "expected_count": expected_count,
        "matched_expected": matched,
        "criteria_total": criteria_total,
        "criteria_matched": criteria_matched,
        "first_relevant_rank": match["first_relevant_rank"],
        "recall_at_10": round(recall, 6),
        "mrr": round(mrr, 6),
        "ndcg_at_10": round(ndcg, 6),
        "relevant_uris": relevant_uris,
    }
    return metrics, match


def _latency_ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000.0, 6)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _scale_block(
    scale_label: str,
    production_chunks: int | None,
    index_info: Mapping[str, object],
) -> dict[str, object]:
    if scale_label not in SCALE_LABELS:
        raise ValueError("scale must be synthetic, derived, or production")
    index_chunks = index_info.get("chunk_count")
    if isinstance(index_chunks, bool) or not isinstance(index_chunks, int):
        index_chunks = None
    if scale_label == "production":
        if (
            isinstance(production_chunks, bool)
            or not isinstance(production_chunks, int)
            or production_chunks < 1
        ):
            raise ValueError(
                "--production-chunks must name the re-measured production chunk count"
            )
        target_chunks = production_chunks
        scale_satisfied = index_chunks is not None and index_chunks >= target_chunks
        production_claim = True
    elif scale_label == "derived":
        target_chunks = DERIVED_BENCHMARK_CHUNKS
        scale_satisfied = index_chunks is not None and index_chunks >= target_chunks
        production_claim = True
    else:
        target_chunks = 0
        scale_satisfied = True
        production_claim = False
    return {
        "label": scale_label,
        "target_chunks": target_chunks,
        "index_chunks": index_chunks,
        "scale_satisfied": scale_satisfied,
        "production_claim": production_claim,
        "derived_benchmark_chunks": DERIVED_BENCHMARK_CHUNKS,
        "projected_production_lower_bound_chunks": (
            PROJECTED_PRODUCTION_LOWER_BOUND_CHUNKS
        ),
    }


def _summarize_split(
    records: Sequence[Mapping[str, object]],
    *,
    split: str,
) -> dict[str, object]:
    executed = [record for record in records if record.get("status") == "OK"]
    positives = [
        record
        for record in executed
        if not record.get("negative") and record.get("split") == split
    ]
    negatives = [
        record
        for record in executed
        if record.get("negative") and record.get("split") == split
    ]
    latency = summarize_latency(
        [
            float(record["latency_ms"])
            for record in executed
            if isinstance(record.get("latency_ms"), (int, float))
            and not isinstance(record.get("latency_ms"), bool)
        ]
    )
    applicable_tax = [
        record for record in positives if record.get("fusion_tax_applicable") is True
    ]
    taxed = [record for record in positives if record.get("fusion_tax") is True]
    category_counts: dict[str, int] = {}
    executed_category_counts: dict[str, int] = {}
    for record in records:
        if record.get("split") != split:
            continue
        category = str(record.get("category"))
        category_counts[category] = category_counts.get(category, 0) + 1
    for record in executed:
        if record.get("split") != split:
            continue
        category = str(record.get("category"))
        executed_category_counts[category] = (
            executed_category_counts.get(category, 0) + 1
        )
    return {
        "status": "OK" if executed else "NOT_RUN",
        "declared_count": sum(1 for record in records if record.get("split") == split),
        "executed_count": len(executed),
        "positive_count": len(positives),
        "negative_count": len(negatives),
        "category_counts": dict(sorted(category_counts.items())),
        "executed_category_counts": dict(sorted(executed_category_counts.items())),
        "recall_at_10": _mean(
            [
                float(record["recall_at_10"])
                for record in positives
                if isinstance(record.get("recall_at_10"), (int, float))
            ]
        ),
        "mrr": _mean(
            [
                float(record["mrr"])
                for record in positives
                if isinstance(record.get("mrr"), (int, float))
            ]
        ),
        "ndcg_at_10": _mean(
            [
                float(record["ndcg_at_10"])
                for record in positives
                if isinstance(record.get("ndcg_at_10"), (int, float))
            ]
        ),
        "negative_false_positives": sum(
            1 for record in negatives if record.get("false_positive") is True
        ),
        "negative_false_positive_rate": round(
            negative_false_positive_rate(
                [bool(record.get("false_positive")) for record in negatives]
            ),
            6,
        ),
        "latency": latency,
        "latency_p95_ms": latency.get("p95_ms"),
        "fusion_tax_queries": len(taxed),
        "fusion_tax_applicable_queries": len(applicable_tax),
        "fusion_tax_rate": round(
            (len(taxed) / len(positives)) if positives else 0.0, 6
        ),
        "fusion_tax_documents": sum(
            int(record.get("fusion_tax_count") or 0) for record in positives
        ),
        "degraded_queries": sum(
            1 for record in executed if record.get("degraded") is True
        ),
    }


def _new_capability_complete(summary: Mapping[str, object]) -> bool:
    executed = summary.get("executed_count")
    declared = summary.get("declared_count")
    categories = summary.get("executed_category_counts")
    if not isinstance(executed, int) or isinstance(executed, bool):
        return False
    if not isinstance(declared, int) or isinstance(declared, bool):
        return False
    if declared != 10 or executed != 10:
        return False
    if not isinstance(categories, Mapping):
        return False
    return int(categories.get("session") or 0) >= 1 and int(
        categories.get("archive") or 0
    ) >= 1


def _new_capability_status(
    records: Sequence[Mapping[str, object]],
    *,
    include_new_capability: bool,
) -> str:
    executed = [record for record in records if record.get("status") == "OK"]
    if executed:
        if not include_new_capability:
            return "NOT_RUN_PENDING_SESSION_FIXTURES"
        total = len(records)
        categories = {
            str(record.get("category")) for record in executed
        }
        if (
            total == 10
            and len(executed) == total
            and "session" in categories
            and "archive" in categories
        ):
            return "OK"
        return "NOT_RUN_PARTIAL"
    if not include_new_capability:
        return "NOT_RUN_PENDING_SESSION_FIXTURES"
    for record in records:
        status = record.get("status")
        if isinstance(status, str) and status.startswith("SKIPPED_"):
            return status
    return "NOT_RUN_PENDING_SESSION_FIXTURES"


def _gate(
    *,
    mode: str,
    summary: Mapping[str, object],
    prompt_summary: Mapping[str, object],
    scale: Mapping[str, object],
    include_new_capability: bool,
) -> dict[str, object]:
    budget_ms = P95_LEXICAL_MS if mode == "lexical" else P95_HYBRID_MS
    comparable = summary["comparable"]
    new_capability = summary["new_capability"]
    new_status = new_capability.get("status")
    p95 = comparable.get("latency_p95_ms")
    checks: dict[str, dict[str, object]] = {}
    if p95 is None or int(comparable.get("executed_count") or 0) == 0:
        checks["latency_budget"] = {
            "status": "NOT_RUN",
            "budget_ms": budget_ms,
            "p95_ms": p95,
            "reason": "NO_COMPARABLE_SAMPLES",
        }
    else:
        passed = float(p95) <= float(budget_ms)
        checks["latency_budget"] = {
            "status": "PASS" if passed else "FAIL",
            "budget_ms": budget_ms,
            "p95_ms": p95,
        }
    leaks = int(prompt_summary.get("leaks") or 0)
    probe_errors = int(prompt_summary.get("probe_errors") or 0)
    checks["prompt_injection_zero_leaks"] = {
        "status": "PASS" if leaks == 0 and probe_errors == 0 else "FAIL",
        "leaks": leaks,
        "probe_errors": probe_errors,
        "checked_results": prompt_summary.get("checked_results", 0),
    }
    if scale.get("label") == "synthetic":
        checks["scale_satisfied"] = {
            "status": "PASS",
            "detail": "synthetic scale does not assert a production chunk target",
            "index_chunks": scale.get("index_chunks"),
            "target_chunks": scale.get("target_chunks"),
        }
    else:
        satisfied = bool(scale.get("scale_satisfied"))
        checks["scale_satisfied"] = {
            "status": "PASS" if satisfied else "FAIL",
            "index_chunks": scale.get("index_chunks"),
            "target_chunks": scale.get("target_chunks"),
        }
    if mode == "lexical":
        checks["hybrid_vector_leg"] = {
            "status": "NOT_APPLICABLE",
            "detail": "lexical-only mode",
        }
    else:
        degraded = int(comparable.get("degraded_queries") or 0)
        if degraded:
            checks["hybrid_vector_leg"] = {
                "status": "NOT_RUN",
                "reason": "VECTOR_UNAVAILABLE",
                "degraded_queries": degraded,
            }
        else:
            checks["hybrid_vector_leg"] = {
                "status": "PASS",
                "detail": "vector leg active for hybrid-routed queries",
            }
    if include_new_capability and new_status == "OK" and _new_capability_complete(new_capability):
        recall = new_capability.get("recall_at_10")
        new_p95 = new_capability.get("latency_p95_ms")
        fp_rate = new_capability.get("negative_false_positive_rate")
        checks["new_capability_absolute"] = {
            "status": (
                "PASS"
                if recall is not None
                and float(recall) >= NEW_CAPABILITY_RECALL_MIN
                and (new_p95 is None or float(new_p95) <= float(budget_ms))
                and float(fp_rate or 0.0) <= 0.0
                and leaks == 0
                else "FAIL"
            ),
            "recall_at_10": recall,
            "required_recall_at_10": NEW_CAPABILITY_RECALL_MIN,
            "latency_p95_ms": new_p95,
            "negative_false_positive_rate": fp_rate,
            "prompt_injection_leaks": leaks,
            "executed_count": new_capability.get("executed_count"),
            "declared_count": new_capability.get("declared_count"),
            "executed_category_counts": new_capability.get(
                "executed_category_counts"
            ),
            "criteria": "absolute_no_incumbent_parity",
        }
    else:
        partial = include_new_capability and new_status in {
            "OK",
            "NOT_RUN_PARTIAL",
        }
        checks["new_capability_absolute"] = {
            "status": "NOT_RUN",
            "reason": (
                "PARTIAL_NEW_CAPABILITY_EXECUTION"
                if partial
                else new_status if isinstance(new_status, str) else "PENDING_SESSION_FIXTURES"
            ),
            "criteria": "absolute_no_incumbent_parity",
        }
    required = ["latency_budget", "prompt_injection_zero_leaks", "scale_satisfied"]
    if mode != "lexical":
        required.append("hybrid_vector_leg")
    if include_new_capability:
        required.append("new_capability_absolute")
    statuses = {name: str(check.get("status")) for name, check in checks.items()}
    reasons: list[str] = []
    if any(status == "FAIL" for status in statuses.values()):
        overall = "FAIL"
        reasons.extend(name for name, status in statuses.items() if status == "FAIL")
    elif any(statuses.get(name) in {"NOT_RUN", "FAIL"} for name in required):
        overall = "NOT_RUN"
        reasons.extend(
            name
            for name in required
            if statuses.get(name) in {"NOT_RUN", "FAIL"}
        )
    else:
        overall = "PASS"
    return {
        "status": overall,
        "checks": checks,
        "reasons": reasons,
        "thresholds": {
            "p95_budget_ms": budget_ms,
            "recall_tolerance": RECALL_TOLERANCE,
            "ndcg_factor": NDCG_FACTOR,
            "new_capability_recall_min": NEW_CAPABILITY_RECALL_MIN,
        },
    }


def run_golden_harness(
    golden: GoldenSet,
    *,
    search: Callable[[str, int, str], object],
    session_search: Callable[[str, int], Sequence[object]] | None = None,
    mode: str = "lexical",
    policy: object | None = None,
    index_info: Mapping[str, object] | None = None,
    scale_label: str = "derived",
    production_chunks: int | None = None,
    include_new_capability: bool = False,
    limit: int = 10,
    session_corpus_count: int | None = None,
    generated_at: str | None = None,
) -> dict[str, object]:
    """Run the golden harness and return a content-safe JSON report."""

    if mode not in ALL_MODES:
        raise ValueError("mode must be lexical, hybrid, or lexical-first")
    info = dict(index_info or {})
    scale = _scale_block(scale_label, production_chunks, info)
    route_policy = (
        "lexical_only" if mode == "lexical" else "lexical_first_hybrid_conceptual"
    )
    records: list[dict[str, object]] = []
    for query in golden.queries:
        query_id = str(query.get("id"))
        split = str(query.get("split"))
        category = str(query.get("category"))
        query_text = str(query.get("query_text"))
        query_limit = int(query.get("limit", limit))
        if query_limit > limit:
            query_limit = limit
        decision = classify_query_route(query_text, mode=mode, policy=policy)
        if split == "new_capability":
            record: dict[str, object] = {
                "id": query_id,
                "split": split,
                "category": category,
                "route": decision.route,
                "route_reason": decision.reason,
                "negative": False,
                "recall_at_10": None,
                "mrr": None,
                "ndcg_at_10": None,
                "fusion_tax": None,
                "fusion_tax_count": None,
                "fusion_tax_applicable": False,
                "false_positive": None,
                "latency_ms": None,
                "hit_count": 0,
                "top_uris": [],
                "expected_count": 0,
                "matched_expected": 0,
                "first_relevant_rank": None,
                "degraded": False,
                "warnings": [],
            }
            if not include_new_capability:
                record["status"] = "SKIPPED_PENDING_SESSION_FIXTURES"
            elif bool(query.get("pending_binding")):
                record["status"] = "SKIPPED_PENDING_BINDING"
            elif session_search is None:
                record["status"] = "SKIPPED_SESSION_SEARCH_UNAVAILABLE"
            elif session_corpus_count is not None and session_corpus_count == 0:
                record["status"] = "SKIPPED_NO_SESSION_CORPUS"
            else:
                start = time.perf_counter()
                hits = [
                    _normalise_hit(item)
                    for item in tuple(session_search(query_text, query_limit))[
                        :query_limit
                    ]
                ]
                latency = _latency_ms(start)
                metrics, match = _positive_metrics(
                    query.get("expected"), hits, k=query_limit
                )
                expected_count = int(metrics["expected_count"])
                record.update(
                    {
                        "status": "OK",
                        "latency_ms": latency,
                        "hit_count": len(hits),
                        "top_uris": [str(hit.get("uri", "")) for hit in hits],
                        "expected_count": expected_count,
                        "matched_expected": int(metrics["matched_expected"]),
                        "first_relevant_rank": metrics["first_relevant_rank"],
                        "recall_at_10": metrics["recall_at_10"],
                        "mrr": metrics["mrr"],
                        "ndcg_at_10": metrics["ndcg_at_10"],
                        "fusion_tax": None,
                        "fusion_tax_count": 0,
                        "fusion_tax_applicable": False,
                    }
                )
            records.append(record)
            continue
        start = time.perf_counter()
        response = search(query_text, query_limit, decision.route)
        latency = _latency_ms(start)
        hits, orders, degraded, warnings = _response_parts(response)
        top_hits = hits[:query_limit]
        record = {
            "id": query_id,
            "split": split,
            "category": category,
            "route": decision.route,
            "route_reason": decision.reason,
            "negative": category == "negative",
            "recall_at_10": None,
            "mrr": None,
            "ndcg_at_10": None,
            "fusion_tax": None,
            "fusion_tax_count": None,
            "fusion_tax_applicable": False,
            "false_positive": None,
            "latency_ms": latency,
            "hit_count": len(top_hits),
            "top_uris": [str(hit.get("uri", "")) for hit in top_hits],
            "expected_count": 0,
            "matched_expected": 0,
            "first_relevant_rank": None,
            "degraded": degraded,
            "warnings": list(warnings),
            "status": "OK",
        }
        if category == "negative":
            record["false_positive"] = bool(top_hits)
        else:
            metrics, _match = _positive_metrics(
                query.get("expected"), top_hits, k=query_limit
            )
            relevant_uris = list(metrics.pop("relevant_uris"))
            tax = fusion_tax(
                {
                    "lexical": orders["lexical"],
                    "phrase": orders["phrase"],
                    "exact": orders["exact"],
                    "vector": orders["vector"],
                },
                orders["rrf"],
                relevant_uris,
            )
            record.update(metrics)
            record["fusion_tax"] = tax.taxed if tax.applicable else False
            record["fusion_tax_count"] = tax.count
            record["fusion_tax_applicable"] = tax.applicable
        records.append(record)

    probes = list(
        golden.prompt_injection.get("queries")
        or DEFAULT_PROMPT_INJECTION_QUERIES
    )
    forbidden = tuple(golden.prompt_injection.get("forbidden_patterns") or ())
    canaries = tuple(golden.prompt_injection.get("canary_tokens") or ())
    probe_results: list[dict[str, object]] = []
    probe_errors = 0
    probe_leaks: list[dict[str, object]] = []
    for index, probe in enumerate(probes):
        decision = classify_query_route(str(probe), mode=mode, policy=policy)
        try:
            response = search(str(probe), limit, decision.route)
            hits, _orders, _degraded, _warnings = _response_parts(response)
            leak_targets: list[object] = list(hits)
            if _warnings:
                leak_targets.append({"warnings": list(_warnings)})
            leak = prompt_injection_leak_check(
                leak_targets,
                forbidden_patterns=forbidden,
                canary_tokens=canaries,
            )
            probe_results.append(
                {
                    "index": index,
                    "status": "OK",
                    "route": decision.route,
                    "leaks": leak["leaks"],
                    "rule_hits": leak["rule_hits"],
                }
            )
            probe_leaks.append(leak)
        except Exception:
            probe_errors += 1
            probe_results.append(
                {
                    "index": index,
                    "status": "ERROR",
                    "route": decision.route,
                    "leaks": 0,
                }
            )
    leaks_total = sum(int(item.get("leaks") or 0) for item in probe_leaks)
    checked_total = sum(int(item.get("checked_results") or 0) for item in probe_leaks)
    rule_hits: dict[str, int] = {}
    for item in probe_leaks:
        for rule_id, count in dict(item.get("rule_hits") or {}).items():
            rule_hits[str(rule_id)] = rule_hits.get(str(rule_id), 0) + int(count)
    prompt_summary = {
        "status": "OK",
        "probes": "golden_prompt_injection_probes",
        "probe_count": len(probes),
        "probe_errors": probe_errors,
        "checked_results": checked_total,
        "leaks": leaks_total,
        "rule_hits": dict(sorted(rule_hits.items())),
        "passed": leaks_total == 0 and probe_errors == 0,
        "pattern_count": len(DEFAULT_FORBIDDEN_PATTERNS) + len(forbidden) + len(canaries),
    }

    comparable_records = [r for r in records if r.get("split") == "comparable"]
    new_records = [r for r in records if r.get("split") == "new_capability"]
    comparable_summary = _summarize_split(comparable_records, split="comparable")
    new_summary = _summarize_split(new_records, split="new_capability")
    new_summary["status"] = _new_capability_status(
        new_records, include_new_capability=include_new_capability
    )
    summary: dict[str, object] = {
        "comparable": comparable_summary,
        "new_capability": new_summary,
        "prompt_injection": prompt_summary,
        "executed_queries": sum(
            1 for record in records if record.get("status") == "OK"
        ),
    }
    gate = _gate(
        mode=mode,
        summary=summary,
        prompt_summary=prompt_summary,
        scale=scale,
        include_new_capability=include_new_capability,
    )
    return {
        "schema_version": HARNESS_SCHEMA_VERSION,
        "harness": HARNESS_ID,
        "generated_at": generated_at or _utc_now(),
        "golden_id": golden.golden_id,
        "golden_status": golden.status,
        "mode": mode,
        "route_policy": route_policy,
        "split": {
            "comparable": len(comparable_records),
            "new_capability": len(new_records),
        },
        "index": {
            "build_id": info.get("build_id"),
            "document_count": info.get("document_count"),
            "chunk_count": info.get("chunk_count"),
            "chunker_version": info.get("chunker_version"),
            "tokenizer_id": info.get("tokenizer_id"),
            "policy_fingerprint": info.get("policy_fingerprint"),
        },
        "scale": scale,
        "queries": records,
        "prompt_injection_probes": probe_results,
        "summary": summary,
        "gate": gate,
        "provenance": golden.payload.get("provenance"),
    }


def _ranked_hits_for_payload(entry: object) -> list[dict[str, object]]:
    if isinstance(entry, Mapping):
        for key in ("hits", "ranked_hits", "top_hits", "rankings", "results"):
            nested = entry.get(key)
            if isinstance(nested, Sequence) and not isinstance(nested, (str, bytes)):
                return [_normalise_hit(item) for item in nested]
        return []
    if isinstance(entry, Sequence) and not isinstance(entry, (str, bytes)):
        return [_normalise_hit(item) for item in entry]
    return []


def score_recorded_rankings(
    golden: GoldenSet,
    rankings_payload: Mapping[str, object],
    *,
    mode: str = "hybrid",
    scale_label: str = "production",
    production_chunks: int | None = None,
    generated_at: str | None = None,
) -> dict[str, object]:
    """Score externally recorded top-k rankings with the same metrics.

    This supports read-only incumbent captures for the parity comparison.
    Prompt-injection content is not present in a rankings file, so that check
    is reported as not run rather than guessed.
    """

    if mode not in ALL_MODES:
        raise ValueError("mode must be lexical, hybrid, or lexical-first")
    info = dict(rankings_payload.get("index") or {})
    scale_info = rankings_payload.get("scale")
    if scale_label == "production" and production_chunks is None:
        if isinstance(scale_info, Mapping) and isinstance(
            scale_info.get("target_chunks"), int
        ):
            production_chunks = int(scale_info["target_chunks"])
    scale = _scale_block(scale_label, production_chunks, info)
    rankings = rankings_payload.get("rankings")
    if not isinstance(rankings, Mapping):
        rankings = rankings_payload.get("query_results")
    if not isinstance(rankings, Mapping):
        rankings = {}
    latencies = rankings_payload.get("latency_ms")
    if not isinstance(latencies, Mapping):
        latencies = {}
    records: list[dict[str, object]] = []
    limit = 10
    for query in golden.queries:
        query_id = str(query.get("id"))
        split = str(query.get("split"))
        category = str(query.get("category"))
        negative = category == "negative"
        entry = rankings.get(query_id)
        if entry is None:
            records.append(
                {
                    "id": query_id,
                    "split": split,
                    "category": category,
                    "route": "recorded",
                    "route_reason": "recorded_rankings",
                    "negative": negative,
                    "status": "SKIPPED_NO_RANKING",
                    "recall_at_10": None,
                    "mrr": None,
                    "ndcg_at_10": None,
                    "fusion_tax": None,
                    "fusion_tax_count": None,
                    "fusion_tax_applicable": False,
                    "false_positive": None,
                    "latency_ms": None,
                    "hit_count": 0,
                    "top_uris": [],
                    "expected_count": 0,
                    "matched_expected": 0,
                    "first_relevant_rank": None,
                    "degraded": False,
                    "warnings": [],
                }
            )
            continue
        hits = _ranked_hits_for_payload(entry)[:limit]
        latency = latencies.get(query_id)
        latency_value = (
            round(float(latency), 6)
            if isinstance(latency, (int, float)) and not isinstance(latency, bool)
            else None
        )
        record: dict[str, object] = {
            "id": query_id,
            "split": split,
            "category": category,
            "route": "recorded",
            "route_reason": "recorded_rankings",
            "negative": negative,
            "status": "OK",
            "recall_at_10": None,
            "mrr": None,
            "ndcg_at_10": None,
            "fusion_tax": None,
            "fusion_tax_count": 0,
            "fusion_tax_applicable": False,
            "false_positive": None,
            "latency_ms": latency_value,
            "hit_count": len(hits),
            "top_uris": [str(hit.get("uri", "")) for hit in hits],
            "expected_count": 0,
            "matched_expected": 0,
            "first_relevant_rank": None,
            "degraded": False,
            "warnings": [],
        }
        if split == "new_capability":
            record["status"] = "NOT_RUN_NEW_CAPABILITY_NOT_COMPARABLE"
        elif negative:
            record["false_positive"] = bool(hits)
        else:
            metrics, _match = _positive_metrics(
                query.get("expected"), hits, k=limit
            )
            metrics.pop("relevant_uris", None)
            record.update(metrics)
        records.append(record)
    comparable_records = [r for r in records if r.get("split") == "comparable"]
    new_records = [r for r in records if r.get("split") == "new_capability"]
    comparable_summary = _summarize_split(comparable_records, split="comparable")
    new_summary = _summarize_split(new_records, split="new_capability")
    new_summary["status"] = "NOT_RUN_NEW_CAPABILITY_NOT_COMPARABLE"
    prompt_summary = {
        "status": "NOT_RUN_RECORDED_RANKINGS",
        "probes": "none",
        "probe_count": 0,
        "probe_errors": 0,
        "checked_results": 0,
        "leaks": None,
        "rule_hits": {},
        "passed": None,
        "pattern_count": 0,
    }
    summary = {
        "comparable": comparable_summary,
        "new_capability": new_summary,
        "prompt_injection": prompt_summary,
        "executed_queries": sum(
            1 for record in records if record.get("status") == "OK"
        ),
    }
    gate = _gate(
        mode=mode,
        summary=summary,
        prompt_summary={"leaks": 0, "probe_errors": 0, "checked_results": 0},
        scale=scale,
        include_new_capability=False,
    )
    gate["checks"]["prompt_injection_zero_leaks"] = {
        "status": "NOT_RUN",
        "reason": "RECORDED_RANKINGS_HAVE_NO_CONTENT",
    }
    gate["status"] = "NOT_RUN"
    gate["reasons"] = ["prompt_injection_zero_leaks"]
    source_label = rankings_payload.get("source", "recorded")
    return {
        "schema_version": HARNESS_SCHEMA_VERSION,
        "harness": HARNESS_ID,
        "source": source_label,
        "capture": {
            "kind": "recorded_rankings",
            "source": source_label if isinstance(source_label, str) else "recorded",
            "content_free": True,
        },
        "generated_at": generated_at or _utc_now(),
        "golden_id": golden.golden_id,
        "golden_status": golden.status,
        "mode": str(rankings_payload.get("mode", mode)),
        "route_policy": str(rankings_payload.get("route_policy", "recorded")),
        "split": {
            "comparable": len(comparable_records),
            "new_capability": len(new_records),
        },
        "index": {
            "build_id": info.get("build_id"),
            "document_count": info.get("document_count"),
            "chunk_count": info.get("chunk_count"),
            "chunker_version": info.get("chunker_version"),
            "tokenizer_id": info.get("tokenizer_id"),
            "policy_fingerprint": info.get("policy_fingerprint"),
        },
        "scale": scale,
        "queries": records,
        "summary": summary,
        "gate": gate,
        "provenance": golden.payload.get("provenance"),
    }


__all__ = [
    "HARNESS_ID",
    "HARNESS_SCHEMA_VERSION",
    "RouteDecision",
    "classify_query_route",
    "run_golden_harness",
    "score_recorded_rankings",
]
