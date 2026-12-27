"""End-to-end tests for the upstream MCP adapter (WP-E)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import threading

import pytest

from tests.integration.test_golden_harness import _build_index, _write_config
from unified_context_core.adapter import config as adapter_config_module
from unified_context_core.adapter.disposition import (
    CORE_TOOL_NAMES,
    DISPOSITION_ROWS,
    INCUMBENT_TOOL_NAMES,
    adapter_surface,
    served_tool_names,
)
from unified_context_core.adapter.server import (
    AdapterRuntime,
    build_adapter_server,
    main,
    serve_adapter,
)
from unified_context_core.adapter.service import create_adapter_service
from unified_context_core.storage.postgres import (
    PostgresIndexReader,
    generation_locator,
)
from unified_context_core.storage.sqlite import SQLiteIndexReader, _schema_version
from unified_context_core.errors import ConfigError

FIXED_NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
VALID_TOKEN = "synthetic-hermes-token-0123456789"


def _write_token_file(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "tokens": [
                    {
                        "client_id": "hermes",
                        "token": VALID_TOKEN,
                        "expires_at": "2027-01-01T00:00:00+00:00",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


def _write_adapter_config(
    tmp_path: Path,
    *,
    core_config: Path,
    token_file: Path,
    bind_address: str = "127.0.0.1",
    **overrides: object,
) -> Path:
    payload: dict[str, object] = {
        "schema_version": "1.0.0",
        "core_config": str(core_config),
        "backend_registry": "builtin:sqlite",
        "transport": {
            "mode": "loopback",
            "bind_address": bind_address,
            "port": 8787,
        },
        "auth": {"token_file": str(token_file), "realm": "unified-context"},
        "limits": {"request_timeout_ms": 5000, "max_request_bytes": 1048576},
        "audit": {
            "path": str(tmp_path / "audit" / "uc-mcp-audit.jsonl"),
            "content": False,
        },
        "tools": {
            "aliases": True,
            "enable_session_inventory_alias": False,
        },
    }
    payload.update(overrides)
    path = tmp_path / "adapter.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    path.chmod(0o600)
    return path


def _sqlite_runtime(
    tmp_path: Path, profile, *, adapter_overrides: dict[str, object] | None = None
) -> AdapterRuntime:
    work = tmp_path / "work"
    work.mkdir()
    index_path, _metadata = _build_index(profile, work)
    core_config = _write_config(work, index_path)
    token_file = _write_token_file(tmp_path / "secrets" / "tokens.json")
    adapter_config = tmp_path / "adapter-config.json"
    adapter_config = _write_adapter_config(
        tmp_path,
        core_config=core_config,
        token_file=token_file,
    )
    if adapter_overrides:
        payload = json.loads(adapter_config.read_text(encoding="utf-8"))
        payload.update(adapter_overrides)
        adapter_config.write_text(json.dumps(payload), encoding="utf-8")
        adapter_config.chmod(0o600)
    return AdapterRuntime.load(
        adapter_config, clock=lambda: FIXED_NOW
    )


def _tool(server, name: str):
    return server._tool_manager._tools[name].fn


def test_adapter_config_rejects_non_loopback_and_missing_auth(
    tmp_path: Path,
) -> None:
    token_file = _write_token_file(tmp_path / "tokens.json")
    core_config = tmp_path / "core.json"
    core_config.write_text("{}", encoding="utf-8")
    for address in ("0.0.0.0", "::", "192.0.2.20", "localhost"):
        config_path = _write_adapter_config(
            tmp_path,
            core_config=core_config,
            token_file=token_file,
            bind_address=address,
        )
        with pytest.raises(ConfigError) as excinfo:
            adapter_config_module.load_adapter_config(config_path)
        assert excinfo.value.reason == "LOOPBACK_ONLY"

    bad_mode = _write_adapter_config(
        tmp_path,
        core_config=core_config,
        token_file=token_file,
        transport={"mode": "non-loopback", "bind_address": "127.0.0.1", "port": 8787},
    )
    with pytest.raises(ConfigError) as excinfo:
        adapter_config_module.load_adapter_config(bad_mode)
    assert excinfo.value.reason == "LOOPBACK_REQUIRED"

    missing_auth = _write_adapter_config(
        tmp_path, core_config=core_config, token_file=token_file
    )
    payload = json.loads(missing_auth.read_text(encoding="utf-8"))
    del payload["auth"]
    missing_auth.write_text(json.dumps(payload), encoding="utf-8")
    missing_auth.chmod(0o600)
    with pytest.raises(ConfigError) as excinfo:
        adapter_config_module.load_adapter_config(missing_auth)
    assert excinfo.value.reason == "AUTH_TOKEN_FILE_REQUIRED"

    content_audit = _write_adapter_config(
        tmp_path,
        core_config=core_config,
        token_file=token_file,
        audit={"path": str(tmp_path / "audit.jsonl"), "content": True},
    )
    with pytest.raises(ConfigError) as excinfo:
        adapter_config_module.load_adapter_config(content_audit)
    assert excinfo.value.reason == "AUDIT_CONTENT_FORBIDDEN"

    repo_root = Path(__file__).resolve().parents[2]
    example = repo_root / "examples" / "homelab" / "mcp_adapter" / "adapter-config.example.json"
    loaded = adapter_config_module.load_adapter_config(example)
    assert loaded.transport.mode == "loopback"
    assert loaded.transport.bind_address == "127.0.0.1"
    assert loaded.audit.content is False
    text = example.read_text(encoding="utf-8")
    assert "0.0.0.0" not in text


def test_adapter_surface_and_disposition_match_committed_table(
    repo_root: Path,
) -> None:
    disposition = json.loads(
        (
            repo_root
            / "examples"
            / "homelab"
            / "golden"
            / "tool-disposition-v1.json"
        ).read_text(encoding="utf-8")
    )
    rows = {row["tool"]: row for row in disposition["rows"]}
    adapter_rows = {row["tool"]: row for row in DISPOSITION_ROWS}
    assert set(adapter_rows) == set(rows)
    assert len(adapter_rows) == 16
    assert set(INCUMBENT_TOOL_NAMES) == {
        "search_homelab_kb",
        "get_homelab_doc",
        "kb_index_stats",
        "session_inventory",
        "search_personal_corpus",
        "get_openrouter_balance",
        "get_openrouter_usage",
    }
    assert set(CORE_TOOL_NAMES) == set(disposition["core"]["tools"])
    assert len(CORE_TOOL_NAMES) == 9
    for name, golden_row in rows.items():
        adapter_row = adapter_rows[name]
        for key in ("surface", "disposition", "target", "owner", "operator_accepted"):
            assert adapter_row[key] == golden_row[key], (name, key)
        assert adapter_row["operator_accepted"] is False

    served = served_tool_names()
    assert served == tuple(CORE_TOOL_NAMES) + (
        "search_homelab_kb",
        "get_homelab_doc",
        "kb_index_stats",
    )
    for retired in (
        "session_inventory",
        "search_personal_corpus",
        "get_openrouter_balance",
        "get_openrouter_usage",
    ):
        assert retired not in served
    surface = adapter_surface()
    assert surface["aliases"] == {
        "search_homelab_kb": "search_context",
        "get_homelab_doc": "kb_get_page",
        "kb_index_stats": "context_health_v1",
    }
    assert surface["moved_tools"] == {
        "get_openrouter_balance": "WP-I",
        "get_openrouter_usage": "WP-I",
    }
    assert all(row["operator_accepted"] is False for row in surface["rows"])


def test_sqlite_and_postgres_backend_reader_injection(tmp_path: Path, profile) -> None:
    runtime = _sqlite_runtime(tmp_path, profile)
    try:
        reader = runtime.service.reader()
        assert isinstance(reader, SQLiteIndexReader)
        assert runtime.service.reader() is reader
        assert str(runtime.service.config.index.backend) == "sqlite"
    finally:
        runtime.close()
    with pytest.raises(Exception):
        runtime.service.reader()

    work = tmp_path / "postgres"
    for name in ("kb", "git", "workstreams"):
        (work / name).mkdir(parents=True)
    core_payload = {
        "config_version": "1.0.0",
        "silo": "silo-a",
        "index": {
            "backend": "postgres",
            "backend_options": {
                "schema": "public",
                "dsn": "postgresql://example.invalid/unified_context",
            },
            "path": generation_locator("gen-1"),
        },
        "sources": [
            {"id": "kb-main", "kind": "kb", "root": "kb"},
            {"id": "git-main", "kind": "git", "root": "git"},
            {
                "id": "workstreams-main",
                "kind": "workstream",
                "root": "workstreams",
            },
        ],
        "policy_scopes": {"default": {"builtin": "generic-v1"}},
        "default_policy_ref": "default",
    }
    core_config = work / "config.json"
    core_config.write_text(json.dumps(core_payload), encoding="utf-8")
    token_file = _write_token_file(tmp_path / "postgres-tokens.json")
    adapter_config = _write_adapter_config(
        tmp_path,
        core_config=core_config,
        token_file=token_file,
        backend_registry="builtin:postgres",
    )
    loaded = adapter_config_module.load_adapter_config(adapter_config)
    from unified_context_core.storage import postgres as postgres_module

    def _no_connect(_dsn):
        raise AssertionError("postgres reader was opened during dispatch")

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(postgres_module, "DBAPIClient", _no_connect)
    monkeypatch.setattr(
        PostgresIndexReader,
        "refresh_active_generation",
        lambda self: "gen-1",
    )
    service = create_adapter_service(loaded)
    try:
        reader = service.reader()
        assert isinstance(reader, PostgresIndexReader)
        assert service.reader() is reader
    finally:
        service.close()
        monkeypatch.undo()


def test_adapter_server_lists_all_core_tools_and_aliases_and_gates_sessions(
    tmp_path: Path, profile
) -> None:
    runtime = _sqlite_runtime(tmp_path, profile)
    try:
        server = build_adapter_server(runtime)
        listed = asyncio.run(server.list_tools())
        names = tuple(tool.name for tool in listed)
        assert names == served_tool_names()
        assert set(CORE_TOOL_NAMES) <= set(names)
        assert {"search_homelab_kb", "get_homelab_doc", "kb_index_stats"} <= set(names)
        for name in (
            "session_inventory",
            "search_personal_corpus",
            "get_openrouter_balance",
            "get_openrouter_usage",
        ):
            assert name not in names
        for tool in listed:
            assert tool.description
            assert len(tool.description) <= 1200

        dossier = _tool(server, "search_context")("retrieval", 5)
        assert isinstance(dossier, str) and not dossier.startswith("Error:")
        structured = _tool(server, "context_search_v1")("retrieval", 5)
        assert structured["ok"] is True
        assert structured["data"]["hits"]

        page = _tool(server, "kb_get_page")("notes/alpha.md")
        assert "Synthetic Retrieval Guide" in page
        doc = _tool(server, "context_get_document_v1")(
            "ucdoc:v1:silo-a:kb:kb-main:notes%2Falpha.md"
        )
        assert doc["ok"] is True
        assert doc["data"]["document"]["display_path"].endswith("notes/alpha.md")

        compat_dossier = _tool(server, "search_homelab_kb")("retrieval", limit=3)
        assert isinstance(compat_dossier, str)
        assert not compat_dossier.startswith("Error:")
        compat_doc = _tool(server, "get_homelab_doc")("notes/alpha.md")
        assert "Synthetic Retrieval Guide" in compat_doc

        stats = json.loads(_tool(server, "kb_index_stats")())
        assert set(stats) >= {
            "ok",
            "build_id",
            "counts",
            "last_success",
            "git_lag",
            "freshness",
            "warnings",
            "error",
        }
        assert stats["build_id"] == "golden-build"
        assert stats["counts"]["documents"] is not None
        assert stats["counts"]["chunks"] is not None
        assert "sources" in stats["counts"]
        assert "status" in stats["git_lag"]
        assert "max_lag_commits" in stats["git_lag"]
        assert "sources" in stats["git_lag"]

        assert _tool(server, "session_get")("session-1").startswith(
            "Error: CAPABILITY_DISABLED"
        )
        disabled = _tool(server, "context_get_session_v1")("silo-a", "session-1")
        assert disabled["ok"] is False
        assert disabled["error"]["code"] == "CAPABILITY_DISABLED"

        capabilities = _tool(server, "context_capabilities_v1")()
        assert capabilities["ok"] is True
        assert capabilities["data"]["tools"]["legacy"] == [
            "search_context",
            "kb_get_page",
            "workstream_get",
            "session_get",
        ]
        health = _tool(server, "context_health_v1")()
        assert health["data"]["index"]["build_id"] == "golden-build"

        audit_path = tmp_path / "audit" / "uc-mcp-audit.jsonl"
        lines = [
            json.loads(line)
            for line in audit_path.read_text(encoding="utf-8").splitlines()
        ]
        assert lines
        tool_names = {line["tool"] for line in lines}
        assert "search_context" in tool_names
        assert "kb_index_stats" in tool_names
        assert "context_get_session_v1" in tool_names
        for line in lines:
            assert "query" not in line
            assert "body" not in line
            assert VALID_TOKEN not in json.dumps(line)
            assert "retrieval" not in json.dumps(line)
    finally:
        runtime.close()


def test_session_inventory_alias_requires_explicit_post_wp_h_flag(
    tmp_path: Path, profile
) -> None:
    runtime = _sqlite_runtime(
        tmp_path,
        profile,
        adapter_overrides={
            "tools": {
                "aliases": True,
                "enable_session_inventory_alias": True,
            }
        },
    )
    try:
        server = build_adapter_server(runtime)
        names = tuple(
            tool.name for tool in asyncio.run(server.list_tools())
        )
        assert "session_inventory" in names
        assert names == served_tool_names(enable_session_inventory=True)
        result = _tool(server, "session_inventory")()
        assert result.startswith("Error: CAPABILITY_DISABLED")
    finally:
        runtime.close()


def test_serve_adapter_binds_loopback_only_and_check_config(
    tmp_path: Path, profile, capsys
) -> None:
    runtime = _sqlite_runtime(tmp_path, profile)
    calls: list[dict[str, object]] = []

    def capture(app, **kwargs):
        calls.append({"app": app, **kwargs})

    serve_adapter(runtime, runner=capture)
    assert len(calls) == 1
    assert calls[0]["host"] == "127.0.0.1"
    assert calls[0]["port"] == 8787
    assert calls[0]["host"] != "0.0.0.0"
    assert hasattr(calls[0]["app"], "authenticator")

    # main --check-config is content-safe and never prints a token.
    original = tmp_path / "adapter.json"
    assert original.is_file()
    exit_code = main(["--config", str(original), "--check-config"])
    assert exit_code == 0
    output = json.loads(capsys.readouterr().out)
    assert output["ok"] is True
    assert output["config"]["transport"]["bind_address"] == "127.0.0.1"
    assert output["config"]["transport"]["loopback_only"] is True
    assert "0.0.0.0" not in json.dumps(output)
    assert VALID_TOKEN not in json.dumps(output)
    assert set(output["tools"]["core_tools"]) == set(CORE_TOOL_NAMES)
    assert set(output["tools"]["served_tools"]) == set(served_tool_names())
    assert VALID_TOKEN not in json.dumps(output)


def test_unit_and_client_config_proposal_templates(repo_root: Path) -> None:
    base = repo_root / "examples" / "homelab" / "mcp_adapter"
    unit = (base / "uc-mcp.service").read_text(encoding="utf-8")
    assert "ExecStart=@UC_PYTHON@ -m unified_context_core.adapter --config @UC_ADAPTER_CONFIG@" in unit
    assert "WantedBy=default.target" in unit
    assert "0.0.0.0" not in unit
    assert "NoNewPrivileges=true" in unit
    assert "UMask=0077" in unit

    hermes = (base / "hermes-mcp.proposed.yaml").read_text(encoding="utf-8")
    assert "http://127.0.0.1:8787/mcp" in hermes
    assert "REDACTED" in hermes
    for tool in (
        "search_homelab_kb",
        "get_homelab_doc",
        "kb_index_stats",
        "context_search_v1",
        "context_get_document_v1",
    ):
        assert tool in hermes
    cursor = json.loads(
        (base / "cursor-mcp.proposed.json").read_text(encoding="utf-8")
    )
    server = cursor["mcpServers"]["homelab-kb"]
    assert server["url"] == "http://127.0.0.1:8787/mcp"
    assert server["headers"]["Authorization"].startswith("Bearer REPLACE_")
    token_template = json.loads(
        (base / "tokens.example.json").read_text(encoding="utf-8")
    )
    assert all(
        entry["token"].startswith("REPLACE_")
        for entry in token_template["tokens"]
    )
    assert "0.0.0.0" not in json.dumps(cursor)


def test_sqlite_adapter_concurrent_calls_and_foreign_thread_holder(
    tmp_path: Path, profile
) -> None:
    runtime = _sqlite_runtime(tmp_path, profile)
    try:
        server = build_adapter_server(runtime)
        search = _tool(server, "search_context")

        ready = threading.Event()
        release = threading.Event()
        holder: dict[str, object] = {}

        def hold_connection() -> None:
            reader = runtime.service.reader()
            holder["build_id"] = reader.metadata().index_build_id
            holder["thread"] = threading.get_ident()
            ready.set()
            try:
                release.wait(5)
            finally:
                runtime.service.release_call_reader()

        holder_thread = threading.Thread(target=hold_connection, daemon=True)
        holder_thread.start()
        assert ready.wait(5)

        barrier = threading.Barrier(8)
        results: list[object] = []
        lock = threading.Lock()

        def call_search() -> None:
            barrier.wait()
            result = search("retrieval", 5)
            with lock:
                results.append(result)

        callers = [
            threading.Thread(target=call_search, daemon=True)
            for _ in range(8)
        ]
        for thread in callers:
            thread.start()
        for thread in callers:
            thread.join(10)
            assert not thread.is_alive()

        release.set()
        holder_thread.join(5)
        assert holder["build_id"] == "golden-build"
        assert len(results) == 8
        assert all(
            isinstance(result, str) and not result.startswith("Error:")
            for result in results
        )
        structured = _tool(server, "context_search_v1")("retrieval", 5)
        assert structured["ok"] is True
        # Worker-thread readers are closed when each tool call returns.
        assert runtime.service._sqlite_readers == set()
    finally:
        runtime.close()


def test_sqlite_adapter_reader_refreshes_after_atomic_replacement(
    tmp_path: Path, profile
) -> None:
    runtime = _sqlite_runtime(tmp_path, profile)
    try:
        server = build_adapter_server(runtime)
        stats = _tool(server, "kb_index_stats")
        assert json.loads(stats())["build_id"] == "golden-build"

        cached = runtime.service.reader()
        assert cached.metadata().index_build_id == "golden-build"
        index_path = Path(runtime.service.config.index.path)
        replacement = tmp_path / "replacement.sqlite"
        shutil.copyfile(index_path, replacement)
        connection = sqlite3.connect(str(replacement))
        try:
            row = connection.execute(
                "SELECT value FROM index_meta WHERE key='metadata_json'"
            ).fetchone()
            metadata = json.loads(row[0])
            metadata["index_build_id"] = "rebuilt-build-2"
            connection.execute(
                "UPDATE index_meta SET value=? WHERE key='metadata_json'",
                (json.dumps(metadata),),
            )
            connection.commit()
        finally:
            connection.close()
        os.replace(replacement, index_path)

        # Existing reader detects the new inode and clears generation caches.
        assert cached.metadata().index_build_id == "rebuilt-build-2"
        assert json.loads(stats())["build_id"] == "rebuilt-build-2"
        health = _tool(server, "context_health_v1")()
        assert health["data"]["index"]["build_id"] == "rebuilt-build-2"
        dossier = _tool(server, "search_context")("retrieval", 5)
        assert isinstance(dossier, str) and not dossier.startswith("Error:")
    finally:
        runtime.close()


def test_sqlite_schema_version_does_not_mask_programming_error() -> None:
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute(
            "CREATE TABLE index_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO index_meta VALUES ('schema_version', '3.1.0')"
        )
        outcome: dict[str, object] = {}

        def foreign_thread() -> None:
            try:
                outcome["value"] = _schema_version(connection)
            except BaseException as exc:  # noqa: BLE001 - asserted below
                outcome["error"] = exc

        thread = threading.Thread(target=foreign_thread)
        thread.start()
        thread.join(5)
        assert isinstance(outcome.get("error"), sqlite3.ProgrammingError)
        assert "value" not in outcome
    finally:
        connection.close()


def test_adapter_search_surfaces_accept_verbosity_and_omit_bodies(
    tmp_path: Path, profile
) -> None:
    runtime = _sqlite_runtime(tmp_path, profile)
    try:
        server = build_adapter_server(runtime)
        compat_default = _tool(server, "search_homelab_kb")("synthetic")
        assert isinstance(compat_default, str)
        assert not compat_default.startswith("Error:")
        assert "Hits:" in compat_default
        assert "URI: ucdoc:" in compat_default
        assert "Presentation:" not in compat_default  # 4 of 4 fits default
        compat_minimal = _tool(server, "search_homelab_kb")(
            "synthetic", verbosity=0
        )
        assert "Hits: 1" in compat_minimal
        assert "verbosity 0" in compat_minimal

        legacy = _tool(server, "search_context")("synthetic", 10, 1)
        assert "Hits:" in legacy and "verbosity 1" in legacy

        structured = _tool(server, "context_search_v1")(
            "synthetic", 10, None, True, None, 5
        )
        assert structured["ok"] is True
        data = structured["data"]
        assert "results" not in data
        assert data["presentation"]["verbosity"] == 5
        assert all("body" not in hit for hit in data["hits"])
        assert all(hit["excerpt"] and len(hit["excerpt"]) <= 400 for hit in data["hits"])

        invalid = _tool(server, "search_homelab_kb")(
            "synthetic", verbosity=9
        )
        assert invalid.startswith("Error: verbosity must be an integer")
        invalid_structured = _tool(server, "context_search_v1")(
            "synthetic", verbosity=9
        )
        assert invalid_structured["ok"] is False
        assert invalid_structured["error"]["code"] == "INVALID_ARGUMENT"
    finally:
        runtime.close()


def test_check_config_example_fails_closed_until_operator_token_exists(
    repo_root: Path, capsys
) -> None:
    example = (
        repo_root
        / "examples"
        / "homelab"
        / "mcp_adapter"
        / "adapter-config.example.json"
    )
    exit_code = main(["--config", str(example), "--check-config"])
    assert exit_code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    error = json.loads(captured.err)
    assert error["ok"] is False
    assert error["error"]["reason"] == "TOKEN_FILE_UNAVAILABLE"
    docs = (repo_root / "docs" / "MCP-ADAPTER.md").read_text(encoding="utf-8")
    assert "TOKEN_FILE_UNAVAILABLE" in docs
    assert "--config examples/homelab/mcp_adapter/adapter-config.example.json" not in docs
