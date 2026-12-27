"""Postgres schema, migration guard, registry, and configuration tests."""

from __future__ import annotations

from pathlib import Path
import re

import pytest

from unified_context_core._version import STORAGE_SCHEMA_VERSION
from unified_context_core.errors import CoreError, ConfigError, ErrorCode
from unified_context_core.models import CoreConfig, IndexConfig, PolicyConfig, SourceConfig
from unified_context_core.storage import postgres as postgres_module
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


def _ddl_table_columns() -> dict[str, set[str]]:
    ddl = _ddl()
    columns: dict[str, set[str]] = {}
    for match in re.finditer(
        r"CREATE TABLE IF NOT EXISTS public\.(uc_[a-z_]+) \((.*?)\n\)",
        ddl,
        re.S,
    ):
        table, body = match.group(1), match.group(2)
        names: set[str] = set()
        for line in body.splitlines():
            stripped = line.strip().rstrip(",")
            if not stripped:
                continue
            if stripped.upper().startswith(
                ("PRIMARY KEY", "UNIQUE", "FOREIGN KEY", "CONSTRAINT")
            ) or re.match(r"^CHECK\s*\(", stripped, re.I):
                continue
            names.add(stripped.split()[0])
        columns[table] = names
    return columns


def _top_level_select_items(sql: str) -> tuple[list[str], int]:
    """Return SELECT-list items and index of top-level FROM."""

    start = sql.find("SELECT")
    if start < 0:
        return [], -1
    i = start + len("SELECT")
    depth = 0
    items: list[str] = []
    current: list[str] = []
    while i < len(sql):
        char = sql[i]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if depth == 0 and sql[i : i + 4].upper() == "FROM":
            items.append("".join(current))
            return items, i
        if depth == 0 and char == ",":
            items.append("".join(current))
            current = []
        else:
            current.append(char)
        i += 1
    return items, -1


def test_ddl_columns_cover_every_runtime_sql_column() -> None:
    """Fail offline if a tagged INSERT/SELECT/UPDATE drifts from the DDL."""

    columns = _ddl_table_columns()
    assert "db_sha256" in columns["uc_generation"]
    problems: list[str] = []
    insert_tables: set[str] = set()
    select_tables: set[str] = set()
    for name, sql in vars(postgres_module).items():
        if not name.startswith("SQL_") or not isinstance(sql, str):
            continue
        for match in re.finditer(
            r"INSERT INTO public\.([a-z_]+)\s*\(([^)]*)\)", sql
        ):
            table = match.group(1)
            insert_tables.add(table)
            if table not in columns:
                problems.append(f"{name}: table {table} missing from DDL")
                continue
            for raw in match.group(2).split(","):
                column = raw.strip()
                if column and column not in columns[table]:
                    problems.append(
                        f"{name}: INSERT column {table}.{column} missing from DDL"
                    )
        for match in re.finditer(
            r"UPDATE public\.([a-z_]+)\s+SET\s+(.*?)\s+WHERE", sql, re.S
        ):
            table = match.group(1)
            if table not in columns:
                problems.append(f"{name}: table {table} missing from DDL")
                continue
            for column in re.findall(
                r"([a-z_][a-z0-9_]*)\s*=", match.group(2)
            ):
                if column not in columns[table]:
                    problems.append(
                        f"{name}: UPDATE column {table}.{column} missing from DDL"
                    )
        public_tables = re.findall(r"(?:FROM|JOIN)\s+public\.([a-z_]+)", sql)
        if not public_tables or not sql.lstrip().startswith("/* uc:") or (
            not re.search(r"\bSELECT\b", sql)
        ):
            continue
        alias_map: dict[str, str] = {}
        for table, alias in re.findall(
            r"(?:FROM|JOIN)\s+public\.([a-z_]+)(?:\s+([a-z_][a-z0-9_]*))?",
            sql,
        ):
            if table in columns:
                alias_map[table] = table
                if alias:
                    alias_map[alias] = table
        if not alias_map:
            continue
        items, _from_index = _top_level_select_items(sql)
        for item in items:
            expr = re.sub(r"\s+AS\s+.*$", "", item.strip(), flags=re.S)
            expr = re.sub(r"^DISTINCT\s+", "", expr, flags=re.I).strip()
            expr = expr.split("::", 1)[0].strip()
            if any(token in expr for token in ("(", ")", "*")):
                continue
            if not re.fullmatch(
                r"(?:[A-Za-z_][A-Za-z0-9_]*\.)?[A-Za-z_][A-Za-z0-9_]*", expr
            ):
                continue
            if "." in expr:
                qualifier, column = expr.split(".", 1)
                table = alias_map.get(qualifier)
                if table is None:
                    continue  # e.g. a LATERAL alias expression
            else:
                column = expr
                unique_tables = set(alias_map.values())
                table = next(iter(unique_tables)) if len(unique_tables) == 1 else None
                if table is None:
                    continue
            select_tables.add(table)
            if column not in columns[table]:
                problems.append(
                    f"{name}: SELECT column {table}.{column} missing from DDL"
                )
    assert not problems, "\n".join(problems)
    assert {
        "uc_generation",
        "uc_document",
        "uc_document_alias",
        "uc_identifier",
        "uc_chunk",
        "uc_turn",
        "uc_session",
        "uc_session_conflict",
        "uc_session_state",
        "uc_source_state",
        "uc_identity_map",
    } <= insert_tables
    assert {
        "uc_generation",
        "uc_document",
        "uc_document_alias",
        "uc_identifier",
        "uc_chunk",
        "uc_turn",
        "uc_session_conflict",
        "uc_session_state",
        "uc_activation",
        "uc_prune_plan",
    } <= select_tables


def test_ddl_columns_cover_subquery_and_inline_tagged_sql_columns() -> None:
    """Catch drift in subquery expressions and qualified inline SQL columns."""

    columns = _ddl_table_columns()
    keywords = {
        "where",
        "order",
        "group",
        "limit",
        "having",
        "on",
        "left",
        "right",
        "inner",
        "outer",
        "join",
        "union",
        "returning",
    }
    problems: list[str] = []
    constants = {
        name: sql
        for name, sql in vars(postgres_module).items()
        if name.startswith("SQL_") and isinstance(sql, str)
    }
    assert "SQL_SELECT_FIRST_PRUNE_HISTORY" in constants
    assert all(sql.lstrip().startswith("/* uc:") for sql in constants.values())
    for name, sql in constants.items():
        alias_tables: dict[str, set[str]] = {}
        for table, alias in re.findall(
            r"(?:FROM|JOIN)\s+public\.([a-z_]+)(?:\s+(?:AS\s+)?([a-z_][a-z0-9_]*))?",
            sql,
            flags=re.I,
        ):
            lowered = (alias or "").lower()
            if not lowered or lowered in keywords:
                continue
            alias_tables.setdefault(lowered, set()).add(table)
        for qualifier, column in re.findall(
            r"\b([a-z_][a-z0-9_]*)\.([a-z_][a-z0-9_]*)\b", sql, flags=re.I
        ):
            if qualifier.lower() == "public":
                continue
            tables = alias_tables.get(qualifier.lower())
            if not tables:
                continue
            for table in tables:
                if table in columns and column not in columns[table]:
                    problems.append(
                        f"{name}: qualified column {qualifier}.{column} "
                        f"({table}) missing from DDL"
                    )
        for match in re.finditer(
            r"SELECT\s+([^()]*?)\s+FROM\s+public\.([a-z_]+)"
            r"(?:\s+(?:AS\s+)?([a-z_][a-z0-9_]*))?",
            sql,
            flags=re.I | re.S,
        ):
            select_list, table, alias = match.groups()
            table = table.lower()
            lowered = (alias or "").lower()
            if table not in columns:
                continue
            alias_map = {table: table}
            if lowered and lowered not in keywords:
                alias_map[lowered] = table
            for item in select_list.split(","):
                expr = re.sub(r"\s+AS\s+.*$", "", item.strip(), flags=re.S)
                expr = re.sub(r"^DISTINCT\s+", "", expr, flags=re.I).strip()
                expr = expr.split("::", 1)[0].strip()
                if any(token in expr for token in ("(", ")", "*", " ")):
                    continue
                if not re.fullmatch(
                    r"(?:[A-Za-z_][A-Za-z0-9_]*\.)?[A-Za-z_][A-Za-z0-9_]*",
                    expr,
                ):
                    continue
                if "." in expr:
                    qualifier, column = expr.split(".", 1)
                    resolved = alias_map.get(qualifier.lower())
                    if resolved is None:
                        continue
                else:
                    column = expr
                    if len(set(alias_map.values())) != 1:
                        continue
                    resolved = table
                if column not in columns[resolved]:
                    problems.append(
                        f"{name}: SELECT column {resolved}.{column} missing from DDL"
                    )
    assert not problems, "\n".join(problems)


def test_validate_foreign_key_query_covers_generation_scoped_tables() -> None:
    sql = postgres_module.SQL_VALIDATE_FOREIGN_KEYS
    for table in GENERATION_SCOPED_TABLES:
        assert f"public.{table} x" in sql, table
    assert "AS dangling_turns" in sql
    assert "AS dangling_aliases" in sql
    assert "AS dangling_identifiers" in sql
    assert "AS dangling_chunks" in sql


def test_per_generation_partial_hnsw_ddl() -> None:
    ddl = per_generation_hnsw_ddl("gen-a")
    assert "USING hnsw (embedding vector_cosine_ops)" in ddl
    assert "WHERE generation_id = 'gen-a'" in ddl
    assert "m = 16" in ddl and "ef_construction = 64" in ddl
    assert hnsw_index_name("gen-a") != hnsw_index_name("gen-b")
    assert ddl.startswith("/* uc:create_hnsw */")
    assert f"CREATE INDEX IF NOT EXISTS {hnsw_index_name('gen-a')} " in ddl
    assert "ON public.uc_chunk USING hnsw" in ddl
    assert f"public.{hnsw_index_name('gen-a')} " not in ddl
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
