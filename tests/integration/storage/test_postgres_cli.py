"""CLI production-wiring tests for the builtin:postgres backend (offline)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from unified_context_core import cli
from unified_context_core.conformance.fixtures.generator import write_synthetic_corpus
from unified_context_core.errors import CoreError, ErrorCode
from unified_context_core.storage import postgres as postgres_module
from unified_context_core.storage.postgres_memory import MemoryPostgresClient


class _FakeConnection:
    """Independent connection facade over shared offline Postgres state."""

    def __init__(self, shared: MemoryPostgresClient) -> None:
        self._shared = shared
        self._closed = False

    def _ensure(self) -> MemoryPostgresClient:
        if self._closed:
            raise CoreError(
                ErrorCode.INDEX_UNAVAILABLE,
                "postgres client is closed",
                field_name="index",
                reason="CLIENT_CLOSED",
            )
        return self._shared

    def execute(self, sql: str, params=()) -> None:
        self._ensure().execute(sql, params)

    def fetchall(self, sql: str, params=()):
        return self._ensure().fetchall(sql, params)

    def fetchone(self, sql: str, params=()):
        return self._ensure().fetchone(sql, params)

    def begin(self) -> None:
        self._ensure().begin()

    def commit(self) -> None:
        self._ensure().commit()

    def rollback(self) -> None:
        self._ensure().rollback()

    def begin_read_snapshot(self) -> None:
        self._ensure().begin_read_snapshot()

    def close(self) -> None:
        self._closed = True


def _write_config(tmp_path: Path, work: Path, corpus: Path) -> Path:
    config = {
        "config_version": "1.0.0",
        "silo": "silo-a",
        "index": {
            "path": str(work / "postgres-index.locator"),
            "expected_schema_major": 3,
            "busy_timeout_ms": 5000,
            "retain_previous": 1,
            "backend": "postgres",
            "backend_options": {
                "schema": "public",
                "embedding_dimensions": 8,
                "dsn": "postgresql://example.invalid/unified_context",
            },
        },
        "sources": [
            {
                "id": "kb-main",
                "kind": "kb",
                "root": str(corpus / "kb"),
                "enabled": True,
                "required": True,
                "connector": "builtin",
                "options": {},
            }
        ],
        "policy_scopes": {
            "default": {
                "builtin": "generic-v1",
                "fail_closed": True,
                "retrieval_legs": {
                    "required": ["lexical"],
                    "optional": [],
                },
            }
        },
        "default_policy_ref": "default",
        "limits": {"default_limit": 10, "max_limit": 50},
        "sessions": {"enabled": False},
        "runtime": {
            "read_only": False,
            "allow_source_sync": False,
            "log_content": False,
            "transport": {"mode": "stdio"},
        },
        "reduction": {
            "enabled": False,
            "dry_run": True,
            "max_reason_samples": 0,
        },
    }
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config, sort_keys=True) + "\n")
    return path


def _run(capsys, argv: list[str], emitted: list) -> tuple[int, dict]:
    code = cli.main(argv)
    capsys.readouterr()
    payload = emitted[-1] if emitted else {}
    return code, payload


def test_cli_postgres_build_validate_activate_rollback_search_and_prune(
    monkeypatch, capsys, tmp_path: Path
) -> None:
    corpus = tmp_path / "corpus"
    write_synthetic_corpus(corpus)
    work = tmp_path / "work"
    work.mkdir()
    config_path = _write_config(tmp_path, work, corpus)
    shared = MemoryPostgresClient()
    monkeypatch.setattr(
        postgres_module, "DBAPIClient", lambda dsn: _FakeConnection(shared)
    )
    emitted: list = []
    monkeypatch.setattr(
        cli, "_emit", lambda payload, stream=None: emitted.append(payload)
    )

    def run(*args: str) -> tuple[int, dict]:
        return _run(
            capsys,
            ["--backend-registry", "builtin:postgres", *args],
            emitted,
        )

    code, receipt = run(
        "index",
        "build",
        "--config",
        str(config_path),
        "--work-dir",
        str(work),
        "--json",
    )
    assert code == 0, receipt
    build_id = receipt["build_id"]
    assert receipt["index_path"] == f"postgres:generation/{build_id}"
    assert receipt["db_sha256"]
    assert build_id in shared.generations
    assert len(shared.generations[build_id]["documents"]) >= 1
    assert not (work / "context_index.db").exists()
    manifest_path = work / "generations" / build_id / "build-manifest.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text())
    assert manifest["db_sha256"] == receipt["db_sha256"]

    code, report = run(
        "index",
        "validate",
        "--config",
        str(config_path),
        "--work-dir",
        str(work),
        "--build-id",
        build_id,
        "--json",
    )
    assert code == 0, report
    assert report["valid"] is True
    assert report["checks"]["manifest_hash"] is True
    assert report["checks"]["db_hash_matches"] is True

    code, activated = run(
        "index",
        "activate",
        "--config",
        str(config_path),
        "--work-dir",
        str(work),
        "--build-id",
        build_id,
        "--json",
    )
    assert code == 0, activated
    assert activated["status"] == "ACTIVATED"
    assert shared.activation["active_build_id"] == build_id

    code, active_report = run(
        "index",
        "validate",
        "--config",
        str(config_path),
        "--active",
        "--json",
    )
    assert code == 0, active_report
    assert active_report["valid"] is True

    code, search = run(
        "search",
        "--config",
        str(config_path),
        "--query",
        "Synthetic Retrieval",
        "--limit",
        "5",
        "--json",
    )
    assert code == 0, search
    assert search["ok"] is True

    code, second = run(
        "index",
        "build",
        "--config",
        str(config_path),
        "--work-dir",
        str(work),
        "--json",
    )
    assert code == 0, second
    second_id = second["build_id"]
    code, second_activated = run(
        "index",
        "activate",
        "--config",
        str(config_path),
        "--work-dir",
        str(work),
        "--build-id",
        second_id,
        "--json",
    )
    assert code == 0, second_activated
    assert second_activated["status"] == "ACTIVATED"

    code, rolled = run(
        "index",
        "rollback",
        "--config",
        str(config_path),
        "--work-dir",
        str(work),
        "--build-id",
        build_id,
        "--json",
    )
    assert code == 0, rolled
    assert rolled["status"] == "ROLLED_BACK"
    assert shared.activation["active_build_id"] == build_id

    # Remove one source document so the next build carries a prune plan.
    kb_docs = sorted((corpus / "kb").rglob("*.md"))
    kb_docs[0].unlink()
    code, prune_source = run(
        "index",
        "build",
        "--config",
        str(config_path),
        "--work-dir",
        str(work),
        "--json",
    )
    assert code == 0, prune_source
    prune_id = prune_source["build_id"]
    code, blocked = run(
        "index",
        "prune",
        "--config",
        str(config_path),
        "--work-dir",
        str(work),
        "--build-id",
        prune_id,
        "--json",
    )
    assert code == 2
    assert blocked["error"]["code"] == "PRUNE_BLOCKED"
    assert blocked["error"]["details"]["reason"] == "BLOCKED_NO_RESTORE_RECEIPT"
    assert blocked["prune_outcome"]["status"] == "BLOCKED_NO_RESTORE_RECEIPT"


def test_cli_rejects_non_public_schema_for_postgres(
    monkeypatch, capsys, tmp_path: Path
) -> None:
    corpus = tmp_path / "corpus"
    write_synthetic_corpus(corpus)
    work = tmp_path / "work"
    work.mkdir()
    config_path = _write_config(tmp_path, work, corpus)
    raw = json.loads(config_path.read_text())
    raw["index"]["backend_options"]["schema"] = "unified_context"
    config_path.write_text(json.dumps(raw, sort_keys=True) + "\n")
    emitted: list = []
    monkeypatch.setattr(
        cli, "_emit", lambda payload, stream=None: emitted.append(payload)
    )
    code, payload = _run(
        capsys,
        [
            "--backend-registry",
            "builtin:postgres",
            "index",
            "build",
            "--config",
            str(config_path),
            "--work-dir",
            str(work),
            "--json",
        ],
        emitted,
    )
    assert code == 2
    assert payload["error"]["details"]["reason"] == "POSTGRES_SCHEMA_UNSUPPORTED"


def test_cli_serve_closes_reader_in_finally(monkeypatch, tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    write_synthetic_corpus(corpus)
    work = tmp_path / "work"
    work.mkdir()
    config_path = _write_config(tmp_path, work, corpus)
    shared = MemoryPostgresClient()
    opened: list[_FakeConnection] = []

    def _connect(dsn: str) -> _FakeConnection:
        connection = _FakeConnection(shared)
        opened.append(connection)
        return connection

    monkeypatch.setattr(postgres_module, "DBAPIClient", _connect)
    from unified_context_core.mcp import server as mcp_server
    from unified_context_core.mcp import tools

    captured: dict[str, object] = {}

    class _FailingServer:
        def __init__(self, service: object) -> None:
            self.service = service
            self.settings = SimpleNamespace(host=None)

        def run(self, transport: str = "stdio") -> None:
            reader = tools._reader(self.service)
            reader._get_client()  # opens the shared connection
            raise RuntimeError("serve failed")

    def _build(service: object, **kwargs: object) -> _FailingServer:
        captured["service"] = service
        return _FailingServer(service)

    monkeypatch.setattr(mcp_server, "build_server", _build)
    args = SimpleNamespace(
        config=str(config_path),
        json=False,
        backend_registry="builtin:postgres",
    )
    with pytest.raises(RuntimeError, match="serve failed"):
        cli._serve_command(args)
    assert opened and all(connection._closed for connection in opened)
    assert getattr(captured["service"], "_mcp_postgres_reader", None) is None
