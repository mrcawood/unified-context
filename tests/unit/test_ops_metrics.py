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
    assert "kb-main" in render_prometheus(store)
