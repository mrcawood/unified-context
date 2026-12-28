#!/usr/bin/env python3
"""Content-safe read-only search smoke for a configured deployment.

Runs the same structured search surface as the CLI/MCP smoke path and writes
only content-safe fields: status, index/build identifiers, result counts, hit
URI identifiers, retrieval-leg statuses, warnings, and latency.  Document
bodies, dossier text, hit excerpts, raw queries, paths, headers, and tokens
never enter the report.

Usage::

    python scripts/search_smoke.py \\
        --config "$UC_CONFIG" \\
        --query "alpha beta gamma retrieval" \\
        --output "$UC_EVIDENCE/search-smoke.json" --json

See ``docs/DEPLOYMENT-VALIDATION.md`` for the full validation runbook.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time
from typing import Mapping

SCHEMA_VERSION = "1.0.0"
SMOKE_ID = "deployment-search-smoke-v1"


def _bootstrap() -> None:
    source = Path(__file__).resolve().parents[1] / "src"
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _string_list(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value if isinstance(item, str)]


def _error_payload(reason: str, code: str = "INVALID_ARGUMENT") -> dict[str, object]:
    return {
        "schema_version": SCHEMA_VERSION,
        "harness": SMOKE_ID,
        "status": "ERROR",
        "error": {
            "code": code,
            "message": "search smoke failed",
            "retryable": False,
            "details": {"reason": reason},
        },
    }


def _write_report(report: Mapping[str, object], output: str | None) -> None:
    text = json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if output:
        target = Path(output)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        except OSError:
            payload = _error_payload("OUTPUT_WRITE_FAILED")
            sys.stdout.write(
                json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
                + "\n"
            )
            raise SystemExit(2) from None
    sys.stdout.write(text)


def _safe_search_report(
    *,
    config: object,
    service: object,
    payload: Mapping[str, object],
    latency_ms: float,
) -> dict[str, object]:
    from unified_context_core.mcp.tools import build_health

    data = _mapping(payload.get("data"))
    freshness = _mapping(payload.get("freshness"))
    hits = data.get("hits") if isinstance(data.get("hits"), list) else []
    hit_uris: list[str] = []
    for hit in hits:
        hit_map = _mapping(hit)
        uri = hit_map.get("uri")
        if uri is None:
            uri = hit_map.get("id")
        if isinstance(uri, str) and uri:
            hit_uris.append(uri)

    index: dict[str, object] = {
        "available": None,
        "build_id": None,
        "document_count": None,
        "chunk_count": None,
        "session_turn_count": None,
    }
    health_status: str | None = None
    retrieval: dict[str, object] = {}
    try:
        health_payload = build_health(service)
        health_data = _mapping(health_payload.get("data"))
        health_status = (
            str(health_data.get("status"))
            if health_data.get("status") is not None
            else None
        )
        raw_index = _mapping(health_data.get("index"))
        index = {
            "available": raw_index.get("available"),
            "build_id": raw_index.get("build_id"),
            "document_count": raw_index.get("document_count"),
            "chunk_count": raw_index.get("chunk_count"),
            "session_turn_count": raw_index.get("session_turn_count"),
        }
        raw_retrieval = _mapping(health_data.get("retrieval_legs"))
        vector = _mapping(raw_retrieval.get("vector"))
        lexical = _mapping(raw_retrieval.get("lexical"))
        retrieval = {
            "required": _string_list(raw_retrieval.get("required")),
            "optional": _string_list(raw_retrieval.get("optional")),
            "lexical_status": lexical.get("status"),
            "vector_status": vector.get("status"),
            "vector_warnings": _string_list(raw_retrieval.get("warnings")),
        }
    except Exception:
        pass

    profile = _mapping(data.get("profile"))
    legs = _mapping(data.get("retrieval_legs"))
    ok = bool(payload.get("ok", False))
    report: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "harness": SMOKE_ID,
        "generated_at": _utc_now(),
        "status": "OK" if ok else "ERROR",
        "backend": str(getattr(getattr(config, "index", None), "backend", "")),
        "index": index,
        "health_status": health_status,
        "retrieval_legs": retrieval,
        "search": {
            "result_count": len(hit_uris),
            "hit_uris": hit_uris,
            "verbosity": data.get("verbosity"),
            "effective_limit": data.get("effective_limit"),
            "omitted_count": data.get("omitted_count"),
            "degraded": freshness.get("status") == "DEGRADED",
            "warnings": _string_list(freshness.get("warnings")),
            "retrieval_legs": {
                "required": _string_list(legs.get("required")),
                "optional": _string_list(legs.get("optional")),
            },
            "profile": {
                "policy_id": profile.get("policy_id"),
                "version": profile.get("version"),
                "fingerprint": profile.get("fingerprint"),
            },
            "latency_ms": round(latency_ms, 6),
        },
    }
    if not ok:
        error = _mapping(payload.get("error"))
        details = _mapping(error.get("details"))
        report["error"] = {
            "code": str(error.get("code") or "INTERNAL"),
            "message": "search smoke failed",
            "retryable": False,
            "details": {
                "reason": str(details.get("reason") or error.get("code") or "INTERNAL")
            },
        }
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="search_smoke.py",
        description=(
            "Read-only content-safe search smoke. Emits status, IDs, counts, "
            "and latency only; never document bodies, dossier text, excerpts, "
            "or raw queries."
        ),
    )
    parser.add_argument("--config", required=True, help="path to deployment config JSON")
    parser.add_argument("--query", required=True, help="bounded smoke query")
    parser.add_argument("--limit", type=int, default=10, help="result limit")
    parser.add_argument(
        "--verbosity", type=int, default=2, help="presentation verbosity 0-5"
    )
    parser.add_argument("--output", help="write the content-safe JSON report here")
    parser.add_argument(
        "--json", action="store_true", help="emit machine-readable JSON (always enabled)"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        from unified_context_core.api import ContextService
        from unified_context_core.cli import _load_cli_config
        from unified_context_core.errors import CoreError
        from unified_context_core.mcp.tools import context_search_v1

        loaded = _load_cli_config(
            argparse.Namespace(
                config=args.config,
                backend_registry="builtin:sqlite",
            )
        )
        service = ContextService(loaded)
        started = time.perf_counter()
        payload = context_search_v1(
            service, args.query, args.limit, verbosity=args.verbosity
        )
        latency_ms = (time.perf_counter() - started) * 1000.0
        report = _safe_search_report(
            config=loaded.config,
            service=service,
            payload=payload,
            latency_ms=latency_ms,
        )
        _write_report(report, args.output)
        return 0 if report.get("status") == "OK" else 2
    except SystemExit:
        raise
    except CoreError as exc:
        payload = _error_payload(str(exc.reason or exc.code), code=str(exc.code))
        _write_report(payload, args.output)
        return 2
    except (OSError, TypeError, ValueError):
        _write_report(_error_payload("SEARCH_SMOKE_INPUT_INVALID"), args.output)
        return 2
    except Exception:
        _write_report(
            _error_payload("SEARCH_SMOKE_FAILED", code="INTERNAL"), args.output
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
