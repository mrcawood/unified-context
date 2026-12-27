"""Postgres/pgvector storage backend (``builtin:postgres``).

The backend realizes the same storage/retrieval SPI as SQLite: normalized
record storage, candidate-only reads with core ``LexicalFeatures``, generation
scoped builds, validation, activation/rollback, and restore-gated pruning.
Postgres never supplies a lexical rank; core owns BM25 scoring and RRF.

Connection parameters come from ``index.backend_options`` or the environment
(``dsn_env`` names the environment variable).  No host, credential, or DSN is
embedded in core code.  A client object can be injected for offline tests;
the live driver (psycopg) is imported lazily only when no client is supplied.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import threading
from typing import Any, Mapping, Protocol, Sequence

from ..chunking import (
    Chunk,
    ChunkCandidate,
    chunk_document,
    chunk_id as _chunk_id,
    count_tokens as _count_chunk_tokens,
)
from ..connectors.base import BuildPlan, fingerprint_json
from ..errors import AmbiguousAliasError, CoreError, ConfigError, ErrorCode
from ..identity import parse_uri
from ..models import (
    Document,
    EmbedderBinding,
    IndexMetadata,
    PruneOutcome,
    PrunePlan,
    SessionConflict,
    SessionSourceState,
    SourceState,
    Turn,
)
from ..retrieval.lexical import (
    CorpusStatistics,
    LexicalCandidate,
    LexicalFeatures,
    PostgresLexicalFeatureBuilder,
    TermFrequency,
    lexical_index_config,
    lexical_query_config,
    phrase_offsets,
    scorer_for,
    tokenize_text,
)
from ..retrieval.pgvector import validate_vector_index_contract
from ..retrieval.vector import VectorLegUnavailable
from .build_planner import transition_plan
from ..sessions.models import (
    filter_session_conflicts,
    filter_session_states,
    filter_session_turns,
)
from .base import (
    ActivationResult,
    BuildReceipt,
    MigrationReport,
    ValidationReport,
)
from .postgres_schema import (
    DEFAULT_EMBEDDING_DIMENSIONS,
    DEFAULT_SCHEMA,
    GENERATION_SCOPED_TABLES,
    POSTGRES_TABLES,
    POSTGRES_SCHEMA_MAJOR,
    POSTGRES_SCHEMA_VERSION,
    drop_hnsw_ddl,
    hnsw_index_name,
    per_generation_hnsw_ddl,
    postgres_schema_checksum,
    postgres_schema_ddl,
    require_supported_migration_source,
    validate_embedding_dimensions,
    validate_generation_id,
)
from .receipts import evaluate_prune_gate, prune_blocked_error
from .sqlite import (
    _chunk_from_row,
    _document_from_row,
    _resolve_chunking_policy,
    _turn_from_row,
    metadata_from_dict,
)

POSTGRES_BACKEND_ID = "postgres"
DEFAULT_POSTGRES_DSN_ENV = "UNIFIED_CONTEXT_POSTGRES_DSN"
_GENERATION_LOCATOR_PREFIX = "postgres:generation/"


def _is_undefined_table_error(exc: Exception) -> bool:
    if getattr(exc, "sqlstate", None) == "42P01":
        return True
    diag = getattr(exc, "diag", None)
    if getattr(diag, "sqlstate", None) == "42P01":
        return True
    return exc.__class__.__name__ == "UndefinedTable"


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def generation_locator(generation_id: str) -> str:
    validate_generation_id(generation_id)
    return f"{_GENERATION_LOCATOR_PREFIX}{generation_id}"


def parse_generation_locator(value: object) -> str | None:
    if isinstance(value, (str, Path)):
        text = str(value)
        if text.startswith(_GENERATION_LOCATOR_PREFIX):
            return validate_generation_id(
                text[len(_GENERATION_LOCATOR_PREFIX) :]
            )
    return None


class PostgresClient(Protocol):
    def execute(self, sql: str, params: Sequence[Any] = ()) -> None: ...

    def fetchall(
        self, sql: str, params: Sequence[Any] = ()
    ) -> list[Mapping[str, Any]]: ...

    def fetchone(
        self, sql: str, params: Sequence[Any] = ()
    ) -> Mapping[str, Any] | None: ...

    def begin(self) -> None: ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...

    def close(self) -> None: ...


class DBAPIClient:
    """Thin DB-API client over psycopg, imported lazily."""

    def __init__(self, dsn: str) -> None:
        try:
            import psycopg  # type: ignore[import-not-found]
        except ImportError as exc:
            raise CoreError(
                ErrorCode.INDEX_UNAVAILABLE,
                "postgres driver is not installed",
                field_name="index.backend",
                reason="POSTGRES_DRIVER_UNAVAILABLE",
            ) from exc
        self._connection = psycopg.connect(dsn)
        self._connection.autocommit = False
        self._snapshot_started = False
        self._transaction_active = False
        self._lock = threading.RLock()

    def _reset_after_failure(self) -> None:
        """Roll back an aborted transaction and clear snapshot state."""

        self._snapshot_started = False
        self._transaction_active = False
        rollback = getattr(self._connection, "rollback", None)
        if callable(rollback):
            try:
                rollback()
            except Exception:
                pass

    def begin_read_snapshot(self) -> None:
        with self._lock:
            if self._snapshot_started:
                return
            try:
                if self._transaction_active:
                    # Queries before the snapshot opened an implicit psycopg
                    # transaction; end it before setting the snapshot mode.
                    self._connection.rollback()
                    self._transaction_active = False
                with self._connection.cursor() as cursor:
                    cursor.execute(
                        "BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
                    )
            except Exception:
                self._reset_after_failure()
                raise
            self._snapshot_started = True
            self._transaction_active = True

    def end_read_snapshot(self) -> None:
        """End any pinned read snapshot so a shared connection sees new commits."""

        with self._lock:
            if not self._snapshot_started:
                return
            self._snapshot_started = False
            self._transaction_active = False
            rollback = getattr(self._connection, "rollback", None)
            if callable(rollback):
                try:
                    rollback()
                except Exception:
                    pass

    def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        with self._lock:
            try:
                with self._connection.cursor() as cursor:
                    cursor.execute(sql, tuple(params))
            except Exception:
                self._reset_after_failure()
                raise
            self._transaction_active = True

    def fetchall(
        self, sql: str, params: Sequence[Any] = ()
    ) -> list[Mapping[str, Any]]:
        with self._lock:
            try:
                with self._connection.cursor() as cursor:
                    cursor.execute(sql, tuple(params))
                    columns = [column.name for column in cursor.description or ()]
                    rows = [
                        dict(zip(columns, row)) for row in cursor.fetchall()
                    ]
            except Exception:
                self._reset_after_failure()
                raise
            self._transaction_active = True
            return rows

    def fetchone(
        self, sql: str, params: Sequence[Any] = ()
    ) -> Mapping[str, Any] | None:
        rows = self.fetchall(sql, params)
        return rows[0] if rows else None

    def begin(self) -> None:
        with self._lock:
            if self._snapshot_started or self._transaction_active:
                self._connection.rollback()
                self._snapshot_started = False
                self._transaction_active = False
            if self._connection.autocommit:
                self._connection.autocommit = False

    def commit(self) -> None:
        with self._lock:
            try:
                self._connection.commit()
            finally:
                self._snapshot_started = False
                self._transaction_active = False

    def rollback(self) -> None:
        with self._lock:
            try:
                self._connection.rollback()
            finally:
                self._snapshot_started = False
                self._transaction_active = False

    def close(self) -> None:
        with self._lock:
            self._snapshot_started = False
            self._connection.close()


def _resolve_options(config: object | None) -> Mapping[str, Any]:
    index = getattr(config, "index", None)
    options = getattr(index, "backend_options", None) or {}
    if not isinstance(options, Mapping):
        raise ConfigError(
            "index.backend_options must be an object",
            field_name="index.backend_options",
            reason="POSTGRES_OPTIONS_INVALID",
        )
    return options


def resolve_dsn(config: object | None) -> str:
    options = _resolve_options(config)
    dsn = options.get("dsn")
    if isinstance(dsn, str) and dsn.strip():
        return dsn
    env_name = options.get("dsn_env", DEFAULT_POSTGRES_DSN_ENV)
    if not isinstance(env_name, str) or not env_name.strip():
        raise ConfigError(
            "postgres dsn_env must be a non-empty environment variable name",
            field_name="index.backend_options.dsn_env",
            reason="POSTGRES_DSN_ENV_INVALID",
        )
    value = os.environ.get(env_name)
    if not value:
        raise ConfigError(
            "postgres DSN is not configured",
            field_name="index.backend_options",
            reason="POSTGRES_DSN_UNAVAILABLE",
        )
    return value


def _client_for(
    config: object | None, client: PostgresClient | None
) -> PostgresClient:
    if client is not None:
        return client
    return DBAPIClient(resolve_dsn(config))


def _schema_name(config: object | None) -> str:
    schema = _resolve_options(config).get("schema", DEFAULT_SCHEMA)
    if not isinstance(schema, str):
        raise ConfigError(
            "postgres schema must be a string",
            field_name="index.backend_options.schema",
            reason="POSTGRES_SCHEMA_INVALID",
        )
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
        raise ConfigError(
            "postgres schema name is invalid",
            field_name="index.backend_options.schema",
            reason="POSTGRES_SCHEMA_INVALID",
        )
    if schema != DEFAULT_SCHEMA:
        raise ConfigError(
            "postgres backend supports only the public schema",
            field_name="index.backend_options.schema",
            reason="POSTGRES_SCHEMA_UNSUPPORTED",
        )
    return schema


def _embed_batch_size() -> int:
    raw = os.environ.get("UNIFIED_CONTEXT_EMBED_BATCH_SIZE", "64")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 64
    return value if value >= 1 else 64


def _embedding_dimensions_from_options(config: object | None) -> int:
    value = _resolve_options(config).get("embedding_dimensions")
    if value is None:
        bindings = getattr(getattr(config, "index", None), "backend_options", {})
        if isinstance(bindings, Mapping) and "embedding_dimensions" in bindings:
            value = bindings["embedding_dimensions"]
    try:
        return validate_embedding_dimensions(
            int(value) if value is not None else DEFAULT_EMBEDDING_DIMENSIONS
        )
    except (TypeError, ValueError):
        raise ConfigError(
            "postgres embedding_dimensions is invalid",
            field_name="index.backend_options.embedding_dimensions",
            reason="POSTGRES_EMBEDDING_DIMENSIONS_INVALID",
        ) from None


def _tokenizer(policy: object | None) -> object:
    tokenize = getattr(policy, "tokenize", None)
    return tokenize if callable(tokenize) else tokenize_text


def _text_search_config(policy: object | None) -> str:
    if policy is None:
        return "english"
    getter = getattr(policy, "lexical_profile", None)
    if callable(getter):
        profile = getter()
        config = getattr(profile, "text_search_config", "english")
        return str(config)
    return "english"


def _token_frequencies(tokens: Sequence[str]) -> str:
    counts: dict[str, int] = {}
    for token in tokens:
        counts[token] = counts.get(token, 0) + 1
    return _json(counts)


_DOCUMENT_JSONB_COLUMNS = (
    "identifiers",
    "legacy_aliases",
    "metadata",
    "authority",
    "epistemic",
    "reduction",
)
_TURN_JSONB_COLUMNS = (
    "files",
    "artifacts",
    "identifiers",
    "legacy_aliases",
)


def _normalize_jsonb_columns(
    row: Mapping[str, Any], columns: Sequence[str]
) -> dict[str, Any]:
    """Accept both text JSON (fake/SQLite shape) and decoded psycopg JSONB."""

    normalized = dict(row)
    for column in columns:
        if column not in normalized:
            continue
        value = normalized[column]
        if value is not None and not isinstance(value, (str, bytes, bytearray)):
            normalized[column] = json.dumps(
                value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
    return normalized


def _generation_db_sha256(
    documents: Sequence[Document],
    chunks: Sequence[Chunk],
    turns: Sequence[Turn],
) -> str:
    """Deterministic content digest stored in generation/manifest."""

    payload = {
        "documents": [
            document.to_dict()
            for document in sorted(documents, key=lambda item: item.uri)
        ],
        "chunks": [
            chunk.to_dict()
            for chunk in sorted(chunks, key=lambda item: item.chunk_id)
        ],
        "turns": [
            turn.to_dict() for turn in sorted(turns, key=lambda item: item.uri)
        ],
    }
    return hashlib.sha256(_json(payload).encode("utf-8")).hexdigest()


def _manifest_path_for(config: object | None, generation_id: str) -> Path | None:
    index = getattr(config, "index", None)
    index_path = getattr(index, "path", None)
    if index_path is None:
        return None
    try:
        base = Path(index_path).parent
    except TypeError:
        return None
    return base / "generations" / generation_id / "build-manifest.json"


def _verify_existing_schema(
    client: PostgresClient,
    *,
    schema: str,
    text_config: str,
    dimensions: int,
    checksum: str,
    applied_at: str,
) -> None:
    """Fail closed when an existing schema/catalog disagrees with config."""

    catalog_rows = client.fetchall(SQL_SCHEMA_CATALOG_TSV, (schema,))
    for row in catalog_rows:
        expression = str(row.get("expression") or "")
        if f"to_tsvector('{text_config}'::regconfig" not in expression:
            raise CoreError(
                ErrorCode.INDEX_SCHEMA_UNSUPPORTED,
                "existing postgres schema text search config differs from policy",
                field_name="index.backend_options.schema",
                reason="POSTGRES_SCHEMA_CONFIG_MISMATCH",
            )
    embedding_rows = client.fetchall(SQL_SCHEMA_CATALOG_EMBEDDING, (schema,))
    for row in embedding_rows:
        data_type = str(row.get("data_type") or "")
        match = re.fullmatch(r"vector\((\d+)\)", data_type)
        if match is not None and int(match.group(1)) != dimensions:
            raise CoreError(
                ErrorCode.INDEX_SCHEMA_UNSUPPORTED,
                "existing postgres embedding dimensions differ from configuration",
                field_name="index.backend_options.embedding_dimensions",
                reason="EMBEDDING_DIMENSIONS_MISMATCH",
            )
    migration_rows = client.fetchall(
        SQL_SELECT_SCHEMA_MIGRATION, (POSTGRES_SCHEMA_VERSION,)
    )
    if migration_rows:
        stored = str(migration_rows[0].get("checksum") or "")
        if stored != checksum:
            raise CoreError(
                ErrorCode.INDEX_SCHEMA_UNSUPPORTED,
                "existing postgres schema checksum differs from configuration",
                field_name="index.backend_options.schema",
                reason="POSTGRES_SCHEMA_CONFIG_MISMATCH",
            )
        return
    client.execute(
        SQL_INSERT_SCHEMA_MIGRATION,
        (POSTGRES_SCHEMA_VERSION, applied_at, checksum),
    )


# -- tagged SQL (comments are ignored by Postgres; the in-memory test double
# -- dispatches on the tag so offline tests exercise the same control flow).

SQL_INSERT_DOCUMENT = (
    "/* uc:insert_document */ INSERT INTO public.uc_document("
    "generation_id, uri, seq, silo, source, source_kind, source_instance, "
    "native_id, schema_version, title, body, token_count, term_frequencies, "
    "temporal, status, updated_at, observed_at, identifiers, display_path, "
    "legacy_aliases, metadata, content_sha256, redaction_count, authority, "
    "epistemic, reduction, authority_tier) VALUES ("
    "%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s::jsonb,"
    "%s,%s::jsonb,%s::jsonb,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s)"
)
SQL_INSERT_ALIAS = (
    "/* uc:insert_alias */ INSERT INTO public.uc_document_alias("
    "generation_id, alias, doc_uri, alias_kind, seq) VALUES (%s,%s,%s,%s,%s)"
)
SQL_INSERT_IDENTIFIER = (
    "/* uc:insert_identifier */ INSERT INTO public.uc_identifier("
    "generation_id, identifier, doc_uri, kind, normalized_value, seq) "
    "VALUES (%s,%s,%s,%s,%s,%s)"
)
SQL_INSERT_CHUNK = (
    "/* uc:insert_chunk */ INSERT INTO public.uc_chunk("
    "generation_id, chunk_id, document_uri, ordinal, seq, text, heading, "
    "token_count, term_frequencies, content_sha256, display_path, embedding) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s::vector)"
)
SQL_INSERT_TURN = (
    "/* uc:insert_turn */ INSERT INTO public.uc_turn("
    "generation_id, uri, session_uri, schema_version, silo, session_id, "
    "turn_index, seq, timestamp, title, prompt, summary, token_count, "
    "term_frequencies, files, artifacts, low_value, interrupted, identifiers, "
    "legacy_aliases, content_sha256) VALUES ("
    "%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,"
    "%s,%s,%s::jsonb,%s::jsonb,%s)"
)
SQL_INSERT_SESSION = (
    "/* uc:insert_session */ INSERT INTO public.uc_session("
    "generation_id, silo, session_id, session_uri, turn_count, content_sha256)"
    " VALUES (%s,%s,%s,%s,%s,%s)"
)
SQL_INSERT_SESSION_STATE = (
    "/* uc:insert_session_state */ INSERT INTO public.uc_session_state("
    "generation_id, silo, session_id, source_instance, producer_id, complete, "
    "turn_count, content_sha256, source_revision, observed_at) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
)
SQL_INSERT_SESSION_CONFLICT = (
    "/* uc:insert_conflict */ INSERT INTO public.uc_session_conflict("
    "generation_id, silo, session_id, source_instances, producer_ids, "
    "content_sha256_values, reason, detected_at) "
    "VALUES (%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s,%s)"
)
SQL_INSERT_SOURCE_STATE = (
    "/* uc:insert_source_state */ INSERT INTO public.uc_source_state("
    "generation_id, source_instance, state_json) VALUES (%s,%s,%s::jsonb)"
)
SQL_INSERT_IDENTITY = (
    "/* uc:insert_identity */ INSERT INTO public.uc_identity_map("
    "generation_id, uri, parsed_json) VALUES (%s,%s,%s::jsonb)"
)
SQL_CREATE_GENERATION = (
    "/* uc:create_generation */ INSERT INTO public.uc_generation("
    "generation_id, schema_version, state, built_at, created_at, metadata_json, "
    "chunker_version, tokenizer_id, document_count, chunk_count, "
    "session_turn_count, content_fingerprint, coverage_fingerprint, "
    "content_coverage_fingerprint, db_sha256) "
    "VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
)
SQL_INSERT_SCHEMA_MIGRATION = (
    "/* uc:schema_migration */ INSERT INTO public.uc_schema_migration("
    "version, applied_at, checksum) VALUES (%s, %s, %s) "
    "ON CONFLICT (version) DO NOTHING"
)
SQL_SELECT_SCHEMA_MIGRATION = (
    "/* uc:select_schema_migration */ SELECT version, applied_at, checksum "
    "FROM public.uc_schema_migration WHERE version = %s"
)
SQL_SCHEMA_CATALOG_TSV = (
    "/* uc:schema_catalog_tsv */ SELECT c.relname AS table_name, "
    "pg_get_expr(d.adbin, d.adrelid) AS expression "
    "FROM pg_attrdef d JOIN pg_attribute a ON a.attrelid = d.adrelid "
    "AND a.attnum = d.adnum JOIN pg_class c ON c.oid = d.adrelid "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = %s AND c.relname IN "
    "('uc_document', 'uc_chunk', 'uc_turn') AND a.attname = 'tsv' "
    "ORDER BY c.relname"
)
SQL_SCHEMA_CATALOG_EMBEDDING = (
    "/* uc:schema_catalog_embedding */ SELECT c.relname AS table_name, "
    "a.attname AS column_name, format_type(a.atttypid, a.atttypmod) AS data_type "
    "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = %s AND c.relname = 'uc_chunk' AND a.attname = 'embedding'"
)
SQL_UPDATE_GENERATION_HNSW = (
    "/* uc:update_generation_hnsw */ UPDATE public.uc_generation "
    "SET hnsw_index_name = %s WHERE generation_id = %s"
)
SQL_UPDATE_GENERATION_STATE = (
    "/* uc:update_generation_state */ UPDATE public.uc_generation "
    "SET state = %s WHERE generation_id = %s"
)
SQL_SELECT_GENERATION = (
    "/* uc:select_generation */ SELECT generation_id, schema_version, state, "
    "built_at, metadata_json, chunker_version, tokenizer_id, document_count, "
    "chunk_count, session_turn_count, content_fingerprint, "
    "coverage_fingerprint, content_coverage_fingerprint, db_sha256, "
    "hnsw_index_name FROM public.uc_generation WHERE generation_id = %s"
)
SQL_SELECT_ACTIVATION = (
    "/* uc:select_activation */ SELECT id, active_build_id, previous_build_id, "
    "updated_at, pointer_json FROM public.uc_activation WHERE id = 1"
)
SQL_UPSERT_ACTIVATION = (
    "/* uc:upsert_activation */ INSERT INTO public.uc_activation("
    "id, active_build_id, previous_build_id, updated_at, pointer_json) "
    "VALUES (1, %s, %s, %s, %s::jsonb) ON CONFLICT (id) DO UPDATE SET "
    "active_build_id = EXCLUDED.active_build_id, "
    "previous_build_id = EXCLUDED.previous_build_id, "
    "updated_at = EXCLUDED.updated_at, pointer_json = EXCLUDED.pointer_json"
)
SQL_UPSERT_PRUNE_PLAN = (
    "/* uc:upsert_prune_plan */ INSERT INTO public.uc_prune_plan("
    "build_id, plan_json, first_prune_authorized, updated_at) "
    "VALUES (%s, %s::jsonb, %s, %s) ON CONFLICT (build_id) DO UPDATE SET "
    "plan_json = EXCLUDED.plan_json, "
    "first_prune_authorized = EXCLUDED.first_prune_authorized, "
    "updated_at = EXCLUDED.updated_at"
)
SQL_SELECT_PRUNE_PLAN = (
    "/* uc:select_prune_plan */ SELECT build_id, plan_json, "
    "first_prune_authorized, updated_at FROM public.uc_prune_plan "
    "WHERE build_id = %s"
)
SQL_INSERT_RESTORE_RECEIPT = (
    "/* uc:insert_restore_receipt */ INSERT INTO public.uc_restore_receipt("
    "receipt_id, payload_json, recorded_at) VALUES (%s, %s::jsonb, %s) "
    "ON CONFLICT (receipt_id) DO UPDATE SET "
    "payload_json = EXCLUDED.payload_json, recorded_at = EXCLUDED.recorded_at"
)
SQL_SELECT_DOCUMENT = (
    "/* uc:select_document */ SELECT generation_id, uri, seq, silo, source, "
    "source_kind, source_instance, native_id, schema_version, title, body, "
    "token_count, term_frequencies, temporal, status, updated_at, observed_at, "
    "identifiers, display_path, legacy_aliases, metadata, content_sha256, "
    "redaction_count, authority, epistemic, reduction, authority_tier "
    "FROM public.uc_document WHERE generation_id = %s AND uri = %s"
)
SQL_SELECT_DOCUMENTS_BY_URIS = (
    "/* uc:select_documents_by_uris */ SELECT generation_id, uri, seq, silo, "
    "source, source_kind, source_instance, native_id, schema_version, title, "
    "body, token_count, term_frequencies, temporal, status, updated_at, "
    "observed_at, identifiers, display_path, legacy_aliases, metadata, "
    "content_sha256, redaction_count, authority, epistemic, reduction, "
    "authority_tier FROM public.uc_document WHERE generation_id = %s "
    "AND uri = ANY(%s)"
)
SQL_SELECT_ALL_DOCUMENTS = (
    "/* uc:select_all_documents */ SELECT generation_id, uri, seq, silo, "
    "source, source_kind, source_instance, native_id, schema_version, title, "
    "body, token_count, term_frequencies, temporal, status, updated_at, "
    "observed_at, identifiers, display_path, legacy_aliases, metadata, "
    "content_sha256, redaction_count, authority, epistemic, reduction, "
    "authority_tier FROM public.uc_document WHERE generation_id = %s "
    "ORDER BY seq"
)
SQL_SELECT_ALIAS_URIS = (
    "/* uc:select_alias_uris */ SELECT DISTINCT a.doc_uri FROM "
    "public.uc_document_alias a JOIN public.uc_document d ON "
    "d.generation_id = a.generation_id AND d.uri = a.doc_uri "
    "WHERE a.generation_id = %s AND a.alias = %s AND "
    "(%s::text IS NULL OR d.silo = %s) ORDER BY a.doc_uri"
)
SQL_IDENTIFIER_SEARCH = (
    "/* uc:identifier_search */ SELECT i.doc_uri FROM public.uc_identifier i "
    "JOIN public.uc_document d ON d.generation_id = i.generation_id AND "
    "d.uri = i.doc_uri WHERE i.generation_id = %s AND i.identifier = %s "
    "AND (%s::text IS NULL OR d.silo = %s) ORDER BY i.seq LIMIT %s"
)
SQL_LEXICAL_TSV_CANDIDATES = (
    "/* uc:lexical_tsv_candidates */ SELECT generation_id, uri, seq, title, "
    "body, token_count, term_frequencies FROM public.uc_document "
    "WHERE generation_id = %s AND tsv @@ plainto_tsquery(%s::regconfig, %s) "
    "ORDER BY seq LIMIT %s"
)
SQL_LEXICAL_FALLBACK_CANDIDATES = (
    "/* uc:lexical_fallback_candidates */ SELECT generation_id, uri, seq, "
    "title, body, token_count, term_frequencies FROM public.uc_document "
    "WHERE generation_id = %s AND term_frequencies ?| %s ORDER BY seq LIMIT %s"
)
SQL_CHUNK_TSV_CANDIDATES = (
    "/* uc:chunk_tsv_candidates */ SELECT chunk_id, document_uri, ordinal, "
    "seq, text, heading, token_count, term_frequencies FROM public.uc_chunk "
    "WHERE generation_id = %s AND tsv @@ plainto_tsquery(%s::regconfig, %s) "
    "ORDER BY seq LIMIT %s"
)
SQL_CHUNK_FALLBACK_CANDIDATES = (
    "/* uc:chunk_fallback_candidates */ SELECT chunk_id, document_uri, "
    "ordinal, seq, text, heading, token_count, term_frequencies "
    "FROM public.uc_chunk WHERE generation_id = %s "
    "AND term_frequencies ?| %s ORDER BY seq LIMIT %s"
)
SQL_CORPUS_STATS = (
    "/* uc:corpus_stats */ SELECT COUNT(*) AS document_count, "
    "COALESCE(AVG(token_count), 0.0) AS average_document_length "
    "FROM public.uc_document WHERE generation_id = %s"
)
SQL_CHUNK_CORPUS_STATS = (
    "/* uc:chunk_corpus_stats */ SELECT COUNT(*) AS document_count, "
    "COALESCE(AVG(token_count), 0.0) AS average_document_length "
    "FROM public.uc_chunk WHERE generation_id = %s"
)
SQL_TERM_STATS = (
    "/* uc:term_stats */ SELECT entry.key AS term, COUNT(*) AS df, "
    "SUM(entry.value::int) AS cf FROM public.uc_document, "
    "LATERAL jsonb_each_text(term_frequencies) AS entry "
    "WHERE generation_id = %s AND entry.key = ANY(%s) GROUP BY entry.key"
)
SQL_CHUNK_TERM_STATS = (
    "/* uc:chunk_term_stats */ SELECT entry.key AS term, COUNT(*) AS df, "
    "SUM(entry.value::int) AS cf FROM public.uc_chunk, "
    "LATERAL jsonb_each_text(term_frequencies) AS entry "
    "WHERE generation_id = %s AND entry.key = ANY(%s) GROUP BY entry.key"
)
SQL_PHRASE_TERMS = (
    "/* uc:phrase_terms */ SELECT generation_id, uri, seq, title, body, "
    "token_count, term_frequencies FROM public.uc_document "
    "WHERE generation_id = %s AND term_frequencies ?& %s ORDER BY seq"
)
SQL_CHUNK_PHRASE_TERMS = (
    "/* uc:chunk_phrase_terms */ SELECT chunk_id, document_uri, ordinal, seq, "
    "text, heading, token_count, term_frequencies FROM public.uc_chunk "
    "WHERE generation_id = %s AND term_frequencies ?& %s ORDER BY seq"
)
SQL_CHUNKS_FOR_DOCUMENT = (
    "/* uc:select_chunks_for_document */ SELECT chunk_id, document_uri, "
    "ordinal, text, heading, token_count, content_sha256 FROM public.uc_chunk "
    "WHERE generation_id = %s AND document_uri = %s ORDER BY ordinal"
)
SQL_SELECT_ALL_CHUNKS = (
    "/* uc:select_all_chunks */ SELECT chunk_id, document_uri, ordinal, seq, "
    "text, heading, token_count, content_sha256 FROM public.uc_chunk "
    "WHERE generation_id = %s ORDER BY seq"
)
SQL_SELECT_TURNS = (
    "/* uc:select_turns */ SELECT generation_id, uri, session_uri, "
    "schema_version, silo, session_id, turn_index, seq, timestamp, title, "
    "prompt, summary, token_count, term_frequencies, files, artifacts, "
    "low_value, interrupted, identifiers, legacy_aliases, content_sha256 "
    "FROM public.uc_turn WHERE generation_id = %s AND silo = %s "
    "AND session_id = %s AND (%s::int IS NULL OR turn_index = %s) "
    "ORDER BY turn_index"
)
SQL_SELECT_ALL_TURNS = (
    "/* uc:select_all_turns */ SELECT generation_id, uri, session_uri, "
    "schema_version, silo, session_id, turn_index, seq, timestamp, title, "
    "prompt, summary, token_count, term_frequencies, files, artifacts, "
    "low_value, interrupted, identifiers, legacy_aliases, content_sha256 "
    "FROM public.uc_turn WHERE generation_id = %s ORDER BY seq"
)
SQL_SELECT_CONFLICTS = (
    "/* uc:select_conflicts */ SELECT generation_id, silo, session_id, "
    "source_instances, producer_ids, content_sha256_values, reason, "
    "detected_at FROM public.uc_session_conflict WHERE generation_id = %s "
    "ORDER BY silo, session_id"
)
SQL_SELECT_SESSION_STATES = (
    "/* uc:select_session_states */ SELECT generation_id, silo, session_id, "
    "source_instance, producer_id, complete, turn_count, content_sha256, "
    "source_revision, observed_at FROM public.uc_session_state "
    "WHERE generation_id = %s ORDER BY silo, session_id, source_instance, "
    "producer_id"
)
SQL_SELECT_FIRST_PRUNE_HISTORY = (
    "/* uc:select_first_prune_history */ SELECT build_id FROM "
    "public.uc_prune_plan WHERE first_prune_authorized = TRUE LIMIT 1"
)
SQL_SELECT_TOMBSTONES = (
    "/* uc:select_tombstones */ SELECT tombstones.* FROM public.uc_tombstone "
    "tombstones WHERE generation_id = %s ORDER BY recorded_at"
)
SQL_LIST_TABLES = (
    "/* uc:list_tables */ SELECT table_name FROM information_schema.tables "
    "WHERE table_schema = %s"
)
SQL_VALIDATE_COUNTS = (
    "/* uc:validate_counts */ SELECT "
    "(SELECT COUNT(*) FROM public.uc_document WHERE generation_id = %s) AS document_count, "
    "(SELECT COUNT(*) FROM public.uc_chunk WHERE generation_id = %s) AS chunk_count, "
    "(SELECT COUNT(*) FROM public.uc_turn WHERE generation_id = %s) AS session_turn_count, "
    "(SELECT COUNT(DISTINCT doc_uri) FROM public.uc_document_alias WHERE generation_id = %s) AS alias_count, "
    "(SELECT COUNT(*) FROM public.uc_document WHERE generation_id = %s AND tsv IS NOT NULL) AS fts_document_count, "
    "(SELECT COUNT(*) FROM public.uc_chunk WHERE generation_id = %s AND tsv IS NOT NULL) AS fts_chunk_count, "
    "(SELECT COUNT(*) FROM public.uc_turn WHERE generation_id = %s AND tsv IS NOT NULL) AS session_fts_count, "
    "g.document_count AS generation_document_count, "
    "g.chunk_count AS generation_chunk_count, "
    "g.session_turn_count AS generation_turn_count "
    "FROM public.uc_generation g WHERE g.generation_id = %s"
)
SQL_VALIDATE_FOREIGN_KEYS = (
    "/* uc:validate_foreign_keys */ SELECT "
    "(SELECT COUNT(*) FROM public.uc_document_alias a LEFT JOIN public.uc_document d "
    "ON d.generation_id = a.generation_id AND d.uri = a.doc_uri "
    "WHERE a.generation_id = %s AND d.uri IS NULL) AS dangling_aliases, "
    "(SELECT COUNT(*) FROM public.uc_identifier i LEFT JOIN public.uc_document d "
    "ON d.generation_id = i.generation_id AND d.uri = i.doc_uri "
    "WHERE i.generation_id = %s AND d.uri IS NULL) AS dangling_identifiers, "
    "(SELECT COUNT(*) FROM public.uc_chunk c LEFT JOIN public.uc_document d "
    "ON d.generation_id = c.generation_id AND d.uri = c.document_uri "
    "WHERE c.generation_id = %s AND d.uri IS NULL) AS dangling_chunks, "
    "(SELECT COUNT(*) FROM public.uc_turn t LEFT JOIN public.uc_session s "
    "ON s.generation_id = t.generation_id AND s.silo = t.silo "
    "AND s.session_id = t.session_id "
    "WHERE t.generation_id = %s AND s.session_id IS NULL) AS dangling_turns, "
    "(SELECT COUNT(*) FROM public.uc_document x LEFT JOIN public.uc_generation g "
    "ON g.generation_id = x.generation_id WHERE g.generation_id IS NULL) "
    "AS orphan_document_rows, "
    "(SELECT COUNT(*) FROM public.uc_document_alias x LEFT JOIN public.uc_generation g "
    "ON g.generation_id = x.generation_id WHERE g.generation_id IS NULL) "
    "AS orphan_document_alias_rows, "
    "(SELECT COUNT(*) FROM public.uc_identifier x LEFT JOIN public.uc_generation g "
    "ON g.generation_id = x.generation_id WHERE g.generation_id IS NULL) "
    "AS orphan_identifier_rows, "
    "(SELECT COUNT(*) FROM public.uc_chunk x LEFT JOIN public.uc_generation g "
    "ON g.generation_id = x.generation_id WHERE g.generation_id IS NULL) "
    "AS orphan_chunk_rows, "
    "(SELECT COUNT(*) FROM public.uc_source_state x LEFT JOIN public.uc_generation g "
    "ON g.generation_id = x.generation_id WHERE g.generation_id IS NULL) "
    "AS orphan_source_state_rows, "
    "(SELECT COUNT(*) FROM public.uc_identity_map x LEFT JOIN public.uc_generation g "
    "ON g.generation_id = x.generation_id WHERE g.generation_id IS NULL) "
    "AS orphan_identity_map_rows, "
    "(SELECT COUNT(*) FROM public.uc_tombstone x LEFT JOIN public.uc_generation g "
    "ON g.generation_id = x.generation_id WHERE g.generation_id IS NULL) "
    "AS orphan_tombstone_rows, "
    "(SELECT COUNT(*) FROM public.uc_session x LEFT JOIN public.uc_generation g "
    "ON g.generation_id = x.generation_id WHERE g.generation_id IS NULL) "
    "AS orphan_session_rows, "
    "(SELECT COUNT(*) FROM public.uc_turn x LEFT JOIN public.uc_generation g "
    "ON g.generation_id = x.generation_id WHERE g.generation_id IS NULL) "
    "AS orphan_turn_rows, "
    "(SELECT COUNT(*) FROM public.uc_session_conflict x "
    "LEFT JOIN public.uc_generation g "
    "ON g.generation_id = x.generation_id WHERE g.generation_id IS NULL) "
    "AS orphan_session_conflict_rows, "
    "(SELECT COUNT(*) FROM public.uc_session_state x "
    "LEFT JOIN public.uc_generation g "
    "ON g.generation_id = x.generation_id WHERE g.generation_id IS NULL) "
    "AS orphan_session_state_rows"
)
SQL_VALIDATE_READ_QUERY = (
    "/* uc:validate_read_query */ SELECT "
    "(SELECT COUNT(*) FROM public.uc_document WHERE generation_id = %s) AS document_count, "
    "(SELECT COUNT(*) FROM public.uc_chunk WHERE generation_id = %s AND tsv @@ "
    "plainto_tsquery(%s::regconfig, COALESCE((SELECT title FROM public.uc_document "
    "WHERE generation_id = %s ORDER BY seq LIMIT 1), ''))) AS chunk_hits "
    "FROM public.uc_generation WHERE generation_id = %s"
)


def _parse_json(value: object) -> Any:
    if isinstance(value, str):
        return json.loads(value)
    return value


def _authority_tier(document: Document) -> int:
    value = None
    if document.authority is not None:
        value = document.authority.authority_tier
    if isinstance(value, str):
        match = re.fullmatch(r"tier-?([1-7])", value)
        if match:
            return int(match.group(1))
        if value.isdigit() and 1 <= int(value) <= 7:
            return int(value)
    return 2


def _validate_chunk_records(
    *,
    policy: object | None,
    eligible_documents: Sequence[Document],
    chunks: Sequence[object] | None,
) -> tuple[tuple[Chunk, ...], object]:
    chunking_policy = _resolve_chunking_policy(policy)
    if chunks is None:
        generated: list[Chunk] = []
        for document in eligible_documents:
            generated.extend(chunk_document(document, policy=policy))
        return tuple(generated), chunking_policy
    chunk_records = tuple(chunks)
    eligible_uris = {document.uri for document in eligible_documents}
    documents_with_chunks: set[str] = set()
    exempt_short_documents: set[str] = set()
    for document in eligible_documents:
        generated_chunks = chunk_document(document, policy=policy)
        if generated_chunks:
            documents_with_chunks.add(document.uri)
        if not generated_chunks or any(
            chunk.token_count < chunking_policy.min_tokens
            for chunk in generated_chunks
        ):
            exempt_short_documents.add(document.uri)
    seen_chunk_ids: set[str] = set()
    ordinals_by_document: dict[str, list[int]] = {}
    for chunk in chunk_records:
        if not isinstance(chunk, Chunk):
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "chunks must contain Chunk values",
                field_name="chunks",
                reason="CHUNK_INPUT_INVALID",
            )
        if chunk.document_uri not in eligible_uris:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "chunk parent document is not eligible for this build",
                field_name="chunks",
                reason="CHUNK_PARENT_INVALID",
            )
        if not isinstance(chunk.text, str) or not chunk.text.strip():
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "chunk text must be non-empty",
                field_name="chunks",
                reason="CHUNK_INPUT_INVALID",
            )
        if not isinstance(chunk.heading, str):
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "chunk heading must be a string",
                field_name="chunks",
                reason="CHUNK_INPUT_INVALID",
            )
        if (
            isinstance(chunk.ordinal, bool)
            or not isinstance(chunk.ordinal, int)
            or chunk.ordinal < 0
        ):
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "chunk ordinal must be a non-negative integer",
                field_name="chunks",
                reason="CHUNK_INPUT_INVALID",
            )
        if chunk.chunk_id != _chunk_id(chunk.document_uri, chunk.ordinal):
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "chunk_id must match document_uri and ordinal",
                field_name="chunks",
                reason="CHUNK_INPUT_INVALID",
            )
        if chunk.content_sha256 != hashlib.sha256(chunk.text.encode()).hexdigest():
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "chunk content_sha256 does not match text",
                field_name="chunks",
                reason="CHUNK_INPUT_INVALID",
            )
        if chunk.token_count != _count_chunk_tokens(
            chunk.text, tokenizer_id=chunking_policy.tokenizer_id
        ):
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "chunk token_count does not match tokenizer",
                field_name="chunks",
                reason="CHUNK_INPUT_INVALID",
            )
        if chunk.token_count > chunking_policy.max_tokens or (
            chunk.token_count < chunking_policy.min_tokens
            and chunk.document_uri not in exempt_short_documents
        ):
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "chunk token_count is outside min_tokens/max_tokens",
                field_name="chunks",
                reason="CHUNK_INPUT_INVALID",
            )
        if (
            chunk.chunk_id in seen_chunk_ids
            or chunk.ordinal in ordinals_by_document.get(chunk.document_uri, [])
        ):
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "duplicate chunk identity or ordinal",
                field_name="chunks",
                reason="CHUNK_IDENTITY_DUPLICATE",
            )
        seen_chunk_ids.add(chunk.chunk_id)
        ordinals_by_document.setdefault(chunk.document_uri, []).append(chunk.ordinal)
    for ordinals in ordinals_by_document.values():
        if sorted(ordinals) != list(range(len(ordinals))):
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "chunk ordinals must be contiguous from zero",
                field_name="chunks",
                reason="CHUNK_INPUT_INVALID",
            )
    missing = sorted(
        uri for uri in documents_with_chunks if uri not in ordinals_by_document
    )
    if missing:
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "explicit chunks must cover every eligible document",
            field_name="chunks",
            reason="CHUNK_INPUT_INVALID",
        )
    return chunk_records, chunking_policy


class PostgresIndexWriter:
    """Build a new generation side by side using tagged SQL."""

    def __init__(
        self,
        *,
        policy: object | None = None,
        config: object | None = None,
        client: PostgresClient | None = None,
        embedder: object | None = None,
        schema: str | None = None,
    ) -> None:
        self.policy = policy
        self.config = config
        self._client = client
        self._owns_client = client is None
        self._closed = False
        self.embedder = embedder
        self.schema = schema

    def _get_client(self) -> PostgresClient:
        if self._closed:
            raise CoreError(
                ErrorCode.INDEX_UNAVAILABLE,
                "postgres writer is closed",
                field_name="index",
                reason="CLIENT_CLOSED",
            )
        if self._client is None:
            self._client = _client_for(self.config, None)
            self._owns_client = True
        return self._client

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._owns_client and self._client is not None:
            close = getattr(self._client, "close", None)
            if callable(close):
                close()

    def build(
        self,
        plan: BuildPlan,
        documents: Sequence[Document],
        turns: Sequence[Turn],
        metadata: IndexMetadata,
        destination: str | Path,
        *,
        chunks: Sequence[Chunk] | None = None,
    ) -> BuildReceipt:
        destination_path = Path(destination)
        if destination_path.suffix == ".db":
            generation_dir = destination_path.parent
        else:
            generation_dir = destination_path
        generation_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if dict(metadata.build_modes) != dict(plan.source_modes):
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "metadata build_modes must equal the complete BuildPlan map",
                field_name="build_modes",
                reason="BUILD_MODE_MISMATCH",
            )
        generation_id = validate_generation_id(metadata.index_build_id)
        eligible_documents = tuple(
            document
            for document in documents
            if document.reduction is None or document.reduction.index_eligible
        )
        conflict_keys = {
            (conflict.silo, conflict.session_id)
            for conflict in getattr(plan, "session_conflicts", ())
        }
        eligible_turns = tuple(
            turn
            for turn in turns
            if (turn.silo, turn.session_id) not in conflict_keys
        )
        chunk_records, chunking_policy = _validate_chunk_records(
            policy=self.policy,
            eligible_documents=eligible_documents,
            chunks=chunks,
        )
        metadata = replace(
            metadata,
            backend_id=POSTGRES_BACKEND_ID,
            document_count=len(eligible_documents),
            session_turn_count=len(eligible_turns),
            chunk_count=len(chunk_records),
            chunker_version=chunking_policy.chunker_version,
            tokenizer_id=chunking_policy.tokenizer_id,
            redaction_count=sum(
                document.redaction_count for document in eligible_documents
            ),
        )
        config = self.config
        schema = self.schema or _schema_name(config)
        dimensions = _embedding_dimensions_from_options(config)
        text_config = _text_search_config(self.policy)

        embeddings: tuple[tuple[float, ...] | None, ...]
        degraded = bool(getattr(metadata, "degraded", False)) or bool(
            getattr(plan, "degraded", False)
        )
        warnings = list(getattr(metadata, "warnings", ())) + [
            warning for warning in getattr(plan, "warnings", ()) if warning not in getattr(metadata, "warnings", ())
        ]
        if self.embedder is not None and chunk_records and callable(
            getattr(self.embedder, "embed_texts", None)
        ):
            try:
                batch_size = _embed_batch_size()
                collected: list[tuple[float, ...]] = []
                for start in range(0, len(chunk_records), batch_size):
                    batch_texts = [
                        chunk.text
                        for chunk in chunk_records[start : start + batch_size]
                    ]
                    embedded = None
                    last_error: Exception | None = None
                    for attempt in range(3):
                        try:
                            embedded = self.embedder.embed_texts(  # type: ignore[attr-defined]
                                batch_texts
                            )
                            break
                        except VectorLegUnavailable as exc:
                            last_error = exc
                            if attempt < 2:
                                import time as _time

                                _time.sleep(0.5 * (attempt + 1))
                    if embedded is None:
                        if last_error is not None:
                            raise last_error
                        raise VectorLegUnavailable("EMBEDDER_UNAVAILABLE")
                    if len(embedded) != len(batch_texts):
                        raise VectorLegUnavailable("EMBEDDER_RESPONSE_INVALID")
                    collected.extend(embedded)
                if len(collected) != len(chunk_records):
                    raise VectorLegUnavailable("EMBEDDER_RESPONSE_INVALID")
                embeddings = tuple(collected)
                binding_getter = getattr(self.embedder, "binding", None)
                binding = binding_getter() if callable(binding_getter) else None
                if isinstance(binding, EmbedderBinding):
                    metadata = replace(
                        metadata, embedder_bindings=(binding,)
                    )
            except VectorLegUnavailable:
                embeddings = tuple(None for _ in chunk_records)
                degraded = True
                if "VECTOR_UNAVAILABLE" not in warnings:
                    warnings.append("VECTOR_UNAVAILABLE")
                if "LEXICAL_ONLY" not in warnings:
                    warnings.append("LEXICAL_ONLY")
        else:
            embeddings = tuple(None for _ in chunk_records)
        metadata = replace(
            metadata,
            degraded=degraded,
            warnings=tuple(warnings),
        )

        tokenize = _tokenizer(self.policy)
        client = self._get_client()
        client.begin()
        try:
            for statement in postgres_schema_ddl(
                text_search_config=text_config,
                embedding_dimensions=dimensions,
                schema=schema,
            ):
                client.execute(f"/* uc:apply_ddl */ {statement}")
            _verify_existing_schema(
                client,
                schema=schema,
                text_config=text_config,
                dimensions=dimensions,
                checksum=postgres_schema_checksum(
                    text_config, dimensions, schema
                ),
                applied_at=metadata.built_at,
            )
            db_hash = _generation_db_sha256(
                eligible_documents, chunk_records, eligible_turns
            )
            client.execute(
                SQL_CREATE_GENERATION,
                (
                    generation_id,
                    POSTGRES_SCHEMA_VERSION,
                    "BUILDING",
                    metadata.built_at,
                    _now(),
                    _json(metadata.to_dict()),
                    metadata.chunker_version,
                    metadata.tokenizer_id,
                    metadata.document_count,
                    metadata.chunk_count,
                    metadata.session_turn_count,
                    metadata.content_fingerprint,
                    metadata.coverage_fingerprint,
                    metadata.content_coverage_fingerprint,
                    db_hash,
                ),
            )
            seq = 0
            for document in eligible_documents:
                seq += 1
                identifiers_payload = [item.to_dict() for item in document.identifiers]
                tokens = tuple(tokenize(f"{document.title}\n{document.body}"))
                client.execute(
                    SQL_INSERT_DOCUMENT,
                    (
                        generation_id,
                        document.uri,
                        seq,
                        document.silo,
                        document.source_kind,
                        document.source_kind,
                        document.source_instance,
                        document.native_id,
                        document.schema_version,
                        document.title,
                        document.body,
                        len(tokens),
                        _token_frequencies(tokens),
                        document.temporal,
                        document.status,
                        document.updated_at,
                        document.observed_at,
                        _json(identifiers_payload),
                        document.display_path,
                        _json(list(document.legacy_aliases)),
                        _json(dict(document.metadata)),
                        document.content_sha256,
                        document.redaction_count,
                        _json(document.authority.to_dict()) if document.authority else None,
                        _json(document.epistemic.to_dict()) if document.epistemic else None,
                        _json(document.reduction.to_dict()) if document.reduction else None,
                        _authority_tier(document),
                    ),
                )
                alias_values: list[tuple[str, str]] = [
                    (alias, "legacy_alias") for alias in document.legacy_aliases
                ]
                collection_aliases = document.metadata.get("collection_aliases", ())
                if isinstance(collection_aliases, (list, tuple)):
                    for alias in collection_aliases:
                        if isinstance(alias, str):
                            alias_values.append((alias, "collection_alias"))
                for alias, kind in alias_values:
                    client.execute(
                        SQL_INSERT_ALIAS,
                        (generation_id, alias, document.uri, kind, seq),
                    )
                identifier_rows = [
                    (item.value, item.kind, item.normalized_value)
                    for item in document.identifiers
                ]
                identifier_rows.append((document.native_id, "native_id", None))
                for alias in document.legacy_aliases:
                    identifier_rows.append((alias, "legacy_alias", None))
                for identifier, kind, normalized in identifier_rows:
                    if not identifier:
                        continue
                    client.execute(
                        SQL_INSERT_IDENTIFIER,
                        (
                            generation_id,
                            identifier,
                            document.uri,
                            kind,
                            normalized,
                            seq,
                        ),
                    )
                parsed = parse_uri(document.uri)
                client.execute(
                    SQL_INSERT_IDENTITY,
                    (
                        generation_id,
                        document.uri,
                        _json(
                            {
                                "kind": type(parsed).__name__,
                                "silo": parsed.silo,
                                "source_kind": getattr(parsed, "source_kind", None),
                                "source_id": getattr(parsed, "source_id", None),
                                "native_id": getattr(parsed, "native_id", None),
                            }
                        ),
                    ),
                )
            display_paths = {
                document.uri: document.display_path for document in eligible_documents
            }
            chunk_seq = 0
            for chunk, embedding in zip(chunk_records, embeddings):
                chunk_seq += 1
                tokens = tuple(tokenize(chunk.text))
                vector_literal = None
                if embedding is not None:
                    if len(embedding) != dimensions:
                        raise CoreError(
                            ErrorCode.VECTOR_MODEL_MISMATCH,
                            "embedding dimensions do not match the vector schema",
                            field_name="embedding",
                            reason="VECTOR_MODEL_MISMATCH",
                        )
                    vector_literal = "[" + ",".join(
                        format(float(value), ".9g") for value in embedding
                    ) + "]"
                client.execute(
                    SQL_INSERT_CHUNK,
                    (
                        generation_id,
                        chunk.chunk_id,
                        chunk.document_uri,
                        chunk.ordinal,
                        chunk_seq,
                        chunk.text,
                        chunk.heading,
                        len(tokens),
                        _token_frequencies(tokens),
                        chunk.content_sha256,
                        display_paths.get(chunk.document_uri, ""),
                        vector_literal,
                    ),
                )
            turn_seq = 0
            for turn in eligible_turns:
                turn_seq += 1
                tokens = tuple(
                    tokenize(f"{turn.title} {turn.prompt} {turn.summary}")
                )
                client.execute(
                    SQL_INSERT_TURN,
                    (
                        generation_id,
                        turn.uri,
                        turn.session_uri,
                        turn.schema_version,
                        turn.silo,
                        turn.session_id,
                        turn.turn_index,
                        turn_seq,
                        turn.timestamp,
                        turn.title,
                        turn.prompt,
                        turn.summary,
                        len(tokens),
                        _token_frequencies(tokens),
                        _json(list(turn.files)),
                        _json(list(turn.artifacts)),
                        bool(turn.low_value),
                        bool(turn.interrupted),
                        _json([item.to_dict() for item in turn.identifiers]),
                        _json(list(turn.legacy_aliases)),
                        turn.content_sha256,
                    ),
                )
                parsed = parse_uri(turn.uri)
                client.execute(
                    SQL_INSERT_IDENTITY,
                    (
                        generation_id,
                        turn.uri,
                        _json(
                            {
                                "kind": type(parsed).__name__,
                                "silo": parsed.silo,
                                "session_id": parsed.session_id,
                                "turn_index": parsed.turn_index,
                            }
                        ),
                    ),
                )
            # Session summary rows for each session with turns.
            by_session: dict[tuple[str, str], list[Turn]] = {}
            for turn in eligible_turns:
                by_session.setdefault((turn.silo, turn.session_id), []).append(turn)
            for (silo, session_id), group in by_session.items():
                client.execute(
                    SQL_INSERT_SESSION,
                    (
                        generation_id,
                        silo,
                        session_id,
                        group[0].session_uri,
                        len(group),
                        group[0].content_sha256,
                    ),
                )
            for state in getattr(plan, "session_states", ()):
                client.execute(
                    SQL_INSERT_SESSION_STATE,
                    (
                        generation_id,
                        state.silo,
                        state.session_id,
                        state.source_instance,
                        state.producer_id,
                        bool(state.complete),
                        state.turn_count,
                        state.content_sha256,
                        state.source_revision,
                        state.observed_at,
                    ),
                )
            for conflict in getattr(plan, "session_conflicts", ()):
                client.execute(
                    SQL_INSERT_SESSION_CONFLICT,
                    (
                        generation_id,
                        conflict.silo,
                        conflict.session_id,
                        _json(list(conflict.source_instances)),
                        _json(list(conflict.producer_ids)),
                        _json(list(conflict.content_sha256_values)),
                        conflict.reason,
                        conflict.detected_at,
                    ),
                )
            for state in metadata.source_states:
                client.execute(
                    SQL_INSERT_SOURCE_STATE,
                    (generation_id, state.source_instance, _json(state.to_dict())),
                )
            hnsw_name: str | None = None
            if any(embedding is not None for embedding in embeddings):
                hnsw_name = hnsw_index_name(generation_id)
                client.execute(
                    per_generation_hnsw_ddl(
                        generation_id, schema=schema, m=16, ef_construction=64
                    ),
                    (),
                )
                client.execute(
                    SQL_UPDATE_GENERATION_HNSW,
                    (hnsw_name, generation_id),
                )
            client.execute(
                SQL_UPDATE_GENERATION_STATE, ("READY", generation_id)
            )
            client.commit()
        except Exception:
            client.rollback()
            raise

        manifest_dir = generation_dir
        manifest_payload = {
            "build_id": metadata.index_build_id,
            "schema_version": POSTGRES_SCHEMA_VERSION,
            "backend_id": POSTGRES_BACKEND_ID,
            "core_version": metadata.core_version,
            "contract_version": metadata.contract_version,
            "config_fingerprint": metadata.config_fingerprint,
            "policy_fingerprint": metadata.policy_fingerprint,
            "built_at": metadata.built_at,
            "build_modes": dict(metadata.build_modes),
            "document_count": metadata.document_count,
            "session_turn_count": metadata.session_turn_count,
            "chunk_count": metadata.chunk_count,
            "chunker_version": metadata.chunker_version,
            "tokenizer_id": metadata.tokenizer_id,
            "redaction_count": metadata.redaction_count,
            "hnsw_index_name": hnsw_name,
            "generation_locator": generation_locator(generation_id),
            "prune_plan": metadata.prune_plan.to_dict(),
            "publishable": metadata.publishable,
            "degraded": metadata.degraded,
            "warnings": list(metadata.warnings),
            "source_requirements": dict(metadata.source_requirements),
            "source_completeness": {
                source_id: completeness.to_dict()
                for source_id, completeness in metadata.source_completeness.items()
            },
            "embedder_bindings": [
                binding.to_dict() for binding in metadata.embedder_bindings
            ],
            "db_sha256": db_hash,
        }
        manifest_path = manifest_dir / "build-manifest.json"
        manifest_path.write_text(
            json.dumps(manifest_payload, sort_keys=True, indent=2, allow_nan=False)
            + "\n"
        )
        return BuildReceipt(
            build_id=metadata.index_build_id,
            generation_dir=str(generation_dir),
            index_path=generation_locator(generation_id),
            source_modes=dict(metadata.build_modes),
            additions=plan.additions,
            updates=plan.updates,
            absence_candidates=plan.absence_candidates,
            explicit_deletions=plan.explicit_deletions,
            carry_forward=plan.carry_forward,
            content_fingerprint=metadata.content_fingerprint,
            coverage_fingerprint=metadata.coverage_fingerprint,
            content_coverage_fingerprint=metadata.content_coverage_fingerprint,
            prune_plan=metadata.prune_plan,
            document_count=metadata.document_count,
            session_turn_count=metadata.session_turn_count,
            redaction_count=metadata.redaction_count,
            db_sha256=db_hash,
            manifest_path=str(manifest_path),
            activated=False,
            publishable=plan.publishable,
            degraded=metadata.degraded,
            warnings=tuple(metadata.warnings),
            source_requirements=dict(
                getattr(plan, "source_requirements", {})
            ),
            source_completeness={
                state.source_instance: state.completeness
                for state in metadata.source_states
            },
        )


class _ReaderVectorClient:
    """Adapt a reader's pinned snapshot fetch to the vector provider SPI."""

    def __init__(self, reader: "PostgresIndexReader") -> None:
        self._reader = reader

    def fetchall(
        self, sql: str, params: Sequence[Any] = ()
    ) -> list[Mapping[str, Any]]:
        return self._reader._fetchall(sql, params)


class PostgresIndexReader:
    """Candidate-only reader pinned to one generation."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        config: object | None = None,
        client: PostgresClient | None = None,
        policy: object | None = None,
        silo: str | None = None,
        tombstones: object = None,
        generation_id: str | None = None,
    ) -> None:
        self.config = config
        self._client = client
        self._owns_client = client is None
        self._closed = False
        self.policy = policy
        self.silo = silo
        self.tombstones = tombstones
        self._explicit_generation = generation_id or parse_generation_locator(path)
        if self._explicit_generation is not None:
            validate_generation_id(self._explicit_generation)
        self.path = path
        self._metadata: IndexMetadata | None = None
        self._resolved_generation: str | None = self._explicit_generation
        self._feature_builder = PostgresLexicalFeatureBuilder(
            tokenize=_tokenizer(policy)
        )
        self.last_index_config = self._index_config()
        self.last_query_config: str | None = None
        self._tombstone_cache: tuple[object, ...] | None = None
        self._snapshot_pinned = False

    def _pin_snapshot(self) -> None:
        if self._snapshot_pinned or self._client is None:
            return
        begin_snapshot = getattr(self._client, "begin_read_snapshot", None)
        if callable(begin_snapshot):
            begin_snapshot()
        self._snapshot_pinned = True

    def _get_client(self) -> PostgresClient:
        if self._closed:
            raise CoreError(
                ErrorCode.INDEX_UNAVAILABLE,
                "postgres reader is closed",
                field_name="index",
                reason="CLIENT_CLOSED",
            )
        if self._client is None:
            self._client = _client_for(self.config, None)
            self._owns_client = True
        self._pin_snapshot()
        return self._client

    def _recover_after_failure(self, client: PostgresClient) -> None:
        """Reset a shared connection after a failed statement."""

        self._snapshot_pinned = False
        rollback = getattr(client, "rollback", None)
        if callable(rollback):
            try:
                rollback()
            except Exception:
                pass

    def _fetchall(
        self, sql: str, params: Sequence[Any] = ()
    ) -> list[Mapping[str, Any]]:
        client = self._get_client()
        try:
            return client.fetchall(sql, params)
        except Exception:
            self._recover_after_failure(client)
            raise

    def _fetchone(
        self, sql: str, params: Sequence[Any] = ()
    ) -> Mapping[str, Any] | None:
        client = self._get_client()
        try:
            return client.fetchone(sql, params)
        except Exception:
            self._recover_after_failure(client)
            raise

    def _end_read_snapshot(self) -> None:
        if not self._snapshot_pinned:
            return
        client = self._client
        self._snapshot_pinned = False
        if client is None:
            return
        end = getattr(client, "end_read_snapshot", None)
        if callable(end):
            try:
                end()
            except Exception:
                self._recover_after_failure(client)
        else:
            rollback = getattr(client, "rollback", None)
            if callable(rollback):
                try:
                    rollback()
                except Exception:
                    pass

    def vector_provider(self) -> object | None:
        """Return a pgvector candidate provider for the active generation.

        Returns ``None`` when the generation has no embedder binding, so the
        caller can visibly degrade to lexical-only instead of guessing a model.
        """

        try:
            metadata = self.metadata()
            bindings = tuple(metadata.embedder_bindings)
        except CoreError:
            return None
        if not bindings:
            return None
        try:
            generation_id = self._generation_id()
        except CoreError:
            return None
        from ..retrieval.pgvector import PgVectorProvider

        return PgVectorProvider(
            _ReaderVectorClient(self),
            generation_id=generation_id,
            binding=bindings[0],
            schema=_schema_name(self.config),
        )

    def refresh_active_generation(self) -> str:
        """Revalidate the active generation for a shared long-lived reader.

        A cached reader must not pin the generation or its derived metadata/
        tombstone caches across ``activate``/``rollback`` changes to
        ``uc_activation.active_build_id``.  The read snapshot is ended so a
        committed pointer change becomes visible, then the pointer is queried
        again and generation-derived caches are cleared when it changed.
        """

        if self._explicit_generation is not None:
            return self._explicit_generation
        self._end_read_snapshot()
        try:
            row = self._fetchone(SQL_SELECT_ACTIVATION, ())
        except Exception as exc:
            if _is_undefined_table_error(exc):
                raise CoreError(
                    ErrorCode.INDEX_UNAVAILABLE,
                    "no active postgres generation",
                    field_name="index",
                    reason="INDEX_UNAVAILABLE",
                ) from exc
            raise
        if row is None or not row.get("active_build_id"):
            self._resolved_generation = None
            self._metadata = None
            self._tombstone_cache = None
            raise CoreError(
                ErrorCode.INDEX_UNAVAILABLE,
                "no active postgres generation",
                field_name="index",
                reason="INDEX_UNAVAILABLE",
            )
        generation_id = str(row["active_build_id"])
        if generation_id != self._resolved_generation:
            self._metadata = None
            self._tombstone_cache = None
        self._resolved_generation = generation_id
        return generation_id

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._owns_client and self._client is not None:
            close = getattr(self._client, "close", None)
            if callable(close):
                close()

    def __enter__(self) -> "PostgresIndexReader":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _index_config(self) -> dict[str, str]:
        if self.policy is not None and callable(
            getattr(self.policy, "lexical_profile", None)
        ):
            return lexical_index_config(self.policy.lexical_profile())
        return {
            "text_search_config": "english",
            "tokenizer_id": "core-lexemes-v1",
        }

    @property
    def text_search_config(self) -> str:
        return str(self.last_index_config["text_search_config"])

    def _generation_id(self) -> str:
        if self._resolved_generation is not None:
            return self._resolved_generation
        try:
            row = self._fetchone(SQL_SELECT_ACTIVATION, ())
        except Exception as exc:
            if _is_undefined_table_error(exc):
                raise CoreError(
                    ErrorCode.INDEX_UNAVAILABLE,
                    "no active postgres generation",
                    field_name="index",
                    reason="INDEX_UNAVAILABLE",
                ) from exc
            raise
        if row is None or not row.get("active_build_id"):
            raise CoreError(
                ErrorCode.INDEX_UNAVAILABLE,
                "no active postgres generation",
                field_name="index",
                reason="INDEX_UNAVAILABLE",
            )
        generation_id = str(row["active_build_id"])
        self._resolved_generation = generation_id
        return generation_id

    def _generation_row(self) -> Mapping[str, Any]:
        try:
            rows = self._fetchall(SQL_SELECT_GENERATION, (self._generation_id(),))
        except Exception as exc:
            if _is_undefined_table_error(exc):
                raise CoreError(
                    ErrorCode.INDEX_UNAVAILABLE,
                    "postgres generation is not available",
                    field_name="index",
                    reason="INDEX_UNAVAILABLE",
                ) from exc
            raise
        if not rows:
            raise CoreError(
                ErrorCode.INDEX_UNAVAILABLE,
                "postgres generation is not available",
                field_name="index",
                reason="INDEX_UNAVAILABLE",
            )
        row = rows[0]
        version = str(row.get("schema_version", ""))
        if version != POSTGRES_SCHEMA_VERSION:
            raise CoreError(
                ErrorCode.INDEX_SCHEMA_UNSUPPORTED,
                "postgres generation schema version is not supported",
                field_name="index",
                reason="INDEX_SCHEMA_UNSUPPORTED",
            )
        return row

    def _require_v3(self) -> str:
        self._generation_row()
        return self._generation_id()

    def generation_id(self) -> str:
        """Resolve and validate the active/configured generation id."""

        return self._require_v3()

    def metadata(self) -> IndexMetadata:
        if self._metadata is None:
            row = self._generation_row()
            try:
                self._metadata = metadata_from_dict(
                    _parse_json(row["metadata_json"])
                )
            except (KeyError, ValueError, TypeError) as exc:
                raise CoreError(
                    ErrorCode.INDEX_CORRUPT,
                    "index metadata is missing",
                    field_name="index",
                    reason="INDEX_METADATA_MISSING",
                ) from exc
        return self._metadata

    def require_embedder_contract(
        self, actual: object
    ) -> EmbedderBinding:
        """Check the query embedder binding against index metadata.

        Raises typed ``VECTOR_MODEL_MISMATCH`` when the index has no binding
        or any of the five contract fields differ.
        """

        return validate_vector_index_contract(
            self.metadata().embedder_bindings,  # type: ignore[arg-type]
            actual,  # type: ignore[arg-type]
        )

    def _document(self, row: Mapping[str, Any]) -> Document:
        return _document_from_row(  # type: ignore[arg-type]
            _normalize_jsonb_columns(row, _DOCUMENT_JSONB_COLUMNS)
        )

    def get_document(self, uri: str) -> Document | None:
        return self.get_document_by_uri(uri)

    def get_document_by_uri(self, uri: str) -> Document | None:
        if not isinstance(uri, str) or not uri:
            return None
        generation_id = self._require_v3()
        rows = self._fetchall(
            SQL_SELECT_DOCUMENT, (generation_id, uri)
        )
        return self._document(rows[0]) if rows else None

    def get_documents(self, uris: Sequence[str]) -> tuple[Document, ...]:
        requested = [uri for uri in uris if isinstance(uri, str) and uri]
        if not requested:
            return ()
        generation_id = self._require_v3()
        rows = self._fetchall(
            SQL_SELECT_DOCUMENTS_BY_URIS, (generation_id, requested)
        )
        by_uri = {row["uri"]: self._document(row) for row in rows}
        return tuple(by_uri[uri] for uri in requested if uri in by_uri)

    def all_documents(self) -> tuple[Document, ...]:
        generation_id = self._require_v3()
        rows = self._fetchall(SQL_SELECT_ALL_DOCUMENTS, (generation_id,))
        return tuple(self._document(row) for row in rows)

    def get_document_by_alias(self, alias: str) -> Document | None:
        if not isinstance(alias, str) or not alias:
            return None
        generation_id = self._require_v3()
        silo = self._silo_scope()
        rows = self._fetchall(
            SQL_SELECT_ALIAS_URIS, (generation_id, alias, silo, silo)
        )
        uris = tuple(str(row["doc_uri"]) for row in rows)
        if not uris:
            return None
        if len(uris) > 1:
            raise AmbiguousAliasError(alias, uris, field_name="alias")
        return self.get_document_by_uri(uris[0])

    def _silo_scope(self) -> str | None:
        if self.silo is not None:
            return self.silo
        generation_id = self._require_v3()
        rows = self._fetchall(
            SQL_SELECT_ALL_DOCUMENTS, (generation_id,)
        )
        silos = {str(row["silo"]) for row in rows}
        return next(iter(silos)) if len(silos) == 1 else None

    def identifier_search(self, value: str, limit: int) -> tuple[str, ...]:
        if not isinstance(value, str) or not value:
            return ()
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("identifier limit must be a positive integer")
        generation_id = self._require_v3()
        silo = self._silo_scope()
        rows = self._fetchall(
            SQL_IDENTIFIER_SEARCH, (generation_id, value, silo, silo, limit)
        )
        return tuple(str(row["doc_uri"]) for row in rows)

    # -- lexical feature construction --------------------------------------
    def _tokenize(self, text: str) -> tuple[str, ...]:
        return self._feature_builder.tokens(text)

    def _statistics(self, generation_id: str, terms: Sequence[str]) -> CorpusStatistics:
        stats_row = self._fetchone(SQL_CORPUS_STATS, (generation_id,))
        term_rows = self._fetchall(
            SQL_TERM_STATS, (generation_id, sorted(set(terms)))
        )
        df = {str(row["term"]): int(row["df"]) for row in term_rows}
        cf = {str(row["term"]): int(row.get("cf", 0)) for row in term_rows}
        return CorpusStatistics(
            document_count=int(stats_row["document_count"]) if stats_row else 0,
            average_document_length=float(
                stats_row["average_document_length"] if stats_row else 0.0
            ),
            document_frequency=tuple(
                TermFrequency(term=term, frequency=df.get(term, 0))
                for term in sorted(set(terms))
            ),
            collection_frequency=tuple(
                TermFrequency(term=term, frequency=cf.get(term, 0))
                for term in sorted(set(terms))
            ),
        )

    def _chunk_statistics(
        self, generation_id: str, terms: Sequence[str]
    ) -> CorpusStatistics:
        stats_row = self._fetchone(SQL_CHUNK_CORPUS_STATS, (generation_id,))
        term_rows = self._fetchall(
            SQL_CHUNK_TERM_STATS, (generation_id, sorted(set(terms)))
        )
        df = {str(row["term"]): int(row["df"]) for row in term_rows}
        cf = {str(row["term"]): int(row.get("cf", 0)) for row in term_rows}
        return CorpusStatistics(
            document_count=int(stats_row["document_count"]) if stats_row else 0,
            average_document_length=float(
                stats_row["average_document_length"] if stats_row else 0.0
            ),
            document_frequency=tuple(
                TermFrequency(term=term, frequency=df.get(term, 0))
                for term in sorted(set(terms))
            ),
            collection_frequency=tuple(
                TermFrequency(term=term, frequency=cf.get(term, 0))
                for term in sorted(set(terms))
            ),
        )

    def lexical_candidates(
        self, query: object, limit: int
    ) -> tuple[LexicalCandidate, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("lexical limit must be a positive integer")
        generation_id = self._require_v3()
        query_config = lexical_query_config(query)  # type: ignore[arg-type]
        self.last_query_config = query_config
        if query_config != self.last_index_config["text_search_config"]:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "lexical query config does not match the index config",
                field_name="text_search_config",
                reason="TEXT_SEARCH_CONFIG_MISMATCH",
            )
        query_terms = set(getattr(query, "term_values"))
        if not query_terms:
            return ()
        normalized = str(getattr(query, "normalized_text", "") or "")
        tsv_rows = self._fetchall(
            SQL_LEXICAL_TSV_CANDIDATES,
            (generation_id, query_config, normalized, limit),
        )
        rows_by_uri = {str(row["uri"]): row for row in tsv_rows}
        if len(rows_by_uri) < limit:
            fallback_rows = self._fetchall(
                SQL_LEXICAL_FALLBACK_CANDIDATES,
                (generation_id, sorted(query_terms), limit),
            )
            for row in fallback_rows:
                rows_by_uri.setdefault(str(row["uri"]), row)
        ordered = sorted(
            rows_by_uri.values(), key=lambda row: int(row.get("seq", 0))
        )[:limit]
        if not ordered:
            return ()
        stats = self._statistics(generation_id, tuple(sorted(query_terms)))
        candidates: list[LexicalCandidate] = []
        for row in ordered:
            tokens = self._tokenize(f"{row['title']}\n{row['body']}")
            candidates.append(
                LexicalCandidate(
                    uri=str(row["uri"]),
                    features=self._feature_builder.features(
                        tokens, query, stats  # type: ignore[arg-type]
                    ),
                )
            )
        return tuple(candidates)

    def phrase_candidates(
        self, phrase_terms: tuple[str, ...], limit: int
    ) -> tuple[str, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("phrase limit must be a positive integer")
        generation_id = self._require_v3()
        if not phrase_terms:
            return ()
        rows = self._fetchall(
            SQL_PHRASE_TERMS, (generation_id, sorted(set(phrase_terms)))
        )
        class _Phrase:
            terms = tuple(phrase_terms)
            position = 0

        hits: list[tuple[int, int, int, str]] = []
        for row in rows:
            tokens = self._tokenize(f"{row['title']}\n{row['body']}")
            offsets = phrase_offsets(tokens, (_Phrase(),))
            positions = offsets[0].offsets if offsets else ()
            if positions:
                hits.append(
                    (-len(positions), positions[0], int(row.get("seq", 0)), str(row["uri"]))
                )
        hits.sort(key=lambda item: (item[0], item[1], item[2]))
        return tuple(uri for _, _, _, uri in hits[:limit])

    def chunks_for_document(self, document_uri: str) -> tuple[Chunk, ...]:
        if not isinstance(document_uri, str) or not document_uri:
            return ()
        generation_id = self._require_v3()
        rows = self._fetchall(
            SQL_CHUNKS_FOR_DOCUMENT, (generation_id, document_uri)
        )
        return tuple(_chunk_from_row(row) for row in rows)  # type: ignore[arg-type]

    def all_chunks(self) -> tuple[Chunk, ...]:
        generation_id = self._require_v3()
        rows = self._fetchall(SQL_SELECT_ALL_CHUNKS, (generation_id,))
        return tuple(_chunk_from_row(row) for row in rows)  # type: ignore[arg-type]

    def chunk_candidates(self, query: object, limit: int) -> tuple[ChunkCandidate, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("chunk limit must be a positive integer")
        generation_id = self._require_v3()
        query_terms = set(getattr(query, "term_values", ()) or ())
        if not query_terms:
            return ()
        query_config = lexical_query_config(query)  # type: ignore[arg-type]
        self.last_query_config = query_config
        if query_config != self.last_index_config["text_search_config"]:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "lexical query config does not match the index config",
                field_name="text_search_config",
                reason="TEXT_SEARCH_CONFIG_MISMATCH",
            )
        normalized = str(getattr(query, "normalized_text", "") or "")
        tsv_rows = self._fetchall(
            SQL_CHUNK_TSV_CANDIDATES,
            (generation_id, query_config, normalized, limit),
        )
        rows_by_id = {str(row["chunk_id"]): row for row in tsv_rows}
        if len(rows_by_id) < limit:
            fallback_rows = self._fetchall(
                SQL_CHUNK_FALLBACK_CANDIDATES,
                (generation_id, sorted(query_terms), limit),
            )
            for row in fallback_rows:
                rows_by_id.setdefault(str(row["chunk_id"]), row)
        ordered = sorted(
            rows_by_id.values(), key=lambda row: int(row.get("seq", 0))
        )[:limit]
        if not ordered:
            return ()
        stats = self._chunk_statistics(generation_id, tuple(sorted(query_terms)))
        lexical_candidates: list[LexicalCandidate] = []
        for row in ordered:
            tokens = self._tokenize(str(row["text"]))
            lexical_candidates.append(
                LexicalCandidate(
                    uri=str(row["chunk_id"]),
                    features=self._feature_builder.features(
                        tokens, query, stats  # type: ignore[arg-type]
                    ),
                )
            )
        profile = (
            self.policy.lexical_profile()
            if self.policy is not None
            and callable(getattr(self.policy, "lexical_profile", None))
            else None
        )
        scorer_id = getattr(profile, "scorer_id", "portable-bm25-v1")
        ordered_ids = scorer_for(str(scorer_id)).score(
            query, tuple(lexical_candidates), profile  # type: ignore[arg-type]
        )
        rows_by_chunk_id = {str(row["chunk_id"]): row for row in ordered}
        features_by_id = {
            candidate.uri: candidate.features for candidate in lexical_candidates
        }
        result: list[ChunkCandidate] = []
        for chunk_id_value in ordered_ids:
            row = rows_by_chunk_id.get(chunk_id_value)
            if row is None:
                continue
            result.append(
                ChunkCandidate(
                    chunk_id=chunk_id_value,
                    document_uri=str(row["document_uri"]),
                    ordinal=int(row["ordinal"]),
                    features=features_by_id[chunk_id_value],
                )
            )
            if len(result) >= limit:
                break
        return tuple(result)

    # -- sessions -----------------------------------------------------------
    def _tombstones(self) -> object:
        if self.tombstones is not None:
            return self.tombstones
        if self._tombstone_cache is not None:
            return self._tombstone_cache
        generation_id = self._require_v3()
        rows = self._fetchall(SQL_SELECT_TOMBSTONES, (generation_id,))
        pairs = {
            (str(row["silo"]), str(row["session_id"]))
            for row in rows
            if row.get("session_id") is not None
        }
        self._tombstone_cache = frozenset(pairs)
        return self._tombstone_cache

    def _turn(self, row: Mapping[str, Any]) -> Turn:
        return _turn_from_row(  # type: ignore[arg-type]
            _normalize_jsonb_columns(row, _TURN_JSONB_COLUMNS)
        )

    def get_session(
        self, silo: str, session_id: str, turn_index: int | None = None
    ) -> tuple[Turn, ...]:
        if (silo, session_id) in set(self._tombstones()):  # type: ignore[arg-type]
            return ()
        generation_id = self._require_v3()
        rows = self._fetchall(
            SQL_SELECT_TURNS,
            (generation_id, silo, session_id, turn_index, turn_index),
        )
        return tuple(self._turn(row) for row in rows)

    def all_turns(self) -> tuple[Turn, ...]:
        generation_id = self._require_v3()
        rows = self._fetchall(SQL_SELECT_ALL_TURNS, (generation_id,))
        turns = tuple(self._turn(row) for row in rows)
        return filter_session_turns(turns, self._tombstones())

    def session_conflicts(self) -> tuple[SessionConflict, ...]:
        generation_id = self._require_v3()
        rows = self._fetchall(SQL_SELECT_CONFLICTS, (generation_id,))
        conflicts = tuple(
            SessionConflict(
                silo=str(row["silo"]),
                session_id=str(row["session_id"]),
                source_instances=tuple(_parse_json(row["source_instances"])),
                producer_ids=tuple(_parse_json(row["producer_ids"])),
                content_sha256_values=tuple(
                    _parse_json(row["content_sha256_values"])
                ),
                reason=str(row["reason"]),
                detected_at=str(row["detected_at"]),
            )
            for row in rows
        )
        return filter_session_conflicts(conflicts, self._tombstones())

    def session_source_states(self) -> tuple[SessionSourceState, ...]:
        generation_id = self._require_v3()
        rows = self._fetchall(
            SQL_SELECT_SESSION_STATES, (generation_id,)
        )
        states = tuple(
            SessionSourceState(
                silo=str(row["silo"]),
                session_id=str(row["session_id"]),
                source_instance=str(row["source_instance"]),
                producer_id=str(row["producer_id"]),
                complete=bool(row["complete"]),
                turn_count=int(row["turn_count"]),
                content_sha256=str(row["content_sha256"]),
                source_revision=row["source_revision"],
                observed_at=str(row["observed_at"]),
            )
            for row in rows
        )
        return filter_session_states(states, self._tombstones())

    def source_states(self) -> tuple[SourceState, ...]:
        return self.metadata().source_states

    def document_count(self) -> int:
        generation_id = self._require_v3()
        rows = self._fetchall(
            SQL_SELECT_ALL_DOCUMENTS, (generation_id,)
        )
        return len(rows)


class PostgresIndexAdmin:
    """Read-only validation and legacy-migration rejection."""

    def __init__(
        self,
        *,
        policy: object | None = None,
        config: object | None = None,
        client: PostgresClient | None = None,
        schema: str | None = None,
    ) -> None:
        self.policy = policy
        self.config = config
        self._client = client
        self._owns_client = client is None
        self._closed = False
        self.schema = schema

    def _get_client(self) -> PostgresClient:
        if self._closed:
            raise CoreError(
                ErrorCode.INDEX_UNAVAILABLE,
                "postgres admin is closed",
                field_name="index",
                reason="CLIENT_CLOSED",
            )
        if self._client is None:
            self._client = _client_for(self.config, None)
            self._owns_client = True
        return self._client

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._owns_client and self._client is not None:
            close = getattr(self._client, "close", None)
            if callable(close):
                close()

    def _empty_report(
        self,
        *,
        path: str | Path,
        build_id: str | None = None,
        schema_version: str | None = None,
        checks: Mapping[str, bool],
        errors: Sequence[str],
        index_path: str | None = None,
        source_modes: Mapping[str, str] | None = None,
        build_modes: Mapping[str, str] | None = None,
    ) -> ValidationReport:
        return ValidationReport(
            valid=False,
            build_id=build_id,
            index_path=index_path or str(path),
            schema_version=schema_version,
            integrity_check="FAIL",
            foreign_key_check="NOT_APPLICABLE",
            document_count=0,
            fts_document_count=0,
            session_turn_count=0,
            session_fts_count=0,
            alias_count=0,
            source_modes=dict(source_modes or {}),
            build_modes=dict(build_modes or {}),
            checks=dict(checks),
            errors=tuple(errors),
        )

    def validate(self, path: str | Path) -> ValidationReport:
        generation_id = parse_generation_locator(path)
        schema = self.schema or _schema_name(self.config)
        if generation_id is None:
            return self._empty_report(
                path=path,
                checks={"generation_locator_valid": False},
                errors=("GENERATION_LOCATOR_INVALID",),
            )
        try:
            client = self._get_client()
            rows = client.fetchall(SQL_SELECT_GENERATION, (generation_id,))
        except CoreError:
            raise
        except Exception:
            return self._empty_report(
                path=path,
                build_id=generation_id,
                checks={"generation_exists": False, "readable": False},
                errors=("INDEX_UNAVAILABLE",),
            )
        if not rows:
            return self._empty_report(
                path=path,
                build_id=generation_id,
                checks={"generation_exists": False},
                errors=("GENERATION_UNAVAILABLE",),
            )
        generation = rows[0]
        errors: list[str] = []
        warnings: list[str] = []
        checks: dict[str, bool] = {"generation_exists": True}
        schema_version = str(generation.get("schema_version", ""))
        checks["schema_version_3_1"] = schema_version == POSTGRES_SCHEMA_VERSION
        if not checks["schema_version_3_1"]:
            errors.append("SCHEMA_VERSION_UNSUPPORTED")
        document_count = chunk_count = turn_count = alias_count = 0
        fts_document_count = fts_chunk_count = session_fts_count = 0
        foreign_keys = "FAIL"
        docs: tuple[Document, ...] = ()
        chunks: tuple[Chunk, ...] = ()
        turns: tuple[Turn, ...] = ()
        db_hash: str | None = None
        manifest_hash: str | None = None
        metadata_row: object = None
        metadata: IndexMetadata | None = None
        build_modes: dict[str, str] = {}
        source_modes: dict[str, str] = {}
        checks["readable"] = True
        tables_readable = True
        present: set[str] = set()
        try:
            table_rows = client.fetchall(SQL_LIST_TABLES, (schema,))
            present = {str(row["table_name"]) for row in table_rows}
        except Exception:
            tables_readable = False
            errors.append("INDEX_CORRUPT")
            checks["tables_readable"] = False
        missing = sorted(set(POSTGRES_TABLES) - present)
        checks["tables_present"] = tables_readable and not missing
        if missing:
            errors.append("TABLES_MISSING")
        if checks["tables_present"]:
            try:
                counts = client.fetchone(
                    SQL_VALIDATE_COUNTS, (generation_id,) * 8
                ) or {}
                document_count = int(counts.get("document_count", 0))
                chunk_count = int(counts.get("chunk_count", 0))
                turn_count = int(counts.get("session_turn_count", 0))
                alias_count = int(counts.get("alias_count", 0))
                fts_document_count = int(counts.get("fts_document_count", 0))
                fts_chunk_count = int(counts.get("fts_chunk_count", 0))
                session_fts_count = int(counts.get("session_fts_count", 0))
                expected_documents = int(counts.get("generation_document_count", -1))
                expected_chunks = int(counts.get("generation_chunk_count", -1))
                expected_turns = int(counts.get("generation_turn_count", -1))
                checks["document_count_matches"] = document_count == expected_documents
                checks["chunk_count_matches"] = chunk_count == expected_chunks
                checks["turn_count_matches"] = turn_count == expected_turns
                checks["document_fts_count"] = document_count == fts_document_count
                checks["chunk_fts_count"] = chunk_count == fts_chunk_count
                checks["session_fts_count"] = turn_count == session_fts_count
                for key, error, check in (
                    ("document_count_matches", "DOCUMENT_COUNT_MISMATCH", "document_count_matches"),
                    ("chunk_count_matches", "CHUNK_COUNT_MISMATCH", "chunk_count_matches"),
                    ("turn_count_matches", "TURN_COUNT_MISMATCH", "turn_count_matches"),
                    ("document_fts_count", "FTS_COUNT_MISMATCH", "document_fts_count"),
                    ("chunk_fts_count", "CHUNK_FTS_COUNT_MISMATCH", "chunk_fts_count"),
                    ("session_fts_count", "SESSION_FTS_COUNT_MISMATCH", "session_fts_count"),
                ):
                    if not checks[check]:
                        errors.append(error)
            except Exception:
                errors.append("INDEX_CORRUPT")
                checks["counts_readable"] = False
                checks["document_count_matches"] = False
                checks["chunk_count_matches"] = False
                checks["turn_count_matches"] = False
                checks["document_fts_count"] = False
                checks["chunk_fts_count"] = False
                checks["session_fts_count"] = False
            try:
                fk_row = client.fetchone(
                    SQL_VALIDATE_FOREIGN_KEYS, (generation_id,) * 4
                ) or {}
                dangling = {
                    str(key): int(value)
                    for key, value in fk_row.items()
                    if isinstance(value, int) or str(value).isdigit()
                }
                fk_ok = all(value == 0 for value in dangling.values())
                foreign_keys = "PASS" if fk_ok else "FAIL"
                checks["foreign_key_check"] = fk_ok
                if not fk_ok:
                    errors.append("FOREIGN_KEY_CHECK_FAILED")
            except Exception:
                foreign_keys = "FAIL"
                checks["foreign_key_check"] = False
                errors.append("FOREIGN_KEY_CHECK_FAILED")
            try:
                doc_rows = client.fetchall(
                    SQL_SELECT_ALL_DOCUMENTS, (generation_id,)
                )
                chunk_rows = client.fetchall(
                    SQL_SELECT_ALL_CHUNKS, (generation_id,)
                )
                turn_rows = client.fetchall(
                    SQL_SELECT_ALL_TURNS, (generation_id,)
                )
                docs = tuple(
                    _document_from_row(  # type: ignore[arg-type]
                        _normalize_jsonb_columns(row, _DOCUMENT_JSONB_COLUMNS)
                    )
                    for row in doc_rows
                )
                chunks = tuple(_chunk_from_row(row) for row in chunk_rows)  # type: ignore[arg-type]
                turns = tuple(
                    _turn_from_row(  # type: ignore[arg-type]
                        _normalize_jsonb_columns(row, _TURN_JSONB_COLUMNS)
                    )
                    for row in turn_rows
                )
                checks["content_hashes_present"] = all(
                    bool(getattr(item, "content_sha256", ""))
                    for item in (*docs, *chunks, *turns)
                )
                checks["document_content_hashes_valid"] = all(
                    re.fullmatch(r"[0-9a-f]{64}", doc.content_sha256) is not None
                    for doc in docs
                )
                checks["chunk_content_hashes_valid"] = all(
                    chunk.content_sha256
                    == hashlib.sha256(chunk.text.encode()).hexdigest()
                    for chunk in chunks
                )
                checks["turn_content_hashes_valid"] = all(
                    re.fullmatch(r"[0-9a-f]{64}", turn.content_sha256) is not None
                    for turn in turns
                )
                if not all(
                    checks[key]
                    for key in (
                        "content_hashes_present",
                        "document_content_hashes_valid",
                        "chunk_content_hashes_valid",
                        "turn_content_hashes_valid",
                    )
                ):
                    errors.append("CONTENT_HASH_INVALID")
                recomputed_content = fingerprint_json(
                    [
                        {
                            "uri": document.uri,
                            "content_sha256": document.content_sha256,
                        }
                        for document in sorted(docs, key=lambda item: item.uri)
                    ]
                )
                content_fingerprint = recomputed_content
                checks["content_fingerprint_matches"] = content_fingerprint == str(
                    generation.get("content_fingerprint", "")
                )
                if not checks["content_fingerprint_matches"]:
                    errors.append("CONTENT_FINGERPRINT_MISMATCH")
                db_hash = _generation_db_sha256(docs, chunks, turns)
                checks["db_hash_present"] = bool(generation.get("db_sha256"))
                checks["db_hash_matches"] = generation.get("db_sha256") == db_hash
                if not checks["db_hash_matches"]:
                    errors.append("DB_HASH_MISMATCH")
            except Exception:
                errors.append("INDEX_CORRUPT")
                checks["records_readable"] = False
            try:
                text_config = _text_search_config(self.policy)
                read = client.fetchone(
                    SQL_VALIDATE_READ_QUERY,
                    (generation_id, generation_id, text_config, generation_id, generation_id),
                )
                checks["read_query"] = bool(
                    read
                    and "document_count" in read
                    and int(read.get("document_count", -1)) == document_count
                )
            except Exception:
                checks["read_query"] = False
            if not checks.get("read_query"):
                errors.append("READ_QUERY_FAILED")
        else:
            for key in (
                "document_count_matches",
                "chunk_count_matches",
                "turn_count_matches",
                "document_fts_count",
                "chunk_fts_count",
                "session_fts_count",
                "foreign_key_check",
                "read_query",
            ):
                checks[key] = False
        try:
            metadata_row = _parse_json(generation["metadata_json"])
        except (KeyError, TypeError, ValueError):
            metadata_row = None
        checks["metadata_present"] = isinstance(metadata_row, Mapping)
        if not checks["metadata_present"]:
            errors.append("INDEX_METADATA_MISSING")
        elif isinstance(metadata_row, Mapping):
            try:
                metadata = metadata_from_dict(metadata_row)
            except (ValueError, TypeError, KeyError, IndexError, AttributeError):
                metadata = None
            checks["metadata_valid"] = metadata is not None
            if metadata is None:
                errors.append("INDEX_METADATA_INVALID")
            else:
                build_id = metadata.index_build_id
                build_modes = dict(metadata.build_modes)
                source_modes = dict(metadata.build_modes)
                checks["metadata_build_id"] = build_id == generation_id
                if not checks["metadata_build_id"]:
                    errors.append("METADATA_BUILD_ID_MISMATCH")
                checks["metadata_schema"] = (
                    metadata.storage_schema_version == POSTGRES_SCHEMA_VERSION
                )
                if not checks["metadata_schema"]:
                    errors.append("METADATA_SCHEMA_MISMATCH")
                state_ids = {
                    state.source_instance for state in metadata.source_states
                }
                checks["build_modes_complete"] = set(build_modes) == state_ids
                if not checks["build_modes_complete"]:
                    errors.append("BUILD_MODES_INCOMPLETE")
                checks["metadata_counts"] = (
                    metadata.document_count == document_count
                    and metadata.session_turn_count == turn_count
                    and metadata.chunk_count == chunk_count
                )
                if not checks["metadata_counts"]:
                    errors.append("METADATA_COUNT_MISMATCH")
                checks["content_fingerprint_present"] = bool(
                    generation.get("content_fingerprint")
                    and metadata.content_fingerprint
                )
                if not checks["content_fingerprint_present"]:
                    errors.append("CONTENT_FINGERPRINT_MISSING")
        manifest_path = _manifest_path_for(self.config, generation_id)
        checks["manifest_present"] = bool(
            manifest_path is not None and manifest_path.is_file()
        )
        if not checks["manifest_present"]:
            errors.append("MANIFEST_MISSING")
            checks["manifest_hash"] = False
        else:
            try:
                assert manifest_path is not None
                manifest = json.loads(manifest_path.read_text())
                if not isinstance(manifest, dict):
                    raise ValueError("manifest must be an object")
                required_manifest = {
                    "build_id",
                    "schema_version",
                    "db_sha256",
                    "build_modes",
                    "publishable",
                    "source_requirements",
                    "source_completeness",
                    "chunk_count",
                    "chunker_version",
                    "tokenizer_id",
                }
                missing_manifest = required_manifest - set(manifest)
                checks["manifest_fields"] = not missing_manifest
                if missing_manifest:
                    errors.append("MANIFEST_INCOMPLETE")
                manifest_hash = str(manifest.get("db_sha256"))
                checks["manifest_hash"] = bool(db_hash) and manifest_hash == db_hash
                if not checks["manifest_hash"]:
                    errors.append("MANIFEST_HASH_MISMATCH")
                checks["manifest_modes"] = manifest.get("build_modes") == build_modes
                if not checks["manifest_modes"]:
                    errors.append("MANIFEST_MODES_MISMATCH")
                checks["manifest_build_id"] = manifest.get("build_id") == generation_id
                if not checks["manifest_build_id"]:
                    errors.append("MANIFEST_BUILD_ID_MISMATCH")
                checks["manifest_schema"] = (
                    manifest.get("schema_version") == POSTGRES_SCHEMA_VERSION
                )
                if not checks["manifest_schema"]:
                    errors.append("MANIFEST_SCHEMA_MISMATCH")
                checks["manifest_publishable"] = isinstance(
                    manifest.get("publishable"), bool
                )
                if not checks["manifest_publishable"]:
                    errors.append("MANIFEST_INVALID")
            except (OSError, ValueError, TypeError, AssertionError):
                errors.append("MANIFEST_INVALID")
                checks["manifest_hash"] = False
        valid = not errors and all(checks.values())
        return ValidationReport(
            valid=valid,
            build_id=generation_id,
            index_path=str(path),
            schema_version=schema_version,
            integrity_check="PASS" if valid else "FAIL",
            foreign_key_check=foreign_keys,
            document_count=document_count,
            fts_document_count=fts_document_count,
            session_turn_count=turn_count,
            session_fts_count=session_fts_count,
            alias_count=alias_count,
            source_modes=source_modes,
            build_modes=build_modes,
            db_sha256=db_hash or generation.get("db_sha256"),
            manifest_db_sha256=manifest_hash,
            checks=checks,
            errors=tuple(dict.fromkeys(errors)),
            warnings=tuple(warnings),
        )

    def migrate_side_by_side(
        self,
        source: str | Path,
        destination: str | Path,
        alias_map: Mapping[str, str] | None = None,
    ) -> MigrationReport:
        source_text = str(source)
        generation_id = parse_generation_locator(source)
        version: str | None = None
        if generation_id is not None:
            try:
                rows = self._get_client().fetchall(
                    SQL_SELECT_GENERATION, (generation_id,)
                )
            except Exception:
                rows = []
            if rows:
                version = str(rows[0].get("schema_version", ""))
        elif re.fullmatch(r"\d+\.\d+\.\d+", source_text):
            version = source_text
        require_supported_migration_source(version)
        if generation_id is None:
            raise ConfigError(
                "postgres side-by-side migration requires a generation locator",
                field_name="source",
                reason="MIGRATION_SOURCE_UNSUPPORTED",
            )
        raise CoreError(
            ErrorCode.INDEX_SCHEMA_UNSUPPORTED,
            "postgres current-schema side-by-side migration is not implemented",
            field_name="source",
            reason="SIDE_BY_SIDE_MIGRATION_UNSUPPORTED",
        )


@dataclass
class PostgresActivation:
    """SPI-matched atomic activation, rollback, and restore-gated prune."""

    config: object
    work_dir: Path
    policy: object | None = None
    client: PostgresClient | None = None
    clock: object | None = None
    schema: str | None = None
    _closed: bool = field(default=False, init=False, repr=False)

    def _get_client(self) -> PostgresClient:
        if self._closed:
            raise CoreError(
                ErrorCode.INDEX_UNAVAILABLE,
                "postgres activation is closed",
                field_name="index",
                reason="CLIENT_CLOSED",
            )
        if self.client is None:
            self.client = _client_for(self.config, None)
        return self.client

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.client is not None:
            close = getattr(self.client, "close", None)
            if callable(close):
                close()

    def _now(self) -> str:
        return self.clock.now().isoformat() if self.clock is not None else _now()

    def _admin(self) -> PostgresIndexAdmin:
        return PostgresIndexAdmin(
            policy=self.policy,
            config=self.config,
            client=self._get_client(),
            schema=self.schema,
        )

    def _metadata(self, generation_id: str) -> IndexMetadata:
        reader = PostgresIndexReader(
            generation_locator(generation_id),
            config=self.config,
            client=self._get_client(),
            policy=self.policy,
        )
        try:
            return reader.metadata()
        finally:
            reader.close()

    def _active(self) -> dict[str, Any] | None:
        rows = self._get_client().fetchall(SQL_SELECT_ACTIVATION, ())
        return dict(rows[0]) if rows else None

    def _require_publishable(self, metadata: object) -> None:
        if not bool(getattr(metadata, "publishable", False)):
            raise CoreError(
                ErrorCode.SOURCE_UNAVAILABLE,
                "a required source is incomplete; publication is blocked",
                field_name="sources",
                reason="REQUIRED_SOURCE_INCOMPLETE",
            )
        requirements = dict(getattr(metadata, "source_requirements", {}))
        completeness_by_source = dict(
            getattr(metadata, "source_completeness", {})
        )
        warnings = tuple(getattr(metadata, "warnings", ()))
        degraded = bool(getattr(metadata, "degraded", False))
        for state in getattr(metadata, "source_states", ()):
            source_id = getattr(state, "source_instance", "")
            if getattr(state, "status", "") == "DISABLED":
                continue
            required = bool(requirements.get(source_id, True))
            completeness = completeness_by_source.get(
                source_id, getattr(state, "completeness", None)
            )
            complete = bool(
                completeness is not None
                and completeness.complete
                and completeness.coverage == "full"
            )
            if required and not complete:
                raise CoreError(
                    ErrorCode.SOURCE_UNAVAILABLE,
                    "a required source is incomplete; publication is blocked",
                    field_name="sources",
                    reason="REQUIRED_SOURCE_INCOMPLETE",
                )
            if not required and not complete:
                if not degraded or "OPTIONAL_SOURCE_INCOMPLETE" not in warnings:
                    raise CoreError(
                        ErrorCode.SOURCE_UNAVAILABLE,
                        "an optional source is incomplete without DEGRADED warnings",
                        field_name="sources",
                        reason="OPTIONAL_SOURCE_INCOMPLETE",
                    )
        outcome = getattr(getattr(metadata, "prune_plan", None), "outcome", None)
        if isinstance(outcome, PruneOutcome) and outcome.status.startswith(
            "BLOCKED_"
        ):
            raise prune_blocked_error(outcome)

    def _source_complete(self, metadata: object) -> bool:
        for state in getattr(metadata, "source_states", ()):
            if getattr(state, "status", "") == "DISABLED":
                continue
            completeness = getattr(state, "completeness", None)
            if completeness is None:
                return False
            if not completeness.complete or completeness.coverage != "full":
                return False
            if getattr(state, "status", "") == "FAILED":
                return False
        return True

    def _transition_plan(
        self, metadata: IndexMetadata, active_build_id: str | None
    ) -> PrunePlan | None:
        if not active_build_id:
            return None
        client = self._get_client()
        target_reader = PostgresIndexReader(
            generation_locator(metadata.index_build_id),
            config=self.config,
            client=client,
            policy=self.policy,
        )
        active_reader = PostgresIndexReader(
            generation_locator(active_build_id),
            config=self.config,
            client=client,
            policy=self.policy,
        )
        try:
            target_documents = target_reader.all_documents()
            active_documents = active_reader.all_documents()
        finally:
            target_reader.close()
            active_reader.close()
        target_plan = metadata.prune_plan
        stores = tuple(
            dict.fromkeys(
                (
                    *tuple(target_plan.required_store_ids),
                )
                or ("context-index",)
            )
        )
        realms = tuple(
            dict.fromkeys(
                (
                    *tuple(target_plan.required_realm_ids),
                )
                or (str(getattr(self.config, "silo", "legacy")),)
            )
        )
        return transition_plan(
            active_documents,
            target_documents,
            source_modes=dict(metadata.build_modes),
            build_id=metadata.index_build_id,
            required_store_ids=stores,
            required_realm_ids=realms,
            first_prune_required=self._first_prune_required(),
        )

    def _evaluate_gate(
        self,
        metadata: IndexMetadata,
        active_build_id: str | None,
        *,
        restore_receipt: str | Path | None,
        authorize_first_prune: bool,
    ) -> PruneOutcome:
        transition = self._transition_plan(metadata, active_build_id)
        if transition is None or not (
            transition.absence_candidates or transition.explicit_deletions
        ):
            return PruneOutcome("NOT_REQUESTED")
        outcome = evaluate_prune_gate(
            transition,
            receipt_path=restore_receipt,
            restore_receipts_dir=getattr(self.config, "restore_receipts_dir", None),
            restore_receipt_key_file=getattr(
                self.config, "restore_receipt_key_file", None
            ),
            authorize_first_prune=authorize_first_prune,
            now=self._now(),
            source_complete=self._source_complete(metadata),
        )
        if outcome.status not in {"READY", "NOT_REQUESTED"}:
            raise prune_blocked_error(outcome)
        return outcome

    def _first_prune_required(self) -> bool:
        try:
            rows = self._get_client().fetchall(
                SQL_SELECT_FIRST_PRUNE_HISTORY,
                (),
            )
        except Exception:
            # A fresh database has no prune-plan table yet; first prune applies.
            return True
        return not bool(rows)

    def first_prune_required(self) -> bool:
        """Public SPI helper for CLI planning/build paths."""

        return self._first_prune_required()

    def _retire_generation(self, generation_id: str) -> None:
        client = self._get_client()
        rows = client.fetchall(SQL_SELECT_GENERATION, (generation_id,))
        if rows and rows[0].get("hnsw_index_name"):
            client.execute(
                drop_hnsw_ddl(
                    generation_id,
                    schema=self.schema or _schema_name(self.config),
                ),
                (),
            )
        client.execute(SQL_UPDATE_GENERATION_HNSW, (None, generation_id))
        client.execute(SQL_UPDATE_GENERATION_STATE, ("RETIRED", generation_id))

    def activate(
        self,
        build_id: str,
        *,
        restore_receipt: str | Path | None = None,
        authorize_first_prune: bool = False,
    ) -> ActivationResult:
        return self._transition(
            build_id,
            restore_receipt=restore_receipt,
            authorize_first_prune=authorize_first_prune,
            status="ACTIVATED",
        )

    def rollback(
        self,
        build_id: str,
        *,
        restore_receipt: str | Path | None = None,
        authorize_first_prune: bool = False,
    ) -> ActivationResult:
        return self._transition(
            build_id,
            restore_receipt=restore_receipt,
            authorize_first_prune=authorize_first_prune,
            status="ROLLED_BACK",
        )

    def _transition(
        self,
        build_id: str,
        *,
        restore_receipt: str | Path | None,
        authorize_first_prune: bool,
        status: str,
    ) -> ActivationResult:
        validate_generation_id(build_id)
        admin = self._admin()
        validation = admin.validate(generation_locator(build_id))
        if not validation.valid:
            raise CoreError(
                ErrorCode.INDEX_CORRUPT,
                "target generation failed validation",
                field_name="build_id",
                reason="TARGET_VALIDATION_FAILED",
            )
        metadata = self._metadata(build_id)
        active = self._active()
        active_build_id = active.get("active_build_id") if active else None
        if status == "ROLLED_BACK":
            if not active_build_id:
                raise CoreError(
                    ErrorCode.INDEX_UNAVAILABLE,
                    "rollback requires an active generation",
                    field_name="build_id",
                    reason="ACTIVE_INDEX_UNAVAILABLE",
                )
            if active_build_id == build_id:
                raise CoreError(
                    ErrorCode.INVALID_ARGUMENT,
                    "build is already active",
                    field_name="build_id",
                    reason="BUILD_ALREADY_ACTIVE",
                )
        else:
            if active_build_id == build_id:
                raise CoreError(
                    ErrorCode.INVALID_ARGUMENT,
                    "build is already active",
                    field_name="build_id",
                    reason="BUILD_ALREADY_ACTIVE",
                )
        self._require_publishable(metadata)
        outcome = self._evaluate_gate(
            metadata,
            active_build_id,
            restore_receipt=restore_receipt,
            authorize_first_prune=authorize_first_prune,
        )
        client = self._get_client()
        client.begin()
        try:
            updated_at = self._now()
            pointer = {
                "active_build_id": build_id,
                "previous_build_id": active_build_id,
                "status": status,
                "updated_at": updated_at,
            }
            client.execute(
                SQL_UPSERT_ACTIVATION,
                (build_id, active_build_id, updated_at, _json(pointer)),
            )
            if outcome.status == "READY":
                client.execute(
                    SQL_UPSERT_PRUNE_PLAN,
                    (
                        build_id,
                        _json(metadata.prune_plan.to_dict()),
                        bool(authorize_first_prune),
                        updated_at,
                    ),
                )
                if status == "ACTIVATED" and active_build_id:
                    self._retire_generation(active_build_id)
            client.commit()
        except Exception:
            client.rollback()
            raise
        result_status = (
            "PRUNED"
            if status == "ACTIVATED" and outcome.status == "READY"
            else status
        )
        return ActivationResult(
            status=result_status,
            build_id=build_id,
            previous_build_id=active_build_id,
            context_db=f"postgres://unified_context/{self.schema or _schema_name(self.config)}",
            target=generation_locator(build_id),
            current_json=_json(pointer),
            prune_outcome=outcome,
            db_sha256=None,
            warnings=tuple(getattr(metadata, "warnings", ())),
        )


class _SharedPostgresClient:
    """Lazy shared client wrapper used by ``PostgresBackend`` components."""

    def __init__(
        self, config: object | None, client: PostgresClient | None = None
    ) -> None:
        self._config = config
        self._client = client
        self._closed = False
        self._lock = threading.RLock()

    def _raw(self) -> PostgresClient:
        if self._closed:
            raise CoreError(
                ErrorCode.INDEX_UNAVAILABLE,
                "postgres client is closed",
                field_name="index",
                reason="CLIENT_CLOSED",
            )
        if self._client is None:
            self._client = _client_for(self._config, None)
        return self._client

    def begin_read_snapshot(self) -> None:
        with self._lock:
            client = self._raw()
            begin_snapshot = getattr(client, "begin_read_snapshot", None)
            if callable(begin_snapshot):
                begin_snapshot()

    def end_read_snapshot(self) -> None:
        with self._lock:
            client = self._raw()
            end_snapshot = getattr(client, "end_read_snapshot", None)
            if callable(end_snapshot):
                end_snapshot()
            else:
                rollback = getattr(client, "rollback", None)
                if callable(rollback):
                    rollback()

    def _recover(self, client: PostgresClient) -> None:
        rollback = getattr(client, "rollback", None)
        if callable(rollback):
            try:
                rollback()
            except Exception:
                pass

    def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        with self._lock:
            client = self._raw()
            try:
                client.execute(sql, params)
            except Exception:
                self._recover(client)
                raise

    def fetchall(
        self, sql: str, params: Sequence[Any] = ()
    ) -> list[Mapping[str, Any]]:
        with self._lock:
            client = self._raw()
            try:
                return client.fetchall(sql, params)
            except Exception:
                self._recover(client)
                raise

    def fetchone(
        self, sql: str, params: Sequence[Any] = ()
    ) -> Mapping[str, Any] | None:
        with self._lock:
            client = self._raw()
            try:
                return client.fetchone(sql, params)
            except Exception:
                self._recover(client)
                raise

    def begin(self) -> None:
        with self._lock:
            self._raw().begin()

    def commit(self) -> None:
        with self._lock:
            self._raw().commit()

    def rollback(self) -> None:
        with self._lock:
            self._raw().rollback()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._client is not None:
                close = getattr(self._client, "close", None)
                if callable(close):
                    close()


class PostgresBackend:
    """The four-part backend tuple returned by ``builtin:postgres``."""

    def __init__(
        self,
        *,
        config: object,
        policy: object | None = None,
        work_dir: str | Path | None = None,
        clock: object | None = None,
        client: PostgresClient | None = None,
        embedder: object | None = None,
    ) -> None:
        self.config = config
        self.policy = policy
        self.schema = _schema_name(config)
        self._shared = _SharedPostgresClient(config, client)
        self._closed = False
        # Construction is side-effect free; the shared wrapper opens the
        # driver lazily on first use, so registry resolution never connects.
        self.reader = PostgresIndexReader(
            getattr(getattr(config, "index", None), "path", None),
            config=config,
            client=self._shared,
            policy=policy,
        )
        self.writer = PostgresIndexWriter(
            policy=policy,
            config=config,
            client=self._shared,
            embedder=embedder,
            schema=self.schema,
        )
        self.admin = PostgresIndexAdmin(
            policy=policy,
            config=config,
            client=self._shared,
            schema=self.schema,
        )
        self.activation = PostgresActivation(
            config=config,
            work_dir=Path(work_dir) if work_dir is not None else Path.cwd(),
            policy=policy,
            client=self._shared,
            clock=clock,
            schema=self.schema,
        )

    def reader_for(
        self, path: str | Path | None = None
    ) -> PostgresIndexReader:
        return PostgresIndexReader(
            path,
            config=self.config,
            client=self._shared,
            policy=self.policy,
        )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.reader.close()
        self.writer.close()
        self.admin.close()
        self.activation.close()
        self._shared.close()

    def __enter__(self) -> "PostgresBackend":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def __iter__(self):
        return iter((self.reader, self.writer, self.admin, self.activation))

    def as_tuple(self):
        return (self.reader, self.writer, self.admin, self.activation)


__all__ = [
    "DEFAULT_POSTGRES_DSN_ENV",
    "DBAPIClient",
    "POSTGRES_BACKEND_ID",
    "PostgresActivation",
    "PostgresBackend",
    "PostgresClient",
    "PostgresIndexAdmin",
    "PostgresIndexReader",
    "PostgresIndexWriter",
    "generation_locator",
    "parse_generation_locator",
    "resolve_dsn",
]
