"""End-to-end golden harness tests against synthetic SQLite indexes."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from tests.golden_support import golden_payload
from unified_context_core.evaluation.golden import GoldenSet, load_golden
from unified_context_core.evaluation.harness import (
    classify_query_route,
    run_golden_harness,
)
from unified_context_core.conformance.fixtures.generator import write_synthetic_corpus
from unified_context_core.conformance.runner import (
    _make_batch,
    collect_profile_documents,
)
from unified_context_core.connectors.base import FULL_SNAPSHOT
from unified_context_core.storage.conformance import _build_generation, _turn
from unified_context_core.storage.registry import builtin_registry
from unified_context_core.storage.sqlite import SQLiteIndexReader


def _build_index(profile, work: Path, *, turns=()):
    write_synthetic_corpus(work)
    documents, _batches = collect_profile_documents(profile, work)
    grouped: dict[str, list] = {}
    for document in documents:
        grouped.setdefault(document.source_instance, []).append(document)
    batches = tuple(
        _make_batch(source_id, FULL_SNAPSHOT, tuple(docs))
        for source_id, docs in sorted(grouped.items())
    )
    index_path, _plan, metadata, _receipt = _build_generation(
        profile=profile,
        work=work,
        documents=documents,
        batches=batches,
        build_id="golden-build",
        backend_factory=builtin_registry().resolve("sqlite"),
        turns=tuple(turns),
    )
    return index_path, metadata


def _write_config(work: Path, index_path: Path) -> Path:
    payload = {
        "config_version": "1.0.0",
        "silo": "silo-a",
        "index": {"path": str(index_path)},
        "sources": [
            {"id": "kb-main", "kind": "kb", "root": "kb"},
            {"id": "git-main", "kind": "git", "root": "git"},
            {"id": "workstreams-main", "kind": "workstream", "root": "workstreams"},
        ],
        "policy_scopes": {"default": {"builtin": "generic-v1"}},
        "default_policy_ref": "default",
    }
    path = work / "config.json"
    path.write_text(json.dumps(payload))
    return path


def _env(repo_root: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_root / "src")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run_cli(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "unified_context_core.cli", *args],
        cwd=repo_root,
        env=_env(repo_root),
        text=True,
        capture_output=True,
        timeout=120,
    )


def test_golden_validate_cli_accepts_committed_seed(repo_root: Path) -> None:
    completed = _run_cli(
        repo_root,
        "golden",
        "validate",
        "--golden",
        "examples/validation/golden.example.json",
        "--json",
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    assert report["status"] == "VALID"
    assert report["split"] == {"comparable": 50, "new_capability": 10}
    wrapper = subprocess.run(
        [
            sys.executable,
            str(repo_root / "scripts" / "run_golden_harness.py"),
            "validate",
            "--golden",
            "examples/validation/golden.example.json",
            "--json",
        ],
        cwd=repo_root,
        env=_env(repo_root),
        text=True,
        capture_output=True,
        timeout=120,
    )
    assert wrapper.returncode == 0, wrapper.stderr
    assert json.loads(wrapper.stdout)["status"] == "VALID"


def test_golden_run_cli_lexical_baseline_on_synthetic_index(
    repo_root: Path, profile, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    index_path, metadata = _build_index(profile, work)
    config = _write_config(work, index_path)
    golden_path = tmp_path / "golden.json"
    golden_path.write_text(json.dumps(golden_payload()))
    dual_log = tmp_path / "evidence" / "dual-run.jsonl"

    completed = _run_cli(
        repo_root,
        "golden",
        "run",
        "--golden",
        str(golden_path),
        "--config",
        str(config),
        "--mode",
        "lexical",
        "--scale",
        "synthetic",
        "--dual-run-log",
        str(dual_log),
        "--json",
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    assert report["harness"] == "golden-harness-v1"
    assert report["golden_id"] == "synthetic-golden-v1"
    assert report["mode"] == "lexical"
    assert report["route_policy"] == "lexical_only"
    assert report["split"] == {"comparable": 50, "new_capability": 10}
    assert len(report["queries"]) == 60
    assert report["index"]["build_id"] == "golden-build"
    assert report["index"]["chunk_count"] == metadata.chunk_count
    assert report["scale"]["label"] == "synthetic"
    assert report["scale"]["scale_satisfied"] is True
    assert report["scale"]["production_claim"] is False

    comparable = report["summary"]["comparable"]
    assert comparable["executed_count"] == 50
    assert comparable["positive_count"] == 44
    assert comparable["negative_count"] == 6
    assert comparable["recall_at_10"] is not None
    assert comparable["mrr"] is not None
    assert comparable["ndcg_at_10"] is not None
    assert comparable["latency_p95_ms"] is not None
    assert comparable["negative_false_positive_rate"] == 0.0
    assert comparable["fusion_tax_queries"] >= 0
    assert report["summary"]["new_capability"]["status"] == "NOT_RUN_PENDING_SESSION_FIXTURES"
    assert report["summary"]["prompt_injection"]["leaks"] == 0
    assert report["summary"]["prompt_injection"]["probe_count"] == 2
    assert report["summary"]["prompt_injection"]["passed"] is True
    assert report["gate"]["status"] == "PASS"
    assert report["gate"]["checks"]["latency_budget"]["status"] == "PASS"
    assert report["gate"]["checks"]["scale_satisfied"]["status"] == "PASS"
    assert report["gate"]["checks"]["new_capability_absolute"]["status"] == "NOT_RUN"
    assert report["gate"]["checks"]["hybrid_vector_leg"]["status"] == (
        "NOT_APPLICABLE"
    )
    # Reports are content-safe: URIs and metrics only, never document bodies.
    text = json.dumps(report)
    assert '"body"' not in text
    assert "Portable lexical contract phrase appears here" not in text
    for record in report["queries"]:
        assert "query_text" not in record
        assert "body" not in record
        if record["split"] == "comparable":
            assert record["status"] == "OK"
            assert "latency_ms" in record

    log_records = [json.loads(line) for line in dual_log.read_text().splitlines()]
    assert len(log_records) == 1
    assert log_records[0]["queries_executed"] == 50
    assert log_records[0]["golden_id"] == "synthetic-golden-v1"
    status = _run_cli(
        repo_root, "golden", "dual-run-status", "--log", str(dual_log), "--json"
    )
    assert status.returncode == 0
    assert json.loads(status.stdout)["runs"] == 1


def test_golden_run_cli_hybrid_degrades_without_vector_adapter(
    repo_root: Path, profile, tmp_path: Path
) -> None:
    work = tmp_path / "hybrid-work"
    work.mkdir()
    index_path, _metadata = _build_index(profile, work)
    config = _write_config(work, index_path)
    golden_path = tmp_path / "golden.json"
    golden_path.write_text(json.dumps(golden_payload()))
    completed = _run_cli(
        repo_root,
        "golden",
        "run",
        "--golden",
        str(golden_path),
        "--config",
        str(config),
        "--mode",
        "hybrid",
        "--scale",
        "synthetic",
        "--json",
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    assert report["mode"] == "hybrid"
    assert report["route_policy"] == "lexical_first_hybrid_conceptual"
    assert report["summary"]["comparable"]["degraded_queries"] > 0
    assert report["summary"]["prompt_injection"]["passed"] is True
    assert report["gate"]["status"] == "NOT_RUN"
    assert report["gate"]["checks"]["hybrid_vector_leg"]["status"] == "NOT_RUN"
    assert report["gate"]["checks"]["hybrid_vector_leg"]["reason"] == (
        "VECTOR_UNAVAILABLE"
    )
    assert "hybrid_vector_leg" in report["gate"]["reasons"]


def test_route_classification_lexical_first() -> None:
    assert classify_query_route("anything", mode="lexical").route == "lexical"
    for text in (
        "REDACTED autofs preflight",
        "docs/decisions.md",
        "deadbeef1234",
        '"portable lexical contract"',
        "https://example.test/path",
    ):
        decision = classify_query_route(text, mode="hybrid")
        assert decision.route == "lexical", (text, decision)
    for text in (
        "why does the backup timer fail",
        "how should staging deploys work",
        "explain the retrieval architecture",
        "development handover notes",
    ):
        decision = classify_query_route(text, mode="hybrid")
        assert decision.route == "hybrid", (text, decision)


def test_new_capability_absolute_gate_with_fixture_turns(
    profile, tmp_path: Path
) -> None:
    work = tmp_path / "turns-work"
    work.mkdir()
    turns = []
    bound_queries = []
    for index in range(5):
        session_id = f"sess-session-{index + 1:02d}"
        marker = f"sessionmarker{index + 1}"
        turns.append(_turn("silo-a", session_id, 0, marker))
        bound_queries.append(
            {
                "id": f"bound-session-{index + 1:02d}",
                "split": "new_capability",
                "category": "session",
                "query_text": marker,
                "limit": 10,
                "pending_binding": False,
                "expected": {"session_ids": [session_id]},
                "gate_after": ["session-fixtures", "archive-projection"],
                "provenance": {
                    "source": "tests/integration/test_golden_harness.py#turns",
                    "grounding": "synthetic_test_only",
                },
            }
        )
    for index in range(5):
        session_id = f"sess-archive-{index + 1:02d}"
        marker = f"archivemarker{index + 1}"
        turns.append(_turn("silo-a", session_id, 0, marker))
        bound_queries.append(
            {
                "id": f"bound-archive-{index + 1:02d}",
                "split": "new_capability",
                "category": "archive",
                "query_text": marker,
                "limit": 10,
                "pending_binding": False,
                "expected": {"session_ids": [session_id]},
                "gate_after": ["session-fixtures", "archive-projection"],
                "provenance": {
                    "source": "tests/integration/test_golden_harness.py#turns",
                    "grounding": "synthetic_test_only",
                },
            }
        )
    index_path, metadata = _build_index(profile, work, turns=turns)
    payload = golden_payload(new_capability=bound_queries)
    golden = GoldenSet(path=None, payload=payload)
    reader = SQLiteIndexReader(index_path, policy=profile.policy)
    try:
        from unified_context_core.retrieval.pipeline import RetrievalPipeline

        pipeline = RetrievalPipeline(policy=profile.policy, repository=reader)
        report = run_golden_harness(
            golden,
            search=lambda query, limit, route: pipeline.search(query, limit),
            session_search=lambda query, limit: reader.session_search(query, limit),
            mode="lexical",
            policy=profile.policy,
            index_info={
                "build_id": metadata.index_build_id,
                "document_count": metadata.document_count,
                "chunk_count": metadata.chunk_count,
            },
            scale_label="synthetic",
            include_new_capability=True,
            session_corpus_count=len(turns),
        )
    finally:
        reader.close()
    new_summary = report["summary"]["new_capability"]
    assert new_summary["status"] == "OK"
    assert new_summary["positive_count"] == 10
    assert new_summary["recall_at_10"] == 1.0
    assert new_summary["ndcg_at_10"] == 1.0
    assert report["gate"]["checks"]["new_capability_absolute"]["status"] == "PASS"
    assert report["gate"]["status"] == "PASS"
    for record in report["queries"]:
        if record["split"] == "new_capability":
            assert record["status"] == "OK"
            assert record["top_uris"]


def test_new_capability_partial_binding_does_not_pass_absolute_gate(
    profile, tmp_path: Path
) -> None:
    work = tmp_path / "partial-binding-work"
    work.mkdir()
    session_id = "sess-partial-01"
    marker = "partialmarker01"
    turns = [_turn("silo-a", session_id, 0, marker)]
    bound = [
        {
            "id": "bound-session-01",
            "split": "new_capability",
            "category": "session",
            "query_text": marker,
            "limit": 10,
            "pending_binding": False,
            "expected": {"session_ids": [session_id]},
            "gate_after": ["session-fixtures", "archive-projection"],
            "provenance": {
                "source": "tests/integration/test_golden_harness.py#partial",
                "grounding": "synthetic_test_only",
            },
        }
    ]
    pending = []
    for index in range(9):
        category = "session" if index < 4 else "archive"
        pending.append(
            {
                "id": f"pending-{category}-{index + 1:02d}",
                "split": "new_capability",
                "category": category,
                "query_text": f"pending topic {index}",
                "limit": 10,
                "pending_binding": True,
                "intended_expectation": f"pending {category} intent",
                "gate_after": ["session-fixtures", "archive-projection"],
                "provenance": {
                    "source": "tests/integration/test_golden_harness.py#partial-pending",
                    "grounding": "synthetic_test_only",
                },
            }
        )
    index_path, metadata = _build_index(profile, work, turns=turns)
    payload = golden_payload(new_capability=[*bound, *pending])
    golden = GoldenSet(path=None, payload=payload)
    reader = SQLiteIndexReader(index_path, policy=profile.policy)
    try:
        from unified_context_core.retrieval.pipeline import RetrievalPipeline

        pipeline = RetrievalPipeline(policy=profile.policy, repository=reader)
        report = run_golden_harness(
            golden,
            search=lambda query, limit, route: pipeline.search(query, limit),
            session_search=lambda query, limit: reader.session_search(query, limit),
            mode="lexical",
            policy=profile.policy,
            index_info={
                "build_id": metadata.index_build_id,
                "document_count": metadata.document_count,
                "chunk_count": metadata.chunk_count,
            },
            scale_label="synthetic",
            include_new_capability=True,
            session_corpus_count=len(turns),
        )
    finally:
        reader.close()
    new_summary = report["summary"]["new_capability"]
    assert new_summary["status"] == "NOT_RUN_PARTIAL"
    assert new_summary["executed_count"] == 1
    assert new_summary["declared_count"] == 10
    absolute = report["gate"]["checks"]["new_capability_absolute"]
    assert absolute["status"] == "NOT_RUN"
    assert absolute["reason"] == "PARTIAL_NEW_CAPABILITY_EXECUTION"
    assert report["gate"]["status"] == "NOT_RUN"


def test_new_capability_pending_binding_is_skipped_not_failed(
    profile, tmp_path: Path
) -> None:
    work = tmp_path / "pending-work"
    work.mkdir()
    index_path, metadata = _build_index(profile, work)
    golden = GoldenSet(path=None, payload=golden_payload())
    reader = SQLiteIndexReader(index_path, policy=profile.policy)
    try:
        from unified_context_core.retrieval.pipeline import RetrievalPipeline

        pipeline = RetrievalPipeline(policy=profile.policy, repository=reader)
        report = run_golden_harness(
            golden,
            search=lambda query, limit, route: pipeline.search(query, limit),
            session_search=lambda query, limit: reader.session_search(query, limit),
            mode="lexical",
            policy=profile.policy,
            index_info={"chunk_count": metadata.chunk_count},
            scale_label="synthetic",
            include_new_capability=True,
            session_corpus_count=0,
        )
    finally:
        reader.close()
    new_records = [
        record
        for record in report["queries"]
        if record["split"] == "new_capability"
    ]
    assert all(record["status"] == "SKIPPED_PENDING_BINDING" for record in new_records)
    assert report["summary"]["new_capability"]["status"] == "SKIPPED_PENDING_BINDING"
    assert report["gate"]["checks"]["new_capability_absolute"]["status"] == "NOT_RUN"


def test_golden_score_and_compare_cli(
    repo_root: Path, tmp_path: Path
) -> None:
    golden_path = repo_root / "examples" / "validation" / "golden.example.json"
    golden = load_golden(golden_path)
    rankings: dict[str, list[dict[str, str]]] = {}
    latencies: dict[str, float] = {}
    for query in golden.queries:
        if query["split"] != "comparable":
            continue
        latencies[query["id"]] = 15.0
        if query["category"] == "negative":
            rankings[query["id"]] = []
            continue
        expected = query["expected"]
        hits: list[dict[str, str]] = []
        for value in expected.get("uris", []):
            hits.append({"uri": value})
        for value in expected.get("native_ids", []):
            hits.append({"uri": f"cap-{query['id']}-native", "native_id": value})
        for value in expected.get("paths", []):
            hits.append({"uri": f"cap-{query['id']}-path", "display_path": value})
        for value in expected.get("source_kinds", []):
            hits.append({"uri": f"cap-{query['id']}-kind", "source_kind": value})
        for value in expected.get("markers", []):
            hits.append(
                {"uri": f"marker-{query['id']}-{len(hits)}", "snippet": value}
            )
        rankings[query["id"]] = hits
    rankings_path = tmp_path / "rankings.json"
    rankings_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "source": "synthetic-incumbent-capture",
                "mode": "hybrid",
                "index": {"chunk_count": 65000},
                "rankings": rankings,
                "latency_ms": latencies,
            }
        )
    )
    scored = _run_cli(
        repo_root,
        "golden",
        "score",
        "--golden",
        str(golden_path),
        "--rankings",
        str(rankings_path),
        "--mode",
        "hybrid",
        "--scale",
        "production",
        "--production-chunks",
        "65000",
        "--json",
    )
    assert scored.returncode == 0, scored.stderr
    baseline = json.loads(scored.stdout)
    assert baseline["summary"]["comparable"]["recall_at_10"] == 1.0
    assert baseline["summary"]["comparable"]["ndcg_at_10"] == 1.0
    assert baseline["summary"]["comparable"]["negative_false_positive_rate"] == 0.0
    assert baseline["scale"]["scale_satisfied"] is True
    baseline["golden_status"] = "PROVISIONAL"
    baseline_path = tmp_path / "baseline.json"
    baseline_path.write_text(json.dumps(baseline))
    candidate = json.loads(json.dumps(baseline))
    candidate["summary"]["prompt_injection"] = {"leaks": 0}
    candidate["summary"]["new_capability"]["status"] = "NOT_RUN_PENDING_SESSION_FIXTURES"
    candidate["gate"] = {
        "status": "PASS",
        "checks": {"hybrid_vector_leg": {"status": "PASS"}},
    }
    candidate_path = tmp_path / "candidate.json"
    candidate_path.write_text(json.dumps(candidate))
    compared = _run_cli(
        repo_root,
        "golden",
        "compare",
        "--golden",
        str(golden_path),
        "--baseline",
        str(baseline_path),
        "--candidate",
        str(candidate_path),
        "--route",
        "hybrid",
        "--json",
    )
    assert compared.returncode == 0, compared.stderr
    report = json.loads(compared.stdout)
    assert report["status"] == "PASS", report
    assert report["checks"]["recall_at_10"]["status"] == "PASS"
    assert report["checks"]["ndcg_at_10"]["status"] == "PASS"
    assert report["checks"]["new_capability_absolute"]["status"] == "NOT_RUN"


def test_harness_rejects_invalid_scale_arguments(profile, tmp_path: Path) -> None:
    work = tmp_path / "scale-work"
    work.mkdir()
    index_path, metadata = _build_index(profile, work)
    golden = GoldenSet(path=None, payload=golden_payload())
    reader = SQLiteIndexReader(index_path, policy=profile.policy)
    try:
        from unified_context_core.retrieval.pipeline import RetrievalPipeline

        pipeline = RetrievalPipeline(policy=profile.policy, repository=reader)
        try:
            run_golden_harness(
                golden,
                search=lambda query, limit, route: pipeline.search(query, limit),
                mode="lexical",
                policy=profile.policy,
                index_info={"chunk_count": metadata.chunk_count},
                scale_label="production",
                production_chunks=None,
            )
        except ValueError as exc:
            assert "production-chunks" in str(exc)
        else:  # pragma: no cover - must fail closed
            raise AssertionError("production scale requires explicit chunk count")
    finally:
        reader.close()


def _assert_metrics_state_roundtrip(
    repo_root: Path,
    state: Path,
    expected: dict[str, object],
    tmp_path: Path,
) -> None:
    state_payload = json.loads(state.read_text())
    assert state_payload["golden"] == expected
    output = tmp_path / "prom" / f"{state.parent.name}-metrics.prom"
    exported = _run_cli(
        repo_root,
        "ops",
        "metrics-export",
        "--state",
        str(state),
        "--output",
        str(output),
        "--json",
    )
    assert exported.returncode == 0, exported.stderr
    export_payload = json.loads(exported.stdout)
    assert export_payload["state_status"] == "LOADED"
    text = output.read_text()
    assert "uc_golden_recall" in text
    assert "uc_golden_precision" in text
    assert "uc_golden_ndcg" in text
    # The next metrics-record timer tick must load and rewrite the same state.
    recorded = _run_cli(
        repo_root,
        "ops",
        "metrics-record",
        "--state",
        str(state),
        "--json",
    )
    assert recorded.returncode == 0, recorded.stderr
    assert json.loads(recorded.stdout)["status"] == "RECORDED"
    assert json.loads(state.read_text())["golden"] == expected


def test_golden_run_metrics_state_roundtrip_with_real_summary_shape(
    repo_root: Path, profile, tmp_path: Path
) -> None:
    work = tmp_path / "golden-metrics-work"
    work.mkdir()
    index_path, _metadata = _build_index(profile, work)
    config = _write_config(work, index_path)
    golden_path = tmp_path / "golden.json"
    golden_path.write_text(json.dumps(golden_payload()))
    state = tmp_path / "golden-run-state" / "metrics.json"
    completed = _run_cli(
        repo_root,
        "golden",
        "run",
        "--golden",
        str(golden_path),
        "--config",
        str(config),
        "--mode",
        "lexical",
        "--scale",
        "synthetic",
        "--metrics-state",
        str(state),
        "--json",
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    comparable = report["summary"]["comparable"]
    assert "precision_at_10" not in comparable
    assert {"recall_at_10", "mrr", "ndcg_at_10"} <= set(comparable)
    _assert_metrics_state_roundtrip(
        repo_root,
        state,
        {
            "recall": comparable["recall_at_10"],
            "precision": None,
            "ndcg": comparable["ndcg_at_10"],
        },
        tmp_path,
    )


def test_golden_score_metrics_state_roundtrip_with_real_summary_shape(
    repo_root: Path, tmp_path: Path
) -> None:
    golden_path = (
        repo_root / "examples" / "validation" / "golden.example.json"
    )
    golden = load_golden(golden_path)
    rankings: dict[str, list[dict[str, str]]] = {}
    latencies: dict[str, float] = {}
    for query in golden.queries:
        if query["split"] != "comparable":
            continue
        latencies[query["id"]] = 12.5
        if query["category"] == "negative":
            rankings[query["id"]] = []
            continue
        expected = query["expected"]
        hits: list[dict[str, str]] = []
        for value in expected.get("uris", []):
            hits.append({"uri": value})
        for value in expected.get("native_ids", []):
            hits.append({"uri": f"recorded-{query['id']}-native", "native_id": value})
        for value in expected.get("paths", []):
            hits.append(
                {"uri": f"recorded-{query['id']}-path", "display_path": value}
            )
        for value in expected.get("source_kinds", []):
            hits.append(
                {"uri": f"recorded-{query['id']}-kind", "source_kind": value}
            )
        for value in expected.get("markers", []):
            hits.append(
                {"uri": f"marker-{query['id']}-{len(hits)}", "snippet": value}
            )
        rankings[query["id"]] = hits
    rankings_path = tmp_path / "golden-rankings.json"
    rankings_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "source": "synthetic-recorded-rankings",
                "mode": "hybrid",
                "index": {"chunk_count": 65000},
                "rankings": rankings,
                "latency_ms": latencies,
            }
        )
    )
    state = tmp_path / "golden-score-state" / "metrics.json"
    completed = _run_cli(
        repo_root,
        "golden",
        "score",
        "--golden",
        str(golden_path),
        "--rankings",
        str(rankings_path),
        "--mode",
        "hybrid",
        "--scale",
        "production",
        "--production-chunks",
        "65000",
        "--metrics-state",
        str(state),
        "--json",
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    comparable = report["summary"]["comparable"]
    assert "precision_at_10" not in comparable
    assert comparable["recall_at_10"] == 1.0
    assert comparable["ndcg_at_10"] == 1.0
    _assert_metrics_state_roundtrip(
        repo_root,
        state,
        {
            "recall": comparable["recall_at_10"],
            "precision": None,
            "ndcg": comparable["ndcg_at_10"],
        },
        tmp_path,
    )
