"""MCP production-wiring lifecycle tests for the builtin:postgres backend."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from unified_context_core._version import (
    BACKEND_CONTRACT_VERSION,
    CORE_VERSION,
    IDENTITY_MAP_VERSION,
    STORAGE_SCHEMA_VERSION,
)
from unified_context_core.conformance.runner import load_profile
from unified_context_core.mcp import tools
from unified_context_core.models import (
    CoreConfig,
    IndexConfig,
    IndexMetadata,
    PolicyConfig,
    PrunePlan,
    RetrievalLegState,
    SessionConfig,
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


def _postgres_service(
    tmp_path: Path,
    path: Path | None = None,
    tombstones_path: Path | None = None,
) -> SimpleNamespace:
    config = CoreConfig(
        config_version="1.0.0",
        silo="silo-a",
        index=IndexConfig(
            path=Path(path or generation_locator("gen-1")),
            backend="postgres",
            backend_options={
                "schema": "public",
                "dsn": "postgresql://example.invalid/unified_context",
            },
        ),
        sources=(SourceConfig(id="kb-main", kind="kb", root=tmp_path / "kb"),),
        policy_scopes={"default": PolicyConfig(builtin="generic-v1")},
        default_policy_ref="default",
        sessions=SessionConfig(tombstones_path=tombstones_path),
    )
    return SimpleNamespace(
        core=SimpleNamespace(config=config),
        policy=load_profile("generic-v1").policy,
    )


def _metadata_payload(build_id: str) -> dict[str, object]:
    metadata = IndexMetadata(
        index_build_id=build_id,
        built_at="2026-01-01T00:00:00+00:00",
        core_version=CORE_VERSION,
        contract_version = BACKEND_CONTRACT_VERSION,
        storage_schema_version = STORAGE_SCHEMA_VERSION,
        backend_id="postgres",
        config_fingerprint="a" * 64,
        policy_fingerprint="b" * 64,
        source_states=(),
        document_count=0,
        session_turn_count=0,
        redaction_count=0,
        identity_map_version = IDENTITY_MAP_VERSION,
        retrieval_legs=RetrievalLegState(),
        reduction_policy_fingerprint=None,
        embedder_bindings=(),
        build_modes={},
        prune_plan=PrunePlan(
            build_id=build_id,
            additions=0,
            updates=0,
            absence_candidates=0,
            absence_candidate_uris=(),
            explicit_deletions=0,
            explicit_deletion_uris=(),
            carry_forward=0,
            content_fingerprint="c" * 64,
            coverage_fingerprint="d" * 64,
            content_coverage_fingerprint="e" * 64,
        ),
        content_fingerprint="c" * 64,
        coverage_fingerprint="d" * 64,
        content_coverage_fingerprint="e" * 64,
        publishable=True,
        degraded=False,
    )
    return metadata.to_dict()


def _generation_row(build_id: str) -> dict[str, object]:
    return {
        "generation_id": build_id,
        "schema_version": "3.1.0",
        "state": "ACTIVE",
        "built_at": "2026-01-01T00:00:00+00:00",
        "created_at": "2026-01-01T00:00:00+00:00",
        "metadata_json": _metadata_payload(build_id),
        "chunker_version": "chunker-v1",
        "tokenizer_id": "core-lexemes-v1",
        "document_count": 0,
        "chunk_count": 0,
        "session_turn_count": 0,
        "content_fingerprint": "c" * 64,
        "coverage_fingerprint": "d" * 64,
        "content_coverage_fingerprint": "e" * 64,
        "db_sha256": "f" * 64,
        "hnsw_index_name": None,
        "documents": [],
        "aliases": [],
        "identifiers": [],
        "chunks": [],
        "turns": [],
        "sessions": [],
        "session_states": [],
        "conflicts": [],
        "source_states": [],
        "identity": [],
        "tombstones": [],
        "hnsw_indexes": [],
    }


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


def test_mcp_postgres_reader_refreshes_after_active_generation_flip(
    monkeypatch, tmp_path: Path
) -> None:
    shared = MemoryPostgresClient()
    shared.generations["gen-a"] = _generation_row("gen-a")
    shared.generations["gen-b"] = _generation_row("gen-b")
    shared.activation = {
        "id": 1,
        "active_build_id": "gen-a",
        "previous_build_id": None,
        "updated_at": "2026-01-01T00:00:00+00:00",
        "pointer_json": {},
    }
    opened: list[_CountingConnection] = []

    def _connect(dsn: str) -> _CountingConnection:
        connection = _CountingConnection(shared)
        opened.append(connection)
        return connection

    monkeypatch.setattr(postgres_module, "DBAPIClient", _connect)
    service = _postgres_service(tmp_path, path=tmp_path / "postgres-index.locator")

    first = tools.context_health_v1(service)
    assert first["freshness"]["index_build_id"] == "gen-a"
    reader = tools._reader(service)
    assert reader.generation_id() == "gen-a"
    assert reader.metadata().index_build_id == "gen-a"

    shared.activation["active_build_id"] = "gen-b"

    second = tools.context_health_v1(service)
    assert second["freshness"]["index_build_id"] == "gen-b"
    assert tools._reader(service) is reader
    assert reader.generation_id() == "gen-b"
    assert reader.metadata().index_build_id == "gen-b"
    assert len(opened) == 1
    assert opened[0].closed is False

    tools.close_reader(service)
    assert opened[0].closed is True


def test_postgres_reader_clears_generation_tombstones_and_metadata_on_flip(
    tmp_path: Path,
) -> None:
    shared = MemoryPostgresClient()
    gen_a = _generation_row("gen-a")
    gen_a["tombstones"] = [
        {
            "generation_id": "gen-a",
            "silo": "silo-a",
            "session_id": "session-a",
            "recorded_at": "2026-01-01T00:00:00+00:00",
        }
    ]
    gen_b = _generation_row("gen-b")
    gen_b["tombstones"] = [
        {
            "generation_id": "gen-b",
            "silo": "silo-a",
            "session_id": "session-b",
            "recorded_at": "2026-01-01T00:00:00+00:00",
        }
    ]
    shared.generations["gen-a"] = gen_a
    shared.generations["gen-b"] = gen_b
    shared.activation = {
        "id": 1,
        "active_build_id": "gen-a",
        "previous_build_id": None,
        "updated_at": "2026-01-01T00:00:00+00:00",
        "pointer_json": {},
    }
    reader = PostgresIndexReader(
        tmp_path / "postgres-index.locator",
        config=_postgres_service(tmp_path).core.config,
        client=shared,
        tombstones=None,
    )
    assert reader.metadata().index_build_id == "gen-a"
    assert reader._tombstones() == frozenset({("silo-a", "session-a")})

    shared.activation["active_build_id"] = "gen-b"
    assert reader.refresh_active_generation() == "gen-b"
    assert reader.metadata().index_build_id == "gen-b"
    assert reader._tombstones() == frozenset({("silo-a", "session-b")})
    reader.close()


def test_mcp_postgres_reader_refreshes_tombstone_store(
    monkeypatch, tmp_path: Path
) -> None:
    shared = MemoryPostgresClient()
    shared.generations["gen-a"] = _generation_row("gen-a")
    shared.activation = {
        "id": 1,
        "active_build_id": "gen-a",
        "previous_build_id": None,
        "updated_at": "2026-01-01T00:00:00+00:00",
        "pointer_json": {},
    }
    monkeypatch.setattr(
        postgres_module,
        "DBAPIClient",
        lambda dsn: _CountingConnection(shared),
    )
    tombstone_path = tmp_path / "tombstones.json"
    service = _postgres_service(
        tmp_path,
        path=tmp_path / "postgres-index.locator",
        tombstones_path=tombstone_path,
    )

    first = tools._reader(service)
    assert not first.tombstones.contains("silo-a", "session-a")
    tombstone_path.write_text(
        '{"schema_version": "1.0.0", "updated_at": "2026-01-01T00:00:00+00:00",'
        ' "tombstones": [{"silo": "silo-a", "session_id": "session-a",'
        ' "deleted_at": "2026-01-01T00:00:00+00:00",'
        ' "reason_fingerprint": "' + ("a" * 64) + '"}]}'
    )
    tombstone_path.chmod(0o600)

    second = tools._reader(service)
    assert second is first
    assert second.tombstones.contains("silo-a", "session-a")
    tools.close_reader(service)
