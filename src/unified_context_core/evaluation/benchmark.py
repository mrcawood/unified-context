"""Deployment performance benchmark for a configured core deployment.

The benchmark reuses the existing core configuration, backend registry, and
``RetrievalPipeline`` search path; it does not implement a separate scoring or
retrieval engine.  Reports are content-safe: query identifiers, index
metadata, counts, and latency percentiles only.  Raw query text and returned
result bodies never enter the report or error payloads.

The accuracy harness (``evaluation.harness``) and this benchmark are
complementary: run ``golden run`` for recall/MRR/nDCG/negative/leak gates and
run this command for repeatable latency and concurrency measurements against
the same deployment.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import threading
from threading import local as _thread_local
import time
from typing import Any, Mapping, Sequence

from ..config import load_config
from ..errors import CoreError, ErrorCode
from ..evaluation.metrics import summarize_latency
from ..evaluation.golden import QUERY_ID_RE
from ..retrieval.pipeline import RetrievalPipeline
from ..storage.registry import load_backend_registry

BENCHMARK_SCHEMA_VERSION = "1.0.0"
BENCHMARK_ID = "deployment-benchmark-v1"
ALLOWED_MODES = ("lexical", "hybrid")
DEFAULT_LIMIT = 10
MAX_LIMIT = 50
DEFAULT_REPETITIONS = 1
MAX_REPETITIONS = 1000
DEFAULT_CONCURRENCY = 1
MAX_CONCURRENCY = 64
DEFAULT_WARMUP = 1
MAX_WARMUP = 1000
MAX_QUERIES = 10000


class BenchmarkError(Exception):
    """Content-safe benchmark input error (fixed message and reason code)."""

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.message = message
        self.reason = reason


@dataclass(frozen=True)
class BenchmarkQuery:
    """One benchmark query.  ``text`` is never serialized into reports."""

    id: str
    text: str
    limit: int


@dataclass(frozen=True)
class BenchmarkOptions:
    mode: str = "lexical"
    limit: int = DEFAULT_LIMIT
    repetitions: int = DEFAULT_REPETITIONS
    concurrency: int = DEFAULT_CONCURRENCY
    warmup: int = DEFAULT_WARMUP
    backend_registry: str = "builtin:sqlite"


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000.0, 6)


def _error_payload(message: str, reason: str, code: str = "INVALID_ARGUMENT") -> dict[str, object]:
    return {
        "schema_version": BENCHMARK_SCHEMA_VERSION,
        "harness": BENCHMARK_ID,
        "status": "ERROR",
        "error": {
            "code": code,
            "message": message,
            "retryable": False,
            "details": {"reason": reason},
        },
    }


class _BenchmarkArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that emits the content-safe JSON error contract."""

    def error(self, message: str) -> None:  # pragma: no cover - exercised via CLI
        _write_stdout(
            _error_payload(
                "benchmark arguments are invalid",
                "BENCHMARK_ARGUMENT_INVALID",
            )
        )
        raise SystemExit(2)


def _error_key(exc: BaseException) -> str:
    if isinstance(exc, CoreError):
        return str(exc.code)
    return type(exc).__name__


def validate_options(options: BenchmarkOptions) -> BenchmarkOptions:
    """Validate numeric/option bounds; raise a content-safe error."""

    if options.mode not in ALLOWED_MODES:
        raise BenchmarkError(
            "benchmark mode must be lexical or hybrid",
            "BENCHMARK_MODE_INVALID",
        )
    for name, value, minimum, maximum in (
        ("limit", options.limit, 1, MAX_LIMIT),
        ("repetitions", options.repetitions, 1, MAX_REPETITIONS),
        ("concurrency", options.concurrency, 1, MAX_CONCURRENCY),
        ("warmup", options.warmup, 0, MAX_WARMUP),
    ):
        if isinstance(value, bool) or not isinstance(value, int):
            raise BenchmarkError(
                f"benchmark {name} must be an integer",
                "BENCHMARK_OPTIONS_INVALID",
            )
        if not minimum <= value <= maximum:
            raise BenchmarkError(
                f"benchmark {name} must be between {minimum} and {maximum}",
                "BENCHMARK_OPTIONS_INVALID",
            )
    if not isinstance(options.backend_registry, str) or not options.backend_registry.strip():
        raise BenchmarkError(
            "backend registry must be a non-empty specification",
            "BENCHMARK_OPTIONS_INVALID",
        )
    return options


def _query_items_from_document(payload: object) -> list[object]:
    if isinstance(payload, Mapping):
        if "queries" in payload:
            raw_queries = payload.get("queries")
            if not isinstance(raw_queries, list):
                raise BenchmarkError("query file is invalid", "QUERY_FILE_INVALID")
            return raw_queries
        # A single-line JSON Lines query object is a valid one-query file.
        if "query_text" in payload:
            return [payload]
        raise BenchmarkError("query file is invalid", "QUERY_FILE_INVALID")
    if isinstance(payload, list):
        return payload
    if isinstance(payload, str):
        # A single-line JSON Lines query string is a valid one-query file.
        return [payload]
    raise BenchmarkError("query file is invalid", "QUERY_FILE_INVALID")


def _parse_query_text(text: str) -> list[object]:
    stripped = text.strip()
    if not stripped:
        raise BenchmarkError("query file contains no queries", "QUERY_FILE_EMPTY")
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        # JSON Lines fallback.  A whole document that parses as JSON but has
        # the wrong structure fails below instead of being split into lines.
        items: list[object] = []
        for line in stripped.splitlines():
            candidate = line.strip()
            if not candidate:
                continue
            try:
                items.append(json.loads(candidate))
            except json.JSONDecodeError:
                raise BenchmarkError(
                    "query file is invalid",
                    "QUERY_FILE_INVALID",
                ) from None
        if not items:
            raise BenchmarkError("query file contains no queries", "QUERY_FILE_EMPTY")
        return items
    return _query_items_from_document(payload)


def _normalise_query_items(
    items: Sequence[object], *, default_limit: int
) -> tuple[BenchmarkQuery, ...]:
    if not items:
        raise BenchmarkError("query file contains no queries", "QUERY_FILE_EMPTY")
    if len(items) > MAX_QUERIES:
        raise BenchmarkError(
            "query file contains too many queries",
            "QUERY_FILE_TOO_LARGE",
        )
    queries: list[BenchmarkQuery] = []
    seen: set[str] = set()
    for index, item in enumerate(items):
        if isinstance(item, str):
            query_id = f"query-{index + 1:03d}"
            query_text = item
            query_limit = default_limit
        elif isinstance(item, Mapping):
            raw_id = item.get("id")
            if raw_id is None:
                query_id = f"query-{index + 1:03d}"
            elif isinstance(raw_id, str) and QUERY_ID_RE.fullmatch(raw_id):
                query_id = raw_id
            else:
                raise BenchmarkError("query id is invalid", "QUERY_ID_INVALID")
            query_text = item.get("query_text")
            raw_limit = item.get("limit", default_limit)
            if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
                raise BenchmarkError(
                    "query limit is invalid",
                    "QUERY_LIMIT_INVALID",
                )
            if not 1 <= raw_limit <= MAX_LIMIT:
                raise BenchmarkError(
                    "query limit is invalid",
                    "QUERY_LIMIT_INVALID",
                )
            query_limit = min(raw_limit, default_limit)
        else:
            raise BenchmarkError("query file is invalid", "QUERY_FILE_INVALID")
        if not isinstance(query_text, str) or not query_text.strip():
            raise BenchmarkError(
                "query text is missing",
                "QUERY_TEXT_REQUIRED",
            )
        if query_id in seen:
            raise BenchmarkError("query ids must be unique", "QUERY_ID_DUPLICATE")
        seen.add(query_id)
        queries.append(
            BenchmarkQuery(id=query_id, text=query_text, limit=query_limit)
        )
    return tuple(queries)


def load_benchmark_queries(
    path: str | Path,
    *,
    default_limit: int = DEFAULT_LIMIT,
) -> tuple[BenchmarkQuery, ...]:
    """Load an operator query file without echoing its content on error.

    Accepted shapes:

    * a golden-set JSON object with a ``queries`` list;
    * a JSON object with a ``queries`` list;
    * a JSON array of query objects or strings;
    * a single query object with ``query_text`` or a single JSON string;
    * JSON Lines of query objects or strings.

    Query objects use ``query_text`` and optional ``id``/``limit``.  Items that
    are plain strings receive deterministic synthetic ids (``query-001``...).
    """

    if isinstance(default_limit, bool) or not isinstance(default_limit, int):
        raise BenchmarkError("benchmark limit is invalid", "BENCHMARK_OPTIONS_INVALID")
    if not 1 <= default_limit <= MAX_LIMIT:
        raise BenchmarkError("benchmark limit is invalid", "BENCHMARK_OPTIONS_INVALID")
    target = Path(path)
    try:
        text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise BenchmarkError(
            "query file could not be read",
            "QUERY_FILE_UNREADABLE",
        ) from None
    items = _parse_query_text(text)
    return _normalise_query_items(items, default_limit=default_limit)


def _configured_index_path(config_path: str | Path) -> Path | None:
    """Read the configured index path without resolving the active symlink."""

    try:
        raw = json.loads(Path(config_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, Mapping):
        return None
    index = raw.get("index")
    if not isinstance(index, Mapping):
        return None
    value = index.get("path")
    if not isinstance(value, str) or not value:
        return None
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = Path(config_path).resolve().parent / candidate
    return Path(os.path.abspath(candidate))


def _load_config(config_path: str | Path, registry_spec: str) -> tuple[Any, object]:
    registry = load_backend_registry(registry_spec)
    loaded = load_config(
        config_path,
        backend_registry=registry,
        registry_spec=registry_spec,
    )
    config = loaded.config
    configured = _configured_index_path(config_path)
    if configured is not None:
        config = replace(
            config,
            index=replace(config.index, path=configured),
        )
    return config, registry


def _policy_for_config(config: object) -> object:
    from ..conformance.runner import load_profile

    scope = config.policy_scopes[config.default_policy_ref]  # type: ignore[attr-defined]
    path = getattr(scope, "path", None)
    builtin = getattr(scope, "builtin", None) or "generic-v1"
    fail_closed = bool(getattr(scope, "fail_closed", True))
    try:
        if path is not None:
            return load_profile(Path(path)).policy
        return load_profile(str(builtin)).policy
    except Exception as exc:
        if fail_closed:
            if isinstance(exc, CoreError):
                raise
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "configured policy could not be loaded",
                field_name="policy",
                reason="POLICY_LOAD_FAILED",
            ) from exc
        return load_profile("generic-v1").policy


def _open_reader(config: object, policy: object, registry: object) -> object:
    factory = registry.resolve(config.index.backend)  # type: ignore[attr-defined]
    produced = factory(config=config, policy=policy)
    if hasattr(produced, "as_tuple"):
        produced = produced.as_tuple()
    parts = tuple(produced)
    if len(parts) != 4:
        raise CoreError(
            ErrorCode.INTERNAL,
            "configured backend factory did not return a backend tuple",
            field_name="index.backend",
            reason="BACKEND_FACTORY_INVALID",
        )
    return parts[0]


def _vector_leg_configured(config: object) -> bool:
    scopes = getattr(config, "policy_scopes", {}) or {}
    for scope in scopes.values():
        legs = getattr(scope, "retrieval_legs", None)
        if legs is None:
            continue
        configured = tuple(getattr(legs, "required", ())) + tuple(
            getattr(legs, "optional", ())
        )
        if "vector" in configured:
            return True
    return False


def _embedder_for_config(config: object) -> object | None:
    if not _vector_leg_configured(config):
        return None
    from ..retrieval.ollama import DEFAULT_OLLAMA_ENDPOINT_ENV, OllamaEmbedder

    if not os.environ.get(DEFAULT_OLLAMA_ENDPOINT_ENV):
        return None
    options = getattr(getattr(config, "index", None), "backend_options", {})
    value = options.get("embedding_dimensions") if isinstance(options, Mapping) else None
    try:
        dimensions = int(value) if value is not None else 1024
    except (TypeError, ValueError):
        dimensions = 1024
    if dimensions < 1:
        dimensions = 1024
    raw_timeout = os.environ.get("UNIFIED_CONTEXT_EMBED_TIMEOUT", "300")
    try:
        timeout = float(raw_timeout)
    except (TypeError, ValueError):
        timeout = 300.0
    if timeout <= 0:
        timeout = 300.0
    return OllamaEmbedder(dimensions=dimensions, timeout=timeout)


def _build_pipeline(
    config: object,
    policy: object,
    reader: object,
    *,
    mode: str,
) -> RetrievalPipeline:
    authority_policy = None
    authority_enabled = False
    scope = config.policy_scopes.get(config.default_policy_ref)  # type: ignore[attr-defined]
    if getattr(scope, "authority_enabled", False):
        factory = getattr(policy, "authority_policy", None)
        if callable(factory):
            authority_policy = factory()
            authority_enabled = True
    if mode == "lexical":
        return RetrievalPipeline(
            policy=policy,  # type: ignore[arg-type]
            repository=reader,  # type: ignore[arg-type]
            limits=config.limits,  # type: ignore[attr-defined]
            authority_policy=authority_policy,
            authority_enabled=authority_enabled,
        )
    optional_vector = True
    vector_provider = None
    provider_factory = getattr(reader, "vector_provider", None)
    if callable(provider_factory):
        try:
            vector_provider = provider_factory()
        except Exception:
            vector_provider = None
    actual_binding = None
    try:
        metadata = reader.metadata()  # type: ignore[attr-defined]
        bindings = tuple(getattr(metadata, "embedder_bindings", ()) or ())
        if bindings:
            actual_binding = bindings[0]
    except Exception:
        actual_binding = None
    return RetrievalPipeline(
        policy=policy,  # type: ignore[arg-type]
        repository=reader,  # type: ignore[arg-type]
        limits=config.limits,  # type: ignore[attr-defined]
        optional_vector=optional_vector,
        embedder=_embedder_for_config(config),
        vector_provider=vector_provider,
        actual_embedder_binding=actual_binding,
        degrade_on_binding_mismatch=optional_vector,
        authority_policy=authority_policy,
        authority_enabled=authority_enabled,
    )


def _storage_size(index_path: object) -> tuple[int | None, str]:
    try:
        path = Path(str(index_path))
        if path.is_file():
            return int(path.stat().st_size), "file_stat"
    except (OSError, ValueError):
        pass
    return None, "unavailable"


def _index_info(metadata: object, reader: object, index_path: object) -> dict[str, object]:
    turn_count = getattr(metadata, "session_turn_count", None)
    all_turns = getattr(reader, "all_turns", None)
    if callable(all_turns):
        try:
            turn_count = len(tuple(all_turns()))
        except Exception:
            pass
    size_bytes, size_method = _storage_size(index_path)
    return {
        "build_id": getattr(metadata, "index_build_id", None),
        "document_count": getattr(metadata, "document_count", None),
        "chunk_count": getattr(metadata, "chunk_count", None),
        "turn_count": turn_count,
        "chunker_version": getattr(metadata, "chunker_version", None),
        "tokenizer_id": getattr(metadata, "tokenizer_id", None),
        "policy_fingerprint": getattr(metadata, "policy_fingerprint", None),
        "storage_size_bytes": size_bytes,
        "storage_size_method": size_method,
    }


class _Collector:
    """Thread-safe accumulator for content-safe request outcomes."""

    def __init__(self, queries: Sequence[BenchmarkQuery]) -> None:
        self._lock = threading.Lock()
        self._latencies: list[float] = []
        self._errors: dict[str, int] = {}
        self._per_query: dict[str, dict[str, object]] = {
            query.id: {
                "samples": 0,
                "error_count": 0,
                "degraded_count": 0,
                "latencies": [],
            }
            for query in queries
        }

    def record(
        self,
        query_id: str,
        latency_ms: float,
        *,
        error: str | None = None,
        degraded: bool = False,
    ) -> None:
        with self._lock:
            self._latencies.append(latency_ms)
            entry = self._per_query[query_id]
            entry["samples"] = int(entry["samples"]) + 1
            latencies = entry["latencies"]
            assert isinstance(latencies, list)
            latencies.append(latency_ms)
            if error is not None:
                entry["error_count"] = int(entry["error_count"]) + 1
                self._errors[error] = self._errors.get(error, 0) + 1
            if degraded:
                entry["degraded_count"] = int(entry["degraded_count"]) + 1

    def summary(self) -> dict[str, object]:
        with self._lock:
            latencies = list(self._latencies)
            errors = dict(self._errors)
            per_query = []
            for query_id, entry in self._per_query.items():
                samples = list(entry["latencies"])  # type: ignore[arg-type]
                per_query.append(
                    {
                        "id": query_id,
                        "samples": entry["samples"],
                        "error_count": entry["error_count"],
                        "degraded_count": entry["degraded_count"],
                        "latency_ms": summarize_latency(samples),
                    }
                )
        error_count = sum(errors.values())
        degraded_count = sum(
            int(entry["degraded_count"]) for entry in per_query
        )
        return {
            "latency_ms": summarize_latency(latencies),
            "error_count": error_count,
            "errors_by_reason": dict(sorted(errors.items())),
            "degraded_count": degraded_count,
            "success_count": len(latencies) - error_count,
            "per_query": per_query,
        }


def _timed_search(
    pipeline: RetrievalPipeline, query: BenchmarkQuery
) -> tuple[float, str | None, bool]:
    started = time.perf_counter()
    try:
        response = pipeline.search(query.text, query.limit)
    except Exception as exc:
        return _elapsed_ms(started), _error_key(exc), False
    degraded = bool(getattr(response, "degraded", False))
    return _elapsed_ms(started), None, degraded


def _warm_pipeline(
    pipeline: RetrievalPipeline,
    queries: Sequence[BenchmarkQuery],
    count: int,
) -> tuple[float | None, str | None]:
    """Run discarded warmup requests; return first-request latency/status."""

    first_latency: float | None = None
    first_status: str | None = None
    if not queries or count <= 0:
        return first_latency, first_status
    for index in range(count):
        query = queries[index % len(queries)]
        latency, error, _degraded = _timed_search(pipeline, query)
        if index == 0:
            first_latency = latency
            first_status = "OK" if error is None else "ERROR"
    return first_latency, first_status


def run_benchmark(
    *,
    config_path: str | Path,
    queries_path: str | Path,
    options: BenchmarkOptions | None = None,
) -> dict[str, object]:
    """Run the deployment benchmark and return a content-safe report dict."""

    opts = validate_options(options or BenchmarkOptions())
    queries = load_benchmark_queries(queries_path, default_limit=opts.limit)
    config, registry = _load_config(config_path, opts.backend_registry)
    policy = _policy_for_config(config)
    reader = _open_reader(config, policy, registry)
    created_readers: list[object] = []
    try:
        metadata = reader.metadata()
        info = _index_info(
            metadata,
            reader,
            getattr(getattr(config, "index", None), "path", None),
        )
        pipeline = _build_pipeline(config, policy, reader, mode=opts.mode)
        warmup_requests = opts.warmup if queries else 0
        cold_start_ms, cold_start_status = _warm_pipeline(
            pipeline, queries, opts.warmup
        )
        collector = _Collector(queries)
        if opts.concurrency == 1:
            for _repetition in range(opts.repetitions):
                for query in queries:
                    latency, error, degraded = _timed_search(pipeline, query)
                    collector.record(
                        query.id,
                        latency,
                        error=error,
                        degraded=degraded,
                    )
        else:
            local = _thread_local()
            state_lock = threading.Lock()

            def execute(query: BenchmarkQuery) -> None:
                nonlocal warmup_requests
                state = getattr(local, "state", None)
                if state is None:
                    worker_reader = _open_reader(config, policy, registry)
                    try:
                        worker_pipeline = _build_pipeline(
                            config, policy, worker_reader, mode=opts.mode
                        )
                        worker_warmup = opts.warmup if queries else 0
                        _warm_pipeline(worker_pipeline, queries, opts.warmup)
                    except Exception:
                        close = getattr(worker_reader, "close", None)
                        if callable(close):
                            try:
                                close()
                            except Exception:
                                pass
                        raise
                    with state_lock:
                        created_readers.append(worker_reader)
                        warmup_requests += worker_warmup
                    state = (worker_reader, worker_pipeline)
                    local.state = state
                worker_pipeline = state[1]
                latency, error, degraded = _timed_search(worker_pipeline, query)
                collector.record(
                    query.id,
                    latency,
                    error=error,
                    degraded=degraded,
                )

            with ThreadPoolExecutor(max_workers=opts.concurrency) as executor:
                futures = [
                    executor.submit(execute, query)
                    for _repetition in range(opts.repetitions)
                    for query in queries
                ]
                for future in as_completed(futures):
                    future.result()
    finally:
        for created in created_readers:
            close = getattr(created, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        close = getattr(reader, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass

    summary = collector.summary()
    error_count = int(summary["error_count"])
    degraded_count = int(summary["degraded_count"])
    if error_count:
        status = "COMPLETED_WITH_ERRORS"
    elif degraded_count:
        status = "DEGRADED"
    else:
        status = "OK"
    total_requests = len(queries) * opts.repetitions
    return {
        "schema_version": BENCHMARK_SCHEMA_VERSION,
        "harness": BENCHMARK_ID,
        "generated_at": _utc_now(),
        "status": status,
        "backend": str(getattr(getattr(config, "index", None), "backend", "")),
        "mode": opts.mode,
        "options": {
            "limit": opts.limit,
            "repetitions": opts.repetitions,
            "concurrency": opts.concurrency,
            "warmup": opts.warmup,
        },
        "index": info,
        "benchmark": {
            "query_count": len(queries),
            "total_requests": total_requests,
            "executed_requests": int(summary["latency_ms"]["samples"]),  # type: ignore[index]
            "success_count": int(summary["success_count"]),
            "error_count": error_count,
            "errors_by_reason": summary["errors_by_reason"],
            "degraded_count": degraded_count,
            "warmup_requests": warmup_requests,
            "warmup_per_reader": opts.warmup,
            "cold_start_ms": cold_start_ms,
            "cold_start_status": cold_start_status,
            "latency_ms": summary["latency_ms"],
            "per_query": summary["per_query"],
        },
    }


def build_parser() -> argparse.ArgumentParser:
    parser = _BenchmarkArgumentParser(
        prog="benchmark_deployment.py",
        description=(
            "Benchmark a configured unified-context deployment using the "
            "existing core retrieval pipeline. Reports content-safe JSON "
            "(IDs, index metadata, counts, latency percentiles)."
        ),
        epilog=(
            "Examples:\n"
            "  python scripts/benchmark_deployment.py \\\n"
            "      --config \"$UC_CONFIG\" \\\n"
            "      --queries examples/validation/queries.example.json \\\n"
            "      --output \"$UC_EVIDENCE/benchmark-lexical.json\" \\\n"
            "      --mode lexical --repetitions 3 --concurrency 1 --warmup 1\n"
            "\n"
            "  python scripts/benchmark_deployment.py \\\n"
            "      --config \"$UC_CONFIG\" \\\n"
            "      --queries examples/validation/queries.example.json \\\n"
            "      --output \"$UC_EVIDENCE/benchmark-hybrid-c4.json\" \\\n"
            "      --mode hybrid --repetitions 5 --concurrency 4 --warmup 2\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--config", required=True, help="path to deployment config JSON")
    parser.add_argument(
        "--queries",
        required=True,
        help=(
            "query file: golden-set JSON, JSON array, single query "
            "object/string, or JSON Lines"
        ),
    )
    parser.add_argument(
        "--output",
        help="write the content-safe JSON report to this path",
    )
    parser.add_argument(
        "--mode",
        choices=ALLOWED_MODES,
        default="lexical",
        help="retrieval mode: lexical (default) or hybrid (exercises configured vector leg)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"result limit caps per-query limits (1-{MAX_LIMIT}, default {DEFAULT_LIMIT})",
    )
    parser.add_argument(
        "--repetitions",
        type=int,
        default=DEFAULT_REPETITIONS,
        help=f"measured passes over the query set (1-{MAX_REPETITIONS}, default {DEFAULT_REPETITIONS})",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=DEFAULT_CONCURRENCY,
        help=(
            "concurrent workers, each with its own read-only reader "
            f"(1-{MAX_CONCURRENCY}, default {DEFAULT_CONCURRENCY})"
        ),
    )
    parser.add_argument(
        "--warmup",
        type=int,
        default=DEFAULT_WARMUP,
        help=(
            "discarded warmup requests per reader; the first request is "
            f"recorded as cold_start_ms (0-{MAX_WARMUP}, default {DEFAULT_WARMUP})"
        ),
    )
    parser.add_argument(
        "--backend-registry",
        default="builtin:sqlite",
        metavar="MODULE:FACTORY",
        help="explicit backend registry (default: builtin:sqlite)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable JSON (always enabled)",
    )
    return parser


def _write_report(report: Mapping[str, object], output: str | None) -> None:
    text = json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if output:
        target = Path(output)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        except OSError:
            raise BenchmarkError(
                "output path could not be written",
                "OUTPUT_WRITE_FAILED",
            ) from None
    import sys

    sys.stdout.write(text)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        if exc.code == 2:
            return 2
        raise
    options = BenchmarkOptions(
        mode=args.mode,
        limit=args.limit,
        repetitions=args.repetitions,
        concurrency=args.concurrency,
        warmup=args.warmup,
        backend_registry=args.backend_registry,
    )
    try:
        validate_options(options)
        report = run_benchmark(
            config_path=args.config,
            queries_path=args.queries,
            options=options,
        )
        _write_report(report, args.output)
    except BenchmarkError as exc:
        payload = _error_payload(exc.message, exc.reason)
        _write_stdout(payload)
        return 2
    except CoreError as exc:
        payload = {"status": "ERROR", **exc.to_dict()}
        _write_stdout(payload)
        return 2
    except (OSError, TypeError, ValueError):
        payload = _error_payload(
            "benchmark inputs are invalid",
            "BENCHMARK_INPUT_INVALID",
        )
        _write_stdout(payload)
        return 2
    except Exception:
        payload = _error_payload(
            "benchmark could not complete",
            "BENCHMARK_FAILED",
            code="INTERNAL",
        )
        _write_stdout(payload)
        return 2
    return 0 if report.get("status") == "OK" else 1


def _write_stdout(payload: Mapping[str, object]) -> None:
    import sys

    sys.stdout.write(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    )


__all__ = [
    "BENCHMARK_ID",
    "BENCHMARK_SCHEMA_VERSION",
    "BenchmarkError",
    "BenchmarkOptions",
    "BenchmarkQuery",
    "build_parser",
    "load_benchmark_queries",
    "main",
    "run_benchmark",
    "validate_options",
]
