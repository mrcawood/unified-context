"""WP-T4 telemetry Prometheus export and historical reporting tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from unified_context_core.models import TelemetryConfig
from unified_context_core.telemetry.errors import TelemetryError
from unified_context_core.telemetry.metrics import (
    METRIC_FAMILIES,
    export_prometheus,
    render_prometheus,
)
from unified_context_core.telemetry.schema import make_event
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


def _write_config(tmp_path: Path, telemetry: dict | None = None) -> Path:
    corpus = tmp_path / "kb"
    corpus.mkdir(exist_ok=True)
    payload = {
        "config_version": "1.0.0",
        "silo": "silo-a",
        "index": {"path": "index/context_index.db"},
        "sources": [{"id": "kb-main", "kind": "kb", "root": "kb"}],
        "policy_scopes": {"default": {"builtin": "generic-v1"}},
        "default_policy_ref": "default",
    }
    if telemetry is not None:
        payload["telemetry"] = telemetry
    path = tmp_path / "config.json"
    path.write_text(json.dumps(payload))
    return path


def _populated_store(tmp_path: Path) -> tuple[Path, TelemetryStore, dict]:
    db_path = tmp_path / "state" / "telemetry.db"
    store = TelemetryStore(db_path)
    day = "2026-12-28"
    epoch = store.start_epoch(
        epoch_id="epoch-a",
        label="steady",
        steady_state_build_id="build-a",
        golden_id="golden-a",
        required_golden_status="PROVISIONAL",
        required_mode="hybrid",
        required_route_policy="lexical_first_hybrid_conceptual",
        target_chunks=100,
        required_comparable_count=50,
        started_at=f"{day}T00:00:00+00:00",
    )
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
            epoch_id=epoch["epoch_id"],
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
            epoch_id=epoch["epoch_id"],
            recall_at_10=0.7,
            ndcg_at_10=0.6,
            precision_at_10=0.5,
            latency_p95_ms=200.0,
            leak_count=2,
            negative_false_positive_rate=0.5,
        )
    )
    store.increment_counter("dropped_total", 2, day=day)
    store.increment_counter("write_failures_total", 1, day=day)
    store.derive_rollups(day)
    return db_path, store, epoch


def test_export_prometheus_math_format_atomic_and_idempotent(
    tmp_path: Path, capsys
) -> None:
    from unified_context_core.cli import main

    db_path, store, epoch = _populated_store(tmp_path)
    config_path = _write_config(
        tmp_path,
        {
            "enabled": True,
            "path": "state/telemetry.db",
            "detail_retention_days": 30,
            "evaluation_retention_days": 730,
            "rollup_retention_days": 365,
        },
    )
    output = tmp_path / "prometheus" / "uc-telemetry.prom"
    code = main(
        [
            "telemetry",
            "export-prometheus",
            "--config",
            str(config_path),
            "--output",
            str(output),
            "--json",
        ]
    )
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["status"] == "PASS"
    assert report["output"] == str(output)
    assert report["epoch_id"] == "epoch-a"
    assert report["epoch_state"] == "open"
    assert report["build_id"] == "build-a"
    assert report["rollup_days"] == 1
    assert report["rollup_rows"] == 3
    assert report["metrics"] == list(METRIC_FAMILIES)
    assert output.is_file()
    assert output.stat().st_mode & 0o777 == 0o644
    assert not any(path.name.endswith(".tmp") for path in output.parent.iterdir())

    text = output.read_text()
    assert text.endswith("\n")
    for name in METRIC_FAMILIES:
        assert f"# HELP {name} " in text, name
        assert f"# TYPE {name} " in text, name
        assert any(
            line.startswith(name + "{") or line.startswith(name + " ")
            for line in text.splitlines()
        ), name
    assert 'uc_telemetry_events_total{build_id="none",event_family="retrieval"} 5' in text
    assert 'uc_telemetry_events_total{build_id="build-a",event_family="evaluation"} 2' in text
    assert "uc_telemetry_write_failures_total 1" in text
    assert "uc_telemetry_dropped_total 2" in text
    assert 'uc_retrieval_latency_p50_ms{build_id="none",day="2026-12-28"} 30' in text
    assert 'uc_retrieval_latency_p95_ms{build_id="none",day="2026-12-28"} 100' in text
    assert 'uc_retrieval_error_rate{build_id="none",day="2026-12-28"} 0.2' in text
    assert 'uc_retrieval_degraded_rate{build_id="none",day="2026-12-28"} 0.4' in text
    assert 'uc_cache_hit_ratio{build_id="none",day="2026-12-28"} 0.333333' in text
    assert 'uc_retrieval_route_total{build_id="none",day="2026-12-28",route="hybrid"} 3' in text
    assert 'uc_retrieval_route_total{build_id="none",day="2026-12-28",route="exact"} 1' in text
    assert 'uc_golden_eval_recall_at_10{build_id="build-a",day="2026-12-28"} 0.8' in text
    assert 'uc_golden_eval_ndcg_at_10{build_id="build-a",day="2026-12-28"} 0.7' in text
    assert 'uc_golden_eval_precision_at_10{build_id="build-a",day="2026-12-28"} 0.6' in text
    assert 'uc_golden_eval_latency_p95_ms{build_id="build-a",day="2026-12-28"} 150' in text
    assert 'uc_golden_eval_leak_count{build_id="build-a",day="2026-12-28"} 2' in text
    assert 'uc_golden_eval_negative_false_positive_rate{build_id="build-a",day="2026-12-28"} 0.25' in text
    assert 'uc_golden_eval_runs_total{build_id="build-a",day="2026-12-28"} 2' in text
    assert 'uc_golden_eval_pass_total{build_id="build-a",day="2026-12-28"} 2' in text
    assert 'uc_golden_eval_fail_total{build_id="build-a",day="2026-12-28"} 0' in text
    soak_labels = 'build_id="build-a",epoch_id="epoch-a",state="open"'
    assert f"uc_telemetry_soak_eligible_days{{{soak_labels}}} 1" in text
    assert f"uc_telemetry_soak_eligible_runs{{{soak_labels}}} 2" in text
    assert f"uc_telemetry_soak_total_runs{{{soak_labels}}} 2" in text
    assert f"uc_telemetry_soak_eligible_comparable_queries{{{soak_labels}}} 100" in text
    assert f"uc_telemetry_soak_queries_executed{{{soak_labels}}} 120" in text
    assert f'uc_telemetry_soak_runs_total{{build_id="build-a",category="eligible",epoch_id="epoch-a",state="open"}} 2' in text
    assert f"uc_telemetry_soak_credit{{{soak_labels}}} 1" in text
    assert f"uc_telemetry_soak_eligible_for_new_soak{{{soak_labels}}} 1" in text
    assert f"uc_telemetry_soak_required_comparable_count{{{soak_labels}}} 50" in text
    # Dropped and failed writes degrade epoch completeness.
    assert f"uc_telemetry_soak_epoch_complete{{{soak_labels}}} 0" in text
    assert "uc_quota_detail_bytes_limit 536870912" in text
    assert "uc_quota_detail_retention_days 30" in text
    assert "uc_quota_evaluation_retention_days 730" in text
    assert "uc_quota_rollup_retention_days 365" in text
    assert "uc_quota_detail_truncated 0" in text
    assert "uc_telemetry_rollup_days 1" in text
    assert "uc_telemetry_rollup_rows 3" in text

    first = output.read_bytes()
    # Re-deriving the same day is idempotent and does not change the export.
    store.derive_rollups("2026-12-28")
    code = main(
        [
            "telemetry",
            "export-prometheus",
            "--config",
            str(config_path),
            "--output",
            str(output),
            "--json",
        ]
    )
    assert code == 0
    capsys.readouterr()
    assert output.read_bytes() == first
    assert not any(path.name.endswith(".tmp") for path in output.parent.iterdir())


def test_export_prometheus_contains_no_content_paths_or_fingerprints(
    tmp_path: Path, capsys
) -> None:
    from unified_context_core.cli import main

    db_path = tmp_path / "state" / "telemetry.db"
    store = TelemetryStore(db_path)
    day = "2026-12-28"
    fingerprint = "a" * 64
    event = _retrieval(
        ts=f"{day}T10:00:00+00:00",
        key_id="hmac-key-1",
        query_fingerprint=fingerprint,
        client="client-secret-label",
    )
    store.write_event(event)
    store.derive_rollups(day)
    config_path = _write_config(
        tmp_path,
        {"enabled": True, "path": "state/telemetry.db"},
    )
    output = tmp_path / "prometheus" / "uc-telemetry.prom"
    code = main(
        [
            "telemetry",
            "export-prometheus",
            "--config",
            str(config_path),
            "--output",
            str(output),
            "--json",
        ]
    )
    assert code == 0
    capsys.readouterr()
    text = output.read_text()
    for forbidden in (
        fingerprint,
        "hmac-key-1",
        "client-secret-label",
        event["event_id"],
        str(db_path),
        str(config_path),
        str(output),
        "state/telemetry.db",
    ):
        assert forbidden not in text
    label_keys = set()
    for line in text.splitlines():
        if line.startswith("#") or "{" not in line:
            continue
        label_block = line.split("{", 1)[1].split("}", 1)[0]
        for item in label_block.split(","):
            label_keys.add(item.split("=", 1)[0])
    assert label_keys <= {
        "event_family",
        "build_id",
        "day",
        "route",
        "epoch_id",
        "state",
        "category",
    }


def test_export_prometheus_empty_store_emits_typed_zero_families(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "state" / "telemetry.db"
    TelemetryStore(db_path)
    output = tmp_path / "prometheus" / "uc-telemetry.prom"
    report = export_prometheus(
        db_path,
        output,
        telemetry_config=TelemetryConfig(detail_retention_days=30),
    )
    assert report["status"] == "PASS"
    assert report["rollup_days"] == 0
    assert report["epoch_id"] is None
    text = output.read_text()
    for name in METRIC_FAMILIES:
        assert f"# TYPE {name} " in text, name
    assert 'uc_telemetry_events_total{build_id="none",event_family="none"} 0' in text
    assert "uc_telemetry_write_failures_total 0" in text
    assert "uc_telemetry_dropped_total 0" in text
    assert "uc_telemetry_soak_eligible_days " in text
    assert 'build_id="none",epoch_id="none",state="none"' in text


def test_export_prometheus_rejects_symlink_output_and_parent(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "telemetry.db"
    TelemetryStore(db_path)
    real_target = tmp_path / "real.prom"
    real_target.write_text("keep\n")
    link = tmp_path / "link.prom"
    link.symlink_to(real_target)
    with pytest.raises(ValueError):
        export_prometheus(db_path, link)
    assert link.is_symlink()
    assert real_target.read_text() == "keep\n"

    real_dir = tmp_path / "real-dir"
    real_dir.mkdir()
    link_dir = tmp_path / "link-dir"
    link_dir.symlink_to(real_dir)
    with pytest.raises(ValueError):
        export_prometheus(db_path, link_dir / "uc-telemetry.prom")
    assert not (real_dir / "uc-telemetry.prom").exists()


def test_export_prometheus_cli_fails_closed_on_bad_config_and_db(
    tmp_path: Path, capsys
) -> None:
    from unified_context_core.cli import main

    output = tmp_path / "prometheus" / "uc-telemetry.prom"

    corrupt_db = tmp_path / "corrupt.db"
    corrupt_db.write_bytes(b"not a sqlite database")
    config_path = _write_config(tmp_path)
    code = main(
        [
            "telemetry",
            "export-prometheus",
            "--config",
            str(config_path),
            "--db",
            str(corrupt_db),
            "--output",
            str(output),
            "--json",
        ]
    )
    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error"]["code"].startswith("TELEMETRY")
    assert not output.exists()

    bad_config = tmp_path / "bad-config.json"
    bad_config.write_text("{not json")
    code = main(
        [
            "telemetry",
            "export-prometheus",
            "--config",
            str(bad_config),
            "--output",
            str(output),
            "--json",
        ]
    )
    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert not output.exists()

    missing_db = tmp_path / "missing.db"
    code = main(
        [
            "telemetry",
            "export-prometheus",
            "--db",
            str(missing_db),
            "--output",
            str(output),
            "--json",
        ]
    )
    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "TELEMETRY_STORE_UNAVAILABLE"
    assert not output.exists()


def test_export_prometheus_rejects_unsafe_label_values(tmp_path: Path) -> None:
    db_path, store, _epoch = _populated_store(tmp_path)
    import sqlite3

    connection = sqlite3.connect(db_path)
    try:
        connection.execute(
            "UPDATE telemetry_daily_rollup SET build_id = ? WHERE event_family = 'retrieval'",
            ('bad"}\nuc_fake 1',),
        )
        connection.commit()
    finally:
        connection.close()
    output = tmp_path / "prometheus" / "uc-telemetry.prom"
    with pytest.raises(TelemetryError) as exc:
        export_prometheus(db_path, output)
    assert exc.value.code == "TELEMETRY_METRICS_INVALID"
    assert not output.exists()


def test_historical_epoch_report_survives_detail_and_rollup_prune(
    tmp_path: Path, capsys
) -> None:
    from unified_context_core.cli import main

    db_path = tmp_path / "state" / "telemetry.db"
    store = TelemetryStore(db_path)
    day = "2025-01-01"
    epoch = store.start_epoch(
        epoch_id="epoch-historical",
        label="historical",
        steady_state_build_id="build-hist",
        golden_id="golden-hist",
        required_golden_status="PROVISIONAL",
        required_mode="hybrid",
        required_route_policy="lexical_first_hybrid_conceptual",
        target_chunks=100,
        required_comparable_count=50,
        started_at=f"{day}T00:00:00+00:00",
    )
    store.write_event(
        _retrieval(
            ts=f"{day}T03:00:00+00:00",
            epoch_id=epoch["epoch_id"],
            build_id="build-hist",
        )
    )
    store.write_event(
        _evaluation(
            ts=f"{day}T04:00:00+00:00",
            epoch_id=epoch["epoch_id"],
            build_id="build-hist",
            run_id="run-hist",
            golden_id="golden-hist",
            comparable_declared_count=50,
            comparable_executed=50,
            queries_executed=60,
        )
    )
    store.close_epoch("epoch-historical", ended_at=f"{day}T05:00:00+00:00")
    derived = store.derive_rollups(day)
    assert derived["rollup_rows"] >= 2
    assert derived["soak_day_rows"] == 1

    pruned = store.prune(
        now="2026-12-28T00:00:00+00:00",
        detail_retention_days=1,
        evaluation_retention_days=30,
        rollup_retention_days=30,
        max_detail_bytes=512 * 1024 * 1024,
    )
    assert pruned["evaluation_events_deleted"] == 1
    assert pruned["retrieval_detail_deleted"] == 1
    assert pruned["rollups_deleted"] >= 1
    assert pruned["soak_days_preserved"] is True
    assert store.event_count() == 0
    assert store.fetch_rollups(day=day) == []
    assert len(store.fetch_soak_days("epoch-historical")) == 1

    status = store.soak_status("epoch-historical")
    assert status["historical"] is True
    assert status["eligible_days"] == 1
    assert status["eligible_comparable_queries"] == 50
    assert status["eligible_for_new_soak"] is False
    assert status["source"] == "soak_day"

    output = tmp_path / "prometheus" / "uc-telemetry.prom"
    code = main(
        [
            "telemetry",
            "export-prometheus",
            "--db",
            str(db_path),
            "--epoch",
            "epoch-historical",
            "--output",
            str(output),
            "--json",
        ]
    )
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["epoch_id"] == "epoch-historical"
    assert report["epoch_state"] == "closed"
    assert report["rollup_days"] == 0
    text = output.read_text()
    labels = 'build_id="build-hist",epoch_id="epoch-historical",state="closed"'
    assert f"uc_telemetry_soak_eligible_days{{{labels}}} 1" in text
    assert f"uc_telemetry_soak_eligible_comparable_queries{{{labels}}} 50" in text
    assert f"uc_telemetry_soak_eligible_for_new_soak{{{labels}}} 0" in text
    assert f"uc_telemetry_soak_credit{{{labels}}} 1" in text
    # Latest soak selection also resolves the only (closed) epoch.
    second = tmp_path / "prometheus" / "uc-telemetry-latest.prom"
    report = export_prometheus(db_path, second)
    assert report["epoch_id"] == "epoch-historical"
