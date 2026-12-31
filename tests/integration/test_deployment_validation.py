"""Tests for the portable deployment validation and performance kit.

All fixtures are synthetic; no test reads a live deployment, host, or secret.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from unified_context_core.conformance.fixtures.generator import write_synthetic_corpus
from unified_context_core.conformance.runner import (
    _make_batch,
    collect_profile_documents,
)
from unified_context_core.connectors.base import FULL_SNAPSHOT
from unified_context_core.evaluation.benchmark import (
    BenchmarkError,
    BenchmarkOptions,
    _Collector,
    load_benchmark_queries,
    validate_options,
)
from unified_context_core.evaluation.golden import load_golden, validate_golden
from unified_context_core.screening import detect_sensitivity_rules, redact_text
from unified_context_core.storage.conformance import _build_generation
from unified_context_core.storage.registry import builtin_registry


def _build_index(profile, work: Path):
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
        build_id="validation-kit-build",
        backend_factory=builtin_registry().resolve("sqlite"),
    )
    return index_path, metadata


def _write_config(
    work: Path,
    index_path: Path,
    *,
    policy_scopes: dict | None = None,
) -> Path:
    payload = {
        "config_version": "1.0.0",
        "silo": "silo-a",
        "index": {"path": str(index_path)},
        "sources": [
            {"id": "kb-main", "kind": "kb", "root": "kb"},
            {"id": "git-main", "kind": "git", "root": "git"},
            {"id": "workstreams-main", "kind": "workstream", "root": "workstreams"},
        ],
        "policy_scopes": policy_scopes or {"default": {"builtin": "generic-v1"}},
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


def _run_benchmark_cli(
    repo_root: Path, *args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(repo_root / "scripts" / "benchmark_deployment.py"),
            *args,
        ],
        cwd=repo_root,
        env=_env(repo_root),
        text=True,
        capture_output=True,
        timeout=180,
    )


def _run_cli(
    repo_root: Path,
    *args: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "unified_context_core.cli", *args],
        cwd=repo_root,
        env=env or _env(repo_root),
        text=True,
        capture_output=True,
        timeout=180,
    )


def test_validation_golden_example_validates(repo_root: Path) -> None:
    path = repo_root / "examples" / "validation" / "golden.example.json"
    loaded = load_golden(path)
    assert validate_golden(loaded.payload) == []
    assert loaded.status == "SEED"
    summary = loaded.summary()
    assert summary["split"] == {"comparable": 50, "new_capability": 10}
    assert summary["categories"] == {
        "archive": 5,
        "negative": 6,
        "positive": 44,
        "session": 5,
    }
    assert summary["comparable_negatives"] == 6
    assert summary["new_capability_pending_bindings"] == 10
    assert summary["prompt_injection_queries"] == 4
    queries = loaded.queries
    assert len(queries) == 60
    assert len({query["id"] for query in queries}) == 60
    for query in queries:
        assert "synthetic" in str(query["provenance"]["grounding"])
        assert "query_text" in query
        assert "body" not in query
    assert loaded.payload["provenance"]["metrics_claim"]
    assert loaded.prompt_injection["canary_tokens"]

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
    assert report["golden_status"] == "SEED"


def test_search_smoke_evidence_path_is_content_safe(
    repo_root: Path, profile, tmp_path: Path
) -> None:
    work = tmp_path / "work-search-smoke"
    work.mkdir()
    index_path, metadata = _build_index(profile, work)
    config = _write_config(work, index_path)
    output = tmp_path / "evidence" / "search-smoke.json"

    completed = subprocess.run(
        [
            sys.executable,
            str(repo_root / "scripts" / "search_smoke.py"),
            "--config",
            str(config),
            "--query",
            "alpha beta gamma retrieval",
            "--output",
            str(output),
            "--json",
        ],
        cwd=repo_root,
        env=_env(repo_root),
        text=True,
        capture_output=True,
        timeout=180,
    )
    assert completed.returncode == 0, completed.stderr
    assert output.is_file()
    report = json.loads(output.read_text())
    assert report == json.loads(completed.stdout)
    assert report["schema_version"] == "1.0.0"
    assert report["harness"] == "deployment-search-smoke-v1"
    assert report["status"] == "OK"
    assert report["backend"] == "sqlite"
    assert report["index"]["build_id"] == metadata.index_build_id
    assert report["search"]["result_count"] >= 1
    assert report["search"]["hit_uris"]
    assert report["search"]["latency_ms"] >= 0

    def keys(value: object) -> set[str]:
        found: set[str] = set()
        if isinstance(value, dict):
            for key, child in value.items():
                found.add(str(key))
                found.update(keys(child))
        elif isinstance(value, list):
            for child in value:
                found.update(keys(child))
        return found

    field_names = keys(report)
    assert {"dossier", "excerpt", "body", "query_text"}.isdisjoint(field_names)
    text = json.dumps(report)
    for raw in (
        "alpha beta gamma retrieval",
        "Portable lexical contract phrase appears here",
        "Phrase matching uses contiguous meaningful runs",
        "Synthetic Retrieval Guide",
    ):
        assert raw not in text


def test_security_canary_shapes_align_with_shared_screening() -> None:
    token = "ghp_" + "A1b2C3d4" * 4
    assignment = "password" + ": " + "synthetic-secret-value"
    ssn = "123" + "-" + "45" + "-" + "6789"
    card = "4111" + " " + "1111" + " " + "1111" + " " + "1111"
    cases = (
        (token, "prefixed_token"),
        (assignment, "variable_assignment_env"),
        (ssn, "government_id_ssn"),
        (card, "payment_card"),
    )
    for value, rule_id in cases:
        rules = detect_sensitivity_rules(value)
        assert rule_id in rules, (value, rules)
        redacted, count, applied = redact_text(f"prefix {value} suffix")
        assert count >= 1
        assert rule_id in applied
        assert value not in redacted

    assert detect_sensitivity_rules("4111" + " " + "1111" + " " + "1111" + " " + "1112") == ()

    email = "synthetic.user" + "@" + "example.test"
    assert detect_sensitivity_rules(email) == ()
    redacted, count, applied = redact_text(email)
    assert redacted == email
    assert count == 0
    assert applied == ()


def test_sqlite_vector_leg_build_succeeds_and_degrades_hybrid(
    repo_root: Path, tmp_path: Path
) -> None:
    """SQLite stores vector-leg metadata and degrades; Postgres fails closed."""

    work = tmp_path / "work-vector"
    work.mkdir()
    write_synthetic_corpus(work)
    index_path = work / "index" / "context_index.db"
    config = _write_config(
        work,
        index_path,
        policy_scopes={
            "default": {
                "builtin": "generic-v1",
                "retrieval_legs": {"required": ["lexical"], "optional": ["vector"]},
            }
        },
    )
    env = _env(repo_root)
    env.pop("UNIFIED_CONTEXT_OLLAMA_ENDPOINT", None)

    completed = _run_cli(
        repo_root,
        "index",
        "build",
        "--config",
        str(config),
        "--work-dir",
        str(work),
        "--json",
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    build = json.loads(completed.stdout)
    assert build["build_id"]
    assert build["document_count"] > 0

    completed = _run_cli(
        repo_root,
        "index",
        "activate",
        "--config",
        str(config),
        "--work-dir",
        str(work),
        "--build-id",
        build["build_id"],
        "--json",
        env=env,
    )
    assert completed.returncode == 0, completed.stderr

    completed = _run_cli(repo_root, "health", "--config", str(config), "--json", env=env)
    assert completed.returncode == 0, completed.stderr
    health = json.loads(completed.stdout)["data"]
    assert health["status"] == "DEGRADED"
    assert health["retrieval_legs"]["optional"] == ["vector"]
    assert health["retrieval_legs"]["vector"]["status"] == "DEGRADED"
    assert "VECTOR_UNAVAILABLE" in health["retrieval_legs"]["warnings"]
    assert "LEXICAL_ONLY" in health["retrieval_legs"]["warnings"]

    completed = _run_cli(
        repo_root,
        "search",
        "--config",
        str(config),
        "--query",
        "alpha beta gamma retrieval",
        "--json",
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    search = json.loads(completed.stdout)
    assert search["ok"] is True
    assert search["freshness"]["status"] == "DEGRADED"
    assert "VECTOR_UNAVAILABLE" in search["warnings"]
    assert "LEXICAL_ONLY" in search["warnings"]


def test_benchmark_cli_on_synthetic_sqlite_is_content_safe(
    repo_root: Path, profile, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    index_path, metadata = _build_index(profile, work)
    config = _write_config(work, index_path)
    output = tmp_path / "evidence" / "benchmark.json"

    completed = _run_benchmark_cli(
        repo_root,
        "--config",
        str(config),
        "--queries",
        "examples/validation/queries.example.json",
        "--output",
        str(output),
        "--mode",
        "lexical",
        "--repetitions",
        "2",
        "--concurrency",
        "1",
        "--warmup",
        "1",
        "--json",
    )
    assert completed.returncode == 0, completed.stderr
    assert output.is_file()
    report = json.loads(output.read_text())
    assert report == json.loads(completed.stdout)
    assert report["harness"] == "deployment-benchmark-v1"
    assert report["schema_version"] == "1.0.0"
    assert report["status"] == "OK"
    assert report["backend"] == "sqlite"
    assert report["mode"] == "lexical"
    assert report["options"] == {
        "limit": 10,
        "repetitions": 2,
        "concurrency": 1,
        "warmup": 1,
    }
    index = report["index"]
    assert index["build_id"] == metadata.index_build_id
    assert index["document_count"] == metadata.document_count
    assert index["chunk_count"] == metadata.chunk_count
    assert index["turn_count"] == metadata.session_turn_count
    assert index["storage_size_bytes"] > 0
    assert index["storage_size_method"] == "file_stat"
    assert index["chunker_version"] == metadata.chunker_version
    assert index["tokenizer_id"] == metadata.tokenizer_id
    assert index["policy_fingerprint"] == metadata.policy_fingerprint

    benchmark = report["benchmark"]
    assert benchmark["query_count"] == 5
    assert benchmark["total_requests"] == 10
    assert benchmark["executed_requests"] == 10
    assert benchmark["success_count"] == 10
    assert benchmark["error_count"] == 0
    assert benchmark["errors_by_reason"] == {}
    assert benchmark["degraded_count"] == 0
    assert benchmark["warmup_requests"] == 1
    assert benchmark["warmup_per_reader"] == 1
    assert benchmark["cold_start_ms"] is not None
    assert benchmark["cold_start_status"] == "OK"
    latency = benchmark["latency_ms"]
    assert latency["samples"] == 10
    assert latency["min_ms"] is not None
    assert latency["p50_ms"] is not None
    assert latency["p95_ms"] is not None
    assert latency["p99_ms"] is not None
    assert latency["max_ms"] is not None
    per_query = benchmark["per_query"]
    assert [item["id"] for item in per_query] == [
        "bench-01",
        "bench-02",
        "bench-03",
        "bench-04",
        "bench-05",
    ]
    for item in per_query:
        assert item["samples"] == 2
        assert item["error_count"] == 0
        assert item["latency_ms"]["samples"] == 2

    # Content safety: no raw query text, result bodies, or fixture content.
    text = json.dumps(report)
    assert "query_text" not in text
    assert '"body"' not in text
    assert '"results"' not in text
    for raw in (
        "alpha beta gamma retrieval",
        "portable lexical contract phrase",
        "phrase matching notes",
        "synthetic retrieval guide",
        "zzqxvbnm plmoknji",
        "Portable lexical contract phrase appears here",
    ):
        assert raw not in text


def test_benchmark_cli_concurrency_runs_independent_readers(
    repo_root: Path, profile, tmp_path: Path
) -> None:
    work = tmp_path / "work-concurrent"
    work.mkdir()
    index_path, _metadata = _build_index(profile, work)
    config = _write_config(work, index_path)

    completed = _run_benchmark_cli(
        repo_root,
        "--config",
        str(config),
        "--queries",
        "examples/validation/queries.example.json",
        "--mode",
        "lexical",
        "--repetitions",
        "2",
        "--concurrency",
        "2",
        "--warmup",
        "1",
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    benchmark = report["benchmark"]
    assert report["status"] == "OK"
    assert benchmark["query_count"] == 5
    assert benchmark["total_requests"] == 10
    assert benchmark["executed_requests"] == 10
    assert benchmark["success_count"] == 10
    assert benchmark["error_count"] == 0
    assert benchmark["latency_ms"]["samples"] == 10
    assert benchmark["cold_start_ms"] is not None
    assert benchmark["warmup_per_reader"] == 1
    assert benchmark["warmup_requests"] >= 2
    assert benchmark["warmup_requests"] > benchmark["warmup_per_reader"]


def test_benchmark_concurrency_warmup_accounting(
    repo_root: Path, profile, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from unified_context_core.evaluation import benchmark as benchmark_module

    work = tmp_path / "work-warmup-accounting"
    work.mkdir()
    index_path, _metadata = _build_index(profile, work)
    config = _write_config(work, index_path)

    warm_calls: list[int] = []
    original_warm = benchmark_module._warm_pipeline
    original_timed = benchmark_module._timed_search

    def counting_warm(pipeline, queries, count):
        warm_calls.append(count)
        return original_warm(pipeline, queries, count)

    def slow_timed(pipeline, query):
        time.sleep(0.01)
        return original_timed(pipeline, query)

    monkeypatch.setattr(benchmark_module, "_warm_pipeline", counting_warm)
    monkeypatch.setattr(benchmark_module, "_timed_search", slow_timed)

    report = benchmark_module.run_benchmark(
        config_path=config,
        queries_path=repo_root / "examples" / "validation" / "queries.example.json",
        options=BenchmarkOptions(
            mode="lexical",
            limit=10,
            repetitions=1,
            concurrency=4,
            warmup=1,
        ),
    )
    benchmark = report["benchmark"]
    assert benchmark["warmup_per_reader"] == 1
    assert benchmark["warmup_requests"] == sum(warm_calls)
    assert benchmark["warmup_requests"] > benchmark["warmup_per_reader"]
    assert len(warm_calls) > 1


def test_benchmark_accepts_single_line_jsonl_query_files(
    repo_root: Path, profile, tmp_path: Path
) -> None:
    work = tmp_path / "work-single-line"
    work.mkdir()
    index_path, _metadata = _build_index(profile, work)
    config = _write_config(work, index_path)

    object_path = tmp_path / "single-object.jsonl"
    object_path.write_text(
        json.dumps(
            {
                "id": "solo-01",
                "query_text": "alpha beta gamma retrieval",
                "limit": 10,
            }
        )
        + "\n"
    )
    string_path = tmp_path / "single-string.jsonl"
    string_path.write_text(json.dumps("alpha beta gamma retrieval") + "\n")

    for query_path, expected_id in (
        (object_path, "solo-01"),
        (string_path, "query-001"),
    ):
        completed = _run_benchmark_cli(
            repo_root,
            "--config",
            str(config),
            "--queries",
            str(query_path),
            "--mode",
            "lexical",
            "--repetitions",
            "1",
            "--concurrency",
            "1",
            "--warmup",
            "0",
        )
        assert completed.returncode == 0, completed.stderr
        report = json.loads(completed.stdout)
        benchmark = report["benchmark"]
        assert benchmark["query_count"] == 1
        assert benchmark["executed_requests"] == 1
        assert report["benchmark"]["per_query"][0]["id"] == expected_id
        assert "alpha beta gamma retrieval" not in completed.stdout


def test_benchmark_accepts_golden_example_as_query_file(
    repo_root: Path, profile, tmp_path: Path
) -> None:
    work = tmp_path / "work-golden-queries"
    work.mkdir()
    index_path, _metadata = _build_index(profile, work)
    config = _write_config(work, index_path)

    completed = _run_benchmark_cli(
        repo_root,
        "--config",
        str(config),
        "--queries",
        "examples/validation/golden.example.json",
        "--mode",
        "lexical",
        "--repetitions",
        "1",
        "--warmup",
        "0",
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    assert report["benchmark"]["query_count"] == 60
    assert report["benchmark"]["executed_requests"] == 60
    assert report["benchmark"]["cold_start_ms"] is None
    assert report["benchmark"]["cold_start_status"] is None
    text = json.dumps(report)
    assert "alpha beta gamma retrieval" not in text
    assert "synthetic session topic 1" not in text


def test_benchmark_invalid_inputs_fail_closed_content_safe(
    repo_root: Path, profile, tmp_path: Path
) -> None:
    work = tmp_path / "work-invalid"
    work.mkdir()
    index_path, _metadata = _build_index(profile, work)
    config = _write_config(work, index_path)

    bad_queries = tmp_path / "bad-queries.json"
    sentinel = "SENTINEL RAW VALUE DO NOT ECHO"
    bad_queries.write_text(
        json.dumps({"queries": [{"id": sentinel, "query_text": "ok"}]})
    )
    completed = _run_benchmark_cli(
        repo_root, "--config", str(config), "--queries", str(bad_queries)
    )
    assert completed.returncode == 2
    assert sentinel not in completed.stdout
    assert sentinel not in completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["status"] == "ERROR"
    assert payload["error"]["code"] == "INVALID_ARGUMENT"
    assert payload["error"]["details"]["reason"] == "QUERY_ID_INVALID"

    malformed = tmp_path / "malformed.json"
    malformed.write_text('{"queries": "not-a-list" ' + sentinel + "}")
    completed = _run_benchmark_cli(
        repo_root, "--config", str(config), "--queries", str(malformed)
    )
    assert completed.returncode == 2
    assert sentinel not in completed.stdout
    assert sentinel not in completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["error"]["details"]["reason"] == "QUERY_FILE_INVALID"

    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"queries": []}))
    completed = _run_benchmark_cli(
        repo_root, "--config", str(config), "--queries", str(empty)
    )
    assert completed.returncode == 2
    payload = json.loads(completed.stdout)
    assert payload["error"]["details"]["reason"] == "QUERY_FILE_EMPTY"

    duplicate = tmp_path / "duplicate.json"
    duplicate.write_text(
        json.dumps(
            {
                "queries": [
                    {"id": "dup", "query_text": "alpha"},
                    {"id": "dup", "query_text": "beta"},
                ]
            }
        )
    )
    completed = _run_benchmark_cli(
        repo_root, "--config", str(config), "--queries", str(duplicate)
    )
    assert completed.returncode == 2
    payload = json.loads(completed.stdout)
    assert payload["error"]["details"]["reason"] == "QUERY_ID_DUPLICATE"

    completed = _run_benchmark_cli(
        repo_root,
        "--config",
        str(config),
        "--queries",
        str(tmp_path / "missing-query-file.json"),
    )
    assert completed.returncode == 2
    assert json.loads(completed.stdout)["error"]["details"]["reason"] == (
        "QUERY_FILE_UNREADABLE"
    )

    completed = _run_benchmark_cli(
        repo_root,
        "--config",
        str(tmp_path / "missing-config.json"),
        "--queries",
        "examples/validation/queries.example.json",
    )
    assert completed.returncode == 2
    payload = json.loads(completed.stdout)
    assert payload["status"] == "ERROR"
    assert "error" in payload
    assert "Traceback" not in completed.stdout
    assert "Traceback" not in completed.stderr

    completed = _run_benchmark_cli(
        repo_root,
        "--config",
        str(config),
        "--queries",
        "examples/validation/queries.example.json",
        "--repetitions",
        "0",
    )
    assert completed.returncode == 2
    payload = json.loads(completed.stdout)
    assert payload["error"]["details"]["reason"] == "BENCHMARK_OPTIONS_INVALID"

    completed = _run_benchmark_cli(
        repo_root,
        "--config",
        str(config),
        "--queries",
        "examples/validation/queries.example.json",
        "--concurrency",
        "999",
    )
    assert completed.returncode == 2
    payload = json.loads(completed.stdout)
    assert payload["error"]["details"]["reason"] == "BENCHMARK_OPTIONS_INVALID"

    blocker = tmp_path / "not-a-directory"
    blocker.write_text("blocked")
    completed = _run_benchmark_cli(
        repo_root,
        "--config",
        str(config),
        "--queries",
        "examples/validation/queries.example.json",
        "--output",
        str(blocker / "benchmark.json"),
        "--warmup",
        "0",
    )
    assert completed.returncode == 2
    payload = json.loads(completed.stdout)
    assert payload["status"] == "ERROR"
    assert payload["error"]["details"]["reason"] == "OUTPUT_WRITE_FAILED"
    assert "alpha beta gamma retrieval" not in completed.stdout
    assert "Traceback" not in completed.stderr


def test_benchmark_query_loader_formats(tmp_path: Path, repo_root: Path) -> None:
    array_path = tmp_path / "array.json"
    array_path.write_text(json.dumps(["alpha beta", "gamma delta"]))
    queries = load_benchmark_queries(array_path, default_limit=5)
    assert [(q.id, q.text, q.limit) for q in queries] == [
        ("query-001", "alpha beta", 5),
        ("query-002", "gamma delta", 5),
    ]

    jsonl_path = tmp_path / "queries.jsonl"
    jsonl_path.write_text(
        json.dumps({"id": "one", "query_text": "alpha", "limit": 10})
        + "\n"
        + json.dumps({"id": "two", "query_text": "beta"})
        + "\n"
    )
    queries = load_benchmark_queries(jsonl_path, default_limit=3)
    assert [(q.id, q.text, q.limit) for q in queries] == [
        ("one", "alpha", 3),
        ("two", "beta", 3),
    ]

    single_object_path = tmp_path / "single-object.jsonl"
    single_object_path.write_text(
        json.dumps({"id": "solo", "query_text": "alpha", "limit": 4}) + "\n"
    )
    queries = load_benchmark_queries(single_object_path, default_limit=10)
    assert [(q.id, q.text, q.limit) for q in queries] == [("solo", "alpha", 4)]

    single_string_path = tmp_path / "single-string.jsonl"
    single_string_path.write_text(json.dumps("gamma delta") + "\n")
    queries = load_benchmark_queries(single_string_path, default_limit=7)
    assert [(q.id, q.text, q.limit) for q in queries] == [
        ("query-001", "gamma delta", 7)
    ]

    golden_path = repo_root / "examples" / "validation" / "golden.example.json"
    queries = load_benchmark_queries(golden_path)
    assert len(queries) == 60
    assert queries[0].id == "cmp-pos-01"

    with pytest.raises(BenchmarkError) as error:
        load_benchmark_queries(tmp_path / "missing.json")
    assert error.value.reason == "QUERY_FILE_UNREADABLE"

    invalid = tmp_path / "invalid-limit.json"
    invalid.write_text(
        json.dumps({"queries": [{"id": "q1", "query_text": "x", "limit": 100}]})
    )
    with pytest.raises(BenchmarkError) as error:
        load_benchmark_queries(invalid)
    assert error.value.reason == "QUERY_LIMIT_INVALID"


def test_benchmark_argparse_errors_emit_content_safe_json(
    repo_root: Path, tmp_path: Path
) -> None:
    config = tmp_path / "config.json"
    queries = tmp_path / "queries.json"
    cases = (
        ("--repetitions", "abc"),
        ("--mode", "bogus"),
    )
    for option, value in cases:
        completed = _run_benchmark_cli(
            repo_root,
            "--config",
            str(config),
            "--queries",
            str(queries),
            option,
            value,
        )
        assert completed.returncode == 2
        assert completed.stderr == ""
        assert "usage:" not in completed.stdout.lower()
        assert "Traceback" not in completed.stdout
        assert "Traceback" not in completed.stderr
        payload = json.loads(completed.stdout)
        assert payload["status"] == "ERROR"
        assert payload["error"]["code"] == "INVALID_ARGUMENT"
        assert payload["error"]["details"]["reason"] == "BENCHMARK_ARGUMENT_INVALID"


def test_benchmark_options_validation() -> None:
    assert validate_options(BenchmarkOptions()) == BenchmarkOptions()
    for kwargs, reason in (
        ({"mode": "other"}, "BENCHMARK_MODE_INVALID"),
        ({"limit": 0}, "BENCHMARK_OPTIONS_INVALID"),
        ({"repetitions": 0}, "BENCHMARK_OPTIONS_INVALID"),
        ({"concurrency": 0}, "BENCHMARK_OPTIONS_INVALID"),
        ({"warmup": -1}, "BENCHMARK_OPTIONS_INVALID"),
        ({"backend_registry": ""}, "BENCHMARK_OPTIONS_INVALID"),
    ):
        with pytest.raises(BenchmarkError) as error:
            validate_options(BenchmarkOptions(**kwargs))
        assert error.value.reason == reason


def test_benchmark_collector_counts_and_errors() -> None:
    from unified_context_core.evaluation.benchmark import BenchmarkQuery

    queries = (
        BenchmarkQuery(id="query-001", text="alpha", limit=10),
        BenchmarkQuery(id="query-002", text="beta", limit=10),
    )
    collector = _Collector(queries)
    collector.record("query-001", 1.5)
    collector.record("query-001", 2.5, degraded=True)
    collector.record("query-002", 0.5, error="CoreError")
    summary = collector.summary()
    assert summary["latency_ms"]["samples"] == 3
    assert summary["success_count"] == 2
    assert summary["error_count"] == 1
    assert summary["degraded_count"] == 1
    assert summary["errors_by_reason"] == {"CoreError": 1}
    per_query = {item["id"]: item for item in summary["per_query"]}
    assert per_query["query-001"]["samples"] == 2
    assert per_query["query-001"]["error_count"] == 0
    assert per_query["query-001"]["degraded_count"] == 1
    assert per_query["query-002"]["error_count"] == 1
