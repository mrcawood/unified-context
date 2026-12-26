"""MCP production-wiring lifecycle tests for the builtin:postgres backend."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from unified_context_core.conformance.runner import load_profile
from unified_context_core.mcp import tools
from unified_context_core.models import (
    CoreConfig,
    IndexConfig,
    PolicyConfig,
    SourceConfig,
)
from unified_context_core.storage import postgres as postgres_module
from unified_context_core.storage.postgres import (
    PostgresIndexReader,
    generation_locator,
)
from unified_context_core.storage.postgres_memory import MemoryPostgresClient


class _CountingConnection:
    """Connection facade that records open/close lifecycle over shared state."""

    def __init__(self, shared: MemoryPostgresClient) -> None:
        self._shared = shared
        self.closed = False

    def execute(self, sql: str, params=()) -> None:
        self._shared.execute(sql, params)

    def fetchall(self, sql: str, params=()):
        return self._shared.fetchall(sql, params)

    def fetchone(self, sql: str, params=()):
        return self._shared.fetchone(sql, params)

    def begin(self) -> None:
        self._shared.begin()

    def commit(self) -> None:
        self._shared.commit()

    def rollback(self) -> None:
        self._shared.rollback()

    def begin_read_snapshot(self) -> None:
        self._shared.begin_read_snapshot()

    def close(self) -> None:
        self.closed = True


def _postgres_service(tmp_path: Path) -> SimpleNamespace:
    config = CoreConfig(
        config_version="1.0.0",
        silo="silo-a",
        index=IndexConfig(
            path=Path(generation_locator("gen-1")),
            backend="postgres",
            backend_options={
                "schema": "public",
                "dsn": "postgresql://example.invalid/unified_context",
            },
        ),
        sources=(SourceConfig(id="kb-main", kind="kb", root=tmp_path / "kb"),),
        policy_scopes={"default": PolicyConfig(builtin="generic-v1")},
        default_policy_ref="default",
    )
    return SimpleNamespace(
        core=SimpleNamespace(config=config),
        policy=load_profile("generic-v1").policy,
    )


def test_mcp_postgres_reader_dispatch_is_shared_and_closes(
    monkeypatch, tmp_path: Path
) -> None:
    shared = MemoryPostgresClient()
    opened: list[_CountingConnection] = []

    def _connect(dsn: str) -> _CountingConnection:
        assert "example.invalid" in dsn
        connection = _CountingConnection(shared)
        opened.append(connection)
        return connection

    monkeypatch.setattr(postgres_module, "DBAPIClient", _connect)
    service = _postgres_service(tmp_path)

    missing = tools.context_get_document_v1(
        service, "ucdoc:v1:silo-a:kb:kb-main:missing"
    )
    assert missing["ok"] is False
    assert len(opened) == 1
    reader = tools._reader(service)
    assert isinstance(reader, PostgresIndexReader)
    assert tools._reader(service) is reader

    tools.context_health_v1(service)
    tools.context_get_document_v1(
        service, "ucdoc:v1:silo-a:kb:kb-main:missing"
    )
    assert tools._reader(service) is reader
    assert len(opened) == 1
    assert opened[0].closed is False

    tools.close_reader(service)
    assert opened[0].closed is True
    assert getattr(service, "_mcp_postgres_reader", None) is None
    tools.close_reader(service)
    assert sum(1 for item in opened if item.closed) == 1

    # A fresh call after explicit close recreates a single new reader.
    tools.context_get_document_v1(
        service, "ucdoc:v1:silo-a:kb:kb-main:missing"
    )
    assert len(opened) == 2
    assert isinstance(tools._reader(service), PostgresIndexReader)
    tools.close_reader(service)
    assert all(item.closed for item in opened)
