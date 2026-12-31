"""Content-free Prometheus text export for telemetry rollups and soak status.

The exporter reads only derived daily rollup rows, the latest soak status, and
aggregate counters from the telemetry store.  It never reads or emits query
text, fingerprints, event identifiers, file paths, or secrets.  Labels are
validated as bounded Prometheus label tokens before rendering so a corrupt or
unexpected value fails closed instead of injecting exposition text.
"""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..models import TelemetryConfig
from .errors import TelemetryError
from .store import TelemetryStore

METRIC_FAMILIES: tuple[str, ...] = (
    "uc_telemetry_events_total",
    "uc_telemetry_write_failures_total",
    "uc_telemetry_dropped_total",
    "uc_retrieval_latency_p50_ms",
    "uc_retrieval_latency_p95_ms",
    "uc_retrieval_error_rate",
    "uc_retrieval_degraded_rate",
    "uc_cache_hit_ratio",
    "uc_retrieval_route_total",
    "uc_golden_eval_recall_at_10",
    "uc_golden_eval_ndcg_at_10",
    "uc_golden_eval_precision_at_10",
    "uc_golden_eval_latency_p95_ms",
    "uc_golden_eval_leak_count",
    "uc_golden_eval_negative_false_positive_rate",
    "uc_golden_eval_runs_total",
    "uc_golden_eval_pass_total",
    "uc_golden_eval_fail_total",
    "uc_telemetry_soak_eligible_days",
    "uc_telemetry_soak_eligible_runs",
    "uc_telemetry_soak_total_runs",
    "uc_telemetry_soak_eligible_comparable_queries",
    "uc_telemetry_soak_queries_executed",
    "uc_telemetry_soak_runs_total",
    "uc_telemetry_soak_credit",
    "uc_telemetry_soak_eligible_for_new_soak",
    "uc_telemetry_soak_required_comparable_count",
    "uc_telemetry_soak_epoch_complete",
    "uc_quota_detail_bytes",
    "uc_quota_detail_bytes_limit",
    "uc_quota_detail_retention_days",
    "uc_quota_evaluation_retention_days",
    "uc_quota_rollup_retention_days",
    "uc_quota_detail_truncated",
    "uc_telemetry_rollup_days",
    "uc_telemetry_rollup_rows",
)

_LABEL_SAFE = set(
    "abcdefghijklmnop"
    "qrstuvwxyzABCDEF"
    "GHIJKLMNOPQRSTUV"
    "WXYZ0123456789._"
    ":-"
)


def _label(value: object, field_name: str) -> str:
    text = str(value)
    if not text or any(char not in _LABEL_SAFE for char in text) or len(text) > 128:
        raise TelemetryError(
            f"{field_name} must be a bounded metric label token",
            code="TELEMETRY_METRICS_INVALID",
        )
    return text


def _escape(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace('"', '\\"')
    )


def _number(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TelemetryError(
            f"{field_name} must be numeric", code="TELEMETRY_METRICS_INVALID"
        )
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise TelemetryError(
            f"{field_name} must be a finite non-negative number",
            code="TELEMETRY_METRICS_INVALID",
        )
    return number


def _format_value(value: float | int) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, bool):
        return "1" if value else "0"
    number = float(value)
    if not math.isfinite(number):
        raise TelemetryError(
            "metric value must be finite", code="TELEMETRY_METRICS_INVALID"
        )
    if number.is_integer():
        return str(int(number))
    return f"{number:.6g}"


def _metric_line(name: str, labels: Mapping[str, str], value: float | int) -> str:
    if labels:
        rendered = ",".join(
            f'{key}="{_escape(value)}"' for key, value in sorted(labels.items())
        )
        return f"{name}{{{rendered}}} {_format_value(value)}"
    return f"{name} {_format_value(value)}"


def _ratio(numerator: object, denominator: object) -> float:
    num = _number(numerator, "ratio_numerator")
    den = _number(denominator, "ratio_denominator")
    return num / den if den else 0.0


def _optional_number(value: object) -> float:
    if value is None:
        return 0.0
    return _number(value, "metric_value")


def _latest_soak(store: TelemetryStore, epoch: str | None) -> dict[str, Any] | None:
    if epoch not in (None, "", "latest"):
        return store.soak_status(str(epoch))
    open_id = store.open_epoch_id()
    if open_id is not None:
        return store.soak_status(open_id)
    epochs = store.list_epochs()
    if not epochs:
        return None
    return store.soak_status(str(epochs[-1]["epoch_id"]))


def _rollup_rows(store: TelemetryStore) -> list[dict[str, Any]]:
    rows = store.fetch_rollups()
    validated: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["day"] = _label(row.get("day"), "day")
        item["event_family"] = _label(row.get("event_family"), "event_family")
        item["build_id"] = _label(row.get("build_id") or "none", "build_id")
        validated.append(item)
    return validated


def _soak_labels(soak: Mapping[str, Any] | None) -> dict[str, str]:
    if soak is None:
        return {"epoch_id": "none", "build_id": "none", "state": "none"}
    return {
        "epoch_id": _label(soak.get("epoch_id") or "none", "epoch_id"),
        "build_id": _label(soak.get("build_id") or "none", "build_id"),
        "state": _label(soak.get("epoch_state") or "none", "epoch_state"),
    }


def _render_family(
    lines: list[str],
    name: str,
    kind: str,
    help_text: str,
    samples: Sequence[str],
    default_line: str,
) -> None:
    lines.append(f"# HELP {name} {help_text}")
    lines.append(f"# TYPE {name} {kind}")
    lines.extend(samples or [default_line])


def render_prometheus(
    store: TelemetryStore,
    *,
    telemetry_config: TelemetryConfig | None = None,
    epoch: str | None = None,
) -> str:
    """Render deterministic Prometheus text from stored telemetry rollups."""

    text, _ = _build_exposition(
        store, telemetry_config=telemetry_config, epoch=epoch
    )
    return text


def _build_exposition(
    store: TelemetryStore,
    *,
    telemetry_config: TelemetryConfig | None = None,
    epoch: str | None = None,
) -> tuple[str, dict[str, Any]]:
    config = telemetry_config or TelemetryConfig()
    rollups = _rollup_rows(store)
    soak = _latest_soak(store, epoch)
    soak_labels = _soak_labels(soak)
    counters = store.counters()
    usage = store.storage_usage()

    families: list[str] = []
    lines: list[str] = []

    # Aggregate event counts across retained daily rollups by family and build.
    totals: dict[tuple[str, str], int] = {}
    for row in rollups:
        if row["event_family"] == "telemetry" and int(row["event_count"]) == 0:
            continue
        key = (row["event_family"], row["build_id"])
        totals[key] = totals.get(key, 0) + int(row["event_count"])
    total_samples = [
        _metric_line(
            "uc_telemetry_events_total",
            {"event_family": family, "build_id": build},
            value,
        )
        for (family, build), value in sorted(totals.items())
    ]
    _render_family(
        lines,
        "uc_telemetry_events_total",
        "counter",
        "Telemetry events in retained daily rollups by event family and build.",
        total_samples,
        'uc_telemetry_events_total{build_id="none",event_family="none"} 0',
    )
    families.append("uc_telemetry_events_total")

    _render_family(
        lines,
        "uc_telemetry_write_failures_total",
        "counter",
        "Total telemetry write failures recorded in the store counters.",
        [
            _metric_line(
                "uc_telemetry_write_failures_total",
                {},
                int(counters["write_failures_total"]),
            )
        ],
        "uc_telemetry_write_failures_total 0",
    )
    families.append("uc_telemetry_write_failures_total")

    _render_family(
        lines,
        "uc_telemetry_dropped_total",
        "counter",
        "Total telemetry retrieval events dropped after queue overflow.",
        [
            _metric_line(
                "uc_telemetry_dropped_total", {}, int(counters["dropped_total"])
            )
        ],
        "uc_telemetry_dropped_total 0",
    )
    families.append("uc_telemetry_dropped_total")

    days = sorted({row["day"] for row in rollups})
    latest_day = days[-1] if days else "none"
    latest_rows = [row for row in rollups if row["day"] == latest_day]
    retrieval_rows = [
        row for row in latest_rows if row["event_family"] == "retrieval"
    ]
    evaluation_rows = [
        row for row in latest_rows if row["event_family"] == "evaluation"
    ]
    default_labels = {"day": latest_day, "build_id": "none"}

    p50_samples: list[str] = []
    p95_samples: list[str] = []
    error_samples: list[str] = []
    degraded_samples: list[str] = []
    cache_samples: list[str] = []
    route_samples: list[str] = []
    for row in retrieval_rows:
        labels = {"day": row["day"], "build_id": row["build_id"]}
        p50_samples.append(
            _metric_line(
                "uc_retrieval_latency_p50_ms",
                labels,
                round(_optional_number(row.get("latency_p50_ms")), 6),
            )
        )
        p95_samples.append(
            _metric_line(
                "uc_retrieval_latency_p95_ms",
                labels,
                round(_optional_number(row.get("latency_p95_ms")), 6),
            )
        )
        error_samples.append(
            _metric_line(
                "uc_retrieval_error_rate",
                labels,
                round(
                    _ratio(row.get("error_count", 0), row.get("event_count", 0)), 6
                ),
            )
        )
        degraded_samples.append(
            _metric_line(
                "uc_retrieval_degraded_rate",
                labels,
                round(
                    _ratio(
                        row.get("degraded_count", 0), row.get("event_count", 0)
                    ),
                    6,
                ),
            )
        )
        cache_samples.append(
            _metric_line(
                "uc_cache_hit_ratio",
                labels,
                round(_optional_number(row.get("cache_hit_ratio")), 6),
            )
        )
        route_counts = row.get("route_counts") or {}
        if not isinstance(route_counts, Mapping):
            raise TelemetryError(
                "route_counts must be an object", code="TELEMETRY_METRICS_INVALID"
            )
        for route, count in sorted(route_counts.items()):
            route_samples.append(
                _metric_line(
                    "uc_retrieval_route_total",
                    {"day": row["day"], "build_id": row["build_id"], "route": _label(route, "route")},
                    int(count),
                )
            )

    _render_family(
        lines,
        "uc_retrieval_latency_p50_ms",
        "gauge",
        "Nearest-rank p50 retrieval latency in milliseconds for the latest rollup day.",
        p50_samples,
        _metric_line("uc_retrieval_latency_p50_ms", default_labels, 0),
    )
    families.append("uc_retrieval_latency_p50_ms")
    _render_family(
        lines,
        "uc_retrieval_latency_p95_ms",
        "gauge",
        "Nearest-rank p95 retrieval latency in milliseconds for the latest rollup day.",
        p95_samples,
        _metric_line("uc_retrieval_latency_p95_ms", default_labels, 0),
    )
    families.append("uc_retrieval_latency_p95_ms")
    _render_family(
        lines,
        "uc_retrieval_error_rate",
        "gauge",
        "Retrieval error rate for the latest rollup day.",
        error_samples,
        _metric_line("uc_retrieval_error_rate", default_labels, 0),
    )
    families.append("uc_retrieval_error_rate")
    _render_family(
        lines,
        "uc_retrieval_degraded_rate",
        "gauge",
        "Retrieval degraded rate for the latest rollup day.",
        degraded_samples,
        _metric_line("uc_retrieval_degraded_rate", default_labels, 0),
    )
    families.append("uc_retrieval_degraded_rate")
    _render_family(
        lines,
        "uc_cache_hit_ratio",
        "gauge",
        "Retrieval cache hit ratio for the latest rollup day.",
        cache_samples,
        _metric_line("uc_cache_hit_ratio", default_labels, 0),
    )
    families.append("uc_cache_hit_ratio")
    _render_family(
        lines,
        "uc_retrieval_route_total",
        "counter",
        "Retrieval events by route for the latest rollup day.",
        route_samples,
        _metric_line(
            "uc_retrieval_route_total",
            {"day": latest_day, "build_id": "none", "route": "none"},
            0,
        ),
    )
    families.append("uc_retrieval_route_total")

    golden_specs: tuple[tuple[str, str, str], ...] = (
        ("uc_golden_eval_recall_at_10", "golden_recall_at_10", "mean recall at 10"),
        ("uc_golden_eval_ndcg_at_10", "golden_ndcg_at_10", "mean nDCG at 10"),
        (
            "uc_golden_eval_precision_at_10",
            "golden_precision_at_10",
            "mean precision at 10",
        ),
        (
            "uc_golden_eval_latency_p95_ms",
            "golden_latency_p95_ms",
            "mean golden p95 latency in milliseconds",
        ),
        (
            "uc_golden_eval_leak_count",
            "golden_leak_count",
            "summed golden leak count",
        ),
        (
            "uc_golden_eval_negative_false_positive_rate",
            "golden_negative_fpr",
            "mean negative false positive rate",
        ),
    )
    for name, column, description in golden_specs:
        samples = [
            _metric_line(
                name,
                {"day": row["day"], "build_id": row["build_id"]},
                round(_optional_number(row.get(column)), 6),
            )
            for row in evaluation_rows
        ]
        _render_family(
            lines,
            name,
            "gauge",
            f"Latest daily rollup golden evaluation {description}.",
            samples,
            _metric_line(name, default_labels, 0),
        )
        families.append(name)

    for name, column, description in (
        ("uc_golden_eval_runs_total", "event_count", "evaluation runs"),
        ("uc_golden_eval_pass_total", "pass_count", "passing evaluation runs"),
        ("uc_golden_eval_fail_total", "fail_count", "failing evaluation runs"),
    ):
        samples = [
            _metric_line(
                name,
                {"day": row["day"], "build_id": row["build_id"]},
                int(row.get(column) or 0),
            )
            for row in evaluation_rows
        ]
        _render_family(
            lines,
            name,
            "counter",
            f"Latest daily rollup golden evaluation {description}.",
            samples,
            _metric_line(name, default_labels, 0),
        )
        families.append(name)

    soak_samples: dict[str, list[str]] = {
        name: []
        for name in (
            "uc_telemetry_soak_eligible_days",
            "uc_telemetry_soak_eligible_runs",
            "uc_telemetry_soak_total_runs",
            "uc_telemetry_soak_eligible_comparable_queries",
            "uc_telemetry_soak_queries_executed",
            "uc_telemetry_soak_runs_total",
            "uc_telemetry_soak_credit",
            "uc_telemetry_soak_eligible_for_new_soak",
            "uc_telemetry_soak_required_comparable_count",
            "uc_telemetry_soak_epoch_complete",
        )
    }
    if soak is None:
        for name in soak_samples:
            if name == "uc_telemetry_soak_runs_total":
                soak_samples[name].append(
                    _metric_line(
                        name,
                        {
                            "epoch_id": "none",
                            "build_id": "none",
                            "state": "none",
                            "category": "none",
                        },
                        0,
                    )
                )
            else:
                soak_samples[name].append(
                    _metric_line(name, soak_labels, 0)
                )
    else:
        soak_samples["uc_telemetry_soak_eligible_days"].append(
            _metric_line(
                "uc_telemetry_soak_eligible_days",
                soak_labels,
                int(soak.get("eligible_days") or 0),
            )
        )
        soak_samples["uc_telemetry_soak_eligible_runs"].append(
            _metric_line(
                "uc_telemetry_soak_eligible_runs",
                soak_labels,
                int(soak.get("eligible_runs") or 0),
            )
        )
        soak_samples["uc_telemetry_soak_total_runs"].append(
            _metric_line(
                "uc_telemetry_soak_total_runs",
                soak_labels,
                int(soak.get("total_runs") or 0),
            )
        )
        soak_samples["uc_telemetry_soak_eligible_comparable_queries"].append(
            _metric_line(
                "uc_telemetry_soak_eligible_comparable_queries",
                soak_labels,
                int(soak.get("eligible_comparable_queries") or 0),
            )
        )
        soak_samples["uc_telemetry_soak_queries_executed"].append(
            _metric_line(
                "uc_telemetry_soak_queries_executed",
                soak_labels,
                int(soak.get("queries_executed") or 0),
            )
        )
        counts = soak.get("counts") or {}
        if not isinstance(counts, Mapping):
            counts = {}
        for category in sorted(counts):
            soak_samples["uc_telemetry_soak_runs_total"].append(
                _metric_line(
                    "uc_telemetry_soak_runs_total",
                    {**soak_labels, "category": _label(category, "category")},
                    int(counts[category] or 0),
                )
            )
        soak_samples["uc_telemetry_soak_credit"].append(
            _metric_line(
                "uc_telemetry_soak_credit",
                soak_labels,
                1 if soak.get("soak_credit", False) else 0,
            )
        )
        soak_samples["uc_telemetry_soak_eligible_for_new_soak"].append(
            _metric_line(
                "uc_telemetry_soak_eligible_for_new_soak",
                soak_labels,
                1 if soak.get("eligible_for_new_soak", False) else 0,
            )
        )
        thresholds = soak.get("thresholds") or {}
        if not isinstance(thresholds, Mapping):
            thresholds = {}
        soak_samples["uc_telemetry_soak_required_comparable_count"].append(
            _metric_line(
                "uc_telemetry_soak_required_comparable_count",
                soak_labels,
                int(thresholds.get("required_comparable_count") or 0),
            )
        )
        health = soak.get("telemetry_health") or {}
        if not isinstance(health, Mapping):
            health = {}
        complete = health.get("epoch_completeness") == "OK"
        soak_samples["uc_telemetry_soak_epoch_complete"].append(
            _metric_line(
                "uc_telemetry_soak_epoch_complete",
                soak_labels,
                1 if complete else 0,
            )
        )

    soak_help = {
        "uc_telemetry_soak_eligible_days": "Eligible soak days in the selected epoch.",
        "uc_telemetry_soak_eligible_runs": "Eligible soak runs in the selected epoch.",
        "uc_telemetry_soak_total_runs": "Total evaluation runs in the selected epoch.",
        "uc_telemetry_soak_eligible_comparable_queries": "Eligible comparable queries in the selected epoch.",
        "uc_telemetry_soak_queries_executed": "Total executed queries in the selected epoch.",
        "uc_telemetry_soak_runs_total": "Evaluation runs in the selected epoch by eligibility category.",
        "uc_telemetry_soak_credit": "1 when the selected epoch is eligible for soak credit.",
        "uc_telemetry_soak_eligible_for_new_soak": "1 when the selected epoch can count for a new soak.",
        "uc_telemetry_soak_required_comparable_count": "Required comparable query count for the selected epoch.",
        "uc_telemetry_soak_epoch_complete": "1 when the selected epoch telemetry completeness is OK.",
    }
    for name in (
        "uc_telemetry_soak_eligible_days",
        "uc_telemetry_soak_eligible_runs",
        "uc_telemetry_soak_total_runs",
        "uc_telemetry_soak_eligible_comparable_queries",
        "uc_telemetry_soak_queries_executed",
        "uc_telemetry_soak_runs_total",
        "uc_telemetry_soak_credit",
        "uc_telemetry_soak_eligible_for_new_soak",
        "uc_telemetry_soak_required_comparable_count",
        "uc_telemetry_soak_epoch_complete",
    ):
        _render_family(
            lines,
            name,
            "gauge",
            soak_help[name],
            soak_samples[name],
            _metric_line(name, soak_labels, 0),
        )
        families.append(name)

    quota_metrics: tuple[tuple[str, str, float | int], ...] = (
        (
            "uc_quota_detail_bytes",
            "Retained retrieval detail bytes in the telemetry store.",
            int(usage["detail_bytes"]),
        ),
        (
            "uc_quota_detail_bytes_limit",
            "Configured retrieval detail byte cap.",
            int(config.max_detail_bytes),
        ),
        (
            "uc_quota_detail_retention_days",
            "Configured retrieval detail retention in days.",
            int(config.detail_retention_days),
        ),
        (
            "uc_quota_evaluation_retention_days",
            "Configured evaluation retention in days.",
            int(config.evaluation_retention_days),
        ),
        (
            "uc_quota_rollup_retention_days",
            "Configured daily rollup retention in days.",
            int(config.rollup_retention_days),
        ),
        (
            "uc_quota_detail_truncated",
            "1 when retrieval detail was truncated by the byte cap.",
            1 if counters.get("detail_truncated") else 0,
        ),
    )
    for name, help_text, value in quota_metrics:
        _render_family(
            lines,
            name,
            "gauge",
            help_text,
            [_metric_line(name, {}, value)],
            _metric_line(name, {}, 0),
        )
        families.append(name)

    _render_family(
        lines,
        "uc_telemetry_rollup_days",
        "gauge",
        "Distinct days present in retained daily rollups.",
        [_metric_line("uc_telemetry_rollup_days", {}, len(days))],
        "uc_telemetry_rollup_days 0",
    )
    families.append("uc_telemetry_rollup_days")
    _render_family(
        lines,
        "uc_telemetry_rollup_rows",
        "gauge",
        "Retained daily rollup rows.",
        [_metric_line("uc_telemetry_rollup_rows", {}, len(rollups))],
        "uc_telemetry_rollup_rows 0",
    )
    families.append("uc_telemetry_rollup_rows")

    if tuple(families) != METRIC_FAMILIES:
        raise TelemetryError(
            "rendered metric families are inconsistent",
            code="TELEMETRY_METRICS_INVALID",
        )
    text = "\n".join(lines) + "\n"
    metadata = {
        "epoch_id": soak.get("epoch_id") if soak else None,
        "epoch_state": soak.get("epoch_state") if soak else None,
        "build_id": soak.get("build_id") if soak else None,
        "rollup_days": len(days),
        "rollup_rows": len(rollups),
        "exposition_bytes": len(text.encode("utf-8")),
    }
    return text, metadata


def _atomic_write_text(target: Path, text: str) -> None:
    if target.is_symlink():
        raise ValueError("telemetry metrics output must not be a symlink")
    parent = target.parent
    if parent.is_symlink():
        raise ValueError("telemetry metrics output directory must not be a symlink")
    parent.mkdir(parents=True, exist_ok=True)
    if not parent.is_dir():
        raise ValueError("telemetry metrics output directory is unavailable")
    temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        with open(temp, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, 0o644)
        os.replace(temp, target)
    except OSError:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def export_prometheus(
    db_path: str | Path,
    output_path: str | Path,
    *,
    telemetry_config: TelemetryConfig | None = None,
    epoch: str | None = None,
) -> dict[str, Any]:
    """Read telemetry rollups and write an atomic Prometheus text exposition."""

    path = Path(db_path)
    if not path.is_file():
        raise TelemetryError(
            "telemetry store does not exist", code="TELEMETRY_STORE_UNAVAILABLE"
        )
    store = TelemetryStore(path, initialize=False)
    text, metadata = _build_exposition(
        store, telemetry_config=telemetry_config, epoch=epoch
    )
    target = Path(output_path)
    _atomic_write_text(target, text)
    return {
        "status": "PASS",
        "metrics": list(METRIC_FAMILIES),
        "output": str(target),
        "epoch_id": metadata["epoch_id"],
        "epoch_state": metadata["epoch_state"],
        "build_id": metadata["build_id"],
        "rollup_days": metadata["rollup_days"],
        "rollup_rows": metadata["rollup_rows"],
        "exposition_bytes": metadata["exposition_bytes"],
    }


__all__ = [
    "METRIC_FAMILIES",
    "export_prometheus",
    "render_prometheus",
]
