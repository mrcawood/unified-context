"""Postgres schema, migration guard, registry, and configuration tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from unified_context_core._version import STORAGE_SCHEMA_VERSION
from unified_context_core.errors import CoreError, ConfigError, ErrorCode
from unified_context_core.models import CoreConfig, IndexConfig, PolicyConfig, SourceConfig
from unified_context_core.storage import registry as backend_registry
from unified_context_core.storage.postgres import (
    DEFAULT_POSTGRES_DSN_ENV,
    PostgresBackend,
    PostgresIndexReader,
    generation_locator,
    resolve_dsn,
)
from unified_context_core.storage.postgres_schema import (
    GENERATION_SCOPED_TABLES,
    POSTGRES_TABLES,
    POSTGRES_SCHEMA_VERSION,
    drop_hnsw_ddl,
    hnsw_index_name,
    legacy_migration_report,
    per_generation_hnsw_ddl,
    postgres_schema_checksum,
    postgres_schema_ddl,
    require_supported_migration_source,
)


def _ddl(config: str = "english") -> str:
    return "\n".join(
        postgres_schema_ddl(text_search_config=config, embedding_dimensions=1024)
    )


def test_schema_reconciles_to_current_core_schema_3_1_0() -> None:
    assert STORAGE_SCHEMA_VERSION == "3.1.0"
    assert POSTGRES_SCHEMA_VERSION == STORAGE_SCHEMA_VERSION == "3.1.0"
    ddl = _ddl()
    for table in POSTGRES_TABLES:
        assert table in ddl
    for table in GENERATION_SCOPED_TABLES:
        marker = f"CREATE TABLE IF NOT EXISTS public.{table} ("
        start = ddl.index(marker)
        end = ddl.index("\n)", start)
        body = ddl[start:end]
        assert body.splitlines()[1].strip().startswith("generation_id TEXT NOT NULL")
        assert "PRIMARY KEY (generation_id" in body
    assert "uc_activation" in ddl
    assert "PRIMARY KEY CHECK (id = 1)" in ddl
    assert ddl.count("tsv tsvector GENERATED ALWAYS AS") == 3
    assert "to_tsvector('english'::regconfig" in ddl
    assert "uc_document_tsv_gin" in ddl and "USING gin (tsv)" in ddl
    assert "uc_document_uri_trgm" in ddl
    assert "gin_trgm_ops" in ddl
    assert "CREATE INDEX IF NOT EXISTS uc_document_source_tier_btree ON public.uc_document (generation_id, source_kind, authority_tier)" in ddl
    assert postgres_schema_checksum("english", 1024) != postgres_schema_checksum(
        "simple", 1024
    )
    with pytest.raises(ValueError):
        postgres_schema_ddl(text_search_config="english;drop")
    with pytest.raises(ValueError):
        postgres_schema_ddl(embedding_dimensions=0)


def test_per_generation_partial_hnsw_ddl() -> None:
    ddl = per_generation_hnsw_ddl("gen-a")
    assert "USING hnsw (embedding vector_cosine_ops)" in ddl
    assert "WHERE generation_id = 'gen-a'" in ddl
    assert "m = 16" in ddl and "ef_construction = 64" in ddl
    assert hnsw_index_name("gen-a") != hnsw_index_name("gen-b")
    assert ddl.startswith("/* uc:create_hnsw */")
    assert "DROP INDEX IF EXISTS public." + hnsw_index_name("gen-a") in drop_hnsw_ddl(
        "gen-a"
    )
    with pytest.raises(ValueError):
        per_generation_hnsw_ddl("bad id")


def test_legacy_migration_sources_rejected_and_current_accepted() -> None:
    for version in ("1.0.0", "1.9.9", "2.0.0", "2.3.4"):
        with pytest.raises(CoreError) as excinfo:
            require_supported_migration_source(version)
        assert excinfo.value.code == ErrorCode.INDEX_SCHEMA_UNSUPPORTED
        assert excinfo.value.reason == "LEGACY_MIGRATION_UNSUPPORTED"
        report = legacy_migration_report(version)
        assert report["status"] == "REJECTED"
        assert report["supported_schema_version"] == "3.1.0"
    assert require_supported_migration_source("3.1.0") == "3.1.0"
    with pytest.raises(CoreError) as excinfo:
        require_supported_migration_source("3.0.0")
    assert excinfo.value.reason == "POSTGRES_SCHEMA_UNSUPPORTED"
    with pytest.raises(CoreError):
        require_supported_migration_source(None)


def test_builtin_registry_registers_postgres_without_opening_database() -> None:
    registry = backend_registry.builtin_registry()
    assert registry.ids() == ("postgres", "sqlite")
    factory = registry.resolve("postgres")
    assert factory is backend_registry.builtin_postgres_factory
    with pytest.raises(NotImplementedError):
        factory()
    with pytest.raises(CoreError) as excinfo:
        registry.resolve("unknown")
    assert excinfo.value.reason == "BACKEND_NOT_REGISTERED"
    loaded = backend_registry.load_backend_registry("builtin:postgres")
    assert loaded.ids() == ("postgres", "sqlite")


def _config(tmp_path: Path, **options) -> CoreConfig:
    return CoreConfig(
        config_version="1.0.0",
        silo="silo-a",
        index=IndexConfig(
            path=tmp_path / "index.locator",
            backend="postgres",
            backend_options=options,
        ),
        sources=(SourceConfig(id="kb-main", kind="kb", root=tmp_path / "kb"),),
        policy_scopes={"default": PolicyConfig(builtin="generic-v1")},
        default_policy_ref="default",
    )


def test_dsn_comes_from_config_or_environment_not_core(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv(DEFAULT_POSTGRES_DSN_ENV, raising=False)
    config = _config(tmp_path)
    with pytest.raises(ConfigError) as excinfo:
        resolve_dsn(config)
    assert excinfo.value.reason == "POSTGRES_DSN_UNAVAILABLE"
    monkeypatch.setenv(
        DEFAULT_POSTGRES_DSN_ENV, "postgresql://example.invalid/unified_context"
    )
    assert resolve_dsn(config) == "postgresql://example.invalid/unified_context"
    custom_env = "UC_TEST_DSN_VAR"
    monkeypatch.setenv(custom_env, "postgresql://example.invalid/custom")
    assert (
        resolve_dsn(_config(tmp_path, dsn_env=custom_env))
        == "postgresql://example.invalid/custom"
    )
    assert (
        resolve_dsn(_config(tmp_path, dsn="postgresql://example.invalid/inline"))
        == "postgresql://example.invalid/inline"
    )
    # Constructing the backend is side-effect free (no connection).
    backend = PostgresBackend(config=config)
    assert isinstance(backend.reader, PostgresIndexReader)
    assert generation_locator("gen-1") == "postgres:generation/gen-1"


def test_missing_dsn_fails_closed_on_use(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv(DEFAULT_POSTGRES_DSN_ENV, raising=False)
    reader = PostgresIndexReader(generation_locator("gen-1"), config=_config(tmp_path))
    with pytest.raises(ConfigError) as excinfo:
        reader.metadata()
    assert excinfo.value.reason == "POSTGRES_DSN_UNAVAILABLE"
