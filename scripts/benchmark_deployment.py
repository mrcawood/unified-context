#!/usr/bin/env python3
"""Operator wrapper for the deployment performance benchmark.

Runs the existing core retrieval pipeline against a configured deployment and
emits content-safe JSON (query IDs, index metadata, counts, latency
percentiles; never raw query text or result bodies).

Usage::

    python scripts/benchmark_deployment.py \
        --config "$UC_CONFIG" \
        --queries examples/validation/queries.example.json \
        --output "$UC_EVIDENCE/benchmark-lexical.json" \
        --mode lexical --repetitions 3 --concurrency 1 --warmup 1

See ``docs/DEPLOYMENT-VALIDATION.md`` for the full validation runbook.
"""

from __future__ import annotations

from pathlib import Path
import sys


def _bootstrap() -> None:
    source = Path(__file__).resolve().parents[1] / "src"
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))


def main(argv: list[str] | None = None) -> int:
    _bootstrap()
    from unified_context_core.evaluation.benchmark import main as benchmark_main

    return benchmark_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
