"""Telemetry store, sink, queue, retention, rollup, and soak tests."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import threading

import pytest

from unified_context_core.models import TelemetryConfig
from unified_context_core.telemetry.errors import (
    TelemetryDisabledError,
    TelemetryEpochError,
    TelemetryWriteError,
)
from unified_context_core.telemetry.schema import make_event
from unified_context_core.telemetry.sink import (
    NullTelemetrySink,
    SQLiteTelemetrySink,
    build_telemetry_sink,
    telemetry_config_health,
)
from unified_context_core.telemetry.store import TelemetryStore


def _retrieval(ts: str | None = None, **overrides):
    fields = {
        "tool": "search_context",
        "outcome": "ok",
        "route": "hybrid",
        "route_policy": "lexical_first_hybrid_conceptual",
        "latency_ms": 10.0,
        "cache_state": "miss",
        "degraded": False,
        "result_count": 2,
        "source_instance_count": 1,
    }
    fields.update(overrides)
    kwargs = {"ts": ts} if ts is not None else {}
    return make_event("retrieval", **fields, **kwargs)


def _evaluation(
    ts: str | None = None,
    *,
    build_id: str = "build-a",
    run_id: str = "run-1",
    epoch_id: str | None = None,
    **overrides,
):
    fields = {
        "run_id": run_id,
        "golden_id": "golden-a",
        "golden_status": "PROVISIONAL",
        "mode": "hybrid",
        "route_policy": "lexical_first_hybrid_conceptual",
        "scale_label": "production",
        "production_claim": True,
        "target_chunks": 100,
        "actual_chunks": 100,
        "scale_satisfied": True,
        "comparable_declared_count": 50,
        "comparable_executed": 50,
        "queries_executed": 60,
        "degraded_queries": 0,
        "gate_status": "PASS",
        "recall_at_10": 0.9,
        "ndcg_at_10": 0.8,
        "precision_at_10": 0.7,
        "latency_p95_ms": 100.0,
        "leak_count": 0,
        "negative_false_positive_rate": 0.0,
    }
    fields.update(overrides)
    kwargs = {"build_id": build_id, "epoch_id": epoch_id}
    if ts is not None:
        kwargs["ts"] = ts
    return make_event("evaluation", **fields, **kwargs)


def _epoch(store: TelemetryStore, **overrides):
    params = {
        "label": "steady",
        "steady_state_build_id": "build-a",
        "golden_id": "golden-a",
        "required_golden_status": "PROVISIONAL",
        "required_mode": "hybrid",
        "required_route_policy": "lexical_first_hybrid_conceptual",
        "target_chunks": 100,
        "required_comparable_count": 50,
    }
    params.update(overrides)
    return store.start_epoch(**params)


def test_store_schema_tables_wal_and_event_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.db"
    store = TelemetryStore(path)
    assert store.journal_mode() == "wal"
    assert path.stat().st_mode & 0o077 == 0
    connection = sqlite3.connect(path)
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    finally:
        connection.close()
    assert {
        "telemetry_event",
        "telemetry_eval_query",
        "telemetry_epoch",
        "telemetry_soak_day",
        "telemetry_daily_rollup",
        "telemetry_meta",
    } <= tables
    event = _retrieval()
    written = store.write_event(event)
    assert written["event_id"] == event["event_id"]
    fetched = store.fetch_events(event_type="retrieval")
    assert len(fetched) == 1
    assert fetched[0]["tool"] == "search_context"
    assert store.event_count() == 1
    assert store.summary()["counts_by_type"] == {"retrieval": 1}
    assert store.status()["journal_mode"] == "wal"


def test_evaluation_write_is_transactional_and_query_rows_fetch(tmp_path: Path) -> None:
    store = TelemetryStore(tmp_path / "telemetry.db")
    epoch = _epoch(store)
    event = _evaluation(epoch_id=epoch["epoch_id"])
    queries = [
        {
            "query_id": "q-1",
            "status": "OK",
            "route_reason_code": "conceptual_query",
            "warning_codes": ["LEXICAL_ONLY"],
            "matched_expected": 1,
            "first_relevant_rank": 1,
            "recall_at_10": 1.0,
            "ndcg_at_10": 1.0,
            "latency_ms": 4.5,
        },
        {"query_id": "q-2", "status": "SKIPPED_PENDING_BINDING"},
    ]
    event_id = store.write_evaluation(event, queries)
    assert event_id == event["event_id"]
    rows = store.fetch_eval_queries(event["run_id"])
    assert [row["query_id"] for row in rows] == ["q-1", "q-2"]
    assert rows[0]["warning_codes"] == ["LEXICAL_ONLY"]
    assert rows[1]["warning_codes"] == []
    # A duplicate run id rolls back the whole transaction.
    with pytest.raises(TelemetryWriteError):
        store.write_evaluation(event, queries[:1])
    assert store.event_count("evaluation") == 1


def test_evaluation_write_fails_closed_on_contention(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.db"
    store = TelemetryStore(path, busy_timeout_ms=50)
    event = _evaluation()
    locker = sqlite3.connect(path, isolation_level=None)
    try:
        locker.execute("BEGIN IMMEDIATE")
        with pytest.raises(TelemetryWriteError) as exc:
            store.write_evaluation(event)
        assert exc.value.code == "TELEMETRY_WRITE_FAILED"
        locker.execute("ROLLBACK")
    finally:
        locker.close()
    assert store.event_count("evaluation") == 0


def test_corrupt_store_disables_sink_and_eval_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "corrupt.db"
    path.write_bytes(b"not a sqlite database")
    sink = SQLiteTelemetrySink(path, start_worker=False)
    assert sink.enabled is True
    assert sink.health_code == "TELEMETRY_STORE_CORRUPT"
    assert sink.record_retrieval_event(_retrieval()) is False
    with pytest.raises(TelemetryWriteError) as exc:
        sink.write_evaluation(_evaluation())
    assert exc.value.code == "TELEMETRY_STORE_CORRUPT"
    health = sink.health()
    assert health["write_failures_total"] >= 2
    sink.close()


def test_wal_concurrent_writers(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.db"
    TelemetryStore(path)
    start = threading.Barrier(4)

    def write_many(worker: int) -> int:
        store = TelemetryStore(path, busy_timeout_ms=3000)
        start.wait(timeout=5)
        written = 0
        for index in range(5):
            event = _retrieval(tool=f"tool_{worker}_{index}")
            for attempt in range(3):
                try:
                    store.write_event(event)
                    written += 1
                    break
                except TelemetryWriteError:
                    if attempt == 2:
                        raise
        return written

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(write_many, range(4)))
    assert results == [5, 5, 5, 5]
    assert TelemetryStore(path).event_count() == 20


def test_retrieval_queue_overflow_counts_drops_and_flushes(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.db"
    sink = SQLiteTelemetrySink(path, queue_size=2, start_worker=False, flush_seconds=0.05)
    assert sink.record_retrieval_event(_retrieval()) is True
    assert sink.record_retrieval_event(_retrieval()) is True
    assert sink.record_retrieval_event(_retrieval()) is False
    health = sink.health()
    assert health["dropped_total"] == 1
    assert health["write_failures_total"] == 0
    store = TelemetryStore(path, initialize=False)
    assert store.event_count() == 0
    assert store.get_meta("dropped_total") == "1"
    assert sink.flush() == 2
    assert store.event_count() == 2
    sink.close()


def test_retrieval_worker_failure_increments_counter_without_blocking(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.db"
    sink = SQLiteTelemetrySink(path, start_worker=False, flush_seconds=0.05)
    assert sink.record_retrieval_event(_retrieval()) is True
    assert sink.record_retrieval_event(_retrieval()) is True

    def fail(_events):
        raise RuntimeError("disk full")

    sink._store.write_events = fail  # type: ignore[method-assign]
    assert sink.flush() == 0
    health = sink.health()
    assert health["write_failures_total"] == 2
    assert TelemetryStore(path, initialize=False).event_count() == 0
    sink.close()


def test_async_worker_writes_and_autofills_open_epoch(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.db"
    store = TelemetryStore(path)
    epoch = _epoch(store)
    sink = SQLiteTelemetrySink(path, batch_size=2, flush_seconds=0.02)
    assert sink.record_retrieval_event(_retrieval()) is True
    assert sink.record_retrieval_event(_retrieval()) is True
    sink.flush(timeout=3.0)
    store = TelemetryStore(path, initialize=False)
    events = store.fetch_events(event_type="retrieval")
    assert len(events) == 2
    assert all(event["epoch_id"] == epoch["epoch_id"] for event in events)
    sink.close()


def test_index_and_ops_events_are_synchronous(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.db"
    sink = SQLiteTelemetrySink(path, start_worker=False)
    assert sink.record_index_event(
        make_event("index", build_id="build-a", action="build_start")
    ) is True
    assert sink.record_ops_event(
        make_event("ops", action="backup", status="ok", duration_ms=10.0)
    ) is True
    assert sink.record_index_event(
        {"action": "activate", "query": "raw forbidden"}
    ) is False
    store = TelemetryStore(path, initialize=False)
    assert store.event_count("index") == 1
    assert store.event_count("ops") == 1
    assert sink.health()["write_failures_total"] == 1
    sink.close()


def test_null_sink_and_config_health(tmp_path: Path) -> None:
    null_sink = NullTelemetrySink("TELEMETRY_DISABLED")
    assert null_sink.enabled is False
    assert null_sink.record_retrieval_event(_retrieval()) is False
    with pytest.raises(TelemetryDisabledError):
        null_sink.write_evaluation(_evaluation())
    assert null_sink.write_evaluation(_evaluation(), required=False) is None

    disabled_cfg = TelemetryConfig(enabled=False)
    assert telemetry_config_health(disabled_cfg)["health_code"] == "TELEMETRY_DISABLED"
    assert isinstance(build_telemetry_sink(disabled_cfg), NullTelemetrySink)

    missing_key_cfg = TelemetryConfig(
        enabled=True,
        path=tmp_path / "telemetry.db",
        key_file=tmp_path / "missing-key",
    )
    health = telemetry_config_health(missing_key_cfg)
    assert health["enabled"] is False
    assert health["health_code"] == "TELEMETRY_KEY_MISSING"
    sink = build_telemetry_sink(missing_key_cfg)
    assert isinstance(sink, NullTelemetrySink)
    assert sink.health_code == "TELEMETRY_KEY_MISSING"


def test_config_factory_records_fingerprint_without_query_text(tmp_path: Path) -> None:
    key_path = tmp_path / "key"
    key_path.write_bytes(b"k" * 32)
    os.chmod(key_path, 0o600)
    cfg = TelemetryConfig(
        enabled=True,
        path=tmp_path / "telemetry.db",
        key_file=key_path,
    )
    health = telemetry_config_health(cfg)
    assert health["enabled"] is True
    assert health["fingerprinting"] is True
    sink = build_telemetry_sink(cfg, start_worker=False)
    assert isinstance(sink, SQLiteTelemetrySink)
    fingerprint, key_id = sink.fingerprint("Sensitive query text")
    assert sink.record_retrieval_event(
        _retrieval(query_fingerprint=fingerprint, key_id=key_id)
    ) is True
    assert sink.record_retrieval_event(
        tool="search_context",
        outcome="ok",
        latency_ms=1.0,
        query="Another sensitive query",
    ) is True
    sink.flush()
    events = TelemetryStore(cfg.path, initialize=False).fetch_events(event_type="retrieval")
    assert len(events) == 2
    assert events[0]["query_fingerprint"] == fingerprint
    assert events[0]["key_id"] == key_id
    assert events[1]["query_fingerprint"] != fingerprint
    assert events[1]["key_id"] == key_id
    rendered = json.dumps(events)
    assert "Sensitive" not in rendered
    assert "Another" not in rendered
    sink.close()


def test_rollup_math_and_idempotency(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.db"
    store = TelemetryStore(path)
    day = "2026-12-28"
    times = [f"{day}T10:0{index}:00+00:00" for index in range(5)]
    latencies = [10.0, 20.0, 30.0, 40.0, 100.0]
    for index, (ts, latency) in enumerate(zip(times, latencies)):
        store.write_event(
            _retrieval(
                ts=ts,
                latency_ms=latency,
                status="error" if index == 4 else ("degraded" if index == 3 else "ok"),
                outcome="error" if index == 4 else "ok",
                degraded=index >= 3,
                cache_state=("hit", "miss", "partial", "not_applicable", "not_applicable")[index],
                route=("hybrid", "hybrid", "lexical", "exact", "hybrid")[index],
                result_count=index + 1,
            )
        )
    store.write_event(
        _evaluation(
            ts=f"{day}T11:00:00+00:00",
            run_id="run-1",
            recall_at_10=0.9,
            ndcg_at_10=0.8,
            precision_at_10=0.7,
            latency_p95_ms=100.0,
            leak_count=0,
            negative_false_positive_rate=0.0,
        )
    )
    store.write_event(
        _evaluation(
            ts=f"{day}T11:05:00+00:00",
            run_id="run-2",
            recall_at_10=0.7,
            ndcg_at_10=0.6,
            precision_at_10=0.5,
            latency_p95_ms=200.0,
            leak_count=2,
            negative_false_positive_rate=0.5,
        )
    )
    report = store.derive_rollup(day)
    assert report == {"day": day, "rows": 2}
    first = {row["event_family"]: row for row in store.fetch_rollups(day=day)}
    retrieval = first["retrieval"]
    assert retrieval["event_count"] == 5
    assert retrieval["ok_count"] == 3
    assert retrieval["error_count"] == 1
    assert retrieval["degraded_count"] == 2
    assert retrieval["cache_hit_count"] == 1
    assert retrieval["cache_miss_count"] == 1
    assert retrieval["cache_partial_count"] == 1
    assert retrieval["cache_applicable_count"] == 3
    assert retrieval["cache_hit_ratio"] == pytest.approx(1 / 3)
    assert retrieval["latency_count"] == 5
    assert retrieval["latency_p50_ms"] == 30.0
    assert retrieval["latency_p95_ms"] == 100.0
    assert retrieval["result_count_sum"] == 15
    assert retrieval["result_count_min"] == 1
    assert retrieval["result_count_max"] == 5
    assert retrieval["route_counts"] == {"exact": 1, "hybrid": 3, "lexical": 1}
    evaluation = first["evaluation"]
    assert evaluation["pass_count"] == 2
    assert evaluation["golden_recall_at_10"] == pytest.approx(0.8)
    assert evaluation["golden_ndcg_at_10"] == pytest.approx(0.7)
    assert evaluation["golden_precision_at_10"] == pytest.approx(0.6)
    assert evaluation["golden_latency_p95_ms"] == pytest.approx(150.0)
    assert evaluation["golden_leak_count"] == 2
    assert evaluation["golden_negative_fpr"] == pytest.approx(0.25)
    # Deriving again replaces rows rather than duplicating them.
    assert store.derive_rollup(day) == {"day": day, "rows": 2}
    second = store.fetch_rollups(day=day)
    assert len(second) == 2
    # Day counters appear in a telemetry family row.
    store.increment_counter("dropped_total", 2, day=day)
    store.increment_counter("write_failures_total", 1, day=day)
    store.derive_rollup(day)
    rows = {row["event_family"]: row for row in store.fetch_rollups(day=day)}
    assert rows["telemetry"]["dropped_count"] == 2
    assert rows["telemetry"]["write_failure_count"] == 1


def test_soak_eligibility_categories_closed_epoch_and_soak_day_fallback(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.db"
    store = TelemetryStore(path)
    epoch = _epoch(store)
    epoch_id = epoch["epoch_id"]
    day1 = "2026-12-26"
    day2 = "2026-12-27"
    store.write_event(
        _evaluation(ts=f"{day1}T04:00:00+00:00", run_id="run-1", epoch_id=epoch_id)
    )
    store.write_event(
        _evaluation(ts=f"{day2}T04:00:00+00:00", run_id="run-2", epoch_id=epoch_id)
    )
    store.write_event(
        _evaluation(
            ts=f"{day2}T05:00:00+00:00",
            run_id="run-synthetic",
            epoch_id=epoch_id,
            scale_label="synthetic",
            production_claim=False,
        )
    )
    store.write_event(
        _evaluation(
            ts=f"{day2}T05:05:00+00:00",
            run_id="run-seed",
            epoch_id=epoch_id,
            golden_status="SEED",
        )
    )
    store.write_event(
        _evaluation(
            ts=f"{day2}T05:10:00+00:00",
            run_id="run-build",
            epoch_id=epoch_id,
            build_id="build-other",
        )
    )
    store.write_event(
        _evaluation(
            ts=f"{day2}T05:15:00+00:00",
            run_id="run-derived",
            epoch_id=epoch_id,
            scale_label="derived",
        )
    )
    store.write_event(
        _evaluation(
            ts=f"{day2}T05:20:00+00:00",
            run_id="run-degraded",
            epoch_id=epoch_id,
            degraded_queries=1,
        )
    )
    store.write_event(
        _evaluation(
            ts=f"{day2}T05:25:00+00:00",
            run_id="run-partial",
            epoch_id=epoch_id,
            comparable_executed=49,
        )
    )
    store.write_event(
        _evaluation(
            ts=f"{day2}T05:30:00+00:00",
            run_id="run-fail",
            epoch_id=epoch_id,
            gate_status="FAIL",
        )
    )
    status = store.soak_status("current")
    assert status["eligible_days"] == 2
    assert status["eligible_runs"] == 2
    assert status["eligible_comparable_queries"] == 100
    assert status["queries_executed"] == 120
    assert status["total_runs"] == 9
    assert status["counts"]["pass"] == 8
    assert status["counts"]["fail"] == 1
    assert status["counts"]["excluded"] == 7
    assert status["counts"]["synthetic"] == 1
    assert status["counts"]["build_mismatch"] == 1
    assert status["counts"]["golden_status"] == 1
    assert status["counts"]["scale_mismatch"] == 1
    assert status["event_build_ids"] == ["build-a", "build-other"]
    assert status["telemetry_health"]["epoch_completeness"] == "OK"
    assert status["first_run"].startswith(day1)
    assert status["last_run"].startswith(day2)
    # Derive durable soak-day summaries before closing/pruning detail.
    derived = store.derive_rollups()
    assert derived["soak_day_rows"] >= 2
    closed = store.close_epoch("current", ended_at=f"{day2}T23:59:59+00:00")
    assert closed["state"] == "closed"
    historical = store.soak_status(epoch_id)
    assert historical["epoch_state"] == "closed"
    assert historical["historical"] is True
    assert historical["eligible_days"] == 2
    assert historical["eligible_comparable_queries"] == 100
    # Prune all evaluation detail; soak_day preserves historical evidence.
    future = datetime(2030, 1, 1, tzinfo=timezone.utc)
    report = store.prune(
        now=future,
        detail_retention_days=30,
        evaluation_retention_days=30,
        rollup_retention_days=30,
        max_detail_bytes=1024 * 1024,
    )
    assert report["evaluation_events_deleted"] == 9
    assert store.fetch_events(event_type="evaluation") == []
    assert store.fetch_soak_days(epoch_id)
    fallback = store.soak_status(epoch_id)
    assert fallback["source"] == "soak_day"
    assert fallback["eligible_days"] == 2
    assert fallback["eligible_comparable_queries"] == 100
    assert fallback["total_runs"] == 9
    # A new open epoch does not inherit closed historical events.
    new_epoch = _epoch(
        store,
        label="new-steady",
        steady_state_build_id="build-b",
        golden_id="golden-b",
    )
    new_status = store.soak_status("current")
    assert new_status["epoch_id"] == new_epoch["epoch_id"]
    assert new_status["eligible_days"] == 0
    assert new_status["eligible_comparable_queries"] == 0
    old_status = store.soak_status(epoch_id)
    assert old_status["eligible_days"] == 2
    assert old_status["eligible_comparable_queries"] == 100


def test_epoch_invariants_and_frozen_requirement(tmp_path: Path) -> None:
    store = TelemetryStore(tmp_path / "telemetry.db")
    epoch = _epoch(store, required_golden_status="FROZEN")
    with pytest.raises(TelemetryEpochError):
        _epoch(store, label="second")
    store.write_event(
        _evaluation(
            ts="2026-12-27T04:00:00+00:00",
            run_id="run-provisional",
            epoch_id=epoch["epoch_id"],
            golden_status="PROVISIONAL",
        )
    )
    status = store.soak_status("current")
    assert status["counts"]["eligible"] == 0
    assert status["excluded_reasons"]["golden_status_below_required"] == 1
    store.close_epoch("current")
    with pytest.raises(TelemetryEpochError):
        store.close_epoch("current")
    with pytest.raises(TelemetryEpochError):
        store.get_epoch("missing")
    epochs = store.list_epochs()
    assert [item["state"] for item in epochs] == ["closed"]


def test_retention_prunes_by_class_and_preserves_soak_and_epoch(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.db"
    store = TelemetryStore(path)
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    old_40 = (now - timedelta(days=40)).isoformat()
    old_800 = (now - timedelta(days=800)).isoformat()
    recent = (now - timedelta(days=2)).isoformat()
    old_pruned_day = (now - timedelta(days=400)).date().isoformat()
    recent_day = recent[:10]
    store.write_event(_retrieval(ts=old_40))
    store.write_event(_retrieval(ts=recent))
    started = (now - timedelta(days=900)).isoformat()
    epoch = store.start_epoch(
        label="historical",
        steady_state_build_id="build-a",
        golden_id="golden-a",
        started_at=started,
    )
    store.write_evaluation(
        _evaluation(ts=old_800, run_id="run-old", epoch_id=epoch["epoch_id"]),
        [{"query_id": "q-old", "status": "OK"}],
    )
    store.write_evaluation(
        _evaluation(ts=old_40, run_id="run-mid", epoch_id=epoch["epoch_id"]),
        [{"query_id": "q-mid", "status": "OK"}],
    )
    store.write_evaluation(
        _evaluation(ts=recent, run_id="run-recent", epoch_id=epoch["epoch_id"]),
        [{"query_id": "q-recent", "status": "OK"}],
    )
    store.derive_rollups()
    store.close_epoch(epoch["epoch_id"], ended_at=now.isoformat())
    # Add an old rollup day that should be pruned.
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "INSERT OR REPLACE INTO telemetry_daily_rollup ("
            "day, event_family, build_id, event_count, ok_count, error_count, degraded_count, "
            "pass_count, fail_count, cache_hit_count, cache_miss_count, cache_partial_count, "
            "cache_applicable_count, cache_hit_ratio, latency_p50_ms, latency_p95_ms, latency_count, "
            "result_count_sum, result_count_min, result_count_max, route_counts, golden_recall_at_10, "
            "golden_ndcg_at_10, golden_precision_at_10, golden_latency_p95_ms, golden_leak_count, "
            "golden_negative_fpr, dropped_count, write_failure_count, derived_at"
            ") VALUES (?, 'retrieval', '', 1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 0, 0, 0, '{}', NULL, NULL, NULL, NULL, NULL, NULL, 0, 0, ?)",
            ((now - timedelta(days=400)).date().isoformat(), now.isoformat()),
        )
        connection.commit()
    finally:
        connection.close()
    report = store.prune(
        now=now,
        detail_retention_days=30,
        evaluation_retention_days=730,
        rollup_retention_days=365,
        max_detail_bytes=1024 * 1024,
    )
    assert report["retrieval_detail_deleted"] == 1
    assert report["evaluation_events_deleted"] == 1
    assert report["evaluation_queries_deleted"] == 1
    assert report["rollups_deleted"] >= 1
    assert report["soak_days_preserved"] is True
    assert report["epochs_preserved"] is True
    events = store.fetch_events()
    retrieval_times = [ev["ts"] for ev in events if ev["event_type"] == "retrieval"]
    assert retrieval_times == [recent]
    eval_runs = {ev["run_id"] for ev in events if ev["event_type"] == "evaluation"}
    assert eval_runs == {"run-mid", "run-recent"}
    assert store.fetch_eval_queries("run-old") == []
    assert len(store.fetch_eval_queries("run-mid")) == 1
    assert store.fetch_soak_days(epoch["epoch_id"])
    assert store.list_epochs()[0]["epoch_id"] == epoch["epoch_id"]
    assert store.fetch_rollups(day=old_pruned_day) == []
    assert store.fetch_rollups(day=recent_day)


def test_max_detail_bytes_prunes_oldest_retrieval_only(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.db"
    store = TelemetryStore(path)
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    times = [
        (now - timedelta(days=offset)).isoformat()
        for offset in (5, 4, 3, 2, 1)
    ]
    for index, ts in enumerate(times):
        store.write_event(_retrieval(ts=ts, result_count=index))
    store.write_event(_evaluation(ts=times[-1]))
    connection = sqlite3.connect(path)
    try:
        sizes = [
            int(row[0])
            for row in connection.execute(
                "SELECT size_bytes FROM telemetry_event WHERE event_type = 'retrieval' ORDER BY ts"
            ).fetchall()
        ]
    finally:
        connection.close()
    cap = sizes[-2] + sizes[-1]
    report = store.prune(
        now=now,
        detail_retention_days=30,
        evaluation_retention_days=730,
        rollup_retention_days=365,
        max_detail_bytes=cap,
    )
    assert report["detail_truncated"] is True
    assert report["retrieval_detail_cap_deleted"] == 3
    assert report["detail_bytes_after"] <= cap
    remaining = store.fetch_events(event_type="retrieval")
    assert len(remaining) == 2
    assert [event["ts"] for event in remaining] == [times[-2], times[-1]]
    assert store.counters()["detail_truncated"] is True
    assert store.get_meta("detail_retained_oldest") == times[-2]
    assert store.get_meta("detail_retained_newest") == times[-1]
    # Evaluation detail is exempt from the retrieval detail cap.
    assert store.event_count("evaluation") == 1


def _legacy_ledger_row(day: str, **overrides):
    record = {
        "schema_version": "1.0.0",
        "timestamp": f"{day}T04:00:00+00:00",
        "golden_id": "homelab-golden-v1",
        "golden_status": "PROVISIONAL",
        "mode": "hybrid",
        "route_policy": "lexical_first_hybrid_conceptual",
        "queries_executed": 60,
        "comparable_executed": 50,
        "gate_status": "PASS",
        "scale": {
            "label": "production",
            "index_chunks": 6110,
            "target_chunks": 6110,
            "scale_satisfied": True,
            "production_claim": True,
        },
        "index": {
            "build_id": "build-20261227T224650Z-b7950035d464",
            "document_count": 100,
            "chunk_count": 6110,
        },
    }
    record.update(overrides)
    return record


def test_legacy_dual_run_import_reports_two_days_and_100_queries_in_closed_epoch(
    tmp_path: Path,
) -> None:
    from unified_context_core.evaluation.parity import load_dual_run_log

    ledger_path = tmp_path / "dual-run.jsonl"
    rows = [
        _legacy_ledger_row("2026-12-27"),
        _legacy_ledger_row("2026-12-28"),
    ]
    ledger_path.write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows),
        encoding="utf-8",
    )
    before = ledger_path.read_bytes()
    store = TelemetryStore(tmp_path / "telemetry.db")
    report = store.import_legacy_dual_run(load_dual_run_log(ledger_path))
    assert report["status"] == "IMPORTED"
    assert report["records_imported"] == 2
    assert report["days"] == ["2026-12-27", "2026-12-28"]
    assert report["epoch"]["state"] == "closed"
    assert report["epoch"]["label"] == "pre-steady-state"
    assert report["epoch"]["soak_credit"] is False
    assert report["eligible_for_new_soak_credit"] is False
    assert report["legacy_ledger_read_only"] is True
    # The old ledger is untouched (read-only import).
    assert ledger_path.read_bytes() == before

    historical = store.soak_status(report["epoch_id"])
    assert historical["epoch_state"] == "closed"
    assert historical["historical"] is True
    assert historical["soak_credit"] is False
    assert historical["eligible_for_new_soak"] is False
    assert historical["eligible_days"] == 2
    assert historical["eligible_comparable_queries"] == 100
    assert historical["queries_executed"] == 120
    assert store.fetch_soak_days(report["epoch_id"])

    # A new steady-state epoch starts at zero; historical rows cannot add credit.
    new_epoch = _epoch(
        store,
        label="truth",
        steady_state_build_id="build-new",
        golden_id="golden-new",
    )
    current = store.soak_status("current")
    assert current["epoch_id"] == new_epoch["epoch_id"]
    assert current["eligible_days"] == 0
    assert current["eligible_comparable_queries"] == 0
    assert current["eligible_for_new_soak"] is True
    old_again = store.soak_status(report["epoch_id"])
    assert old_again["eligible_days"] == 2
    assert old_again["eligible_comparable_queries"] == 100


def test_legacy_dual_run_import_excludes_synthetic_seed_build_mismatch(
    tmp_path: Path,
) -> None:
    from unified_context_core.evaluation.parity import load_dual_run_log

    ledger_path = tmp_path / "dual-run.jsonl"
    rows = [
        _legacy_ledger_row("2026-12-27"),
        _legacy_ledger_row("2026-12-28"),
        _legacy_ledger_row(
            "2026-12-28",
            scale={
                "label": "synthetic",
                "index_chunks": 6110,
                "target_chunks": 6110,
                "scale_satisfied": True,
                "production_claim": False,
            },
        ),
        _legacy_ledger_row("2026-12-28", golden_status="SEED"),
        _legacy_ledger_row(
            "2026-12-28",
            index={"build_id": "build-other", "chunk_count": 6110},
        ),
        _legacy_ledger_row("2026-12-28", golden_status="PROVISIONAL", mode="lexical"),
        _legacy_ledger_row("2026-12-28", gate_status="FAIL"),
    ]
    ledger_path.write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows),
        encoding="utf-8",
    )
    store = TelemetryStore(tmp_path / "telemetry.db")
    report = store.import_legacy_dual_run(load_dual_run_log(ledger_path))
    status = store.soak_status(report["epoch_id"])
    assert status["eligible_days"] == 2
    assert status["eligible_comparable_queries"] == 100
    assert status["eligible_runs"] == 2
    assert status["total_runs"] == 7
    assert status["counts"]["synthetic"] == 1
    assert status["counts"]["golden_status"] == 1
    assert status["counts"]["build_mismatch"] == 1
    assert status["counts"]["fail"] == 1
    assert status["excluded_reasons"]["synthetic_scale"] == 1
    assert status["excluded_reasons"]["golden_status_seed"] == 1
    assert status["excluded_reasons"]["build_mismatch"] == 1
    assert status["excluded_reasons"]["gate_not_pass"] == 1
    assert status["excluded_reasons"]["mode_mismatch"] == 1
    # Imported events all carry the closed historical epoch id.
    events = store.fetch_events(
        event_type="evaluation", epoch_id=report["epoch_id"]
    )
    assert len(events) == 7
    assert {event["epoch_id"] for event in events} == {report["epoch_id"]}


def test_legacy_dual_run_import_cli_and_duplicate_epoch_rejected(
    tmp_path: Path, capsys
) -> None:
    from unified_context_core.cli import main as cli_main

    ledger_path = tmp_path / "dual-run.jsonl"
    ledger_path.write_text(
        "".join(
            json.dumps(row, sort_keys=True) + "\n"
            for row in (
                _legacy_ledger_row("2026-12-27"),
                _legacy_ledger_row("2026-12-28"),
            )
        ),
        encoding="utf-8",
    )
    before = ledger_path.read_bytes()
    db_path = tmp_path / "telemetry.db"
    code = cli_main(
        [
            "telemetry",
            "import-legacy",
            "--db",
            str(db_path),
            "--dual-run-log",
            str(ledger_path),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 0
    assert payload["ok"] is True
    assert payload["records_imported"] == 2
    assert payload["epoch"]["state"] == "closed"
    assert payload["eligible_for_new_soak_credit"] is False
    assert ledger_path.read_bytes() == before
    store = TelemetryStore(db_path, initialize=False)
    with pytest.raises(TelemetryEpochError):
        store.import_legacy_dual_run(
            [_legacy_ledger_row("2026-12-27")]
        )
