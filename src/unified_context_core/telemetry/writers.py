"""Content-free event writer mappings for adapter, CLI, golden, index, and ops.

This module keeps the mapping from existing content-free audit records and
reports into the strict telemetry event contract in one place.  Retrieval and
tool events are fail-open; golden evaluation events are synchronous and fail
closed; index and ops events are synchronous single-event writes whose failure
is recorded by the sink without failing the surrounding operation.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any, Iterable, Iterator, Mapping, Sequence
import uuid

from .errors import TelemetryWriteError
from .schema import (
    ERROR_CODES,
    EVAL_QUERY_STATUSES,
    GATE_CHECK_STATUSES,
    GATE_CHECK_KEYS,
    GATE_STATUSES,
    GOLDEN_STATUSES,
    MODES,
    OUTCOME_ALIASES,
    OUTCOME_VALUES,
    ROUTE_REASON_CODES,
    SCALE_LABELS,
    WARNING_CODES,
    make_event,
)
from .sink import (
    NullTelemetrySink,
    SQLiteTelemetrySink,
    TelemetrySink,
    build_telemetry_sink,
)
from .store import TelemetryStore

_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_AUTH_ERROR_CODES = frozenset(
    {
        "MISSING_TOKEN",
        "INVALID_TOKEN",
        "EXPIRED_TOKEN",
        "INVALID_CONTENT_LENGTH",
        "REQUEST_TOO_LARGE",
        "AUTH_TOKEN_FILE_REQUIRED",
    }
)


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _bounded_token(value: object, *, max_chars: int) -> str | None:
    if not isinstance(value, str) or not value or len(value) > max_chars:
        return None
    if _TOKEN_RE.fullmatch(value) is None:
        return None
    return value


def _hex64(value: object) -> str | None:
    if isinstance(value, str) and _HEX64_RE.fullmatch(value):
        return value
    return None


def _normalize_ts(value: object) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 64:
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc).isoformat()


def _int_value(value: object, *, minimum: int = 0) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        return None
    return int(value)


def _float_value(
    value: object, *, minimum: float = 0.0, maximum: float | None = None
) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    if not math.isfinite(result) or result < minimum:
        return None
    if maximum is not None and result > maximum:
        return None
    return result


def _unit_value(value: object) -> float | None:
    return _float_value(value, minimum=0.0, maximum=1.0)


def map_error_code(value: object) -> str | None:
    """Map an existing bounded error token to the telemetry error enum."""

    if value is None:
        return None
    if not isinstance(value, str) or not value:
        return None
    if value in ERROR_CODES:
        return value
    upper = value.upper()
    if upper in {"OK", "NONE", "NULL"}:
        return None
    if upper in ERROR_CODES:
        return upper
    if upper in _AUTH_ERROR_CODES:
        return "POLICY_VIOLATION"
    if upper in {"TIMEOUT", "TOOL_TIMEOUT"}:
        return "TIMEOUT"
    return "INTERNAL"


def config_fingerprint(config: object) -> str | None:
    """Return the telemetry config fingerprint without telemetry settings."""

    if config is None:
        return None
    payload: object = None
    getter = getattr(config, "to_fingerprint_dict", None)
    try:
        if callable(getter):
            payload = getter()
        else:
            raw = getattr(config, "to_dict", None)
            if callable(raw):
                value = raw()
                if isinstance(value, Mapping):
                    payload = {
                        key: item
                        for key, item in value.items()
                        if key != "telemetry"
                    }
    except Exception:
        payload = None
    if not isinstance(payload, Mapping):
        return None
    try:
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(encoded).hexdigest()


def policy_fingerprint(
    policy: object = None,
    *,
    metadata: object = None,
    config: object = None,
) -> str | None:
    """Return a policy fingerprint when the policy/metadata exposes one."""

    if metadata is not None:
        direct = _hex64(getattr(metadata, "policy_fingerprint", None))
        if direct is not None:
            return direct
        if isinstance(metadata, Mapping):
            direct = _hex64(metadata.get("policy_fingerprint"))
            if direct is not None:
                return direct
    if policy is not None:
        describe = getattr(policy, "describe", None)
        if callable(describe):
            try:
                descriptor = describe()
            except Exception:
                descriptor = None
            if isinstance(descriptor, Mapping):
                direct = _hex64(descriptor.get("fingerprint"))
                if direct is not None:
                    return direct
    return None


def audit_record_to_retrieval_fields(
    record: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Map one content-free adapter audit record to retrieval event fields."""

    if not isinstance(record, Mapping):
        return None
    tool = _bounded_token(record.get("tool"), max_chars=64)
    if tool is None:
        return None
    client = _bounded_token(record.get("client_id"), max_chars=64) or "local"
    raw_outcome = record.get("outcome", "OK")
    if isinstance(raw_outcome, str):
        outcome = OUTCOME_ALIASES.get(raw_outcome, raw_outcome)
        if outcome not in OUTCOME_VALUES:
            outcome = OUTCOME_ALIASES.get(raw_outcome.upper(), "error")
        if outcome not in OUTCOME_VALUES:
            outcome = "error"
    else:
        outcome = "error"
    latency = _float_value(
        record.get("latency_ms", 0), minimum=0.0, maximum=3_600_000.0
    )
    if latency is None:
        latency = 0.0
    source_values = record.get("source_instances", ())
    if isinstance(source_values, Sequence) and not isinstance(
        source_values, (str, bytes)
    ):
        source_count = sum(1 for item in source_values if isinstance(item, str))
    else:
        source_count = 0
    fields: dict[str, Any] = {
        "client": client,
        "tool": tool,
        "outcome": outcome,
        "route": "not_applicable",
        "cache_state": "not_applicable",
        "latency_ms": latency,
        "degraded": False,
        "result_count": _int_value(record.get("result_count"), minimum=0) or 0,
        "source_instance_count": source_count,
    }
    error_code = map_error_code(record.get("error_code"))
    if error_code is not None:
        fields["error_code"] = error_code
    build_id = _bounded_token(record.get("index_build_id"), max_chars=96)
    if build_id is not None:
        fields["build_id"] = build_id
    silo = _bounded_token(record.get("silo"), max_chars=64)
    if silo is not None:
        fields["silo"] = silo
    ts = _normalize_ts(record.get("timestamp"))
    if ts is not None:
        fields["ts"] = ts
    return fields


# ---------------------------------------------------------------------------
# Retrieval (CLI search)


def cli_search_retrieval_fields(
    config: object,
    *,
    payload: Mapping[str, Any] | None,
    failed: bool,
    latency_ms: float,
    verbosity: object = None,
    limit: object = None,
    error_code: object = None,
    result_count: object = None,
) -> dict[str, Any] | None:
    """Map one CLI search result to bounded, content-free retrieval fields."""

    data = _mapping(_mapping(payload).get("data"))
    hits = data.get("hits")
    if result_count is None:
        result_count = len(hits) if isinstance(hits, list) else 0
    count = _int_value(result_count, minimum=0)
    if count is None:
        count = 0
    freshness = _mapping(_mapping(payload).get("freshness"))
    degraded = freshness.get("status") == "DEGRADED"
    error = _mapping(_mapping(payload).get("error"))
    raw_error = error_code if error_code is not None else error.get("code")
    mapped_error = map_error_code(raw_error)
    if failed:
        outcome = "timeout" if mapped_error == "TIMEOUT" else "error"
    else:
        outcome = "ok"
    sources = getattr(config, "sources", ()) or ()
    source_count = len(tuple(sources))
    fields: dict[str, Any] = {
        "client": "cli",
        "tool": "cli_search",
        "outcome": outcome,
        "route": "not_applicable",
        "cache_state": "not_applicable",
        "latency_ms": max(0.0, min(float(latency_ms), 3_600_000.0))
        if math.isfinite(float(latency_ms))
        else 0.0,
        "degraded": bool(degraded),
        "result_count": count,
        "source_instance_count": max(0, source_count),
    }
    verbosity_value = _int_value(verbosity, minimum=0)
    if verbosity_value is not None and verbosity_value <= 5:
        fields["verbosity"] = verbosity_value
    limit_value = _int_value(limit, minimum=0)
    if limit_value is not None and limit_value <= 10_000:
        fields["limit"] = limit_value
    if mapped_error is not None:
        fields["error_code"] = mapped_error
    build_id = _bounded_token(freshness.get("index_build_id"), max_chars=96)
    if build_id is not None:
        fields["build_id"] = build_id
    policy = _bounded_token(
        _mapping(data.get("profile")).get("fingerprint"), max_chars=128
    )
    if policy is not None and _HEX64_RE.fullmatch(policy):
        fields["policy_fingerprint"] = policy
    config_fp = config_fingerprint(config)
    if config_fp is not None:
        fields["config_fingerprint"] = config_fp
    return fields


def record_cli_search_event(
    config: object,
    *,
    query: object,
    payload: Mapping[str, Any] | None,
    failed: bool,
    latency_ms: float,
    verbosity: object = None,
    limit: object = None,
    error_code: object = None,
    result_count: object = None,
) -> bool:
    """Emit one fail-open CLI retrieval event and flush it before return."""

    telemetry_config = getattr(config, "telemetry", None)
    if telemetry_config is None or not bool(getattr(telemetry_config, "enabled", False)):
        return False
    fields = cli_search_retrieval_fields(
        config,
        payload=payload,
        failed=failed,
        latency_ms=latency_ms,
        verbosity=verbosity,
        limit=limit,
        error_code=error_code,
        result_count=result_count,
    )
    if fields is None:
        return False
    try:
        with telemetry_sink_session(config, start_worker=True) as sink:
            if not sink.enabled:
                return False
            recorded = sink.record_retrieval_event(
                fields,
                query=query if isinstance(query, str) else None,
            )
            close = getattr(sink, "close", None)
            # Closing inside the context flushes the short-lived queue.
            if callable(close):
                close()
            return bool(recorded)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Golden evaluation


def evaluation_event_fields(
    report: Mapping[str, Any], *, run_id: str | None = None
) -> dict[str, Any]:
    """Map one golden harness report aggregate to evaluation event fields."""

    summary = _mapping(report.get("summary"))
    comparable = _mapping(summary.get("comparable"))
    new_capability = _mapping(summary.get("new_capability"))
    gate = _mapping(report.get("gate"))
    scale = _mapping(report.get("scale"))
    index = _mapping(report.get("index"))
    prompt = _mapping(summary.get("prompt_injection"))

    golden_status = report.get("golden_status")
    if golden_status not in GOLDEN_STATUSES:
        golden_status = "SEED"
    mode = report.get("mode")
    if mode not in MODES:
        mode = "lexical"
    route_policy = _bounded_token(report.get("route_policy"), max_chars=64)
    if route_policy is None:
        route_policy = (
            "lexical_only" if mode == "lexical" else "lexical_first_hybrid_conceptual"
        )
    scale_label = scale.get("label")
    if scale_label not in SCALE_LABELS:
        scale_label = "unknown"
    gate_status = gate.get("status")
    if gate_status not in GATE_STATUSES:
        gate_status = "NOT_RUN"
    gate_checks: dict[str, str] = {}
    for name, check in _mapping(gate.get("checks")).items():
        if name not in GATE_CHECK_KEYS:
            continue
        status = check.get("status") if isinstance(check, Mapping) else check
        if isinstance(status, str) and status in GATE_CHECK_STATUSES:
            gate_checks[str(name)] = status
        elif isinstance(status, bool):
            gate_checks[str(name)] = "PASS" if status else "FAIL"

    comparable_declared = _int_value(comparable.get("declared_count"), minimum=0) or 0
    comparable_executed = _int_value(comparable.get("executed_count"), minimum=0) or 0
    queries_executed = _int_value(summary.get("executed_queries"), minimum=0)
    if queries_executed is None:
        queries_executed = comparable_executed
    degraded_queries = (
        (_int_value(comparable.get("degraded_queries"), minimum=0) or 0)
        + (_int_value(new_capability.get("degraded_queries"), minimum=0) or 0)
    )
    target_chunks = _int_value(scale.get("target_chunks"), minimum=0)
    actual_chunks = _int_value(scale.get("index_chunks"), minimum=0)
    if actual_chunks is None:
        actual_chunks = _int_value(index.get("chunk_count"), minimum=0)
    fields: dict[str, Any] = {
        "run_id": run_id or f"run-{uuid.uuid4().hex}",
        "golden_id": report.get("golden_id"),
        "golden_status": golden_status,
        "mode": mode,
        "route_policy": route_policy,
        "scale_label": scale_label,
        "production_claim": bool(scale.get("production_claim", False)),
        "target_chunks": target_chunks,
        "actual_chunks": actual_chunks,
        "scale_satisfied": bool(scale.get("scale_satisfied", False)),
        "comparable_declared_count": comparable_declared,
        "comparable_executed": comparable_executed,
        "queries_executed": queries_executed,
        "degraded_queries": degraded_queries,
        "gate_status": gate_status,
        "gate_checks": gate_checks,
        "recall_at_10": _unit_value(comparable.get("recall_at_10")),
        "ndcg_at_10": _unit_value(comparable.get("ndcg_at_10")),
        "precision_at_10": _unit_value(comparable.get("precision_at_10")),
        "latency_p95_ms": _float_value(
            comparable.get("latency_p95_ms"), minimum=0.0, maximum=3_600_000.0
        ),
        "leak_count": _int_value(prompt.get("leaks"), minimum=0),
        "negative_false_positive_rate": _unit_value(
            comparable.get("negative_false_positive_rate")
        ),
    }
    build_id = _bounded_token(index.get("build_id"), max_chars=96)
    if build_id is not None:
        fields["build_id"] = build_id
    policy_fp = _hex64(index.get("policy_fingerprint"))
    if policy_fp is not None:
        fields["policy_fingerprint"] = policy_fp
    ts = _normalize_ts(report.get("generated_at"))
    if ts is not None:
        fields["ts"] = ts
    return fields


def evaluation_query_rows(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Map golden per-query records to allowlisted evaluation detail rows."""

    rows: list[dict[str, Any]] = []
    for record in report.get("queries") or ():
        if not isinstance(record, Mapping):
            continue
        raw_id = record.get("id")
        if not isinstance(raw_id, str) or not raw_id:
            continue
        if re.fullmatch(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$", raw_id) is None:
            continue
        status = record.get("status")
        if status not in EVAL_QUERY_STATUSES:
            status = "ERROR"
        row: dict[str, Any] = {"query_id": raw_id, "status": status}
        route_reason = record.get("route_reason")
        if isinstance(route_reason, str) and route_reason in ROUTE_REASON_CODES:
            row["route_reason_code"] = route_reason
        raw_warnings = record.get("warnings")
        warning_codes: list[str] = []
        if isinstance(raw_warnings, Iterable) and not isinstance(
            raw_warnings, (str, bytes)
        ):
            for warning in raw_warnings:
                if not isinstance(warning, str):
                    continue
                if warning in WARNING_CODES or warning.startswith("warning."):
                    if warning not in warning_codes:
                        warning_codes.append(warning)
        row["warning_codes"] = warning_codes
        matched = _int_value(record.get("matched_expected"), minimum=0)
        if matched is not None:
            row["matched_expected"] = matched
        rank = _int_value(record.get("first_relevant_rank"), minimum=1)
        if rank is not None:
            row["first_relevant_rank"] = rank
        recall = _unit_value(record.get("recall_at_10"))
        if recall is not None:
            row["recall_at_10"] = recall
        ndcg = _unit_value(record.get("ndcg_at_10"))
        if ndcg is not None:
            row["ndcg_at_10"] = ndcg
        latency = _float_value(
            record.get("latency_ms"), minimum=0.0, maximum=3_600_000.0
        )
        if latency is not None:
            row["latency_ms"] = latency
        rows.append(row)
    return rows


def persist_golden_evaluation(
    config: object,
    report: Mapping[str, Any],
    *,
    run_id: str | None = None,
    sink: TelemetrySink | None = None,
) -> dict[str, str] | None:
    """Synchronously persist one golden evaluation; fail closed on error.

    Returns ``{"event_id": ..., "run_id": ...}`` only after the event id is
    readable back from the store.  Returns ``None`` when telemetry is disabled.
    """

    telemetry_config = getattr(config, "telemetry", None)
    if telemetry_config is None or not bool(getattr(telemetry_config, "enabled", False)):
        return None
    fields = evaluation_event_fields(report, run_id=run_id)
    config_fp = config_fingerprint(config)
    if config_fp is not None:
        fields.setdefault("config_fingerprint", config_fp)
    if "epoch_id" not in fields:
        path = getattr(telemetry_config, "path", None)
        if path is not None and Path(path).is_file():
            try:
                store = TelemetryStore(path, initialize=False)
                fields["epoch_id"] = store.open_epoch_id()
            except Exception:
                fields["epoch_id"] = None
    event = make_event("evaluation", **fields)
    queries = evaluation_query_rows(report)
    owns_sink = sink is None
    active_sink = sink
    if active_sink is None:
        active_sink = build_telemetry_sink(telemetry_config, start_worker=False)
    try:
        event_id = active_sink.write_evaluation(event, queries, required=True)
        if not isinstance(event_id, str) or not event_id:
            raise TelemetryWriteError(
                "evaluation event id was not returned",
                code="TELEMETRY_WRITE_FAILED",
            )
        path = getattr(telemetry_config, "path", None)
        if isinstance(active_sink, SQLiteTelemetrySink) and path is not None:
            store = TelemetryStore(path, initialize=False)
            if not store.event_exists(event_id):
                raise TelemetryWriteError(
                    "evaluation event was not persisted",
                    code="TELEMETRY_WRITE_FAILED",
                )
        else:
            # A direct store write also verifies the id in its transaction.  For
            # custom sinks, require the sink to return the persisted event id.
            if _bounded_token(event["event_id"], max_chars=64) is None:
                raise TelemetryWriteError(
                    "evaluation event id was not persisted",
                    code="TELEMETRY_WRITE_FAILED",
                )
        return {"event_id": event_id, "run_id": str(event["run_id"])}
    finally:
        if owns_sink and active_sink is not None:
            _safe_close(active_sink)


# ---------------------------------------------------------------------------
# Index and ops writers


def _safe_close(sink: object) -> None:
    close = getattr(sink, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


@contextmanager
def telemetry_sink_session(
    config: object, *, start_worker: bool = False
) -> Iterator[TelemetrySink]:
    """Yield a sink for one short-lived CLI operation and close it safely."""

    telemetry_config = getattr(config, "telemetry", None)
    sink: TelemetrySink
    try:
        if telemetry_config is None:
            sink = NullTelemetrySink()
        else:
            sink = build_telemetry_sink(telemetry_config, start_worker=start_worker)
    except Exception:
        sink = NullTelemetrySink("TELEMETRY_STORE_UNAVAILABLE")
    try:
        yield sink
    finally:
        _safe_close(sink)


def _emit_sync_event(
    config: object,
    method_name: str,
    action: str,
    *,
    status: str | None = None,
    error_code: object = None,
    **fields: Any,
) -> bool:
    telemetry_config = getattr(config, "telemetry", None)
    if telemetry_config is None or not bool(getattr(telemetry_config, "enabled", False)):
        return False
    payload = {"action": action}
    for key, value in fields.items():
        if value is not None:
            payload[key] = value
    if status is not None:
        payload["status"] = status
    if error_code is not None:
        mapped = map_error_code(error_code)
        if mapped is not None:
            payload["error_code"] = mapped
    config_fp = config_fingerprint(config)
    if config_fp is not None:
        payload.setdefault("config_fingerprint", config_fp)
    sink: TelemetrySink | None = None
    try:
        sink = build_telemetry_sink(telemetry_config, start_worker=False)
        method = getattr(sink, method_name)
        return bool(method(payload))
    except Exception:
        return False
    finally:
        if sink is not None:
            _safe_close(sink)


def emit_index_event(
    config: object,
    action: str,
    *,
    status: str | None = None,
    error_code: object = None,
    **fields: Any,
) -> bool:
    """Synchronously write one index event; failures are counted, not raised."""

    return _emit_sync_event(
        config,
        "record_index_event",
        action,
        status=status,
        error_code=error_code,
        **fields,
    )


def emit_ops_event(
    config: object,
    action: str,
    *,
    status: str | None = None,
    error_code: object = None,
    **fields: Any,
) -> bool:
    """Synchronously write one ops event; failures are counted, not raised."""

    return _emit_sync_event(
        config,
        "record_ops_event",
        action,
        status=status,
        error_code=error_code,
        **fields,
    )


def _load_config_for_path(config_path: object) -> object | None:
    if config_path is None:
        return None
    try:
        from ..config import load_config

        return load_config(config_path).config
    except Exception:
        return None


def emit_index_event_for_config_path(
    config_path: object,
    action: str,
    **fields: Any,
) -> bool:
    config = _load_config_for_path(config_path)
    if config is None:
        return False
    return emit_index_event(config, action, **fields)


def emit_ops_event_for_config_path(
    config_path: object,
    action: str,
    **fields: Any,
) -> bool:
    config = _load_config_for_path(config_path)
    if config is None:
        return False
    return emit_ops_event(config, action, **fields)


__all__ = [
    "audit_record_to_retrieval_fields",
    "cli_search_retrieval_fields",
    "config_fingerprint",
    "emit_index_event",
    "emit_index_event_for_config_path",
    "emit_ops_event",
    "emit_ops_event_for_config_path",
    "evaluation_event_fields",
    "evaluation_query_rows",
    "map_error_code",
    "persist_golden_evaluation",
    "policy_fingerprint",
    "record_cli_search_event",
    "telemetry_sink_session",
]
