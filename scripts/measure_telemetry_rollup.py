#!/usr/bin/env python3
"""Synthetic telemetry rollup and prune benchmark.

Runs entirely in a temporary directory and never touches live telemetry state,
services, indexes, or databases.  Emits a content-free JSON summary of write,
rollup, prune, and storage measurements for acceptance evidence.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import time

from unified_context_core.telemetry.schema import make_event
from unified_context_core.telemetry.store import TelemetryStore


def _retrieval(ts: str, index: int) -> dict:
    return make_event(
        "retrieval",
        ts=ts,
        tool="search_context",
        outcome="ok",
        route=("hybrid", "lexical", "exact")[index % 3],
        route_policy="lexical_first_hybrid_conceptual",
        latency_ms=float(5 + (index % 100)),
        cache_state=("hit", "miss", "partial", "not_applicable")[index % 4],
        degraded=index % 25 == 0,
        result_count=index % 10,
        source_instance_count=1,
    )


def _evaluation(ts: str, run_id: str, epoch_id: str) -> dict:
    return make_event(
        "evaluation",
        ts=ts,
        epoch_id=epoch_id,
        build_id="build-bench",
        run_id=run_id,
        golden_id="golden-bench",
        golden_status="PROVISIONAL",
        mode="hybrid",
        route_policy="lexical_first_hybrid_conceptual",
        scale_label="production",
        production_claim=True,
        target_chunks=100,
        actual_chunks=100,
        scale_satisfied=True,
        comparable_declared_count=50,
        comparable_executed=50,
        queries_executed=60,
        degraded_queries=0,
        gate_status="PASS",
        recall_at_10=0.9,
        ndcg_at_10=0.8,
        precision_at_10=0.7,
        latency_p95_ms=120.0,
        leak_count=0,
        negative_false_positive_rate=0.0,
    )


def run_benchmark(
    *,
    days: int,
    events_per_day: int,
    batch_size: int,
    detail_retention_days: int,
    evaluation_retention_days: int,
    rollup_retention_days: int,
) -> dict:
    if days < 1 or events_per_day < 1 or batch_size < 1:
        raise ValueError("days, events_per_day, and batch_size must be positive")
    start_day = datetime(2026, 1, 1, tzinfo=timezone.utc).date()
    now = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=days + 45)
    with tempfile.TemporaryDirectory(prefix="uc-telemetry-bench-") as temp_dir:
        store = TelemetryStore(Path(temp_dir) / "telemetry.db")
        epoch = store.start_epoch(
            epoch_id="epoch-bench",
            label="bench",
            steady_state_build_id="build-bench",
            golden_id="golden-bench",
            required_golden_status="PROVISIONAL",
            required_mode="hybrid",
            required_route_policy="lexical_first_hybrid_conceptual",
            target_chunks=100,
            required_comparable_count=50,
            started_at=f"{start_day.isoformat()}T00:00:00+00:00",
        )
        write_start = time.perf_counter()
        events_written = 0
        for day_offset in range(days):
            day = (start_day + timedelta(days=day_offset)).isoformat()
            pending: list[dict] = []
            for index in range(events_per_day):
                second = index % 60
                minute = (index // 60) % 60
                hour = (index // 3600) % 24
                ts = f"{day}T{hour:02d}:{minute:02d}:{second:02d}+00:00"
                pending.append(_retrieval(ts, index))
                if len(pending) >= batch_size:
                    store.write_events(pending)
                    events_written += len(pending)
                    pending = []
            if pending:
                store.write_events(pending)
                events_written += len(pending)
            store.write_event(
                _evaluation(
                    f"{day}T11:00:00+00:00",
                    f"run-bench-{day_offset}",
                    epoch["epoch_id"],
                )
            )
            events_written += 1
        write_seconds = time.perf_counter() - write_start

        rollup_start = time.perf_counter()
        rollup_report = store.derive_rollups()
        rollup_seconds = time.perf_counter() - rollup_start

        prune_start = time.perf_counter()
        prune_report = store.prune(
            now=now,
            detail_retention_days=detail_retention_days,
            evaluation_retention_days=evaluation_retention_days,
            rollup_retention_days=rollup_retention_days,
            max_detail_bytes=512 * 1024 * 1024,
        )
        prune_seconds = time.perf_counter() - prune_start
        db_bytes = store.path.stat().st_size

    return {
        "days": days,
        "events_per_day": events_per_day,
        "events_written": events_written,
        "write_seconds": round(write_seconds, 4),
        "write_events_per_second": round(events_written / write_seconds, 1)
        if write_seconds
        else 0.0,
        "rollup_seconds": round(rollup_seconds, 4),
        "rollup_days": len(rollup_report["days"]),
        "rollup_rows": rollup_report["rollup_rows"],
        "soak_day_rows": rollup_report["soak_day_rows"],
        "prune_seconds": round(prune_seconds, 4),
        "prune_retrieval_detail_deleted": prune_report["retrieval_detail_deleted"],
        "prune_evaluation_events_deleted": prune_report["evaluation_events_deleted"],
        "prune_rollups_deleted": prune_report["rollups_deleted"],
        "soak_days_preserved": prune_report["soak_days_preserved"],
        "database_bytes": db_bytes,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=3)
    parser.add_argument("--events-per-day", type=int, default=2000)
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument("--detail-retention-days", type=int, default=30)
    parser.add_argument("--evaluation-retention-days", type=int, default=730)
    parser.add_argument("--rollup-retention-days", type=int, default=365)
    args = parser.parse_args(argv)
    report = run_benchmark(
        days=args.days,
        events_per_day=args.events_per_day,
        batch_size=args.batch_size,
        detail_retention_days=args.detail_retention_days,
        evaluation_retention_days=args.evaluation_retention_days,
        rollup_retention_days=args.rollup_retention_days,
    )
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
