"""Golden-set evaluation, wall-clock harness, and tool parity helpers.

WP-D keeps the harness portable: queries, thresholds, and indexes are
configuration or caller inputs.  No silo host, path, or secret is embedded in
this package.
"""

from __future__ import annotations

from .golden import (
    COMPARABLE_COUNT,
    NEW_CAPABILITY_COUNT,
    GoldenSet,
    GoldenValidationError,
    load_golden,
    validate_golden,
)
from .harness import (
    classify_query_route,
    run_golden_harness,
    score_recorded_rankings,
)
from .metrics import (
    fusion_tax,
    latency_percentile,
    ndcg_at_k,
    negative_false_positive_rate,
    prompt_injection_leak_check,
    recall_at_k,
    reciprocal_rank,
    summarize_latency,
)
from .parity import (
    DERIVED_BENCHMARK_CHUNKS,
    DUAL_RUN_DAYS,
    DUAL_RUN_QUERIES,
    NDCG_FACTOR,
    NEW_CAPABILITY_RECALL_MIN,
    P95_HYBRID_MS,
    P95_LEXICAL_MS,
    PROJECTED_PRODUCTION_LOWER_BOUND_CHUNKS,
    RECALL_TOLERANCE,
    append_dual_run_record,
    dual_run_status,
    evaluate_parity,
)
from .tool_parity import (
    ToolParityError,
    evaluate_tool_parity,
    load_disposition,
    load_inventory,
)

__all__ = [
    "COMPARABLE_COUNT",
    "DERIVED_BENCHMARK_CHUNKS",
    "DUAL_RUN_DAYS",
    "DUAL_RUN_QUERIES",
    "GoldenSet",
    "GoldenValidationError",
    "NDCG_FACTOR",
    "NEW_CAPABILITY_COUNT",
    "NEW_CAPABILITY_RECALL_MIN",
    "P95_HYBRID_MS",
    "P95_LEXICAL_MS",
    "PROJECTED_PRODUCTION_LOWER_BOUND_CHUNKS",
    "RECALL_TOLERANCE",
    "ToolParityError",
    "append_dual_run_record",
    "classify_query_route",
    "dual_run_status",
    "evaluate_parity",
    "evaluate_tool_parity",
    "fusion_tax",
    "latency_percentile",
    "load_disposition",
    "load_golden",
    "load_inventory",
    "ndcg_at_k",
    "negative_false_positive_rate",
    "prompt_injection_leak_check",
    "recall_at_k",
    "reciprocal_rank",
    "run_golden_harness",
    "score_recorded_rankings",
    "summarize_latency",
    "validate_golden",
]
