"""Content-free operations metrics recorder and Prometheus text exporter.

Covers every 04 section 3.8 / proposal Section 5 item:

``uc_index_lag_seconds``, ``uc_source_generation``, ``uc_documents_total``,
``uc_chunks_total``, ``uc_search_latency_p95``, ``uc_search_failures_total``,
``uc_vector_degraded_total``, ``uc_golden_recall``, ``uc_golden_precision``,
``uc_golden_ndcg``, ``uc_authority_tier_hits_total``, ``uc_mcp_up``, and
``uc_grep_fallback_total``.

The state document contains only labels, counters, and aggregate numbers;
it never stores queries, prompts, document bodies, paths, or credentials.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
from typing import Mapping, Sequence

from ..evaluation.metrics import latency_percentile

SCHEMA_VERSION = "1.0.0"
DEFAULT_SILO = "unknown"
DEFAULT_SOURCE = "unknown"
MAX_LATENCY_SAMPLES = 2048
REQUIRED_METRICS: tuple[str, ...] = (
    "uc_index_lag_seconds",
    "uc_source_generation",
    "uc_documents_total",
    "uc_chunks_total",
    "uc_search_latency_p95",
    "uc_search_failures_total",
    "uc_vector_degraded_total",
    "uc_golden_recall",
    "uc_golden_precision",
    "uc_golden_ndcg",
    "uc_authority_tier_hits_total",
    "uc_mcp_up",
    "uc_grep_fallback_total",
)
_LABEL_SAFE = set("REDACTED._:-")


def _now(now: str | datetime | None) -> str:
    if isinstance(now, datetime):
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc).replace(microsecond=0).isoformat()
    if isinstance(now, str) and now:
        return now
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _label(value: object, field_name: str) -> str:
    text = str(value)
    if not text or any(char not in _LABEL_SAFE for char in text) or len(text) > 128:
        raise ValueError(f"{field_name} must be a bounded metric label token")
    return text


def _number(value: object, field_name: str, *, non_negative: bool = True) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be numeric")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{field_name} must be finite")
    if non_negative and number < 0:
        raise ValueError(f"{field_name} must be non-negative")
    return number


def _count(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be a non-negative integer")
    return value


def _escape(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace('"', '\\"')
    )


def _format_value(value: float | int) -> str:
    if isinstance(value, int):
        return str(value)
    if float(value).is_integer():
        return str(int(value))
    return f"{float(value):.6g}"


@dataclass
class MetricsStore:
    silo: str = DEFAULT_SILO
    updated_at: str = field(default_factory=lambda: _now(None))
    index: dict[str, dict[str, float | int]] = field(default_factory=dict)
    latencies_ms: list[float] = field(default_factory=list)
    search_failures_total: int = 0
    vector_degraded_total: int = 0
    grep_fallback_total: int = 0
    authority_tier_hits_total: dict[str, int] = field(default_factory=dict)
    golden_recall: float | None = None
    golden_precision: float | None = None
    golden_ndcg: float | None = None
    mcp_up: int = 0

    def __post_init__(self) -> None:
        self.silo = _label(self.silo, "silo")

    def _touch(self, now: str | datetime | None) -> None:
        self.updated_at = _now(now)

    def set_index_state(
        self,
        source: str,
        *,
        lag_seconds: float,
        source_generation: int,
        documents: int,
        chunks: int,
        now: str | datetime | None = None,
    ) -> None:
        label = _label(source, "source")
        entry = self.index.setdefault(label, {})
        entry["lag_seconds"] = _number(lag_seconds, "lag_seconds")
        entry["source_generation"] = _count(source_generation, "source_generation")
        entry["documents"] = _count(documents, "documents")
        entry["chunks"] = _count(chunks, "chunks")
        self._touch(now)

    def record_search(
        self,
        *,
        latency_ms: float,
        failed: bool = False,
        vector_degraded: bool = False,
        grep_fallback: bool = False,
        authority_tier: int | str | None = None,
        now: str | datetime | None = None,
    ) -> None:
        latency = _number(latency_ms, "latency_ms")
        self.latencies_ms.append(latency)
        if len(self.latencies_ms) > MAX_LATENCY_SAMPLES:
            del self.latencies_ms[: len(self.latencies_ms) - MAX_LATENCY_SAMPLES]
        if failed:
            self.search_failures_total += 1
        if vector_degraded:
            self.vector_degraded_total += 1
        if grep_fallback:
            self.grep_fallback_total += 1
        if authority_tier is not None:
            if isinstance(authority_tier, bool):
                raise ValueError("authority_tier must be a tier number or token")
            if isinstance(authority_tier, int):
                if not 1 <= authority_tier <= 7:
                    raise ValueError("authority_tier must be in [1, 7]")
                tier_label = str(authority_tier)
            else:
                tier_label = _label(authority_tier, "authority_tier")
            self.authority_tier_hits_total[tier_label] = (
                self.authority_tier_hits_total.get(tier_label, 0) + 1
            )
        self._touch(now)

    def record_golden(
        self,
        *,
        recall: float,
        precision: float,
        ndcg: float,
        now: str | datetime | None = None,
    ) -> None:
        for name, value in (("recall", recall), ("precision", precision), ("ndcg", ndcg)):
            number = _number(value, f"golden_{name}", non_negative=False)
            if not 0.0 <= number <= 1.0:
                raise ValueError(f"golden_{name} must be in [0, 1]")
        self.golden_recall = float(recall)
        self.golden_precision = float(precision)
        self.golden_ndcg = float(ndcg)
        self._touch(now)

    def set_mcp_up(self, up: bool, *, now: str | datetime | None = None) -> None:
        if not isinstance(up, bool):
            raise ValueError("mcp_up must be boolean")
        self.mcp_up = 1 if up else 0
        self._touch(now)

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": SCHEMA_VERSION,
            "silo": self.silo,
            "updated_at": self.updated_at,
            "index": {
                source: dict(values) for source, values in sorted(self.index.items())
            },
            "search": {
                "latencies_ms": [round(value, 6) for value in self.latencies_ms],
                "failures_total": self.search_failures_total,
                "vector_degraded_total": self.vector_degraded_total,
                "authority_tier_hits_total": {
                    key: self.authority_tier_hits_total[key]
                    for key in sorted(self.authority_tier_hits_total)
                },
            },
            "golden": {
                "recall": self.golden_recall,
                "precision": self.golden_precision,
                "ndcg": self.golden_ndcg,
            },
            "mcp_up": self.mcp_up,
            "grep_fallback_total": self.grep_fallback_total,
        }

    @classmethod
    def from_dict(cls, payload: object) -> "MetricsStore":
        if not isinstance(payload, Mapping):
            raise ValueError("metrics state must be an object")
        if payload.get("schema_version") != SCHEMA_VERSION:
            raise ValueError("unsupported metrics state schema")
        store = cls(silo=str(payload.get("silo", DEFAULT_SILO)))
        index = payload.get("index", {})
        if not isinstance(index, Mapping):
            raise ValueError("metrics index must be an object")
        for source, values in index.items():
            if not isinstance(values, Mapping):
                raise ValueError("metrics index entry must be an object")
            store.set_index_state(
                str(source),
                lag_seconds=values.get("lag_seconds", 0),
                source_generation=values.get("source_generation", 0),
                documents=values.get("documents", 0),
                chunks=values.get("chunks", 0),
                now=str(payload.get("updated_at", "")) or None,
            )
        search = payload.get("search", {})
        if not isinstance(search, Mapping):
            raise ValueError("metrics search must be an object")
        latencies = search.get("latencies_ms", [])
        if not isinstance(latencies, list):
            raise ValueError("metrics latency samples must be an array")
        store.latencies_ms = [_number(value, "latency_ms") for value in latencies][
            -MAX_LATENCY_SAMPLES:
        ]
        store.search_failures_total = _count(
            search.get("failures_total", 0), "failures_total"
        )
        store.vector_degraded_total = _count(
            search.get("vector_degraded_total", 0), "vector_degraded_total"
        )
        tiers = search.get("authority_tier_hits_total", {})
        if not isinstance(tiers, Mapping):
            raise ValueError("metrics authority tiers must be an object")
        for key, value in tiers.items():
            store.authority_tier_hits_total[_label(key, "authority_tier")] = _count(
                value, "authority_tier_hits_total"
            )
        golden = payload.get("golden", {})
        if not isinstance(golden, Mapping):
            raise ValueError("metrics golden must be an object")
        if any(golden.get(name) is not None for name in ("recall", "precision", "ndcg")):
            store.record_golden(
                recall=golden.get("recall", 0),
                precision=golden.get("precision", 0),
                ndcg=golden.get("ndcg", 0),
                now=str(payload.get("updated_at", "")) or None,
            )
        store.mcp_up = 1 if bool(payload.get("mcp_up", False)) else 0
        store.grep_fallback_total = _count(
            payload.get("grep_fallback_total", 0), "grep_fallback_total"
        )
        store.updated_at = _now(payload.get("updated_at"))
        return store

    def save(self, path: str | Path) -> Path:
        target = Path(path)
        if target.is_symlink():
            raise ValueError("metrics state path must not be a symlink")
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        data = json.dumps(self.to_dict(), sort_keys=True, indent=2) + "\n"
        with open(temp, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, target)
        return target

    @classmethod
    def load(cls, path: str | Path) -> "MetricsStore":
        target = Path(path)
        if not target.is_file() or target.is_symlink():
            raise ValueError("metrics state file is unavailable")
        return cls.from_dict(json.loads(target.read_text(encoding="utf-8")))

    def p95_ms(self) -> float | None:
        if not self.latencies_ms:
            return None
        return latency_percentile(self.latencies_ms, 95.0)


def _metric_line(name: str, labels: Mapping[str, str], value: float | int) -> str:
    if labels:
        rendered = ",".join(
            f'{key}="{_escape(value)}"' for key, value in sorted(labels.items())
        )
        return f"{name}{{{rendered}}} {_format_value(value)}"
    return f"{name} {_format_value(value)}"


def render_prometheus(store: MetricsStore) -> str:
    """Render a deterministic Prometheus text exposition for all metrics."""

    silo = store.silo
    lines: list[str] = []

    def family(name: str, kind: str, help_text: str, samples: Sequence[str]) -> None:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {kind}")
        lines.extend(samples or [f'{name}{{silo="{_escape(silo)}"}} 0'])

    index_sources = sorted(store.index) or [DEFAULT_SOURCE]
    lag_samples = []
    generation_samples = []
    document_samples = []
    chunk_samples = []
    for source in index_sources:
        entry = store.index.get(source, {})
        labels = {"silo": silo, "source": source}
        lag_samples.append(
            _metric_line("uc_index_lag_seconds", labels, entry.get("lag_seconds", 0))
        )
        generation_samples.append(
            _metric_line(
                "uc_source_generation",
                labels,
                entry.get("source_generation", 0),
            )
        )
        document_samples.append(
            _metric_line("uc_documents_total", labels, entry.get("documents", 0))
        )
        chunk_samples.append(
            _metric_line("uc_chunks_total", labels, entry.get("chunks", 0))
        )

    family(
        "uc_index_lag_seconds",
        "gauge",
        "Seconds since the last successful index cycle per source.",
        lag_samples,
    )
    family(
        "uc_source_generation",
        "gauge",
        "Observed source generation/revision per source.",
        generation_samples,
    )
    family(
        "uc_documents_total",
        "gauge",
        "Indexed document count per source.",
        document_samples,
    )
    family(
        "uc_chunks_total",
        "gauge",
        "Indexed chunk count per source.",
        chunk_samples,
    )
    p95 = store.p95_ms()
    family(
        "uc_search_latency_p95",
        "gauge",
        "Nearest-rank p95 search latency in milliseconds.",
        [
            _metric_line(
                "uc_search_latency_p95",
                {"silo": silo},
                round(p95, 6) if p95 is not None else 0,
            )
        ],
    )
    family(
        "uc_search_failures_total",
        "counter",
        "Total failed search requests.",
        [
            _metric_line(
                "uc_search_failures_total", {"silo": silo}, store.search_failures_total
            )
        ],
    )
    family(
        "uc_vector_degraded_total",
        "counter",
        "Total searches that degraded to lexical-only.",
        [
            _metric_line(
                "uc_vector_degraded_total",
                {"silo": silo},
                store.vector_degraded_total,
            )
        ],
    )
    family(
        "uc_golden_recall",
        "gauge",
        "Golden-set recall at 10 for the latest run.",
        [
            _metric_line(
                "uc_golden_recall",
                {"silo": silo},
                round(store.golden_recall, 6) if store.golden_recall is not None else 0,
            )
        ],
    )
    family(
        "uc_golden_precision",
        "gauge",
        "Golden-set precision for the latest run.",
        [
            _metric_line(
                "uc_golden_precision",
                {"silo": silo},
                round(store.golden_precision, 6)
                if store.golden_precision is not None
                else 0,
            )
        ],
    )
    family(
        "uc_golden_ndcg",
        "gauge",
        "Golden-set nDCG at 10 for the latest run.",
        [
            _metric_line(
                "uc_golden_ndcg",
                {"silo": silo},
                round(store.golden_ndcg, 6) if store.golden_ndcg is not None else 0,
            )
        ],
    )
    tier_keys = sorted(store.authority_tier_hits_total) or ["unobserved"]
    tier_samples = [
        _metric_line(
            "uc_authority_tier_hits_total",
            {"silo": silo, "tier": tier},
            store.authority_tier_hits_total.get(tier, 0),
        )
        for tier in tier_keys
    ]
    family(
        "uc_authority_tier_hits_total",
        "counter",
        "Returned search hits per authority tier.",
        tier_samples,
    )
    family(
        "uc_mcp_up",
        "gauge",
        "1 when the MCP adapter listener probe is up, 0 otherwise.",
        [_metric_line("uc_mcp_up", {"silo": silo}, store.mcp_up)],
    )
    family(
        "uc_grep_fallback_total",
        "counter",
        "Total searches answered by the documented grep fallback.",
        [
            _metric_line(
                "uc_grep_fallback_total", {"silo": silo}, store.grep_fallback_total
            )
        ],
    )
    return "\n".join(lines) + "\n"


def export_metrics(
    state_path: str | Path,
    output_path: str | Path | None = None,
    *,
    silo: str | None = None,
) -> dict[str, object]:
    """Read state, render Prometheus text, and optionally write atomically."""

    store = MetricsStore.load(state_path)
    if silo is not None:
        store.silo = _label(silo, "silo")
    text = render_prometheus(store)
    output = None
    if output_path is not None:
        target = Path(output_path)
        if target.is_symlink():
            raise ValueError("metrics output must not be a symlink")
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        with open(temp, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, 0o644)
        os.replace(temp, target)
        output = str(target)
    return {
        "status": "PASS",
        "metrics": list(REQUIRED_METRICS),
        "silo": store.silo,
        "output": output,
        "exposition_bytes": len(text.encode("utf-8")),
    }


def record_from_health(
    store: MetricsStore,
    health: Mapping[str, object],
    *,
    now: str | datetime | None = None,
    source_generations: Mapping[str, int] | None = None,
    lag_seconds: Mapping[str, float] | None = None,
    chunks: Mapping[str, int] | None = None,
) -> MetricsStore:
    """Update document/chunk counts and vector state from a health envelope."""

    data = health.get("data") if isinstance(health.get("data"), Mapping) else health
    if not isinstance(data, Mapping):
        raise ValueError("health payload must be an object")
    index = data.get("index") if isinstance(data.get("index"), Mapping) else {}
    document_count = index.get("document_count") if isinstance(index, Mapping) else None
    if isinstance(document_count, int) and not isinstance(document_count, bool):
        for source in data.get("sources", ()) or ():
            if not isinstance(source, Mapping):
                continue
            source_id = str(source.get("source_instance") or DEFAULT_SOURCE)
            docs = source.get("record_count")
            chunk_count = (chunks or {}).get(source_id, 0)
            store.set_index_state(
                source_id,
                lag_seconds=float((lag_seconds or {}).get(source_id, 0.0)),
                source_generation=int(
                    (source_generations or {}).get(source_id, 0)
                ),
                documents=int(docs) if isinstance(docs, int) and docs >= 0 else 0,
                chunks=chunk_count,
                now=now,
            )
    retrieval = data.get("retrieval_legs")
    if isinstance(retrieval, Mapping):
        vector = retrieval.get("vector")
        if isinstance(vector, Mapping) and vector.get("status") in {
            "DEGRADED",
            "UNAVAILABLE",
            "MISMATCH",
        }:
            store.vector_degraded_total += 1
            store._touch(now)
    return store


__all__ = [
    "DEFAULT_SILO",
    "DEFAULT_SOURCE",
    "MAX_LATENCY_SAMPLES",
    "MetricsStore",
    "REQUIRED_METRICS",
    "SCHEMA_VERSION",
    "export_metrics",
    "record_from_health",
    "render_prometheus",
]
