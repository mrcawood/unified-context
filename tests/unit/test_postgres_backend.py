"""Postgres backend unit tests for row adaptation, lifecycle, and schema guards."""

from __future__ import annotations

import hashlib
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from unified_context_core.errors import ConfigError, CoreError, ErrorCode
from unified_context_core.models import (
    CoreConfig,
    IndexConfig,
    Identifier,
    PolicyConfig,
    SourceConfig,
)
from unified_context_core.retrieval.pgvector import (
    PgVectorProvider,
    vector_distance_query,
)
from unified_context_core.storage import postgres as postgres_module
from unified_context_core.storage.postgres import (
    DBAPIClient,
    PostgresBackend,
    PostgresIndexReader,
    generation_locator,
)
from unified_context_core.storage.postgres_memory import MemoryPostgresClient


def _config(tmp_path: Path, **options) -> CoreConfig:
    return CoreConfig(
        config_version="1.0.0",
        silo="silo-a",
        index=IndexConfig(
            path=tmp_path / "index.locator",
            backend="postgres",
            backend_options={"schema": "public", **options},
        ),
        sources=(SourceConfig(id="kb-main", kind="kb", root=tmp_path / "kb"),),
        policy_scopes={"default": PolicyConfig(builtin="generic-v1")},
        default_policy_ref="default",
    )


def test_reader_maps_psycopg_decoded_jsonb_rows(tmp_path: Path) -> None:
    reader = PostgresIndexReader(
        generation_locator("gen-1"),
        config=_config(tmp_path),
        client=MemoryPostgresClient(),
    )
    document_row = {
        "schema_version": "1.0.0",
        "uri": "ucdoc:v1:silo-a:kb:kb-main:doc-1",
        "silo": "silo-a",
        "source_kind": "kb",
        "source_instance": "kb-main",
        "native_id": "doc-1",
        "title": "Synthetic title",
        "body": "Synthetic body",
        "temporal": "living",
        "status": "active",
        "updated_at": None,
        "observed_at": "2026-01-01T00:00:00+00:00",
        "identifiers": [
            {"value": "SYN-001", "kind": "jira", "normalized_value": "SYN-001"}
        ],
        "display_path": "notes/doc.md",
        "legacy_aliases": ["legacy/path.md"],
        "metadata": {"collection_aliases": ["alias-1"]},
        "content_sha256": "a" * 64,
        "redaction_count": 0,
        "authority": {"authority_tier": "tier-1"},
        "epistemic": None,
        "reduction": None,
    }
    document = reader._document(document_row)
    assert document.uri == "ucdoc:v1:silo-a:kb:kb-main:doc-1"
    assert document.identifiers == (
        Identifier(value="SYN-001", kind="jira", normalized_value="SYN-001"),
    )
    assert document.legacy_aliases == ("legacy/path.md",)
    assert document.metadata == {"collection_aliases": ["alias-1"]}
    assert document.authority is not None
    turn_row = {
        "schema_version": "1.0.0",
        "uri": "ucturn:v1:silo-a:session-x:0",
        "session_uri": "ucsession:v1:silo-a:session-x",
        "silo": "silo-a",
        "session_id": "session-x",
        "turn_index": 0,
        "timestamp": None,
        "title": "Synthetic turn",
        "prompt": "prompt",
        "summary": "summary",
        "files": ["a.md"],
        "artifacts": [],
        "low_value": False,
        "interrupted": False,
        "identifiers": [],
        "legacy_aliases": [],
        "content_sha256": "b" * 64,
    }
    turn = reader._turn(turn_row)
    assert turn.files == ("a.md",)
    assert turn.legacy_aliases == ()
    reader.close()


def test_reader_all_chunks_definition_and_execution(tmp_path: Path) -> None:
    client = MemoryPostgresClient()
    client.generations["gen-1"] = {
        "generation_id": "gen-1",
        "schema_version": "3.1.0",
        "state": "READY",
        "built_at": "2026-01-01T00:00:00+00:00",
        "created_at": "2026-01-01T00:00:00+00:00",
        "metadata_json": {},
        "chunker_version": "chunker-v1",
        "tokenizer_id": "core-lexemes-v1",
        "document_count": 1,
        "chunk_count": 1,
        "session_turn_count": 0,
        "content_fingerprint": "a" * 64,
        "coverage_fingerprint": "b" * 64,
        "content_coverage_fingerprint": "c" * 64,
        "db_sha256": "d" * 64,
        "hnsw_index_name": None,
        "documents": [],
        "aliases": [],
        "identifiers": [],
        "chunks": [
            {
                "generation_id": "gen-1",
                "chunk_id": "ucdoc:v1:silo-a:kb:kb-main:doc-1#chunk-0",
                "document_uri": "ucdoc:v1:silo-a:kb:kb-main:doc-1",
                "ordinal": 0,
                "seq": 1,
                "text": "Synthetic chunk text",
                "heading": "Heading",
                "token_count": 3,
                "term_frequencies": {"synthetic": 1},
                "content_sha256": hashlib.sha256(
                    b"Synthetic chunk text"
                ).hexdigest(),
                "display_path": "notes/doc.md",
                "embedding": None,
            }
        ],
        "turns": [],
        "sessions": [],
        "session_states": [],
        "conflicts": [],
        "source_states": [],
        "identity": [],
        "tombstones": [],
        "hnsw_indexes": [],
    }
    reader = PostgresIndexReader(
        generation_locator("gen-1"),
        config=_config(tmp_path),
        client=client,
    )
    chunks = reader.all_chunks()
    assert len(chunks) == 1
    assert chunks[0].chunk_id.endswith("#chunk-0")
    assert chunks[0].content_sha256 == hashlib.sha256(
        b"Synthetic chunk text"
    ).hexdigest()
    reader.close()


def test_reader_closes_owned_client_and_rejects_reads_after_close(
    monkeypatch, tmp_path: Path
) -> None:
    fake = MemoryPostgresClient()
    created: list[object] = []

    def _fake_client_for(config: object, client: object) -> object:
        created.append(fake)
        return fake

    monkeypatch.setattr(postgres_module, "_client_for", _fake_client_for)
    reader = PostgresIndexReader(generation_locator("gen-1"), config=_config(tmp_path))
    with pytest.raises(CoreError) as excinfo:
        reader.metadata()
    assert excinfo.value.code == ErrorCode.INDEX_UNAVAILABLE
    assert created == [fake]
    reader.close()
    assert fake.closed is True
    reader.close()
    with pytest.raises(CoreError) as excinfo:
        reader.metadata()
    assert excinfo.value.reason == "CLIENT_CLOSED"
    with pytest.raises(CoreError) as excinfo:
        reader.all_documents()
    assert excinfo.value.reason == "CLIENT_CLOSED"


def test_backend_shares_one_client_and_closes_it(tmp_path: Path) -> None:
    fake = MemoryPostgresClient()
    backend = PostgresBackend(config=_config(tmp_path), client=fake)
    shared = backend._shared
    assert backend.reader._client is shared
    assert backend.writer._client is shared
    assert backend.admin._client is shared
    assert backend.activation.client is shared
    assert not hasattr(backend, "_connect_if_needed")
    backend.close()
    assert fake.closed is True
    with pytest.raises(CoreError) as excinfo:
        backend.reader.metadata()
    assert excinfo.value.reason == "CLIENT_CLOSED"


def test_non_public_schema_is_rejected_at_runtime_and_vector_sql(tmp_path: Path) -> None:
    config = _config(tmp_path, schema="unified_context")
    with pytest.raises(ConfigError) as excinfo:
        PostgresBackend(config=config)
    assert excinfo.value.reason == "POSTGRES_SCHEMA_UNSUPPORTED"
    with pytest.raises(ValueError):
        vector_distance_query(schema="unified_context")
    from unified_context_core.models import EmbedderBinding

    binding = EmbedderBinding(
        id="ollama",
        version="1.0.0",
        fingerprint="a" * 64,
        dimensions=4,
        normalization="l2",
    )
    with pytest.raises(ValueError):
        PgVectorProvider(
            MemoryPostgresClient(),
            generation_id="gen-1",
            binding=binding,
            schema="unified_context",
        )
    assert "FROM public.uc_chunk" in vector_distance_query()


class _FakePsycopgCursor:
    def __init__(self, connection: "_FakePsycopgConnection") -> None:
        self.connection = connection
        self.description = []

    def __enter__(self) -> "_FakePsycopgCursor":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str, params: object = ()) -> None:
        if sql.startswith("BEGIN TRANSACTION"):
            self.connection.begin_count += 1
            if self.connection.fail_begin:
                raise RuntimeError("begin failed")
        if self.connection.fail_next:
            self.connection.fail_next = False
            raise RuntimeError("current transaction is aborted")
        self.connection.statements.append((sql, tuple(params or ())))

    def fetchall(self) -> list[object]:
        return []


class _FakePsycopgConnection:
    def __init__(self) -> None:
        self.autocommit = True
        self.fail_next = False
        self.fail_begin = False
        self.rollback_calls = 0
        self.commit_calls = 0
        self.begin_count = 0
        self.closed = False
        self.statements: list[tuple[str, tuple[object, ...]]] = []

    def cursor(self) -> _FakePsycopgCursor:
        return _FakePsycopgCursor(self)

    def rollback(self) -> None:
        self.rollback_calls += 1

    def commit(self) -> None:
        self.commit_calls += 1

    def close(self) -> None:
        self.closed = True


def test_dbapi_client_rolls_back_failed_statement_and_resets_snapshot(
    monkeypatch,
) -> None:
    connection = _FakePsycopgConnection()
    monkeypatch.setitem(
        sys.modules,
        "psycopg",
        SimpleNamespace(connect=lambda dsn: connection),
    )
    client = DBAPIClient("postgresql://example.invalid/unified_context")
    client.begin_read_snapshot()
    assert connection.begin_count == 1
    assert client._snapshot_started is True

    connection.fail_next = True
    with pytest.raises(RuntimeError, match="aborted"):
        client.fetchall("/* uc:select_activation */ SELECT 1")
    assert connection.rollback_calls == 1
    assert client._snapshot_started is False
    assert client._lock.locked() is False

    # A fresh snapshot can start and queries work again after recovery.
    client.begin_read_snapshot()
    assert connection.begin_count == 2
    assert client.fetchall("/* uc:select_activation */ SELECT 1") == []
    client.end_read_snapshot()
    assert connection.rollback_calls == 2
    assert client._snapshot_started is False

    connection.fail_next = True
    with pytest.raises(RuntimeError):
        client.execute("/* uc:select_activation */ SELECT 1")
    assert connection.rollback_calls == 3
    client.close()
    assert connection.closed is True


def test_dbapi_client_ends_implicit_transaction_before_read_snapshot(
    monkeypatch,
) -> None:
    connection = _FakePsycopgConnection()
    monkeypatch.setitem(
        sys.modules,
        "psycopg",
        SimpleNamespace(connect=lambda dsn: connection),
    )
    client = DBAPIClient("postgresql://example.invalid/unified_context")
    assert client.fetchall("/* uc:pre_snapshot */ SELECT 1") == []
    assert client._transaction_active is True
    client.begin_read_snapshot()
    assert connection.rollback_calls == 1
    assert connection.begin_count == 1
    assert client._snapshot_started is True
    client.begin()
    assert connection.rollback_calls == 2
    assert client._snapshot_started is False
    client.close()


def test_reader_recovers_shared_client_after_failed_statement(tmp_path: Path) -> None:
    class _FailOnceClient(MemoryPostgresClient):
        def __init__(self) -> None:
            super().__init__()
            self.fail_next = True
            self.snapshot_begins = 0
            self.snapshot_ends = 0
            self.rollbacks = 0

        def begin_read_snapshot(self) -> None:
            self.snapshot_begins += 1

        def end_read_snapshot(self) -> None:
            self.snapshot_ends += 1

        def rollback(self) -> None:
            self.rollbacks += 1
            super().rollback()

        def fetchall(self, sql, params=()):
            if self.fail_next:
                self.fail_next = False
                raise RuntimeError("current transaction is aborted")
            return super().fetchall(sql, params)

    client = _FailOnceClient()
    reader = PostgresIndexReader(
        generation_locator("gen-1"), config=_config(tmp_path), client=client
    )
    sql = postgres_module.SQL_SELECT_ACTIVATION
    with pytest.raises(RuntimeError, match="aborted"):
        reader._fetchall(sql, ())
    assert client.rollbacks == 1
    assert reader._snapshot_pinned is False

    assert reader._fetchall(sql, ()) == []
    assert client.snapshot_begins == 2
    reader._end_read_snapshot()
    assert client.snapshot_ends == 1
    reader.close()


def test_retrieval_exports_optional_adapters() -> None:
    import unified_context_core.retrieval as retrieval

    for name in (
        "OllamaEmbedder",
        "PgVectorProvider",
        "PostgresBM25Scorer",
        "PostgresLexicalFeatureBuilder",
        "validate_vector_index_contract",
    ):
        assert hasattr(retrieval, name), name


def test_cli_embedder_for_config_requires_vector_and_endpoint(
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    from unified_context_core.cli import _embedder_for_config
    from unified_context_core.retrieval.ollama import OllamaEmbedder

    config = SimpleNamespace(
        policy_scopes={
            "default": SimpleNamespace(
                retrieval_legs=SimpleNamespace(
                    required=("lexical",), optional=("vector",)
                )
            )
        },
        index=SimpleNamespace(backend_options={"embedding_dimensions": 1024}),
    )
    monkeypatch.delenv("UNIFIED_CONTEXT_OLLAMA_ENDPOINT", raising=False)
    assert _embedder_for_config(config) is None
    monkeypatch.setenv("UNIFIED_CONTEXT_OLLAMA_ENDPOINT", "http://127.0.0.1:9")
    embedder = _embedder_for_config(config)
    assert isinstance(embedder, OllamaEmbedder)
    assert embedder.dimensions == 1024
    assert embedder.timeout == 300.0


def test_reader_missing_schema_maps_to_index_unavailable(tmp_path: Path) -> None:
    class UndefinedTable(Exception):
        sqlstate = "42P01"

    class MissingSchemaClient:
        def fetchone(self, sql, params=()):
            raise UndefinedTable("relation public.uc_activation does not exist")

        def fetchall(self, sql, params=()):
            raise UndefinedTable("relation public.uc_generation does not exist")

        def rollback(self) -> None:
            pass

        def close(self) -> None:
            pass

    reader = PostgresIndexReader(None, config=_config(tmp_path), client=MissingSchemaClient())
    with pytest.raises(CoreError) as excinfo:
        reader.metadata()
    assert excinfo.value.code == ErrorCode.INDEX_UNAVAILABLE
    with pytest.raises(CoreError) as excinfo:
        reader.refresh_active_generation()
    assert excinfo.value.code == ErrorCode.INDEX_UNAVAILABLE
    reader.close()
