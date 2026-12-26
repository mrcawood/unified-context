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

from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any, Mapping, Protocol, Sequence

from .._version import (
    BACKEND_CONTRACT_VERSION,
    STORAGE_SCHEMA_VERSION,
)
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
    Completeness,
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
    TermFrequency,
    build_features,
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
    LegacyInventory,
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

    def begin_read_snapshot(self) -> None:
        if self._snapshot_started:
            return
        with self._connection.cursor() as cursor:
            cursor.execute(
                "BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
            )
        self._snapshot_started = True

    def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(sql, tuple(params))

    def fetchall(
        self, sql: str, params: Sequence[Any] = ()
    ) -> list[Mapping[str, Any]]:
        with self._connection.cursor() as cursor:
            cursor.execute(sql, tuple(params))
            columns = [column.name for column in cursor.description or ()]
            return [
                dict(zip(columns, row)) for row in cursor.fetchall()
            ]

    def fetchone(
        self, sql: str, params: Sequence[Any] = ()
    ) -> Mapping[str, Any] | None:
        rows = self.fetchall(sql, params)
        return rows[0] if rows else None

    def begin(self) -> None:
        self._connection.autocommit = False

    def commit(self) -> None:
        self._connection.commit()

    def rollback(self) -> None:
        self._connection.rollback()

    def close(self) -> None:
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
    return schema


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


# -- tagged SQL (comments are ignored by Postgres; the in-memory test double
# -- dispatches on the tag so offline tests exercise the same control flow).

SQL_INSERT_DOCUMENT = (
    "/* uc:insert_document */ INSERT INTO uc_document("
    "generation_id, uri, seq, silo, source, source_kind, source_instance, "
    "native_id, schema_version, title, body, token_count, term_frequencies, "
    "temporal, status, updated_at, observed_at, identifiers, display_path, "
    "legacy_aliases, metadata, content_sha256, redaction_count, authority, "
    "epistemic, reduction, authority_tier) VALUES ("
    + ", ".join(["%s"] * 27)
    + ")"
)
SQL_INSERT_ALIAS = (
    "/* uc:insert_alias */ INSERT INTO uc_document_alias("
    "generation_id, alias, doc_uri, alias_kind, seq) VALUES (%s,%s,%s,%s,%s)"
)
SQL_INSERT_IDENTIFIER = (
    "/* uc:insert_identifier */ INSERT INTO uc_identifier("
    "generation_id, identifier, doc_uri, kind, normalized_value, seq) "
    "VALUES (%s,%s,%s,%s,%s,%s)"
)
SQL_INSERT_CHUNK = (
    "/* uc:insert_chunk */ INSERT INTO uc_chunk("
    "generation_id, chunk_id, document_uri, ordinal, seq, text, heading, "
    "token_count, term_frequencies, content_sha256, display_path, embedding) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::vector)"
)
SQL_INSERT_TURN = (
    "/* uc:insert_turn */ INSERT INTO uc_turn("
    "generation_id, uri, session_uri, schema_version, silo, session_id, "
    "turn_index, seq, timestamp, title, prompt, summary, token_count, "
    "term_frequencies, files, artifacts, low_value, interrupted, identifiers, "
    "legacy_aliases, content_sha256) VALUES ("
    + ", ".join(["%s"] * 21)
    + ")"
)
SQL_INSERT_SESSION = (
    "/* uc:insert_session */ INSERT INTO uc_session("
    "generation_id, silo, session_id, session_uri, turn_count, content_sha256)"
    " VALUES (%s,%s,%s,%s,%s,%s)"
)
SQL_INSERT_SESSION_STATE = (
    "/* uc:insert_session_state */ INSERT INTO uc_session_state("
    "generation_id, silo, session_id, source_instance, producer_id, complete, "
    "turn_count, content_sha256, source_revision, observed_at) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
)
SQL_INSERT_SESSION_CONFLICT = (
    "/* uc:insert_conflict */ INSERT INTO uc_session_conflict("
    "generation_id, silo, session_id, source_instances, producer_ids, "
    "content_sha256_values, reason, detected_at) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)"
)
SQL_INSERT_SOURCE_STATE = (
    "/* uc:insert_source_state */ INSERT INTO uc_source_state("
    "generation_id, source_instance, state_json) VALUES (%s,%s,%s)"
)
SQL_INSERT_IDENTITY = (
    "/* uc:insert_identity */ INSERT INTO uc_identity_map("
    "generation_id, uri, parsed_json) VALUES (%s,%s,%s)"
)
SQL_CREATE_GENERATION = (
    "/* uc:create_generation */ INSERT INTO uc_generation("
    "generation_id, schema_version, state, built_at, created_at, metadata_json, "
    "chunker_version, tokenizer_id, document_count, chunk_count, "
    "session_turn_count, content_fingerprint, coverage_fingerprint, "
    "content_coverage_fingerprint) "
    "VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s,%s)"
)
SQL_UPDATE_GENERATION_HNSW = (
    "/* uc:update_generation_hnsw */ UPDATE uc_generation "
    "SET hnsw_index_name = %s WHERE generation_id = %s"
)
SQL_UPDATE_GENERATION_STATE = (
    "/* uc:update_generation_state */ UPDATE uc_generation "
    "SET state = %s WHERE generation_id = %s"
)
SQL_SELECT_GENERATION = (
    "/* uc:select_generation */ SELECT generation_id, schema_version, state, "
    "built_at, metadata_json, chunker_version, tokenizer_id, document_count, "
    "chunk_count, session_turn_count, content_fingerprint, "
    "coverage_fingerprint, content_coverage_fingerprint, hnsw_index_name "
    "FROM uc_generation WHERE generation_id = %s"
)
SQL_SELECT_ACTIVATION = (
    "/* uc:select_activation */ SELECT id, active_build_id, previous_build_id, "
    "updated_at, pointer_json FROM uc_activation WHERE id = 1"
)
SQL_UPSERT_ACTIVATION = (
    "/* uc:upsert_activation */ INSERT INTO uc_activation("
    "id, active_build_id, previous_build_id, updated_at, pointer_json) "
    "VALUES (1, %s, %s, %s, %s::jsonb) ON CONFLICT (id) DO UPDATE SET "
    "active_build_id = EXCLUDED.active_build_id, "
    "previous_build_id = EXCLUDED.previous_build_id, "
    "updated_at = EXCLUDED.updated_at, pointer_json = EXCLUDED.pointer_json"
)
SQL_UPSERT_PRUNE_PLAN = (
    "/* uc:upsert_prune_plan */ INSERT INTO uc_prune_plan("
    "build_id, plan_json, first_prune_authorized, updated_at) "
    "VALUES (%s, %s::jsonb, %s, %s) ON CONFLICT (build_id) DO UPDATE SET "
    "plan_json = EXCLUDED.plan_json, "
    "first_prune_authorized = EXCLUDED.first_prune_authorized, "
    "updated_at = EXCLUDED.updated_at"
)
SQL_SELECT_PRUNE_PLAN = (
    "/* uc:select_prune_plan */ SELECT build_id, plan_json, "
    "first_prune_authorized, updated_at FROM uc_prune_plan WHERE build_id = %s"
)
SQL_INSERT_RESTORE_RECEIPT = (
    "/* uc:insert_restore_receipt */ INSERT INTO uc_restore_receipt("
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
    "FROM uc_document WHERE generation_id = %s AND uri = %s"
)
SQL_SELECT_DOCUMENTS_BY_URIS = (
    "/* uc:select_documents_by_uris */ SELECT generation_id, uri, seq, silo, "
    "source, source_kind, source_instance, native_id, schema_version, title, "
    "body, token_count, term_frequencies, temporal, status, updated_at, "
    "observed_at, identifiers, display_path, legacy_aliases, metadata, "
    "content_sha256, redaction_count, authority, epistemic, reduction, "
    "authority_tier FROM uc_document WHERE generation_id = %s AND uri = ANY(%s)"
)
SQL_SELECT_ALL_DOCUMENTS = (
    "/* uc:select_all_documents */ SELECT generation_id, uri, seq, silo, "
    "source, source_kind, source_instance, native_id, schema_version, title, "
    "body, token_count, term_frequencies, temporal, status, updated_at, "
    "observed_at, identifiers, display_path, legacy_aliases, metadata, "
    "content_sha256, redaction_count, authority, epistemic, reduction, "
    "authority_tier FROM uc_document WHERE generation_id = %s ORDER BY seq"
)
SQL_SELECT_ALIAS_URIS = (
    "/* uc:select_alias_uris */ SELECT DISTINCT a.doc_uri FROM "
    "uc_document_alias a JOIN uc_document d ON d.generation_id = "
    "a.generation_id AND d.uri = a.doc_uri "
    "WHERE a.generation_id = %s AND a.alias = %s AND "
    "(%s::text IS NULL OR d.silo = %s) ORDER BY a.doc_uri"
)
SQL_IDENTIFIER_SEARCH = (
    "/* uc:identifier_search */ SELECT i.doc_uri FROM uc_identifier i "
    "JOIN uc_document d ON d.generation_id = i.generation_id AND "
    "d.uri = i.doc_uri WHERE i.generation_id = %s AND i.identifier = %s "
    "AND (%s::text IS NULL OR d.silo = %s) ORDER BY i.seq LIMIT %s"
)
SQL_LEXICAL_TSV_CANDIDATES = (
    "/* uc:lexical_tsv_candidates */ SELECT generation_id, uri, seq, title, "
    "body, token_count, term_frequencies FROM uc_document "
    "WHERE generation_id = %s AND tsv @@ plainto_tsquery(%s::regconfig, %s) "
    "ORDER BY seq LIMIT %s"
)
SQL_LEXICAL_FALLBACK_CANDIDATES = (
    "/* uc:lexical_fallback_candidates */ SELECT generation_id, uri, seq, "
    "title, body, token_count, term_frequencies FROM uc_document "
    "WHERE generation_id = %s AND term_frequencies ?| %s ORDER BY seq LIMIT %s"
)
SQL_CHUNK_TSV_CANDIDATES = (
    "/* uc:chunk_tsv_candidates */ SELECT chunk_id, document_uri, ordinal, "
    "seq, text, heading, token_count, term_frequencies FROM uc_chunk "
    "WHERE generation_id = %s AND tsv @@ plainto_tsquery(%s::regconfig, %s) "
    "ORDER BY seq LIMIT %s"
)
SQL_CHUNK_FALLBACK_CANDIDATES = (
    "/* uc:chunk_fallback_candidates */ SELECT chunk_id, document_uri, "
    "ordinal, seq, text, heading, token_count, term_frequencies FROM uc_chunk "
    "WHERE generation_id = %s AND term_frequencies ?| %s ORDER BY seq LIMIT %s"
)
SQL_CORPUS_STATS = (
    "/* uc:corpus_stats */ SELECT COUNT(*) AS document_count, "
    "COALESCE(AVG(token_count), 0.0) AS average_document_length "
    "FROM uc_document WHERE generation_id = %s"
)
SQL_CHUNK_CORPUS_STATS = (
    "/* uc:chunk_corpus_stats */ SELECT COUNT(*) AS document_count, "
    "COALESCE(AVG(token_count), 0.0) AS average_document_length "
    "FROM uc_chunk WHERE generation_id = %s"
)
SQL_TERM_STATS = (
    "/* uc:term_stats */ SELECT entry.key AS term, COUNT(*) AS df, "
    "SUM(entry.value::int) AS cf FROM uc_document, "
    "LATERAL jsonb_each_text(term_frequencies) AS entry "
    "WHERE generation_id = %s AND entry.key = ANY(%s) GROUP BY entry.key"
)
SQL_CHUNK_TERM_STATS = (
    "/* uc:chunk_term_stats */ SELECT entry.key AS term, COUNT(*) AS df, "
    "SUM(entry.value::int) AS cf FROM uc_chunk, "
    "LATERAL jsonb_each_text(term_frequencies) AS entry "
    "WHERE generation_id = %s AND entry.key = ANY(%s) GROUP BY entry.key"
)
SQL_PHRASE_TERMS = (
    "/* uc:phrase_terms */ SELECT generation_id, uri, seq, title, body, "
    "token_count, term_frequencies FROM uc_document "
    "WHERE generation_id = %s AND term_frequencies ?& %s ORDER BY seq"
)
SQL_CHUNK_PHRASE_TERMS = (
    "/* uc:chunk_phrase_terms */ SELECT chunk_id, document_uri, ordinal, seq, "
    "text, heading, token_count, term_frequencies FROM uc_chunk "
    "WHERE generation_id = %s AND term_frequencies ?& %s ORDER BY seq"
)
SQL_CHUNKS_FOR_DOCUMENT = (
    "/* uc:select_chunks_for_document */ SELECT chunk_id, document_uri, "
    "ordinal, text, heading, token_count, content_sha256 FROM uc_chunk "
    "WHERE generation_id = %s AND document_uri = %s ORDER BY ordinal"
)
SQL_SELECT_TURNS = (
    "/* uc:select_turns */ SELECT generation_id, uri, session_uri, "
    "schema_version, silo, session_id, turn_index, seq, timestamp, title, "
    "prompt, summary, token_count, term_frequencies, files, artifacts, "
    "low_value, interrupted, identifiers, legacy_aliases, content_sha256 "
    "FROM uc_turn WHERE generation_id = %s AND silo = %s AND session_id = %s "
    "AND (%s::int IS NULL OR turn_index = %s) ORDER BY turn_index"
)
SQL_SELECT_ALL_TURNS = (
    "/* uc:select_all_turns */ SELECT generation_id, uri, session_uri, "
    "schema_version, silo, session_id, turn_index, seq, timestamp, title, "
    "prompt, summary, token_count, term_frequencies, files, artifacts, "
    "low_value, interrupted, identifiers, legacy_aliases, content_sha256 "
    "FROM uc_turn WHERE generation_id = %s ORDER BY seq"
)
SQL_SELECT_CONFLICTS = (
    "/* uc:select_conflicts */ SELECT generation_id, silo, session_id, "
    "source_instances, producer_ids, content_sha256_values, reason, "
    "detected_at FROM uc_session_conflict WHERE generation_id = %s "
    "ORDER BY silo, session_id"
)
SQL_SELECT_SESSION_STATES = (
    "/* uc:select_session_states */ SELECT generation_id, silo, session_id, "
    "source_instance, producer_id, complete, turn_count, content_sha256, "
    "source_revision, observed_at FROM uc_session_state "
    "WHERE generation_id = %s ORDER BY silo, session_id, source_instance, "
    "producer_id"
)
SQL_SELECT_TOMBSTONES = (
    "/* uc:select_tombstones */ SELECT tombstones.* FROM uc_tombstone tombstones "
    "WHERE generation_id = %s ORDER BY recorded_at"
)
SQL_LIST_TABLES = (
    "/* uc:list_tables */ SELECT table_name FROM information_schema.tables "
    "WHERE table_schema = %s"
)
SQL_VALIDATE_COUNTS = (
    "/* uc:validate_counts */ SELECT "
    "(SELECT COUNT(*) FROM uc_document WHERE generation_id = %s) AS document_count, "
    "(SELECT COUNT(*) FROM uc_chunk WHERE generation_id = %s) AS chunk_count, "
    "(SELECT COUNT(*) FROM uc_turn WHERE generation_id = %s) AS session_turn_count, "
    "(SELECT COUNT(DISTINCT doc_uri) FROM uc_document_alias WHERE generation_id = %s) AS alias_count, "
    "g.document_count AS generation_document_count, "
    "g.chunk_count AS generation_chunk_count, "
    "g.session_turn_count AS generation_turn_count "
    "FROM uc_generation g WHERE g.generation_id = %s"
)
SQL_VALIDATE_READ_QUERY = (
    "/* uc:validate_read_query */ SELECT 1 AS ok FROM uc_generation "
    "WHERE generation_id = %s"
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
        self.embedder = embedder
        self.schema = schema

    def _get_client(self) -> PostgresClient:
        if self._client is None:
            self._client = _client_for(self.config, None)
        return self._client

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
                embedded = self.embedder.embed_texts(  # type: ignore[attr-defined]
                    [chunk.text for chunk in chunk_records]
                )
                if len(embedded) != len(chunk_records):
                    raise VectorLegUnavailable("EMBEDDER_RESPONSE_INVALID")
                embeddings = tuple(embedded)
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
            client.execute(
                "/* uc:schema_migration */ INSERT INTO uc_schema_migration("
                "version, applied_at, checksum) VALUES (%s, %s, %s) "
                "ON CONFLICT (version) DO NOTHING",
                (
                    POSTGRES_SCHEMA_VERSION,
                    metadata.built_at,
                    postgres_schema_checksum(
                        text_config, dimensions, schema
                    ),
                ),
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
            "embedder_bindings": [
                binding.to_dict() for binding in metadata.embedder_bindings
            ],
        }
        db_hash = hashlib.sha256(
            _json(metadata.to_dict()).encode("utf-8")
        ).hexdigest()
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
        self.policy = policy
        self.silo = silo
        self.tombstones = tombstones
        self._explicit_generation = generation_id or parse_generation_locator(path)
        if self._explicit_generation is not None:
            validate_generation_id(self._explicit_generation)
        self.path = path
        self._metadata: IndexMetadata | None = None
        self._resolved_generation: str | None = self._explicit_generation
        self._closed = False
        self.last_index_config = self._index_config()
        self.last_query_config: str | None = None
        self._tombstone_cache: tuple[object, ...] | None = None
        self._snapshot_pinned = False
        self._pin_snapshot()

    def _pin_snapshot(self) -> None:
        if self._snapshot_pinned or self._client is None:
            return
        begin_snapshot = getattr(self._client, "begin_read_snapshot", None)
        if callable(begin_snapshot):
            begin_snapshot()
        self._snapshot_pinned = True

    def _get_client(self) -> PostgresClient:
        if self._client is None:
            self._client = _client_for(self.config, None)
            self._pin_snapshot()
        return self._client

    def close(self) -> None:
        self._closed = True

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
        client = self._get_client()
        row = client.fetchone(SQL_SELECT_ACTIVATION, ())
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
        client = self._get_client()
        rows = client.fetchall(SQL_SELECT_GENERATION, (self._generation_id(),))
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
        return _document_from_row(row)  # type: ignore[arg-type]

    def get_document(self, uri: str) -> Document | None:
        return self.get_document_by_uri(uri)

    def get_document_by_uri(self, uri: str) -> Document | None:
        if not isinstance(uri, str) or not uri:
            return None
        generation_id = self._require_v3()
        rows = self._get_client().fetchall(
            SQL_SELECT_DOCUMENT, (generation_id, uri)
        )
        return self._document(rows[0]) if rows else None

    def get_documents(self, uris: Sequence[str]) -> tuple[Document, ...]:
        requested = [uri for uri in uris if isinstance(uri, str) and uri]
        if not requested:
            return ()
        generation_id = self._require_v3()
        rows = self._get_client().fetchall(
            SQL_SELECT_DOCUMENTS_BY_URIS, (generation_id, requested)
        )
        by_uri = {row["uri"]: self._document(row) for row in rows}
        return tuple(by_uri[uri] for uri in requested if uri in by_uri)

    def all_documents(self) -> tuple[Document, ...]:
        generation_id = self._require_v3()
        rows = self._get_client().fetchall(SQL_SELECT_ALL_DOCUMENTS, (generation_id,))
        return tuple(self._document(row) for row in rows)

    def get_document_by_alias(self, alias: str) -> Document | None:
        if not isinstance(alias, str) or not alias:
            return None
        generation_id = self._require_v3()
        silo = self._silo_scope()
        rows = self._get_client().fetchall(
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
        rows = self._get_client().fetchall(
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
        rows = self._get_client().fetchall(
            SQL_IDENTIFIER_SEARCH, (generation_id, value, silo, silo, limit)
        )
        return tuple(str(row["doc_uri"]) for row in rows)

    # -- lexical feature construction --------------------------------------
    def _tokenize(self, text: str) -> tuple[str, ...]:
        tokenize = _tokenizer(self.policy)
        return tuple(tokenize(text))  # type: ignore[operator]

    def _statistics(self, generation_id: str, terms: Sequence[str]) -> CorpusStatistics:
        client = self._get_client()
        stats_row = client.fetchone(SQL_CORPUS_STATS, (generation_id,))
        term_rows = client.fetchall(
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
        client = self._get_client()
        stats_row = client.fetchone(SQL_CHUNK_CORPUS_STATS, (generation_id,))
        term_rows = client.fetchall(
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
        client = self._get_client()
        normalized = str(getattr(query, "normalized_text", "") or "")
        tsv_rows = client.fetchall(
            SQL_LEXICAL_TSV_CANDIDATES,
            (generation_id, query_config, normalized, limit),
        )
        rows_by_uri = {str(row["uri"]): row for row in tsv_rows}
        if len(rows_by_uri) < limit:
            fallback_rows = client.fetchall(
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
                    features=build_features(tokens, query, stats),  # type: ignore[arg-type]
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
        rows = self._get_client().fetchall(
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
        rows = self._get_client().fetchall(
            SQL_CHUNKS_FOR_DOCUMENT, (generation_id, document_uri)
        )
        return tuple(_chunk_from_row(row) for row in rows)  # type: ignore[arg-type]

    def all_chunks(self) -> tuple[Chunk, ...]:
        generation_id = self._require_v3()
        rows = self._get_client().fetchall(SQL_SELECT_ALL_CHUNKS, (generation_id,))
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
        client = self._get_client()
        normalized = str(getattr(query, "normalized_text", "") or "")
        tsv_rows = client.fetchall(
            SQL_CHUNK_TSV_CANDIDATES,
            (generation_id, query_config, normalized, limit),
        )
        rows_by_id = {str(row["chunk_id"]): row for row in tsv_rows}
        if len(rows_by_id) < limit:
            fallback_rows = client.fetchall(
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
                    features=build_features(tokens, query, stats),  # type: ignore[arg-type]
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
        rows = self._get_client().fetchall(SQL_SELECT_TOMBSTONES, (generation_id,))
        pairs = {
            (str(row["silo"]), str(row["session_id"]))
            for row in rows
            if row.get("session_id") is not None
        }
        self._tombstone_cache = frozenset(pairs)
        return self._tombstone_cache

    def _turn(self, row: Mapping[str, Any]) -> Turn:
        return _turn_from_row(row)  # type: ignore[arg-type]

    def get_session(
        self, silo: str, session_id: str, turn_index: int | None = None
    ) -> tuple[Turn, ...]:
        if (silo, session_id) in set(self._tombstones()):  # type: ignore[arg-type]
            return ()
        generation_id = self._require_v3()
        rows = self._get_client().fetchall(
            SQL_SELECT_TURNS,
            (generation_id, silo, session_id, turn_index, turn_index),
        )
        return tuple(self._turn(row) for row in rows)

    def all_turns(self) -> tuple[Turn, ...]:
        generation_id = self._require_v3()
        rows = self._get_client().fetchall(SQL_SELECT_ALL_TURNS, (generation_id,))
        turns = tuple(self._turn(row) for row in rows)
        return filter_session_turns(turns, self._tombstones())

    def session_conflicts(self) -> tuple[SessionConflict, ...]:
        generation_id = self._require_v3()
        rows = self._get_client().fetchall(SQL_SELECT_CONFLICTS, (generation_id,))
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
        rows = self._get_client().fetchall(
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
        rows = self._get_client().fetchall(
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
        self.schema = schema

    def _get_client(self) -> PostgresClient:
        if self._client is None:
            self._client = _client_for(self.config, None)
        return self._client

    def validate(self, path: str | Path) -> ValidationReport:
        generation_id = parse_generation_locator(path)
        schema = self.schema or _schema_name(self.config)
        client = self._get_client()
        errors: list[str] = []
        checks: dict[str, bool] = {}
        if generation_id is None:
            return ValidationReport(
                valid=False,
                build_id=None,
                index_path=str(path),
                schema_version=None,
                integrity_check="FAIL",
                foreign_key_check="NOT_APPLICABLE",
                document_count=0,
                fts_document_count=0,
                session_turn_count=0,
                session_fts_count=0,
                alias_count=0,
                source_modes={},
                build_modes={},
                checks={"generation_locator_valid": False},
                errors=("GENERATION_LOCATOR_INVALID",),
            )
        rows = client.fetchall(SQL_SELECT_GENERATION, (generation_id,))
        if not rows:
            return ValidationReport(
                valid=False,
                build_id=generation_id,
                index_path=str(path),
                schema_version=None,
                integrity_check="FAIL",
                foreign_key_check="NOT_APPLICABLE",
                document_count=0,
                fts_document_count=0,
                session_turn_count=0,
                session_fts_count=0,
                alias_count=0,
                source_modes={},
                build_modes={},
                checks={"generation_exists": False},
                errors=("GENERATION_UNAVAILABLE",),
            )
        generation = rows[0]
        schema_version = str(generation.get("schema_version", ""))
        checks["schema_version_3_1"] = schema_version == POSTGRES_SCHEMA_VERSION
        if not checks["schema_version_3_1"]:
            errors.append("SCHEMA_VERSION_UNSUPPORTED")
        table_rows = client.fetchall(SQL_LIST_TABLES, (schema,))
        present = {str(row["table_name"]) for row in table_rows}
        missing = sorted(set(POSTGRES_TABLES) - present)
        checks["tables_present"] = not missing
        if missing:
            errors.append("TABLES_MISSING")
        counts = client.fetchone(SQL_VALIDATE_COUNTS, (generation_id,) * 5)
        document_count = int(counts["document_count"]) if counts else 0
        chunk_count = int(counts["chunk_count"]) if counts else 0
        turn_count = int(counts["session_turn_count"]) if counts else 0
        alias_count = int(counts["alias_count"]) if counts else 0
        expected_documents = (
            int(counts["generation_document_count"]) if counts else -1
        )
        expected_chunks = int(counts["generation_chunk_count"]) if counts else -1
        expected_turns = int(counts["generation_turn_count"]) if counts else -1
        checks["document_count_matches"] = document_count == expected_documents
        checks["chunk_count_matches"] = chunk_count == expected_chunks
        checks["turn_count_matches"] = turn_count == expected_turns
        if not checks["document_count_matches"]:
            errors.append("DOCUMENT_COUNT_MISMATCH")
        if not checks["chunk_count_matches"]:
            errors.append("CHUNK_COUNT_MISMATCH")
        if not checks["turn_count_matches"]:
            errors.append("TURN_COUNT_MISMATCH")
        read = client.fetchone(SQL_VALIDATE_READ_QUERY, (generation_id,))
        checks["read_query"] = bool(read and int(read.get("ok", 0)) == 1)
        if not checks["read_query"]:
            errors.append("READ_QUERY_FAILED")
        metadata_row = _parse_json(generation["metadata_json"])
        checks["content_hashes_present"] = all(
            bool(item.get("content_fingerprint"))
            for item in [metadata_row]
            if isinstance(item, Mapping)
        )
        if not checks["content_hashes_present"]:
            errors.append("CONTENT_FINGERPRINT_MISSING")
        valid = all(checks.values()) and not errors
        return ValidationReport(
            valid=valid,
            build_id=generation_id,
            index_path=str(path),
            schema_version=schema_version,
            integrity_check="PASS" if valid else "FAIL",
            foreign_key_check="PASS",
            document_count=document_count,
            fts_document_count=document_count,
            session_turn_count=turn_count,
            session_fts_count=turn_count,
            alias_count=alias_count,
            source_modes=dict(metadata_row.get("build_modes", {})),
            build_modes=dict(metadata_row.get("build_modes", {})),
            db_sha256=None,
            manifest_db_sha256=None,
            checks=checks,
            errors=tuple(errors),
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
            rows = self._get_client().fetchall(
                SQL_SELECT_GENERATION, (generation_id,)
            )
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
        rows = self._get_client().fetchall(SQL_SELECT_GENERATION, (generation_id,))
        metadata = metadata_from_dict(_parse_json(rows[0]["metadata_json"]))
        return MigrationReport(
            build_id=metadata.index_build_id,
            generation_dir=str(destination),
            index_path=generation_locator(generation_id),
            source_modes=dict(metadata.build_modes),
            additions=metadata.document_count,
            updates=0,
            absence_candidates=0,
            explicit_deletions=0,
            carry_forward=0,
            content_fingerprint=metadata.content_fingerprint,
            coverage_fingerprint=metadata.coverage_fingerprint,
            content_coverage_fingerprint=metadata.content_coverage_fingerprint,
            prune_plan=metadata.prune_plan,
            legacy_sources=(),
            preserved={
                "document_count": metadata.document_count,
                "chunk_count": metadata.chunk_count,
                "session_turn_count": metadata.session_turn_count,
            },
            aliases={},
            collisions=(),
            db_sha256="",
            manifest_path="",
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

    def _get_client(self) -> PostgresClient:
        if self.client is None:
            self.client = _client_for(self.config, None)
        return self.client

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
        return reader.metadata()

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
        target_documents = target_reader.all_documents()
        active_documents = active_reader.all_documents()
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
            authorize_first_prune=authorize_first_prune,
            now=self._now(),
            source_complete=self._source_complete(metadata),
        )
        if outcome.status not in {"READY", "NOT_REQUESTED"}:
            raise prune_blocked_error(outcome)
        return outcome

    def _first_prune_required(self) -> bool:
        rows = self._get_client().fetchall(
            "/* uc:select_first_prune_history */ SELECT build_id FROM "
            "uc_prune_plan WHERE first_prune_authorized = TRUE LIMIT 1",
            (),
        )
        return not bool(rows)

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
        self._client = client
        self._embedder = embedder
        # Construct client lazily only in reader/admin/activation so registry
        # resolution and config validation never open a database.
        self._lazy_client = client
        self._shared_client: PostgresClient | None = client
        self.reader = PostgresIndexReader(
            getattr(getattr(config, "index", None), "path", None),
            config=config,
            client=self._shared_client,
            policy=policy,
        )
        self.writer = PostgresIndexWriter(
            policy=policy,
            config=config,
            client=self._shared_client,
            embedder=embedder,
            schema=self.schema,
        )
        self.admin = PostgresIndexAdmin(
            policy=policy,
            config=config,
            client=self._shared_client,
            schema=self.schema,
        )
        self.activation = PostgresActivation(
            config=config,
            work_dir=Path(work_dir) if work_dir is not None else Path.cwd(),
            policy=policy,
            client=self._shared_client,
            clock=clock,
            schema=self.schema,
        )

    def _connect_if_needed(self) -> None:
        if self._shared_client is None:
            self._shared_client = _client_for(self.config, None)
            self.reader._client = self._shared_client
            self.writer._client = self._shared_client
            self.admin._client = self._shared_client
            self.activation.client = self._shared_client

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
