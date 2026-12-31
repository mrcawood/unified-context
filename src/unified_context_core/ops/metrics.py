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
import hashlib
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
CACHE_METRICS: tuple[str, ...] = (
    "uc_cache_hits_total",
    "uc_cache_misses_total",
    "uc_cache_evictions_total",
)
_LABEL_SAFE = set("abcdefghijklmnop"
    "qrstuvwxyzABCDEF"
    "GHIJKLMNOPQRSTUV"
    "WXYZ0123456789._"
    ":-")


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
    cache_counters: dict[str, dict[str, int]] = field(default_factory=dict)
    golden_recall: float | None = None
    golden_precision: float | None = None
    golden_ndcg: float | None = None
    mcp_up: int = 0
    vector_degraded_active: bool = False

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
        recall: float | None,
        precision: float | None,
        ndcg: float | None,
        now: str | datetime | None = None,
    ) -> None:
        for name, value in (("recall", recall), ("precision", precision), ("ndcg", ndcg)):
            if value is None:
                continue
            number = _number(value, f"golden_{name}", non_negative=False)
            if not 0.0 <= number <= 1.0:
                raise ValueError(f"golden_{name} must be in [0, 1]")
        if recall is not None:
            self.golden_recall = float(recall)
        if precision is not None:
            self.golden_precision = float(precision)
        if ndcg is not None:
            self.golden_ndcg = float(ndcg)
        self._touch(now)

    def record_golden_report(
        self,
        report: Mapping[str, object],
        *,
        precision: float | None = None,
        now: str | datetime | None = None,
    ) -> bool:
        summary = report.get("summary")
        if not isinstance(summary, Mapping):
            return False
        comparable = summary.get("comparable")
        if not isinstance(comparable, Mapping):
            return False
        recall = comparable.get("recall_at_10")
        ndcg = comparable.get("ndcg_at_10")
        if recall is None and ndcg is None:
            return False
        precision_value = comparable.get("precision_at_10", precision)
        self.record_golden(
            recall=recall,  # type: ignore[arg-type]
            precision=precision_value,  # type: ignore[arg-type]
            ndcg=ndcg,  # type: ignore[arg-type]
            now=now,
        )
        # A harness report describes one complete run.  Fields absent from the
        # report (e.g. precision_at_10, which the real harness does not emit)
        # clear any stale value rather than being retained from an older run.
        self.golden_recall = float(recall) if recall is not None else None
        self.golden_precision = (
            float(precision_value) if precision_value is not None else None
        )
        self.golden_ndcg = float(ndcg) if ndcg is not None else None
        return True

    def set_mcp_up(self, up: bool, *, now: str | datetime | None = None) -> None:
        if not isinstance(up, bool):
            raise ValueError("mcp_up must be boolean")
        self.mcp_up = 1 if up else 0
        self._touch(now)

    def record_cache(
        self,
        cache: str,
        *,
        hits: int = 0,
        misses: int = 0,
        evictions: int = 0,
        now: str | datetime | None = None,
    ) -> None:
        """Fold content-free cache delta counters into the metrics state."""

        label = _label(cache, "cache")
        entry = self.cache_counters.setdefault(
            label, {"hits": 0, "misses": 0, "evictions": 0}
        )
        entry["hits"] += _count(hits, "hits")
        entry["misses"] += _count(misses, "misses")
        entry["evictions"] += _count(evictions, "evictions")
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
            "vector_degraded_active": self.vector_degraded_active,
            "grep_fallback_total": self.grep_fallback_total,
            "cache": {
                name: dict(values) for name, values in sorted(self.cache_counters.items())
            },
        }

    @classmethod
    def from_dict(cls, payload: object) -> "MetricsStore":
        if not isinstance(payload, Mapping):
            raise ValueError("metrics state must be an object")
        allowed_top = {
            "schema_version",
            "silo",
            "updated_at",
            "index",
            "search",
            "golden",
            "mcp_up",
            "vector_degraded_active",
            "grep_fallback_total",
            "cache",
        }
        unknown = set(payload) - allowed_top
        if unknown:
            raise ValueError("metrics state contains unknown fields")
        if payload.get("schema_version") != SCHEMA_VERSION:
            raise ValueError("unsupported metrics state schema")
        raw_silo = payload.get("silo", DEFAULT_SILO)
        if not isinstance(raw_silo, str):
            raise ValueError("metrics silo must be a string")
        store = cls(silo=raw_silo)
        index = payload.get("index", {})
        if not isinstance(index, Mapping):
            raise ValueError("metrics index must be an object")
        for source, values in index.items():
            if not isinstance(source, str):
                raise ValueError("metrics index source must be a string")
            if not isinstance(values, Mapping):
                raise ValueError("metrics index entry must be an object")
            expected_keys = {"lag_seconds", "source_generation", "documents", "chunks"}
            if set(values) != expected_keys:
                raise ValueError("metrics index entry fields are invalid")
            store.set_index_state(
                source,
                lag_seconds=values["lag_seconds"],
                source_generation=values["source_generation"],
                documents=values["documents"],
                chunks=values["chunks"],
                now=str(payload.get("updated_at", "")) or None,
            )
        search = payload.get("search", {})
        if not isinstance(search, Mapping):
            raise ValueError("metrics search must be an object")
        allowed_search = {
            "latencies_ms",
            "failures_total",
            "vector_degraded_total",
            "authority_tier_hits_total",
        }
        if set(search) - allowed_search:
            raise ValueError("metrics search contains unknown fields")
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
            if not isinstance(key, str):
                raise ValueError("metrics authority tier label must be a string")
            store.authority_tier_hits_total[_label(key, "authority_tier")] = _count(
                value, "authority_tier_hits_total"
            )
        golden = payload.get("golden", {})
        if not isinstance(golden, Mapping):
            raise ValueError("metrics golden must be an object")
        if set(golden) - {"recall", "precision", "ndcg"}:
            raise ValueError("metrics golden contains unknown fields")
        golden_values = [golden.get(name) for name in ("recall", "precision", "ndcg")]
        # Golden fields are independently nullable: harness summaries carry
        # recall_at_10/mrr/ndcg_at_10 but no precision_at_10.  Any present
        # value is still validated by record_golden (finite, in [0, 1]).
        if any(value is not None for value in golden_values):
            store.record_golden(
                recall=golden.get("recall"),
                precision=golden.get("precision"),
                ndcg=golden.get("ndcg"),
                now=str(payload.get("updated_at", "")) or None,
            )
        raw_mcp = payload.get("mcp_up", False)
        if isinstance(raw_mcp, bool):
            store.mcp_up = 1 if raw_mcp else 0
        elif isinstance(raw_mcp, int) and raw_mcp in {0, 1}:
            store.mcp_up = raw_mcp
        else:
            raise ValueError("mcp_up must be boolean or integer 0/1")
        raw_degraded = payload.get("vector_degraded_active", False)
        if not isinstance(raw_degraded, bool):
            raise ValueError("vector_degraded_active must be boolean")
        store.vector_degraded_active = raw_degraded
        store.grep_fallback_total = _count(
            payload.get("grep_fallback_total", 0), "grep_fallback_total"
        )
        cache = payload.get("cache", {})
        if not isinstance(cache, Mapping):
            raise ValueError("metrics cache must be an object")
        for name, values in cache.items():
            if not isinstance(name, str):
                raise ValueError("metrics cache name must be a string")
            if not isinstance(values, Mapping):
                raise ValueError("metrics cache entry must be an object")
            if set(values) - {"hits", "misses", "evictions"}:
                raise ValueError("metrics cache entry contains unknown fields")
            store.record_cache(
                name,
                hits=values.get("hits", 0),
                misses=values.get("misses", 0),
                evictions=values.get("evictions", 0),
                now=str(payload.get("updated_at", "")) or None,
            )
        updated = payload.get("updated_at")
        if updated is not None and not isinstance(updated, str):
            raise ValueError("metrics updated_at must be a string")
        store.updated_at = _now(updated)
        return store

    def save(self, path: str | Path) -> Path:
        target = Path(path)
        if target.is_symlink():
            raise ValueError("metrics state path must not be a symlink")
        parent = target.parent
        if parent.is_symlink():
            raise ValueError("metrics state directory must not be a symlink")
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not parent.is_dir():
            raise ValueError("metrics state directory is unavailable")
        os.chmod(parent, 0o700)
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
    cache_names = sorted(store.cache_counters) or ["none"]
    cache_hit_samples = [
        _metric_line(
            "uc_cache_hits_total",
            {"silo": silo, "cache": name},
            store.cache_counters.get(name, {}).get("hits", 0),
        )
        for name in cache_names
    ]
    cache_miss_samples = [
        _metric_line(
            "uc_cache_misses_total",
            {"silo": silo, "cache": name},
            store.cache_counters.get(name, {}).get("misses", 0),
        )
        for name in cache_names
    ]
    cache_eviction_samples = [
        _metric_line(
            "uc_cache_evictions_total",
            {"silo": silo, "cache": name},
            store.cache_counters.get(name, {}).get("evictions", 0),
        )
        for name in cache_names
    ]
    family(
        "uc_cache_hits_total",
        "counter",
        "Total process-local retrieval cache hits.",
        cache_hit_samples,
    )
    family(
        "uc_cache_misses_total",
        "counter",
        "Total process-local retrieval cache misses.",
        cache_miss_samples,
    )
    family(
        "uc_cache_evictions_total",
        "counter",
        "Total process-local retrieval cache evictions/expirations.",
        cache_eviction_samples,
    )
    return "\n".join(lines) + "\n"


def export_metrics(
    state_path: str | Path,
    output_path: str | Path | None = None,
    *,
    silo: str | None = None,
) -> dict[str, object]:
    """Read state, render Prometheus text, and optionally write atomically.

    A missing state file exports a typed empty exposition so the timer succeeds
    before any producer has run; it never invents non-zero live values.
    """

    path = Path(state_path)
    state_status = "LOADED"
    if not path.exists() and not path.is_symlink():
        store = MetricsStore(silo=silo or DEFAULT_SILO)
        state_status = "MISSING_DEFAULTED_EMPTY"
    else:
        store = MetricsStore.load(path)
        if silo is not None:
            store.silo = _label(silo, "silo")
    text = render_prometheus(store)
    output = None
    if output_path is not None:
        target = Path(output_path)
        if target.is_symlink():
            raise ValueError("metrics output must not be a symlink")
        if target.parent.is_symlink():
            raise ValueError("metrics output directory must not be a symlink")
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
        "state": str(path),
        "state_status": state_status,
        "metrics": list(REQUIRED_METRICS),
        "silo": store.silo,
        "output": output,
        "exposition_bytes": len(text.encode("utf-8")),
    }


def _source_generation_value(source: Mapping[str, object]) -> int:
    direct = source.get("source_generation")
    if isinstance(direct, int) and not isinstance(direct, bool) and direct >= 0:
        return direct
    for key in ("resolved_revision", "checkpoint_fingerprint"):
        value = source.get(key)
        if isinstance(value, Mapping):
            value = value.get("commit")
        if isinstance(value, str) and len(value) >= 8:
            token = value[:8]
            try:
                number = int(token, 16)
            except ValueError:
                continue
            if number >= 0:
                return number
    return 0


def record_from_health(
    store: MetricsStore,
    health: Mapping[str, object],
    *,
    now: str | datetime | None = None,
    source_generations: Mapping[str, int] | None = None,
    lag_seconds: Mapping[str, float] | None = None,
    chunks: Mapping[str, int] | None = None,
) -> MetricsStore:
    """Update document/chunk counts and vector state from a health envelope.

    Lag is derived from each source entry's ``age_seconds`` when not supplied,
    and ``source_generation`` from the health source generation/commit when not
    supplied.  ``vector_degraded_total`` increments only on a transition into a
    degraded vector status, so repeated polling during sustained degradation
    does not inflate the counter.
    """

    data = health.get("data") if isinstance(health.get("data"), Mapping) else health
    if not isinstance(data, Mapping):
        raise ValueError("health payload must be an object")
    sources = data.get("sources", ()) or ()
    if not isinstance(sources, (list, tuple)):
        raise ValueError("health sources must be an array")
    source_entries = [source for source in sources if isinstance(source, Mapping)]
    index_block = data.get("index")
    global_chunks = (
        index_block.get("chunk_count") if isinstance(index_block, Mapping) else None
    )
    if (
        isinstance(global_chunks, bool)
        or not isinstance(global_chunks, int)
        or global_chunks < 0
    ):
        global_chunks = None
    single_source = len(source_entries) == 1
    for source in source_entries:
        source_id = source.get("source_instance") or DEFAULT_SOURCE
        if not isinstance(source_id, str):
            source_id = DEFAULT_SOURCE
        docs = source.get("record_count")
        chunk_count = (chunks or {}).get(source_id)
        if chunk_count is None:
            chunk_count = source.get("chunk_count")
        if chunk_count is None and single_source and global_chunks is not None:
            # Health exposes an index-wide chunk total; attribute it only when
            # there is one source so multi-source counts are not multiplied.
            chunk_count = global_chunks
        if chunk_count is None:
            chunk_count = 0
        if isinstance(docs, bool) or not isinstance(docs, int) or docs < 0:
            docs = 0
        if isinstance(chunk_count, bool) or not isinstance(chunk_count, int) or chunk_count < 0:
            chunk_count = 0
        lag_value = (lag_seconds or {}).get(source_id)
        if lag_value is None:
            lag_value = source.get("age_seconds", 0)
        if isinstance(lag_value, bool) or not isinstance(lag_value, (int, float)):
            lag_value = 0.0
        generation = (source_generations or {}).get(source_id)
        if generation is None:
            generation = _source_generation_value(source)
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
            generation = 0
        store.set_index_state(
            source_id,
            lag_seconds=float(lag_value),
            source_generation=generation,
            documents=docs,
            chunks=chunk_count,
            now=now,
        )
    retrieval = data.get("retrieval_legs")
    degraded = False
    if isinstance(retrieval, Mapping):
        vector = retrieval.get("vector")
        if isinstance(vector, Mapping) and vector.get("status") in {
            "DEGRADED",
            "UNAVAILABLE",
            "MISMATCH",
        }:
            degraded = True
    if degraded and not store.vector_degraded_active:
        store.vector_degraded_total += 1
        store.vector_degraded_active = True
        store._touch(now)
    elif not degraded and store.vector_degraded_active:
        store.vector_degraded_active = False
        store._touch(now)
    return store


def record_metrics(
    *,
    state_path: str | Path,
    config_path: str | Path | None = None,
    silo: str | None = None,
    health: Mapping[str, object] | None = None,
    search: Mapping[str, object] | None = None,
    golden: Mapping[str, object] | None = None,
    golden_precision: float | None = None,
    mcp_up: bool | None = None,
    mcp_probe: object = None,
    chunks: Mapping[str, int] | None = None,
    cache: Mapping[str, Mapping[str, int]] | None = None,
    now: str | datetime | None = None,
) -> dict[str, object]:
    """Real producer path: update and atomically save content-free metrics state.

    Wired from ``ops metrics-record`` and index-cycle; health is derived from
    the configured index when ``health`` is not supplied.  Search/golden/MCP
    probe observations can be folded into the same state document.
    """

    target = Path(state_path)
    if target.exists() or target.is_symlink():
        store = MetricsStore.load(target)
    else:
        store = MetricsStore(silo=DEFAULT_SILO)
    if silo is not None:
        store.silo = _label(silo, "silo")
    health_envelope = health
    if health_envelope is None and config_path is not None:
        from ..api import ContextService
        from ..mcp.tools import build_health

        service = ContextService.from_config(config_path)
        health_envelope = build_health(service, now=now)
    if health_envelope is not None:
        record_from_health(store, health_envelope, now=now, chunks=chunks)
    if search is not None:
        allowed = {
            "latency_ms",
            "failed",
            "vector_degraded",
            "grep_fallback",
            "authority_tier",
        }
        unknown = set(search) - allowed
        if unknown:
            raise ValueError("search metrics contain unknown fields")
        if "latency_ms" not in search:
            raise ValueError("search metrics require latency_ms")
        store.record_search(now=now, **dict(search))  # type: ignore[arg-type]
    if golden is not None:
        recorded = store.record_golden_report(
            golden, precision=golden_precision, now=now
        )
        if not recorded:
            recall = golden.get("recall")
            precision = golden.get("precision", golden_precision)
            ndcg = golden.get("ndcg")
            store.record_golden(
                recall=recall, precision=precision, ndcg=ndcg, now=now  # type: ignore[arg-type]
            )
    if callable(mcp_probe):
        store.set_mcp_up(bool(mcp_probe()), now=now)
    elif mcp_up is not None:
        store.set_mcp_up(bool(mcp_up), now=now)
    if cache is not None:
        if not isinstance(cache, Mapping):
            raise ValueError("cache metrics must be an object")
        for name, values in cache.items():
            if not isinstance(values, Mapping):
                raise ValueError("cache metrics entry must be an object")
            unknown_cache = set(values) - {"hits", "misses", "evictions"}
            if unknown_cache:
                raise ValueError("cache metrics entry contains unknown fields")
            store.record_cache(
                str(name),
                hits=values.get("hits", 0),
                misses=values.get("misses", 0),
                evictions=values.get("evictions", 0),
                now=now,
            )
    store.save(target)
    return {
        "status": "RECORDED",
        "state": str(target),
        "silo": store.silo,
        "state_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
        "metrics": list(REQUIRED_METRICS),
    }


__all__ = [
    "CACHE_METRICS",
    "DEFAULT_SILO",
    "DEFAULT_SOURCE",
    "MAX_LATENCY_SAMPLES",
    "MetricsStore",
    "REQUIRED_METRICS",
    "SCHEMA_VERSION",
    "export_metrics",
    "record_from_health",
    "record_metrics",
    "render_prometheus",
]
