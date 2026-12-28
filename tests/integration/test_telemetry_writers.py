"""WP-T2 telemetry event writer integration tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.golden_support import golden_payload
from tests.integration.test_golden_harness import _build_index, _write_config
from tests.integration.test_mcp_adapter import (
    _write_adapter_config,
    _write_token_file,
)
from unified_context_core.adapter.audit import client_context
from unified_context_core.adapter.server import AdapterRuntime
from unified_context_core.cli import main
from unified_context_core.ops.index_cycle import run_index_cycle
from unified_context_core.telemetry.store import TelemetryStore


def _enable_telemetry(
    config_path: Path,
    db_path: Path,
    *,
    key_file: Path | None = None,
) -> Path:
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    telemetry: dict[str, object] = {
        "enabled": True,
        "path": str(db_path),
    }
    if key_file is not None:
        telemetry["key_file"] = str(key_file)
    payload["telemetry"] = telemetry
    config_path.write_text(json.dumps(payload), encoding="utf-8")
    return config_path


def _key_file(tmp_path: Path) -> Path:
    path = tmp_path / "telemetry-key"
    path.write_bytes(b"k" * 32)
    os.chmod(path, 0o600)
    return path


def _retrieval_events(db_path: Path) -> list[dict]:
    return TelemetryStore(db_path, initialize=False).fetch_events(event_type="retrieval")


def test_adapter_audit_hook_emits_one_content_free_event_and_closes(
    tmp_path: Path, profile
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    index_path, _metadata = _build_index(profile, work)
    db_path = tmp_path / "telemetry.db"
    core_config = _enable_telemetry(
        _write_config(work, index_path),
        db_path,
        key_file=_key_file(tmp_path),
    )
    token_file = _write_token_file(tmp_path / "secrets" / "tokens.json")
    adapter_config = _write_adapter_config(
        tmp_path,
        core_config=core_config,
        token_file=token_file,
    )
    runtime = AdapterRuntime.load(adapter_config)
    sink = runtime.audit.telemetry_sink
    assert sink is not None
    try:
        from unified_context_core.adapter.server import build_adapter_server

        server = build_adapter_server(runtime)
        tool = lambda name: server._tool_manager._tools[name].fn
        with client_context("hermes"):
            tool("search_context")("UniqueSensitiveQueryMarker", 5)
            tool("context_search_v1")("UniqueSensitiveQueryMarker", 5)
            tool("context_get_document_v1")("not-a-uri")
        audit_path = tmp_path / "audit" / "uc-mcp-audit.jsonl"
        audit_lines = [
            json.loads(line)
            for line in audit_path.read_text(encoding="utf-8").splitlines()
        ]
        assert len(audit_lines) == 3
    finally:
        runtime.close()

    assert sink.health()["worker_started"] is False
    assert getattr(sink, "_closed", False) is True
    events = _retrieval_events(db_path)
    assert len(events) == len(audit_lines) == 3
    assert sorted(event["tool"] for event in events) == sorted(
        line["tool"] for line in audit_lines
    )
    rendered = json.dumps(events)
    assert "UniqueSensitiveQueryMarker" not in rendered
    assert "ucdoc:" not in rendered
    assert "synthetic-hermes-token" not in rendered
    for event in events:
        assert event["event_type"] == "retrieval"
        assert event["client"] == "hermes"
        assert event["source_instance_count"] == 3
        assert event["silo"] == "silo-a"
        assert event["latency_ms"] >= 0
        assert "query" not in event
        assert "body" not in event
    structured = next(
        event for event in events if event["tool"] == "context_search_v1"
    )
    assert structured["build_id"] == "golden-build"
    failed = next(
        event for event in events if event["tool"] == "context_get_document_v1"
    )
    assert failed["status"] == "error"
    assert failed["error_code"] == "INVALID_ARGUMENT"


def test_cli_search_emits_one_content_free_event_when_enabled(
    tmp_path: Path, profile, capsys
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    index_path, _metadata = _build_index(profile, work)
    base_config = _write_config(work, index_path)
    db_path = tmp_path / "search-telemetry.db"
    enabled_config = _enable_telemetry(
        base_config,
        db_path,
        key_file=_key_file(tmp_path),
    )
    code = main(
        [
            "search",
            "--config",
            str(enabled_config),
            "--query",
            "UniqueSensitiveQueryMarker",
            "--json",
        ]
    )
    assert code == 0
    capsys.readouterr()
    events = _retrieval_events(db_path)
    assert len(events) == 1
    event = events[0]
    assert event["tool"] == "cli_search"
    assert event["client"] == "cli"
    assert event["outcome"] == "ok"
    assert event["build_id"] == "golden-build"
    assert event["query_fingerprint"]
    assert event["key_id"]
    assert event["latency_ms"] >= 0
    assert event["result_count"] >= 0
    assert event["config_fingerprint"]
    rendered = json.dumps(event)
    assert "UniqueSensitiveQueryMarker" not in rendered
    assert "ucdoc:" not in rendered
    assert "kb-main" not in rendered

    disabled_config = _write_config(work, index_path)
    disabled_db = tmp_path / "disabled-telemetry.db"
    payload = json.loads(disabled_config.read_text(encoding="utf-8"))
    payload["telemetry"] = {"enabled": False, "path": str(disabled_db)}
    disabled_config.write_text(json.dumps(payload), encoding="utf-8")
    code = main(
        [
            "search",
            "--config",
            str(disabled_config),
            "--query",
            "UniqueSensitiveQueryMarker",
            "--json",
        ]
    )
    assert code == 0
    capsys.readouterr()
    assert not disabled_db.exists()


def test_golden_run_persists_events_and_fails_closed_when_telemetry_fails(
    tmp_path: Path, profile, capsys
) -> None:
    work = tmp_path / "golden-work"
    work.mkdir()
    index_path, _metadata = _build_index(profile, work)
    db_path = tmp_path / "golden-telemetry.db"
    config = _enable_telemetry(_write_config(work, index_path), db_path)
    golden_path = tmp_path / "golden.json"
    golden_path.write_text(json.dumps(golden_payload()), encoding="utf-8")

    code = main(
        [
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
            "--json",
        ]
    )
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["gate"]["status"] == "PASS"
    telemetry = report["telemetry"]
    assert telemetry["event_id"]
    assert telemetry["run_id"]
    store = TelemetryStore(db_path, initialize=False)
    events = store.fetch_events(event_type="evaluation")
    assert len(events) == 1
    event = events[0]
    assert event["event_id"] == telemetry["event_id"]
    assert event["run_id"] == telemetry["run_id"]
    assert event["golden_status"] == "SEED"
    assert event["mode"] == "lexical"
    assert event["scale_label"] == "synthetic"
    assert event["gate_status"] == "PASS"
    assert event["build_id"] == "golden-build"
    assert event["comparable_declared_count"] == 50
    assert event["comparable_executed"] == 50
    assert store.event_exists(telemetry["event_id"]) is True
    rows = store.fetch_eval_queries(telemetry["run_id"])
    assert len(rows) == 60
    assert all("top_uris" not in row for row in rows)
    assert all("route_reason" not in row for row in rows)
    assert all("query_text" not in row for row in rows)
    rendered = json.dumps({"event": event, "rows": rows})
    assert report["queries"][0]["id"] in rendered
    assert "UniqueSensitiveQueryMarker" not in rendered

    corrupt_db = tmp_path / "corrupt-telemetry.db"
    corrupt_db.write_bytes(b"not a sqlite database")
    failing_config = work / "failing-config.json"
    payload = json.loads(config.read_text(encoding="utf-8"))
    payload["telemetry"] = {"enabled": True, "path": str(corrupt_db)}
    failing_config.write_text(json.dumps(payload), encoding="utf-8")
    output_path = tmp_path / "golden-output.json"
    dual_log = tmp_path / "dual-run.jsonl"
    code = main(
        [
            "golden",
            "run",
            "--golden",
            str(golden_path),
            "--config",
            str(failing_config),
            "--mode",
            "lexical",
            "--scale",
            "synthetic",
            "--output",
            str(output_path),
            "--dual-run-log",
            str(dual_log),
            "--json",
        ]
    )
    assert code != 0
    failed = json.loads(capsys.readouterr().out)
    assert failed.get("ok") is not False or "error" in failed
    assert "gate" not in failed
    assert failed["error"]["details"]["reason"] in {
        "TELEMETRY_STORE_CORRUPT",
        "TELEMETRY_WRITE_FAILED",
    }
    assert not output_path.exists()
    assert not dual_log.exists()


def test_index_lifecycle_emits_content_free_index_events(
    tmp_path: Path, capsys
) -> None:
    corpus = tmp_path / "corpus" / "kb"
    corpus.mkdir(parents=True)
    (corpus / "alpha.md").write_text("# Alpha\n\nSynthetic document.\n")
    db_path = tmp_path / "index-telemetry.db"
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "config_version": "1.0.0",
                "silo": "silo-a",
                "index": {"path": str(tmp_path / "index" / "context_index.db")},
                "sources": [
                    {
                        "id": "kb-main",
                        "kind": "kb",
                        "root": str(corpus),
                    }
                ],
                "policy_scopes": {"default": {"builtin": "generic-v1"}},
                "default_policy_ref": "default",
                "telemetry": {"enabled": True, "path": str(db_path)},
            }
        ),
        encoding="utf-8",
    )
    work = tmp_path / "index"

    def run_json(argv: list[str]) -> tuple[int, dict]:
        code = main(argv)
        out = capsys.readouterr().out.strip().splitlines()
        return code, json.loads(out[-1]) if out else {}

    code, build_one = run_json(
        ["index", "build", "--config", str(config_path), "--work-dir", str(work), "--json"]
    )
    assert code == 0, build_one
    code, validation = run_json(
        [
            "index",
            "validate",
            "--config",
            str(config_path),
            "--work-dir",
            str(work),
            "--build-id",
            build_one["build_id"],
            "--json",
        ]
    )
    assert code == 0, validation
    code, activated_one = run_json(
        [
            "index",
            "activate",
            "--config",
            str(config_path),
            "--work-dir",
            str(work),
            "--build-id",
            build_one["build_id"],
            "--json",
        ]
    )
    assert code == 0, activated_one
    code, build_two = run_json(
        ["index", "build", "--config", str(config_path), "--work-dir", str(work), "--json"]
    )
    assert code == 0, build_two
    code, activated_two = run_json(
        [
            "index",
            "activate",
            "--config",
            str(config_path),
            "--work-dir",
            str(work),
            "--build-id",
            build_two["build_id"],
            "--json",
        ]
    )
    assert code == 0, activated_two
    code, rolled_back = run_json(
        [
            "index",
            "rollback",
            "--config",
            str(config_path),
            "--work-dir",
            str(work),
            "--build-id",
            build_one["build_id"],
            "--json",
        ]
    )
    assert code == 0, rolled_back
    code, prune_report = run_json(
        [
            "index",
            "prune",
            "--config",
            str(config_path),
            "--work-dir",
            str(work),
            "--build-id",
            build_one["build_id"],
            "--json",
        ]
    )
    assert code == 0, prune_report
    cycle = run_index_cycle(
        config_path=config_path,
        work_dir=work,
        trigger="main",
    )
    assert cycle["status"] == "ACTIVATED", cycle

    events = TelemetryStore(db_path, initialize=False).fetch_events(event_type="index")
    actions = {event["action"] for event in events}
    assert {
        "build_start",
        "build_finish",
        "validate",
        "activate",
        "rollback",
        "prune",
        "index_cycle",
    } <= actions
    build_finish = [e for e in events if e["action"] == "build_finish"]
    assert any(e["status"] == "ok" for e in build_finish)
    assert any(e["build_id"] == build_one["build_id"] for e in build_finish)
    activate = [e for e in events if e["action"] == "activate"]
    assert any(e.get("activated") is True for e in activate)
    rollback = [e for e in events if e["action"] == "rollback"]
    assert rollback and rollback[0]["build_id"] == build_one["build_id"]
    cycle_events = [e for e in events if e["action"] == "index_cycle"]
    assert cycle_events and cycle_events[-1]["cycle_id"] == cycle["cycle_id"]
    rendered = json.dumps(events)
    assert str(corpus) not in rendered
    assert "alpha.md" not in rendered


def test_ops_backup_restore_and_session_enablement_emit_events(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    from unified_context_core.ops import backup as backup_module
    from unified_context_core.ops import restore as restore_module
    from unified_context_core.ops import session_enablement as enablement_module

    corpus = tmp_path / "corpus"
    (corpus / "kb").mkdir(parents=True)
    db_path = tmp_path / "ops-telemetry.db"
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "config_version": "1.0.0",
                "silo": "silo-a",
                "index": {"path": str(tmp_path / "index" / "context_index.db")},
                "sources": [
                    {"id": "kb-main", "kind": "kb", "root": str(corpus / "kb")}
                ],
                "policy_scopes": {"default": {"builtin": "generic-v1"}},
                "default_policy_ref": "default",
                "telemetry": {"enabled": True, "path": str(db_path)},
            }
        ),
        encoding="utf-8",
    )
    manifest = backup_module.DumpManifest(
        manifest_version="1.0.0",
        database="unified_context",
        artifact_name="dump.pgdmp",
        artifact_sha256="a" * 64,
        artifact_bytes=10,
        created_at="2026-12-28T00:00:00+00:00",
        toc_table_count=4,
        tables_present=("uc_generation", "uc_document", "uc_chunk", "uc_activation"),
    )
    monkeypatch.setattr(backup_module, "run_dump", lambda *a, **k: manifest)
    code = main(
        [
            "ops",
            "dump",
            "--output",
            str(tmp_path / "dump.pgdmp"),
            "--config",
            str(config_path),
            "--json",
        ]
    )
    assert code == 0, capsys.readouterr()
    drill = SimpleNamespace(
        status="PASS",
        dump_artifact_sha256="b" * 64,
        to_dict=lambda: {"status": "PASS"},
    )
    monkeypatch.setattr(restore_module, "run_restore_drill", lambda *a, **k: drill)
    code = main(
        [
            "ops",
            "restore-drill",
            "--dump",
            str(tmp_path / "dump.pgdmp"),
            "--config",
            str(config_path),
            "--json",
        ]
    )
    assert code == 0, capsys.readouterr()
    gate_report = {
        "ready_for_operator_approval": True,
        "gate_fingerprint": "c" * 64,
        "config_fingerprint": "d" * 64,
    }
    approval = {
        "approval_fingerprint": "e" * 64,
        "gate_fingerprint": "c" * 64,
        "status": "APPROVED",
    }
    monkeypatch.setattr(
        enablement_module,
        "record_session_enablement_approval",
        lambda *a, **k: approval,
    )
    code = main(
        [
            "ops",
            "session-enablement",
            "approve",
            "--gate-report",
            str(tmp_path / "gate.json"),
            "--output",
            str(tmp_path / "approval.json"),
            "--operator",
            "synthetic-operator",
            "--wp-e-parity-verified",
            "--key-file",
            str(tmp_path / "key"),
            "--config",
            str(config_path),
            "--json",
        ]
    )
    assert code == 0, capsys.readouterr()

    events = TelemetryStore(db_path, initialize=False).fetch_events(event_type="ops")
    actions = {event["action"] for event in events}
    assert {"backup", "restore_drill", "session_enablement"} <= actions
    backup_event = next(event for event in events if event["action"] == "backup")
    assert backup_event["artifact_fingerprint"] == "a" * 64
    assert backup_event["status"] == "ok"
    drill_event = next(event for event in events if event["action"] == "restore_drill")
    assert drill_event["artifact_fingerprint"] == "b" * 64
    assert drill_event["status"] == "ok"
    rendered = json.dumps(events)
    assert str(tmp_path) not in rendered
    assert "dump.pgdmp" not in rendered
