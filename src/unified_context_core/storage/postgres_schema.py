"""Postgres/pgvector schema, migrations, and per-generation ANN DDL.

The Postgres backend implements the current core storage schema
(:data:`STORAGE_SCHEMA_VERSION`, ``3.1.0`` after the WP-J chunk layer).  The
delivery proposal's stale ``3.0.0`` wording is reconciled here: ``3.1.0`` is
the only supported Postgres schema, and legacy SQLite v1/v2 migration sources
are rejected.  SQLite keeps its own legacy migration path.

Schema invariants enforced by this module:

* ``generation_id`` is the leading key on every generation-scoped table;
* ``uc_activation`` is the only cross-generation data table;
* one ``tsv`` tsvector per indexed text table, built from the single
  ``text_search_config`` value in the policy;
* one GIN index on that ``tsv`` column;
* trigram indexes on ``uri``, ``native_id``, and ``display_path``;
* a btree on ``(generation_id, source_kind, authority_tier)``;
* a per-generation partial HNSW index over ``embedding vector_cosine_ops``
  created during build and dropped on retire.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from .._version import STORAGE_SCHEMA_VERSION
from ..errors import CoreError, ErrorCode
from ..policy.base import validate_text_search_config

POSTGRES_SCHEMA_VERSION = STORAGE_SCHEMA_VERSION
POSTGRES_SCHEMA_MAJOR = 3
POSTGRES_SCHEMA_NUMBER = 31000
LEGACY_MIGRATION_MAJORS = frozenset({"1", "2"})
_SUPPORTED_SCHEMAS = frozenset({POSTGRES_SCHEMA_VERSION})
_SQL_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_BUILD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
DEFAULT_EMBEDDING_DIMENSIONS = 1024
MAX_EMBEDDING_DIMENSIONS = 16000
DEFAULT_SCHEMA = "public"

GENERATION_SCOPED_TABLES = (
    "uc_document",
    "uc_document_alias",
    "uc_identifier",
    "uc_chunk",
    "uc_source_state",
    "uc_identity_map",
    "uc_tombstone",
    "uc_session",
    "uc_turn",
    "uc_session_conflict",
    "uc_session_state",
)

POSTGRES_TABLES = (
    "uc_generation",
    *GENERATION_SCOPED_TABLES,
    "uc_prune_plan",
    "uc_restore_receipt",
    "uc_activation",
)

POSTGRES_INDEXES = (
    "uc_document_tsv_gin",
    "uc_document_uri_trgm",
    "uc_document_native_id_trgm",
    "uc_document_display_path_trgm",
    "uc_document_source_tier_btree",
    "uc_chunk_tsv_gin",
    "uc_chunk_uri_trgm",
    "uc_chunk_display_path_trgm",
    "uc_turn_tsv_gin",
    "uc_document_alias_lookup",
    "uc_identifier_lookup",
    "uc_session_turn_lookup",
)


def _validate_schema(schema: str) -> str:
    if not isinstance(schema, str) or not _SQL_NAME_RE.fullmatch(schema):
        raise ValueError("schema name is invalid")
    return schema


def validate_generation_id(generation_id: str) -> str:
    if not isinstance(generation_id, str) or not _BUILD_ID_RE.fullmatch(generation_id):
        raise ValueError("generation_id is invalid")
    return generation_id


def validate_embedding_dimensions(dimensions: int) -> int:
    if isinstance(dimensions, bool) or not isinstance(dimensions, int):
        raise ValueError("embedding dimensions must be an integer")
    if dimensions < 1 or dimensions > MAX_EMBEDDING_DIMENSIONS:
        raise ValueError("embedding dimensions are outside supported bounds")
    return dimensions


def postgres_schema_checksum(
    text_search_config: str = "english",
    embedding_dimensions: int = DEFAULT_EMBEDDING_DIMENSIONS,
    schema: str = DEFAULT_SCHEMA,
) -> str:
    sql = "\n".join(
        postgres_schema_ddl(
            text_search_config=text_search_config,
            embedding_dimensions=embedding_dimensions,
            schema=schema,
        )
    )
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()


def postgres_schema_ddl(
    *,
    text_search_config: str = "english",
    embedding_dimensions: int = DEFAULT_EMBEDDING_DIMENSIONS,
    schema: str = DEFAULT_SCHEMA,
) -> tuple[str, ...]:
    """Return ordered DDL statements for the Postgres 3.1.0 schema."""

    config = validate_text_search_config(text_search_config)
    dims = validate_embedding_dimensions(embedding_dimensions)
    schema = _validate_schema(schema)
    p = f"{schema}."
    doc_tsv = (
        f"tsv tsvector GENERATED ALWAYS AS "
        f"(to_tsvector('{config}'::regconfig, "
        f"coalesce(title, '') || ' ' || coalesce(body, ''))) STORED"
    )
    chunk_tsv = (
        f"tsv tsvector GENERATED ALWAYS AS "
        f"(to_tsvector('{config}'::regconfig, "
        f"coalesce(heading, '') || ' ' || coalesce(text, ''))) STORED"
    )
    turn_tsv = (
        f"tsv tsvector GENERATED ALWAYS AS "
        f"(to_tsvector('{config}'::regconfig, "
        f"coalesce(title, '') || ' ' || coalesce(prompt, '') || ' ' || "
        f"coalesce(summary, ''))) STORED"
    )
    statements = (
        f"CREATE EXTENSION IF NOT EXISTS vector",
        f"CREATE EXTENSION IF NOT EXISTS pg_trgm",
        f"""CREATE TABLE IF NOT EXISTS {p}uc_schema_migration (
    version TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL,
    checksum TEXT NOT NULL
)""",
        f"""CREATE TABLE IF NOT EXISTS {p}uc_generation (
    generation_id TEXT PRIMARY KEY,
    schema_version TEXT NOT NULL,
    state TEXT NOT NULL,
    built_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    metadata_json JSONB NOT NULL,
    chunker_version TEXT NOT NULL,
    tokenizer_id TEXT NOT NULL,
    document_count INTEGER NOT NULL,
    chunk_count INTEGER NOT NULL,
    session_turn_count INTEGER NOT NULL,
    content_fingerprint TEXT NOT NULL,
    coverage_fingerprint TEXT NOT NULL,
    content_coverage_fingerprint TEXT NOT NULL,
    db_sha256 TEXT NOT NULL,
    hnsw_index_name TEXT
)""",
        f"""CREATE TABLE IF NOT EXISTS {p}uc_document (
    generation_id TEXT NOT NULL REFERENCES {p}uc_generation(generation_id) ON DELETE CASCADE,
    uri TEXT NOT NULL,
    seq BIGINT NOT NULL,
    silo TEXT NOT NULL,
    source TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    source_instance TEXT NOT NULL,
    native_id TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    {doc_tsv},
    token_count INTEGER NOT NULL,
    term_frequencies JSONB NOT NULL,
    temporal TEXT NOT NULL,
    status TEXT NOT NULL,
    updated_at TEXT,
    observed_at TEXT NOT NULL,
    identifiers JSONB NOT NULL,
    display_path TEXT NOT NULL,
    legacy_aliases JSONB NOT NULL,
    metadata JSONB NOT NULL,
    content_sha256 TEXT NOT NULL,
    redaction_count INTEGER NOT NULL,
    authority JSONB,
    epistemic JSONB,
    reduction JSONB,
    authority_tier INTEGER NOT NULL DEFAULT 2,
    PRIMARY KEY (generation_id, uri),
    UNIQUE (generation_id, silo, source_instance, native_id)
)""",
        f"""CREATE TABLE IF NOT EXISTS {p}uc_document_alias (
    generation_id TEXT NOT NULL REFERENCES {p}uc_generation(generation_id) ON DELETE CASCADE,
    alias TEXT NOT NULL,
    doc_uri TEXT NOT NULL,
    alias_kind TEXT NOT NULL,
    seq BIGINT NOT NULL,
    PRIMARY KEY (generation_id, alias, doc_uri)
)""",
        f"""CREATE TABLE IF NOT EXISTS {p}uc_identifier (
    generation_id TEXT NOT NULL REFERENCES {p}uc_generation(generation_id) ON DELETE CASCADE,
    identifier TEXT NOT NULL,
    doc_uri TEXT NOT NULL,
    kind TEXT NOT NULL,
    normalized_value TEXT,
    seq BIGINT NOT NULL,
    PRIMARY KEY (generation_id, identifier, doc_uri, kind)
)""",
        f"""CREATE TABLE IF NOT EXISTS {p}uc_chunk (
    generation_id TEXT NOT NULL REFERENCES {p}uc_generation(generation_id) ON DELETE CASCADE,
    chunk_id TEXT NOT NULL,
    document_uri TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    seq BIGINT NOT NULL,
    text TEXT NOT NULL,
    heading TEXT NOT NULL,
    {chunk_tsv},
    token_count INTEGER NOT NULL,
    term_frequencies JSONB NOT NULL,
    content_sha256 TEXT NOT NULL,
    display_path TEXT NOT NULL,
    embedding vector({dims}),
    PRIMARY KEY (generation_id, chunk_id),
    UNIQUE (generation_id, document_uri, ordinal)
)""",
        f"""CREATE TABLE IF NOT EXISTS {p}uc_session (
    generation_id TEXT NOT NULL REFERENCES {p}uc_generation(generation_id) ON DELETE CASCADE,
    silo TEXT NOT NULL,
    session_id TEXT NOT NULL,
    session_uri TEXT NOT NULL,
    turn_count INTEGER NOT NULL,
    content_sha256 TEXT NOT NULL,
    PRIMARY KEY (generation_id, silo, session_id)
)""",
        f"""CREATE TABLE IF NOT EXISTS {p}uc_turn (
    generation_id TEXT NOT NULL REFERENCES {p}uc_generation(generation_id) ON DELETE CASCADE,
    uri TEXT NOT NULL,
    session_uri TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    silo TEXT NOT NULL,
    session_id TEXT NOT NULL,
    turn_index INTEGER NOT NULL,
    seq BIGINT NOT NULL,
    timestamp TEXT,
    title TEXT NOT NULL,
    prompt TEXT NOT NULL,
    summary TEXT NOT NULL,
    {turn_tsv},
    token_count INTEGER NOT NULL,
    term_frequencies JSONB NOT NULL,
    files JSONB NOT NULL,
    artifacts JSONB NOT NULL,
    low_value BOOLEAN NOT NULL,
    interrupted BOOLEAN NOT NULL,
    identifiers JSONB NOT NULL,
    legacy_aliases JSONB NOT NULL,
    content_sha256 TEXT NOT NULL,
    PRIMARY KEY (generation_id, uri),
    UNIQUE (generation_id, silo, session_id, turn_index)
)""",
        f"""CREATE TABLE IF NOT EXISTS {p}uc_session_conflict (
    generation_id TEXT NOT NULL REFERENCES {p}uc_generation(generation_id) ON DELETE CASCADE,
    silo TEXT NOT NULL,
    session_id TEXT NOT NULL,
    source_instances JSONB NOT NULL,
    producer_ids JSONB NOT NULL,
    content_sha256_values JSONB NOT NULL,
    reason TEXT NOT NULL,
    detected_at TEXT NOT NULL,
    PRIMARY KEY (generation_id, silo, session_id, reason)
)""",
        f"""CREATE TABLE IF NOT EXISTS {p}uc_session_state (
    generation_id TEXT NOT NULL REFERENCES {p}uc_generation(generation_id) ON DELETE CASCADE,
    silo TEXT NOT NULL,
    session_id TEXT NOT NULL,
    source_instance TEXT NOT NULL,
    producer_id TEXT NOT NULL,
    complete BOOLEAN NOT NULL,
    turn_count INTEGER NOT NULL,
    content_sha256 TEXT NOT NULL,
    source_revision TEXT,
    observed_at TEXT NOT NULL,
    PRIMARY KEY (generation_id, silo, session_id, source_instance, producer_id)
)""",
        f"""CREATE TABLE IF NOT EXISTS {p}uc_source_state (
    generation_id TEXT NOT NULL REFERENCES {p}uc_generation(generation_id) ON DELETE CASCADE,
    source_instance TEXT NOT NULL,
    state_json JSONB NOT NULL,
    PRIMARY KEY (generation_id, source_instance)
)""",
        f"""CREATE TABLE IF NOT EXISTS {p}uc_identity_map (
    generation_id TEXT NOT NULL REFERENCES {p}uc_generation(generation_id) ON DELETE CASCADE,
    uri TEXT NOT NULL,
    parsed_json JSONB NOT NULL,
    PRIMARY KEY (generation_id, uri)
)""",
        f"""CREATE TABLE IF NOT EXISTS {p}uc_tombstone (
    generation_id TEXT NOT NULL REFERENCES {p}uc_generation(generation_id) ON DELETE CASCADE,
    tombstone_id TEXT NOT NULL,
    silo TEXT NOT NULL,
    session_id TEXT,
    uri TEXT,
    reason TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    payload JSONB NOT NULL,
    PRIMARY KEY (generation_id, tombstone_id)
)""",
        f"""CREATE TABLE IF NOT EXISTS {p}uc_prune_plan (
    build_id TEXT PRIMARY KEY,
    plan_json JSONB NOT NULL,
    first_prune_authorized BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TEXT NOT NULL
)""",
        f"""CREATE TABLE IF NOT EXISTS {p}uc_restore_receipt (
    receipt_id TEXT PRIMARY KEY,
    payload_json JSONB NOT NULL,
    recorded_at TEXT NOT NULL
)""",
        f"""CREATE TABLE IF NOT EXISTS {p}uc_activation (
    id SMALLINT PRIMARY KEY CHECK (id = 1),
    active_build_id TEXT,
    previous_build_id TEXT,
    updated_at TEXT NOT NULL,
    pointer_json JSONB NOT NULL
)""",
        # Single tsvector GIN index per indexed table; no second tsv column.
        f"CREATE INDEX IF NOT EXISTS uc_document_tsv_gin "
        f"ON {p}uc_document USING gin (tsv)",
        f"CREATE INDEX IF NOT EXISTS uc_document_uri_trgm "
        f"ON {p}uc_document USING gin (uri gin_trgm_ops)",
        f"CREATE INDEX IF NOT EXISTS uc_document_native_id_trgm "
        f"ON {p}uc_document USING gin (native_id gin_trgm_ops)",
        f"CREATE INDEX IF NOT EXISTS uc_document_display_path_trgm "
        f"ON {p}uc_document USING gin (display_path gin_trgm_ops)",
        f"CREATE INDEX IF NOT EXISTS uc_document_source_tier_btree "
        f"ON {p}uc_document (generation_id, source_kind, authority_tier)",
        f"CREATE INDEX IF NOT EXISTS uc_chunk_tsv_gin "
        f"ON {p}uc_chunk USING gin (tsv)",
        f"CREATE INDEX IF NOT EXISTS uc_chunk_uri_trgm "
        f"ON {p}uc_chunk USING gin (document_uri gin_trgm_ops)",
        f"CREATE INDEX IF NOT EXISTS uc_chunk_display_path_trgm "
        f"ON {p}uc_chunk USING gin (display_path gin_trgm_ops)",
        f"CREATE INDEX IF NOT EXISTS uc_turn_tsv_gin "
        f"ON {p}uc_turn USING gin (tsv)",
        f"CREATE INDEX IF NOT EXISTS uc_document_alias_lookup "
        f"ON {p}uc_document_alias (generation_id, alias)",
        f"CREATE INDEX IF NOT EXISTS uc_identifier_lookup "
        f"ON {p}uc_identifier (generation_id, identifier)",
        f"CREATE INDEX IF NOT EXISTS uc_session_turn_lookup "
        f"ON {p}uc_turn (generation_id, silo, session_id, turn_index)",
    )
    return statements


def hnsw_index_name(generation_id: str) -> str:
    validate_generation_id(generation_id)
    digest = hashlib.sha256(generation_id.encode("utf-8")).hexdigest()[:16]
    return f"uc_chunk_hnsw_{digest}"


def per_generation_hnsw_ddl(
    generation_id: str,
    *,
    schema: str = DEFAULT_SCHEMA,
    m: int = 16,
    ef_construction: int = 64,
) -> str:
    """Create the partial HNSW index scoped to one generation."""

    validate_generation_id(generation_id)
    schema = _validate_schema(schema)
    if isinstance(m, bool) or not isinstance(m, int) or m < 2:
        raise ValueError("HNSW m must be an integer >= 2")
    if (
        isinstance(ef_construction, bool)
        or not isinstance(ef_construction, int)
        or ef_construction < 4
    ):
        raise ValueError("HNSW ef_construction must be an integer >= 4")
    name = hnsw_index_name(generation_id)
    return (
        f"/* uc:create_hnsw */ CREATE INDEX IF NOT EXISTS {schema}.{name} "
        f"ON {schema}.uc_chunk USING hnsw (embedding vector_cosine_ops) "
        f"WITH (m = {m}, ef_construction = {ef_construction}) "
        f"WHERE generation_id = '{generation_id}'"
    )


def drop_hnsw_ddl(generation_id: str, *, schema: str = DEFAULT_SCHEMA) -> str:
    validate_generation_id(generation_id)
    schema = _validate_schema(schema)
    return (
        f"/* uc:drop_hnsw */ DROP INDEX IF EXISTS "
        f"{schema}.{hnsw_index_name(generation_id)}"
    )


def is_legacy_schema_version(version: object) -> bool:
    if not isinstance(version, str) or not version.strip():
        return False
    return version.strip().split(".", 1)[0] in LEGACY_MIGRATION_MAJORS


def require_supported_migration_source(version: object) -> str:
    """Accept only the current schema; reject legacy v1/v2 explicitly."""

    if isinstance(version, str):
        normalized = version.strip()
    else:
        normalized = ""
    if not normalized:
        raise CoreError(
            ErrorCode.INDEX_SCHEMA_UNSUPPORTED,
            "postgres migration source has no readable schema version",
            field_name="source",
            reason="POSTGRES_SCHEMA_UNVERSIONED",
        )
    if is_legacy_schema_version(normalized):
        raise CoreError(
            ErrorCode.INDEX_SCHEMA_UNSUPPORTED,
            "postgres backend rejects legacy v1/v2 migration sources",
            field_name="source",
            reason="LEGACY_MIGRATION_UNSUPPORTED",
        )
    if normalized not in _SUPPORTED_SCHEMAS:
        raise CoreError(
            ErrorCode.INDEX_SCHEMA_UNSUPPORTED,
            "postgres backend supports only the current core storage schema",
            field_name="source",
            reason="POSTGRES_SCHEMA_UNSUPPORTED",
        )
    return normalized


def legacy_migration_report(source_version: object) -> dict[str, Any]:
    """Machine-readable guard used by CLI/reporting and tests."""

    try:
        supported = require_supported_migration_source(source_version)
    except CoreError as exc:
        return {
            "status": "REJECTED",
            "source_schema_version": source_version,
            "error_code": str(exc.code),
            "reason": exc.reason,
            "supported_schema_version": POSTGRES_SCHEMA_VERSION,
        }
    return {
        "status": "ACCEPTED",
        "source_schema_version": source_version,
        "supported_schema_version": supported,
    }


__all__ = [
    "DEFAULT_EMBEDDING_DIMENSIONS",
    "DEFAULT_SCHEMA",
    "GENERATION_SCOPED_TABLES",
    "LEGACY_MIGRATION_MAJORS",
    "POSTGRES_INDEXES",
    "POSTGRES_SCHEMA_MAJOR",
    "POSTGRES_SCHEMA_NUMBER",
    "POSTGRES_SCHEMA_VERSION",
    "POSTGRES_TABLES",
    "drop_hnsw_ddl",
    "hnsw_index_name",
    "is_legacy_schema_version",
    "legacy_migration_report",
    "per_generation_hnsw_ddl",
    "postgres_schema_checksum",
    "postgres_schema_ddl",
    "require_supported_migration_source",
    "validate_embedding_dimensions",
    "validate_generation_id",
]
