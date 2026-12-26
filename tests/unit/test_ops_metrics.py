"""WP-I metrics recorder and Prometheus exposition tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from unified_context_core.ops.metrics import (
    REQUIRED_METRICS,
    MetricsStore,
    export_metrics,
    record_from_health,
    render_prometheus,
)


def _store() -> MetricsStore:
    store = MetricsStore(silo="homelab")
    store.set_index_state(
        "kb-main",
        lag_seconds=12.5,
        source_generation=7,
        documents=12,
        chunks=34,
        now="2026-01-02T00:00:00+00:00",
    )
    for latency in (10.0, 20.0, 30.0, 40.0, 100.0):
        store.record_search(
            latency_ms=latency,
            failed=latency == 100.0,
            vector_degraded=latency == 40.0,
            grep_fallback=latency == 100.0,
            authority_tier=1 if latency < 50 else 6,
        )
    store.record_golden(recall=0.9, precision=0.8, ndcg=0.85)
    store.set_mcp_up(True)
    return store


def test_exposition_covers_every_required_metric_name() -> None:
    text = render_prometheus(_store())
    for name in REQUIRED_METRICS:
        assert f"# HELP {name} " in text, name
        assert f"# TYPE {name} " in text, name
        assert any(
            line.startswith(name + "{") or line.startswith(name + " ")
            for line in text.splitlines()
        ), name
    assert set(REQUIRED_METRICS) == {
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
    }
    assert 'uc_index_lag_seconds{silo="homelab",source="kb-main"} 12.5' in text
    assert 'uc_source_generation{silo="homelab",source="kb-main"} 7' in text
    assert 'uc_documents_total{silo="homelab",source="kb-main"} 12' in text
    assert 'uc_chunks_total{silo="homelab",source="kb-main"} 34' in text
    assert 'uc_search_latency_p95{silo="homelab"} 100' in text
    assert 'uc_search_failures_total{silo="homelab"} 1' in text
    assert 'uc_vector_degraded_total{silo="homelab"} 1' in text
    assert 'uc_authority_tier_hits_total{silo="homelab",tier="1"} 4' in text
    assert 'uc_authority_tier_hits_total{silo="homelab",tier="6"} 1' in text
    assert 'uc_golden_recall{silo="homelab"} 0.9' in text
    assert 'uc_mcp_up{silo="homelab"} 1' in text
    assert 'uc_grep_fallback_total{silo="homelab"} 1' in text


def test_empty_state_still_emits_all_metric_families() -> None:
    text = render_prometheus(MetricsStore(silo="silo-a"))
    for name in REQUIRED_METRICS:
        assert f"# TYPE {name} " in text
    assert 'uc_mcp_up{silo="silo-a"} 0' in text


def test_state_round_trip_export_and_content_free(tmp_path: Path) -> None:
    store = _store()
    state_path = tmp_path / "state" / "metrics.json"
    store.save(state_path)
    loaded = MetricsStore.load(state_path)
    assert loaded.to_dict() == store.to_dict()
    assert state_path.stat().st_mode & 0o077 == 0
    output = tmp_path / "prometheus" / "uc-index-metrics.prom"
    report = export_metrics(state_path, output)
    assert report["status"] == "PASS"
    assert report["metrics"] == list(REQUIRED_METRICS)
    assert output.is_file()
    rendered = output.read_text()
    assert "uc_search_latency_p95" in rendered
    # The state document never contains raw query/body keys.
    state_payload = json.loads(state_path.read_text())
    rendered_state = json.dumps(state_payload)
    assert "latencies_ms" in rendered_state
    for forbidden in ("query", "prompt", "body", "path", "token", "password"):
        assert f'"{forbidden}"' not in rendered_state


def test_metrics_reject_invalid_values() -> None:
    store = MetricsStore()
    with pytest.raises(ValueError):
        store.set_index_state("kb", lag_seconds=-1, source_generation=0, documents=0, chunks=0)
    with pytest.raises(ValueError):
        store.set_index_state("bad source", lag_seconds=1, source_generation=0, documents=0, chunks=0)
    with pytest.raises(ValueError):
        store.record_search(latency_ms=float("nan"))
    with pytest.raises(ValueError):
        store.record_search(latency_ms=1.0, authority_tier=9)
    with pytest.raises(ValueError):
        store.record_golden(recall=1.5, precision=0.0, ndcg=0.0)
    with pytest.raises(ValueError):
        store.set_mcp_up(1)  # type: ignore[arg-type]


def test_record_from_health_tracks_sources_and_vector_degradation() -> None:
    store = MetricsStore(silo="silo-a")
    health = {
        "data": {
            "index": {"document_count": 2},
            "sources": [
                {"source_instance": "kb-main", "record_count": 2},
                {"source_instance": "git-main", "record_count": 0},
            ],
            "retrieval_legs": {"vector": {"status": "DEGRADED"}},
        }
    }
    record_from_health(
        store,
        health,
        now="2026-01-02T00:00:00+00:00",
        source_generations={"kb-main": 3},
        lag_seconds={"kb-main": 5.0},
    )
    payload = store.to_dict()
    assert payload["index"]["kb-main"]["documents"] == 2
    assert payload["index"]["kb-main"]["source_generation"] == 3
    assert payload["index"]["git-main"]["documents"] == 0
    assert payload["search"]["vector_degraded_total"] == 1
    assert payload["index"]["kb-main"]["lag_seconds"] == 5.0
    assert "kb-main" in render_prometheus(store)


def test_record_from_health_derives_lag_generation_and_idempotent_degradation() -> None:
    store = MetricsStore(silo="silo-a")
    health = {
        "data": {
            "sources": [
                {
                    "source_instance": "kb-main",
                    "record_count": 3,
                    "age_seconds": 42,
                    "source_generation": 17,
                },
                {
                    "source_instance": "git-main",
                    "record_count": 1,
                    "resolved_revision": {"commit": "abcdef1234567890"},
                    "age_seconds": 7,
                },
            ],
            "retrieval_legs": {"vector": {"status": "DEGRADED"}},
        }
    }
    record_from_health(store, health, now="2026-01-02T00:00:00+00:00")
    record_from_health(store, health, now="2026-01-02T00:01:00+00:00")
    payload = store.to_dict()
    assert payload["index"]["kb-main"]["lag_seconds"] == 42.0
    assert payload["index"]["kb-main"]["source_generation"] == 17
    assert payload["index"]["git-main"]["source_generation"] == 0xABCDEF12
    assert payload["index"]["git-main"]["lag_seconds"] == 7.0
    # Sustained degradation increments the counter once, not once per poll.
    assert payload["search"]["vector_degraded_total"] == 1
    assert payload["vector_degraded_active"] is True
    healthy = {"data": {"sources": [], "retrieval_legs": {"vector": {"status": "AVAILABLE"}}}}
    record_from_health(store, healthy, now="2026-01-02T00:02:00+00:00")
    record_from_health(store, health, now="2026-01-02T00:03:00+00:00")
    assert store.to_dict()["search"]["vector_degraded_total"] == 2


def test_metrics_state_strict_coercion_and_directory_mode(tmp_path: Path) -> None:
    store = MetricsStore(silo="silo-a")
    state = tmp_path / "shared" / "metrics.json"
    state.parent.mkdir(mode=0o755)
    state.parent.chmod(0o755)
    store.save(state)
    assert state.parent.stat().st_mode & 0o777 == 0o700
    assert state.stat().st_mode & 0o777 == 0o600
    payload = json.loads(state.read_text())
    payload["mcp_up"] = "false"
    with pytest.raises(ValueError):
        MetricsStore.from_dict(payload)
    payload["mcp_up"] = 1
    assert MetricsStore.from_dict(payload).mcp_up == 1
    payload["mcp_up"] = 2
    with pytest.raises(ValueError):
        MetricsStore.from_dict(payload)
    payload["mcp_up"] = True
    payload["search"]["failures_total"] = True
    with pytest.raises(ValueError):
        MetricsStore.from_dict(payload)
    payload["search"]["failures_total"] = 0
    payload["extra"] = "not-allowed"
    with pytest.raises(ValueError):
        MetricsStore.from_dict(payload)


def test_export_missing_state_defaults_to_typed_empty_exposition(
    tmp_path: Path, capsys
) -> None:
    from unified_context_core.cli import main

    state = tmp_path / "missing" / "metrics.json"
    output = tmp_path / "prom" / "metrics.prom"
    code = main(
        [
            "ops",
            "metrics-export",
            "--state",
            str(state),
            "--output",
            str(output),
            "--silo",
            "homelab",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "PASS"
    assert payload["state_status"] == "MISSING_DEFAULTED_EMPTY"
    text = output.read_text()
    assert 'uc_documents_total{silo="homelab",source="unknown"} 0' in text
    assert 'uc_mcp_up{silo="homelab"} 0' in text


def test_metrics_producer_end_to_end_index_health_record_export(
    tmp_path: Path, capsys
) -> None:
    from unified_context_core.cli import main
    from unified_context_core.ops.index_cycle import run_index_cycle

    corpus = tmp_path / "corpus" / "kb"
    corpus.mkdir(parents=True)
    (corpus / "alpha.md").write_text("# Alpha\n\nSynthetic metric corpus document.\n")
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "config_version": "1.0.0",
                "silo": "silo-a",
                "index": {"path": str(tmp_path / "index" / "context_index.db")},
                "sources": [{"id": "kb-main", "kind": "kb", "root": str(corpus)}],
                "policy_scopes": {"default": {"builtin": "generic-v1"}},
                "default_policy_ref": "default",
            }
        )
    )
    report = run_index_cycle(
        config_path=config,
        work_dir=tmp_path / "index",
        trigger="main",
    )
    assert report["status"] == "ACTIVATED", report
    state = tmp_path / "ops" / "metrics.json"
    code = main(
        [
            "ops",
            "metrics-record",
            "--state",
            str(state),
            "--config",
            str(config),
            "--silo",
            "silo-a",
            "--probe-mcp",
            "--search-latency-ms",
            "12.5",
            "--authority-tier",
            "1",
            "--golden-recall",
            "0.9",
            "--golden-precision",
            "0.8",
            "--golden-ndcg",
            "0.85",
        ]
    )
    assert code == 0
    recorded = json.loads(capsys.readouterr().out)
    assert recorded["status"] == "RECORDED"
    assert state.stat().st_mode & 0o777 == 0o600
    assert state.parent.stat().st_mode & 0o777 == 0o700
    state_payload = json.loads(state.read_text())
    assert state_payload["index"]["kb-main"]["documents"] == 1
    assert state_payload["index"]["kb-main"]["chunks"] >= 1
    assert state_payload["mcp_up"] == 1
    assert state_payload["golden"]["recall"] == 0.9
    assert state_payload["search"]["authority_tier_hits_total"]["1"] == 1
    assert state_payload["search"]["latencies_ms"] == [12.5]
    # Content-free state never contains query/body/path fields.
    for forbidden in ("query", "prompt", "body", "path", "token", "password"):
        assert f'"{forbidden}"' not in json.dumps(state_payload)
    output = tmp_path / "prom" / "metrics.prom"
    code = main(
        [
            "ops",
            "metrics-export",
            "--state",
            str(state),
            "--output",
            str(output),
        ]
    )
    assert code == 0
    exported = json.loads(capsys.readouterr().out)
    assert exported["state_status"] == "LOADED"
    text = output.read_text()
    assert 'uc_documents_total{silo="silo-a",source="kb-main"} 1' in text
    assert 'uc_golden_recall{silo="silo-a"} 0.9' in text
    assert 'uc_authority_tier_hits_total{silo="silo-a",tier="1"} 1' in text
    assert 'uc_mcp_up{silo="silo-a"} 1' in text
    capsys.readouterr()
    # Search CLI wiring records latency/degradation into the same state.
    code = main(
        [
            "search",
            "--config",
            str(config),
            "--query",
            "Synthetic metric corpus",
            "--limit",
            "5",
            "--metrics-state",
            str(state),
            "--json",
        ]
    )
    assert code == 0
    capsys.readouterr()
    updated = json.loads(state.read_text())
    assert len(updated["search"]["latencies_ms"]) == 2
    assert updated["search"]["latencies_ms"][-1] >= 0.0
    assert updated["grep_fallback_total"] == 0


def test_record_metrics_accepts_golden_report_shape() -> None:
    from unified_context_core.ops.metrics import record_metrics

    report = {
        "summary": {
            "comparable": {
                "recall_at_10": 0.75,
                "precision_at_10": 0.6,
                "ndcg_at_10": 0.8,
            }
        }
    }
    store = MetricsStore(silo="silo-a")
    assert store.record_golden_report(report) is True
    payload = store.to_dict()
    assert payload["golden"] == {"recall": 0.75, "precision": 0.6, "ndcg": 0.8}


def test_record_metrics_accepts_real_harness_shape_without_precision(
    tmp_path: Path,
) -> None:
    """The real harness summary has recall/mrr/ndcg and no precision_at_10."""
    from unified_context_core.ops.metrics import record_metrics

    report = {
        "summary": {
            "comparable": {
                "recall_at_10": 0.75,
                "mrr": 0.7,
                "ndcg_at_10": 0.8,
            }
        }
    }
    state = tmp_path / "metrics" / "state.json"
    recorded = record_metrics(state_path=state, golden=report)
    assert recorded["status"] == "RECORDED"
    first = json.loads(state.read_text())
    assert first["golden"] == {"recall": 0.75, "precision": None, "ndcg": 0.8}
    # Partial golden state must load, export, and accept the next record.
    loaded = MetricsStore.load(state)
    assert loaded.golden_recall == 0.75
    assert loaded.golden_precision is None
    assert loaded.golden_ndcg == 0.8
    exported = export_metrics(state, tmp_path / "metrics" / "metrics.prom")
    assert exported["state_status"] == "LOADED"
    text = (tmp_path / "metrics" / "metrics.prom").read_text()
    assert 'uc_golden_recall{silo="unknown"} 0.75' in text
    assert 'uc_golden_precision{silo="unknown"} 0' in text
    # A later complete golden record replaces the partial values.
    second_report = {
        "summary": {
            "comparable": {
                "recall_at_10": 0.9,
                "precision_at_10": 0.6,
                "ndcg_at_10": 0.95,
            }
        }
    }
    record_metrics(state_path=state, golden=second_report)
    second = MetricsStore.load(state)
    assert second.golden_precision == 0.6
    # A subsequent partial report clears the stale precision field.
    record_metrics(state_path=state, golden=report)
    third = json.loads(state.read_text())
    assert third["golden"] == {"recall": 0.75, "precision": None, "ndcg": 0.8}


def test_metrics_reject_partial_golden_invalid_values(tmp_path: Path) -> None:
    state = tmp_path / "metrics.json"
    store = MetricsStore(silo="silo-a")
    store.record_golden_report(
        {
            "summary": {
                "comparable": {"recall_at_10": 0.5, "ndcg_at_10": None}
            }
        }
    )
    store.save(state)
    payload = json.loads(state.read_text())
    payload["golden"]["recall"] = 1.5
    with pytest.raises(ValueError):
        MetricsStore.from_dict(payload)


def test_metrics_telemetry_records_chunks_pack_tier_and_grep_fallback(
    repo_root: Path, tmp_path: Path, capsys
) -> None:
    from unified_context_core.cli import main
    from unified_context_core.ops.index_cycle import run_index_cycle

    corpus = tmp_path / "corpus" / "kb"
    corpus.mkdir(parents=True)
    (corpus / "decisions.md").write_text(
        "# Decisions\n\nDecision record for the synthetic telemetry corpus.\n"
    )
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "config_version": "1.0.0",
                "silo": "homelab",
                "index": {"path": str(tmp_path / "index" / "context_index.db")},
                "sources": [{"id": "kb-main", "kind": "kb", "root": str(corpus)}],
                "policy_scopes": {
                    "default": {
                        "builtin": None,
                        "path": str(
                            repo_root
                            / "examples"
                            / "homelab"
                            / "policy"
                            / "homelab-v1.json"
                        ),
                        "fail_closed": True,
                        "authority_enabled": True,
                    }
                },
                "default_policy_ref": "default",
            }
        )
    )
    report = run_index_cycle(config_path=config, work_dir=tmp_path / "index", trigger="main")
    assert report["status"] == "ACTIVATED", report
    state = tmp_path / "ops" / "metrics.json"
    code = main(
        [
            "ops",
            "metrics-record",
            "--state",
            str(state),
            "--config",
            str(config),
            "--silo",
            "homelab",
            "--probe-mcp",
            "--json",
        ]
    )
    assert code == 0
    capsys.readouterr()
    recorded = json.loads(state.read_text())
    assert recorded["index"]["kb-main"]["documents"] == 1
    assert recorded["index"]["kb-main"]["chunks"] >= 1
    # Search metrics use the policy-pack authority tier label, not result tier.
    code = main(
        [
            "search",
            "--config",
            str(config),
            "--query",
            "decision record",
            "--limit",
            "1",
            "--metrics-state",
            str(state),
            "--grep-fallback",
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["data"]["hits"][0]["authority_tier"]
    updated = json.loads(state.read_text())
    assert (
        updated["search"]["authority_tier_hits_total"].get("tier.normative") == 1
    )
    assert updated["grep_fallback_total"] == 1
    code = main(
        [
            "search",
            "--config",
            str(config),
            "--query",
            "decision record",
            "--limit",
            "1",
            "--metrics-state",
            str(state),
            "--json",
        ]
    )
    assert code == 0
    capsys.readouterr()
    final = json.loads(state.read_text())
    assert final["grep_fallback_total"] == 1
    assert final["search"]["authority_tier_hits_total"]["tier.normative"] == 2
