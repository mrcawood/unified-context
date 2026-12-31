"""Strict, content-free telemetry event schema.

Every event is an allowlisted JSON object.  Unknown keys, free-text values,
paths, URIs, overlong strings, and secret-shaped values are rejected.  There is
no free-text note or error message field.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import re
from typing import Any, Mapping, Sequence
import unicodedata
import uuid

from ..errors import ErrorCode
from .errors import TelemetryValidationError

TELEMETRY_SCHEMA_VERSION = "1.0.0"
MAX_EVENT_BYTES = 4096
MAX_TOKEN_CHARS = 128
MAX_IDENTIFIER_CHARS = 128

_EVENT_ID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_GOLDEN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$")
_QUERY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{10,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{10,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}\b"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{12,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*\b"),
    re.compile(r"-----BEGIN[ A-Z0-9_-]*PRIVATE KEY-----"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{8,}", re.IGNORECASE),
    re.compile(r"https?://[^/\s:@]+:[^@\s]+@"),
)

EVENT_TYPES = ("retrieval", "index", "evaluation", "ops")
STATUS_VALUES = frozenset(
    {"ok", "error", "degraded", "pass", "fail", "denied", "skipped", "timeout"}
)
ROUTE_VALUES = frozenset(
    {"lexical", "hybrid", "lexical-first", "exact", "not_applicable"}
)
CACHE_STATES = frozenset({"hit", "miss", "partial", "not_applicable"})
OUTCOME_VALUES = frozenset(
    {"ok", "error", "denied", "timeout", "not_applicable"}
)
OUTCOME_ALIASES = {
    "OK": "ok",
    "ERROR": "error",
    "DENIED": "denied",
    "TIMEOUT": "timeout",
}
GOLDEN_STATUSES = frozenset({"SEED", "PROVISIONAL", "FROZEN"})
MODES = frozenset({"lexical", "hybrid", "lexical-first"})
SCALE_LABELS = frozenset({"derived", "production", "synthetic", "unknown"})
GATE_STATUSES = frozenset({"PASS", "FAIL", "NOT_RUN"})
GATE_CHECK_STATUSES = frozenset({"PASS", "FAIL", "NOT_RUN", "NOT_APPLICABLE"})
EVAL_QUERY_STATUSES = frozenset(
    {
        "OK",
        "ERROR",
        "SKIPPED_PENDING_SESSION_FIXTURES",
        "SKIPPED_PENDING_BINDING",
        "SKIPPED_SESSION_SEARCH_UNAVAILABLE",
        "SKIPPED_NO_SESSION_CORPUS",
    }
)
ROUTE_REASON_CODES = frozenset(
    {
        "mode_lexical_only",
        "empty_query",
        "exact_phrase_shape",
        "policy_identifier",
        "identifier_or_path_shape",
        "conceptual_question",
        "conceptual_query",
        "recorded_rankings",
        "not_applicable",
    }
)
WARNING_CODES = frozenset(
    {
        "VECTOR_UNAVAILABLE",
        "LEXICAL_ONLY",
        "VECTOR_MODEL_MISMATCH",
        "SESSION_QUERY_FAILED",
        "POLICY_FALLBACK_GENERIC",
        "OPTIONAL_SOURCE_INCOMPLETE",
        "REQUIRED_SOURCE_INCOMPLETE",
        "CACHE_PARTIAL",
        "DEGRADED_SEARCH",
        "warning.working_status",
        "warning.low_authority_tier",
        "warning.session_demoted",
        "warning.synthetic",
    }
)
STRENGTH_BANDS = frozenset(
    {
        "exact",
        "strong",
        "moderate",
        "weak",
        "none",
        "high",
        "medium",
        "low",
        "lexical",
        "vector",
        "phrase",
        "rrf",
    }
)
GATE_CHECK_KEYS = frozenset(
    {
        "latency_budget",
        "prompt_injection_zero_leaks",
        "scale_satisfied",
        "hybrid_vector_leg",
        "new_capability_absolute",
        "new_capability",
    }
)
ERROR_CODES = frozenset(str(code) for code in ErrorCode) | frozenset(
    {
        "TELEMETRY_DISABLED",
        "TELEMETRY_KEY_MISSING",
        "TELEMETRY_KEY_UNSAFE",
        "TELEMETRY_KEY_INVALID",
        "TELEMETRY_STORE_UNAVAILABLE",
        "TELEMETRY_STORE_CORRUPT",
        "TELEMETRY_WRITE_FAILED",
        "TELEMETRY_SCHEMA_INVALID",
        "TELEMETRY_EPOCH_INVALID",
        "TELEMETRY_VALIDATION_FAILED",
        "NO_OPEN_EPOCH",
        "DETAIL_TRUNCATED",
    }
)

ENVELOPE_FIELDS = frozenset(
    {
        "schema_version",
        "event_id",
        "event_type",
        "ts",
        "epoch_id",
        "build_id",
        "policy_fingerprint",
        "config_fingerprint",
        "key_id",
        "status",
        "error_code",
    }
)
RETRIEVAL_FIELDS = frozenset(
    {
        "client",
        "tool",
        "outcome",
        "silo",
        "route",
        "route_policy",
        "verbosity",
        "limit",
        "query_fingerprint",
        "latency_ms",
        "cache_state",
        "degraded",
        "result_count",
        "strength_summary",
        "source_instance_count",
    }
)
INDEX_FIELDS = frozenset(
    {
        "action",
        "cycle_id",
        "duration_ms",
        "document_count",
        "chunk_count",
        "source_count",
        "activated",
        "pruned_count",
    }
)
EVALUATION_FIELDS = frozenset(
    {
        "run_id",
        "golden_id",
        "golden_status",
        "mode",
        "route_policy",
        "scale_label",
        "production_claim",
        "target_chunks",
        "actual_chunks",
        "scale_satisfied",
        "comparable_declared_count",
        "comparable_executed",
        "queries_executed",
        "degraded_queries",
        "gate_status",
        "gate_checks",
        "recall_at_10",
        "ndcg_at_10",
        "precision_at_10",
        "latency_p95_ms",
        "leak_count",
        "negative_false_positive_rate",
    }
)
OPS_FIELDS = frozenset(
    {
        "action",
        "duration_ms",
        "receipt_fingerprint",
        "artifact_fingerprint",
    }
)
EVENT_FIELDS = {
    "retrieval": RETRIEVAL_FIELDS,
    "index": INDEX_FIELDS,
    "evaluation": EVALUATION_FIELDS,
    "ops": OPS_FIELDS,
}
EVAL_QUERY_FIELDS = frozenset(
    {
        "query_id",
        "status",
        "route_reason_code",
        "warning_codes",
        "matched_expected",
        "first_relevant_rank",
        "recall_at_10",
        "ndcg_at_10",
        "latency_ms",
    }
)


def _fail(field_name: str, message: str) -> None:
    raise TelemetryValidationError(f"{field_name}: {message}", field_name=field_name)


def _require(condition: bool, field_name: str, message: str) -> None:
    if not condition:
        _fail(field_name, message)


def _check_content_free(value: str, field_name: str) -> None:
    for pattern in _SECRET_PATTERNS:
        if pattern.search(value):
            _fail(field_name, "contains a secret-shaped value")


def _token(
    value: object,
    field_name: str,
    *,
    max_chars: int = MAX_TOKEN_CHARS,
) -> str:
    _require(isinstance(value, str), field_name, "must be a string")
    _require(bool(value) and len(value) <= max_chars, field_name, "is empty or overlong")
    _require(_TOKEN_RE.fullmatch(value) is not None, field_name, "must be a bounded token")
    _check_content_free(value, field_name)
    return value


def _identifier(value: object, field_name: str) -> str:
    return _token(value, field_name, max_chars=MAX_IDENTIFIER_CHARS)


def _optional_token(value: object, field_name: str, *, max_chars: int = MAX_TOKEN_CHARS) -> str | None:
    if value is None:
        return None
    return _token(value, field_name, max_chars=max_chars)


def _golden_id(value: object, field_name: str) -> str:
    _require(isinstance(value, str), field_name, "must be a string")
    _require(
        _GOLDEN_ID_RE.fullmatch(value) is not None,
        field_name,
        "must be a lowercase golden identifier",
    )
    _check_content_free(value, field_name)
    return value


def _query_id(value: object, field_name: str) -> str:
    _require(isinstance(value, str), field_name, "must be a string")
    _require(
        _QUERY_ID_RE.fullmatch(value) is not None,
        field_name,
        "must be a bounded query identifier",
    )
    _check_content_free(value, field_name)
    return value


def _hex64(value: object, field_name: str) -> str:
    _require(isinstance(value, str), field_name, "must be a string")
    _require(_HEX64_RE.fullmatch(value) is not None, field_name, "must be 64 lowercase hex characters")
    return value


def _optional_hex64(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    return _hex64(value, field_name)


def _boolean(value: object, field_name: str) -> bool:
    _require(isinstance(value, bool), field_name, "must be a boolean")
    return value


def _integer(
    value: object,
    field_name: str,
    *,
    minimum: int = 0,
    maximum: int | None = None,
) -> int:
    _require(
        isinstance(value, int) and not isinstance(value, bool),
        field_name,
        "must be an integer",
    )
    _require(value >= minimum, field_name, f"must be >= {minimum}")
    if maximum is not None:
        _require(value <= maximum, field_name, f"must be <= {maximum}")
    return value


def _optional_integer(
    value: object,
    field_name: str,
    *,
    minimum: int = 0,
    maximum: int | None = None,
) -> int | None:
    if value is None:
        return None
    return _integer(value, field_name, minimum=minimum, maximum=maximum)


def _number(
    value: object,
    field_name: str,
    *,
    minimum: float = 0.0,
    maximum: float | None = None,
) -> float:
    _require(
        isinstance(value, (int, float)) and not isinstance(value, bool),
        field_name,
        "must be a number",
    )
    result = float(value)
    _require(math.isfinite(result), field_name, "must be finite")
    _require(result >= minimum, field_name, f"must be >= {minimum}")
    if maximum is not None:
        _require(result <= maximum, field_name, f"must be <= {maximum}")
    return result


def _optional_number(
    value: object,
    field_name: str,
    *,
    minimum: float = 0.0,
    maximum: float | None = None,
) -> float | None:
    if value is None:
        return None
    return _number(value, field_name, minimum=minimum, maximum=maximum)


def _unit_interval(value: object, field_name: str) -> float | None:
    return _optional_number(value, field_name, minimum=0.0, maximum=1.0)


def _utc_timestamp(value: object, field_name: str = "ts") -> str:
    _require(isinstance(value, str) and bool(value), field_name, "must be a timestamp string")
    _require(len(value) <= 64, field_name, "is overlong")
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        _fail(field_name, "must be an ISO 8601 timestamp")
    _require(parsed.tzinfo is not None, field_name, "must include a timezone")
    offset = parsed.utcoffset()
    _require(offset is not None and offset.total_seconds() == 0, field_name, "must be UTC")
    return parsed.astimezone(timezone.utc).isoformat()


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _event_id(value: object) -> str:
    _require(isinstance(value, str) and bool(value), "event_id", "must be a UUID string")
    _require(
        _EVENT_ID_RE.fullmatch(value) is not None,
        "event_id",
        "must be a lowercase UUID with a supported version",
    )
    return value


def _status(value: object, field_name: str = "status") -> str:
    _require(isinstance(value, str), field_name, "must be a string")
    _require(value in STATUS_VALUES, field_name, "is not a bounded status")
    return value


def _error_code(value: object, field_name: str = "error_code") -> str | None:
    if value is None:
        return None
    _require(isinstance(value, str), field_name, "must be a string or null")
    _require(value in ERROR_CODES, field_name, "is not a bounded error code")
    return value


def _gate_checks(value: object) -> dict[str, str]:
    if value is None:
        return {}
    _require(isinstance(value, Mapping), "gate_checks", "must be an object")
    _require(len(value) <= 16, "gate_checks", "contains too many entries")
    result: dict[str, str] = {}
    for key, item in value.items():
        _require(isinstance(key, str) and key in GATE_CHECK_KEYS, "gate_checks", "contains an unknown check name")
        if isinstance(item, bool):
            result[key] = "PASS" if item else "FAIL"
            continue
        _require(
            isinstance(item, str) and item in GATE_CHECK_STATUSES,
            f"gate_checks.{key}",
            "must be a bounded gate status",
        )
        result[key] = item
    return result


def _strength_summary(value: object) -> dict[str, int] | None:
    if value is None:
        return None
    _require(isinstance(value, Mapping), "strength_summary", "must be an object")
    _require(len(value) <= 8, "strength_summary", "contains too many bands")
    result: dict[str, int] = {}
    for key, item in value.items():
        _require(
            isinstance(key, str) and key in STRENGTH_BANDS,
            "strength_summary",
            "contains an unknown strength band",
        )
        result[key] = _integer(item, f"strength_summary.{key}", minimum=0)
    return result


def _warning_codes(value: object) -> list[str]:
    if value is None:
        return []
    _require(
        isinstance(value, (list, tuple)),
        "warning_codes",
        "must be an array",
    )
    _require(len(value) <= 16, "warning_codes", "contains too many entries")
    result: list[str] = []
    for index, item in enumerate(value):
        field = f"warning_codes[{index}]"
        _require(isinstance(item, str) and bool(item), field, "must be a string")
        _require(
            item in WARNING_CODES or item.startswith("warning."),
            field,
            "is not an allowlisted warning code",
        )
        _token(item, field)
        result.append(item)
    return result


def _route_reason_code(value: object) -> str | None:
    if value is None:
        return None
    _require(isinstance(value, str), "route_reason_code", "must be a string or null")
    _require(value in ROUTE_REASON_CODES, "route_reason_code", "is not a bounded route reason code")
    return value


def _validate_retrieval_fields(data: Mapping[str, Any]) -> dict[str, Any]:
    tool = _token(data.get("tool"), "tool", max_chars=64)
    raw_outcome = data.get("outcome", "ok")
    _require(isinstance(raw_outcome, str), "outcome", "must be a string")
    outcome = OUTCOME_ALIASES.get(raw_outcome, raw_outcome)
    _require(outcome in OUTCOME_VALUES, "outcome", "is not a bounded outcome")
    route = data.get("route", "not_applicable")
    _require(isinstance(route, str) and route in ROUTE_VALUES, "route", "is not a bounded route")
    cache_state = data.get("cache_state", "not_applicable")
    _require(
        isinstance(cache_state, str) and cache_state in CACHE_STATES,
        "cache_state",
        "is not a bounded cache state",
    )
    latency = data.get("latency_ms")
    _require(latency is not None, "latency_ms", "is required")
    query_fingerprint = _optional_hex64(data.get("query_fingerprint"), "query_fingerprint")
    key_id = _optional_token(data.get("key_id"), "key_id", max_chars=64)
    if query_fingerprint is not None:
        _require(key_id is not None, "key_id", "is required when query_fingerprint is present")
    else:
        _require(key_id is None, "key_id", "must be null when query_fingerprint is absent")
    return {
        "client": _token(data.get("client", "local"), "client", max_chars=64),
        "tool": tool,
        "outcome": outcome,
        "silo": _optional_token(data.get("silo"), "silo", max_chars=64),
        "route": route,
        "route_policy": _optional_token(data.get("route_policy"), "route_policy", max_chars=64),
        "verbosity": _optional_integer(data.get("verbosity"), "verbosity", minimum=0, maximum=5),
        "limit": _optional_integer(data.get("limit"), "limit", minimum=0, maximum=10_000),
        "query_fingerprint": query_fingerprint,
        "latency_ms": _number(latency, "latency_ms", minimum=0.0, maximum=3_600_000.0),
        "cache_state": cache_state,
        "degraded": _boolean(data.get("degraded", False), "degraded"),
        "result_count": _integer(data.get("result_count", 0), "result_count", minimum=0),
        "strength_summary": _strength_summary(data.get("strength_summary")),
        "source_instance_count": _integer(
            data.get("source_instance_count", 0), "source_instance_count", minimum=0
        ),
    }


def _validate_index_fields(data: Mapping[str, Any]) -> dict[str, Any]:
    action = _token(data.get("action"), "action", max_chars=64)
    return {
        "action": action,
        "cycle_id": _optional_token(data.get("cycle_id"), "cycle_id", max_chars=64),
        "duration_ms": _optional_number(data.get("duration_ms"), "duration_ms", maximum=86_400_000.0),
        "document_count": _integer(data.get("document_count", 0), "document_count", minimum=0),
        "chunk_count": _integer(data.get("chunk_count", 0), "chunk_count", minimum=0),
        "source_count": _integer(data.get("source_count", 0), "source_count", minimum=0),
        "activated": _boolean(data.get("activated", False), "activated"),
        "pruned_count": _integer(data.get("pruned_count", 0), "pruned_count", minimum=0),
    }


def _validate_evaluation_fields(data: Mapping[str, Any]) -> dict[str, Any]:
    run_id = _token(data.get("run_id"), "run_id", max_chars=96)
    golden_id = _golden_id(data.get("golden_id"), "golden_id")
    golden_status = data.get("golden_status")
    _require(
        isinstance(golden_status, str) and golden_status in GOLDEN_STATUSES,
        "golden_status",
        "must be SEED, PROVISIONAL, or FROZEN",
    )
    mode = data.get("mode")
    _require(isinstance(mode, str) and mode in MODES, "mode", "must be lexical, hybrid, or lexical-first")
    route_policy = _token(data.get("route_policy"), "route_policy", max_chars=64)
    scale_label = data.get("scale_label")
    _require(
        isinstance(scale_label, str) and scale_label in SCALE_LABELS,
        "scale_label",
        "must be derived, production, synthetic, or unknown",
    )
    gate_status = data.get("gate_status")
    _require(
        isinstance(gate_status, str) and gate_status in GATE_STATUSES,
        "gate_status",
        "must be PASS, FAIL, or NOT_RUN",
    )
    gate_checks = _gate_checks(data.get("gate_checks"))
    return {
        "run_id": run_id,
        "golden_id": golden_id,
        "golden_status": golden_status,
        "mode": mode,
        "route_policy": route_policy,
        "scale_label": scale_label,
        "production_claim": _boolean(data.get("production_claim", False), "production_claim"),
        "target_chunks": _optional_integer(data.get("target_chunks"), "target_chunks", minimum=0),
        "actual_chunks": _optional_integer(data.get("actual_chunks"), "actual_chunks", minimum=0),
        "scale_satisfied": _boolean(data.get("scale_satisfied", False), "scale_satisfied"),
        "comparable_declared_count": _integer(
            data.get("comparable_declared_count", 0), "comparable_declared_count", minimum=0
        ),
        "comparable_executed": _integer(
            data.get("comparable_executed", 0), "comparable_executed", minimum=0
        ),
        "queries_executed": _integer(
            data.get("queries_executed", 0), "queries_executed", minimum=0
        ),
        "degraded_queries": _integer(
            data.get("degraded_queries", 0), "degraded_queries", minimum=0
        ),
        "gate_status": gate_status,
        "gate_checks": gate_checks,
        "recall_at_10": _unit_interval(data.get("recall_at_10"), "recall_at_10"),
        "ndcg_at_10": _unit_interval(data.get("ndcg_at_10"), "ndcg_at_10"),
        "precision_at_10": _unit_interval(data.get("precision_at_10"), "precision_at_10"),
        "latency_p95_ms": _optional_number(
            data.get("latency_p95_ms"), "latency_p95_ms", maximum=3_600_000.0
        ),
        "leak_count": _optional_integer(data.get("leak_count"), "leak_count", minimum=0),
        "negative_false_positive_rate": _unit_interval(
            data.get("negative_false_positive_rate"), "negative_false_positive_rate"
        ),
    }


def _validate_ops_fields(data: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "action": _token(data.get("action"), "action", max_chars=64),
        "duration_ms": _optional_number(data.get("duration_ms"), "duration_ms", maximum=86_400_000.0),
        "receipt_fingerprint": _optional_hex64(
            data.get("receipt_fingerprint"), "receipt_fingerprint"
        ),
        "artifact_fingerprint": _optional_hex64(
            data.get("artifact_fingerprint"), "artifact_fingerprint"
        ),
    }


def validate_event(event: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize one telemetry event.

    Unknown fields are rejected.  The returned mapping is a strict JSON-safe
    dictionary with every envelope field present.
    """

    _require(isinstance(event, Mapping), "event", "must be an object")
    for key in event:
        _require(isinstance(key, str) and bool(key), "event", "keys must be non-empty strings")
    schema_version = event.get("schema_version")
    _require(
        schema_version == TELEMETRY_SCHEMA_VERSION,
        "schema_version",
        f"must be {TELEMETRY_SCHEMA_VERSION}",
    )
    event_type = event.get("event_type")
    _require(
        isinstance(event_type, str) and event_type in EVENT_TYPES,
        "event_type",
        "must be retrieval, index, evaluation, or ops",
    )
    allowed = ENVELOPE_FIELDS | EVENT_FIELDS[event_type]
    unknown = sorted(set(event) - allowed)
    if unknown:
        _fail("event", "contains an unknown field: " + ", ".join(unknown))
    status = _status(event.get("status"))
    error_code = _error_code(event.get("error_code"))
    envelope = {
        "schema_version": TELEMETRY_SCHEMA_VERSION,
        "event_id": _event_id(event.get("event_id")),
        "event_type": event_type,
        "ts": _utc_timestamp(event.get("ts")),
        "epoch_id": _optional_token(event.get("epoch_id"), "epoch_id", max_chars=96),
        "build_id": _optional_token(event.get("build_id"), "build_id", max_chars=96),
        "policy_fingerprint": _optional_hex64(
            event.get("policy_fingerprint"), "policy_fingerprint"
        ),
        "config_fingerprint": _optional_hex64(
            event.get("config_fingerprint"), "config_fingerprint"
        ),
        "key_id": None,
        "status": status,
        "error_code": error_code,
    }
    if event_type == "retrieval":
        fields = _validate_retrieval_fields(event)
        # Retrieval validation owns key_id / query_fingerprint coupling.
        envelope["key_id"] = _optional_token(event.get("key_id"), "key_id", max_chars=64)
        if fields["query_fingerprint"] is not None:
            _require(
                envelope["key_id"] is not None,
                "key_id",
                "is required when query_fingerprint is present",
            )
        else:
            _require(
                envelope["key_id"] is None,
                "key_id",
                "must be null when query_fingerprint is absent",
            )
    elif event_type == "index":
        fields = _validate_index_fields(event)
        envelope["key_id"] = _optional_token(event.get("key_id"), "key_id", max_chars=64)
        _require(
            envelope["key_id"] is None,
            "key_id",
            "must be null without a query fingerprint",
        )
    elif event_type == "evaluation":
        fields = _validate_evaluation_fields(event)
        envelope["key_id"] = _optional_token(event.get("key_id"), "key_id", max_chars=64)
        _require(
            envelope["key_id"] is None,
            "key_id",
            "must be null without a query fingerprint",
        )
    else:
        fields = _validate_ops_fields(event)
        envelope["key_id"] = _optional_token(event.get("key_id"), "key_id", max_chars=64)
        _require(
            envelope["key_id"] is None,
            "key_id",
            "must be null without a query fingerprint",
        )
    normalized = {**envelope, **fields}
    encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":"), allow_nan=False)
    _require(
        len(encoded.encode("utf-8")) <= MAX_EVENT_BYTES,
        "event",
        "serialized size exceeds the bounded maximum",
    )
    return json.loads(encoded)


def make_event(
    event_type: str,
    *,
    event_id: str | None = None,
    ts: str | None = None,
    status: str | None = None,
    error_code: str | None = None,
    epoch_id: str | None = None,
    build_id: str | None = None,
    policy_fingerprint: str | None = None,
    config_fingerprint: str | None = None,
    key_id: str | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """Build and validate one telemetry event with bounded defaults."""

    _require(
        isinstance(event_type, str) and event_type in EVENT_TYPES,
        "event_type",
        "must be retrieval, index, evaluation, or ops",
    )
    if status is None:
        if event_type == "evaluation":
            gate = fields.get("gate_status")
            status = "pass" if gate == "PASS" else "fail" if gate == "FAIL" else "ok"
        elif event_type == "retrieval":
            raw_outcome = fields.get("outcome", "ok")
            outcome = OUTCOME_ALIASES.get(str(raw_outcome), raw_outcome)
            if outcome == "error":
                status = "error"
            elif outcome == "denied":
                status = "denied"
            elif outcome == "timeout":
                status = "timeout"
            else:
                status = "ok"
        else:
            status = "ok"
    payload: dict[str, Any] = {
        "schema_version": TELEMETRY_SCHEMA_VERSION,
        "event_id": event_id or str(uuid.uuid4()),
        "event_type": event_type,
        "ts": ts or utc_now(),
        "epoch_id": epoch_id,
        "build_id": build_id,
        "policy_fingerprint": policy_fingerprint,
        "config_fingerprint": config_fingerprint,
        "key_id": key_id,
        "status": status,
        "error_code": error_code,
    }
    for key, value in fields.items():
        if key in ENVELOPE_FIELDS:
            _fail(key, "must be supplied through the envelope arguments")
        payload[key] = value
    return validate_event(payload)


def validate_eval_query(row: Mapping[str, Any]) -> dict[str, Any]:
    """Validate one content-free per-query evaluation metric row."""

    _require(isinstance(row, Mapping), "eval_query", "must be an object")
    unknown = sorted(set(row) - EVAL_QUERY_FIELDS)
    if unknown:
        _fail("eval_query", "contains an unknown field: " + ", ".join(unknown))
    query_id = _query_id(row.get("query_id"), "query_id")
    status = row.get("status", "OK")
    _require(
        isinstance(status, str) and status in EVAL_QUERY_STATUSES,
        "status",
        "is not a bounded evaluation query status",
    )
    normalized = {
        "query_id": query_id,
        "status": status,
        "route_reason_code": _route_reason_code(row.get("route_reason_code")),
        "warning_codes": _warning_codes(row.get("warning_codes")),
        "matched_expected": _optional_integer(
            row.get("matched_expected"), "matched_expected", minimum=0
        ),
        "first_relevant_rank": _optional_integer(
            row.get("first_relevant_rank"), "first_relevant_rank", minimum=1
        ),
        "recall_at_10": _unit_interval(row.get("recall_at_10"), "recall_at_10"),
        "ndcg_at_10": _unit_interval(row.get("ndcg_at_10"), "ndcg_at_10"),
        "latency_ms": _optional_number(row.get("latency_ms"), "latency_ms", maximum=3_600_000.0),
    }
    encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":"), allow_nan=False)
    _require(
        len(encoded.encode("utf-8")) <= MAX_EVENT_BYTES,
        "eval_query",
        "serialized size exceeds the bounded maximum",
    )
    return json.loads(encoded)


def validate_eval_queries(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if isinstance(rows, (str, bytes)) or not isinstance(rows, Sequence):
        _fail("eval_queries", "must be an array")
    _require(len(rows) <= 1000, "eval_queries", "contains too many rows")
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for row in rows:
        normalized = validate_eval_query(row)
        query_id = normalized["query_id"]
        _require(query_id not in seen, "query_id", "is duplicated in the evaluation run")
        seen.add(query_id)
        result.append(normalized)
    return result


def normalize_query_text(query: str) -> str:
    """Deterministic query normalization used before keyed fingerprinting."""

    if not isinstance(query, str):
        raise TelemetryValidationError("query: must be a string", field_name="query")
    text = unicodedata.normalize("NFKC", query)
    return " ".join(text.casefold().split())


__all__ = [
    "CACHE_STATES",
    "ENVELOPE_FIELDS",
    "ERROR_CODES",
    "EVALUATION_FIELDS",
    "EVAL_QUERY_FIELDS",
    "EVAL_QUERY_STATUSES",
    "EVENT_FIELDS",
    "EVENT_TYPES",
    "GATE_CHECK_KEYS",
    "GATE_STATUSES",
    "GOLDEN_STATUSES",
    "INDEX_FIELDS",
    "MAX_EVENT_BYTES",
    "MODES",
    "OPS_FIELDS",
    "OUTCOME_VALUES",
    "RETRIEVAL_FIELDS",
    "ROUTE_REASON_CODES",
    "ROUTE_VALUES",
    "SCALE_LABELS",
    "STATUS_VALUES",
    "TELEMETRY_SCHEMA_VERSION",
    "WARNING_CODES",
    "make_event",
    "normalize_query_text",
    "utc_now",
    "validate_eval_queries",
    "validate_eval_query",
    "validate_event",
]
