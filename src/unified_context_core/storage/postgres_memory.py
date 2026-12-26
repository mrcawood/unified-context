"""In-memory Postgres test double for offline SPI and conformance tests.

It is not a database engine.  The production backend emits tagged,
parameterized SQL (a leading ``/* uc:<operation> */`` comment that Postgres
ignores); this double dispatches on those operation tags so the backend's
control flow, core feature construction, activation pointer semantics, and
prune gates can be exercised without a live Postgres/pgvector server.

To make offline evidence less prone to masking driver/schema drift, the double
also models the parts of PostgreSQL this backend depends on:

* JSONB parameters must be cast in SQL and are returned as decoded objects
  (matching psycopg's default JSONB decoding);
* primary-key/unique constraints on generation-scoped inserts;
* ``IF NOT EXISTS`` DDL catalog retention (a second DDL with different
  ``text_search_config``/``embedding`` dimensions does not rewrite existing
  tables);
* ``plainto_tsquery`` AND candidate matching followed by the ``?|`` OR
  fallback;
* cosine distance ordering for vector candidates;
* validate counts/FTS counts and foreign-key queries.

Live integration tests are gated by explicit DSN configuration and are
skipped when absent.
"""

from __future__ import annotations

import copy
import json
import math
import re
from typing import Any, Mapping, Sequence

from ..errors import CoreError, ErrorCode
from .postgres_schema import POSTGRES_SCHEMA_VERSION

_TAG_RE = re.compile(r"/\* uc:([a-z_]+) \*/")
_TABLE_RE = re.compile(
    r"CREATE TABLE IF NOT EXISTS\s+(?:public\.)?(uc_[a-z_]+)\s*\("
)
_INDEX_RE = re.compile(
    r"CREATE INDEX IF NOT EXISTS\s+(?:public\.)?([a-z0-9_]+)\s+ON"
)
_HNSW_RE = re.compile(
    r"CREATE INDEX IF NOT EXISTS\s+(?:public\.)?([a-z0-9_]+)\s+ON"
)
_DROP_INDEX_RE = re.compile(
    r"DROP INDEX IF EXISTS\s+(?:public\.)?([a-z0-9_]+)"
)
_VECTOR_RE = re.compile(r"vector\((\d+)\)")

_TOKEN_RE = re.compile(r"[A-Za-z0-9_./:-]+")
_STRIP_CHARS = ":;,.!?()[]{}"
_ENGLISH_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "to",
        "with",
    }
)

# JSONB placeholders in these inserts must carry an explicit ``::jsonb`` cast;
# the fake asserts the cast so regressions of the psycopg text-vs-jsonb bug are
# visible offline.
_EXPECTED_JSONB_CASTS = {
    "insert_document": 7,
    "insert_chunk": 1,
    "insert_turn": 5,
    "insert_conflict": 3,
    "insert_source_state": 1,
    "insert_identity": 1,
}

# Kept in one place to avoid drift across call sites.
REQUIRED_DOCUMENT_COLUMNS = (
    "generation_id",
    "uri",
    "seq",
    "silo",
    "source",
    "source_kind",
    "source_instance",
    "native_id",
    "schema_version",
    "title",
    "body",
    "token_count",
    "term_frequencies",
    "temporal",
    "status",
    "updated_at",
    "observed_at",
    "identifiers",
    "display_path",
    "legacy_aliases",
    "metadata",
    "content_sha256",
    "redaction_count",
    "authority",
    "epistemic",
    "reduction",
    "authority_tier",
)


def _tag(sql: str) -> str:
    match = _TAG_RE.search(sql)
    if match is None:
        raise ValueError("sql statement is not tagged with /* uc:<op> */")
    return match.group(1)


def _decode_jsonb(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _terms(value: Any) -> dict[str, int]:
    if isinstance(value, Mapping):
        return {str(key): int(count) for key, count in value.items()}
    if isinstance(value, str):
        parsed = json.loads(value)
        return {str(key): int(count) for key, count in parsed.items()}
    return {}


def _tokenize_text(text: str) -> tuple[str, ...]:
    return tuple(
        token.strip(_STRIP_CHARS).lower()
        for token in _TOKEN_RE.findall(text)
        if token.strip(_STRIP_CHARS)
    )


def _stem(token: str) -> str:
    value = token.lower()
    if len(value) > 4 and value.endswith("ies"):
        value = value[:-3] + "y"
    elif len(value) > 4 and value.endswith("ing"):
        value = value[:-3]
    elif len(value) > 4 and value.endswith("ed"):
        value = value[:-2]
    elif len(value) > 3 and value.endswith("es"):
        value = value[:-2]
    elif (
        len(value) > 3
        and value.endswith("s")
        and not value.endswith("ss")
    ):
        value = value[:-1]
    return value


def _stems(text: str) -> set[str]:
    return {_stem(token) for token in _tokenize_text(text)}


def _tsquery_terms(query_text: str) -> set[str]:
    return {
        _stem(token)
        for token in _tokenize_text(query_text)
        if token.lower() not in _ENGLISH_STOPWORDS
    }


def _row_tsv_text(row: Mapping[str, Any]) -> str:
    if "body" in row:
        return f"{row.get('title', '')}\n{row.get('body', '')}"
    if "text" in row:
        return f"{row.get('heading', '')}\n{row.get('text', '')}"
    return f"{row.get('title', '')}\n{row.get('prompt', '')}\n{row.get('summary', '')}"


def _parse_vector(value: Any) -> tuple[float, ...] | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
        except ValueError:
            return None
        if isinstance(parsed, list):
            return tuple(float(item) for item in parsed)
        return None
    if isinstance(value, (list, tuple)):
        return tuple(float(item) for item in value)
    return None


def _cosine_distance(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b):
        raise RuntimeError("vector dimensions do not match")
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 1.0
    return 1.0 - dot / (norm_a * norm_b)


class MemoryPostgresClient:
    """Injectable client implementing the backend's tagged SQL contract."""

    def __init__(self) -> None:
        self.ddl: list[str] = []
        self.statements: list[tuple[str, tuple[Any, ...]]] = []
        self.raw_statements: list[str] = []
        self.generations: dict[str, dict[str, Any]] = {}
        self.activation: dict[str, Any] | None = None
        self.prune_plans: dict[str, dict[str, Any]] = {}
        self.restore_receipts: dict[str, dict[str, Any]] = {}
        self.schema_migrations: dict[str, dict[str, Any]] = {}
        self.tables: set[str] = set()
        self.table_catalog: dict[str, dict[str, Any]] = {}
        self.indexes: set[str] = set()
        self.created_hnsw: list[str] = []
        self.dropped_hnsw: list[str] = []
        self.drop_attempts: list[str] = []
        self.closed = False
        self.begin_calls = 0
        self.commit_calls = 0
        self.rollback_calls = 0
        self._snapshot: dict[str, Any] | None = None
        self.fail_on: set[str] = set()

    # -- transaction surface ------------------------------------------------
    def begin(self) -> None:
        self.begin_calls += 1
        self._snapshot = copy.deepcopy(
            {
                "generations": self.generations,
                "activation": self.activation,
                "prune_plans": self.prune_plans,
                "restore_receipts": self.restore_receipts,
                "schema_migrations": self.schema_migrations,
                "tables": self.tables,
                "table_catalog": self.table_catalog,
                "indexes": self.indexes,
            }
        )

    def begin_read_snapshot(self) -> None:
        # Readers pin their resolved active generation in-process; the fake
        # exposes the hook so SPI tests cover the live repeatable-read call.
        return None

    def commit(self) -> None:
        self.commit_calls += 1
        self._snapshot = None

    def rollback(self) -> None:
        self.rollback_calls += 1
        if self._snapshot is not None:
            self.generations = self._snapshot["generations"]
            self.activation = self._snapshot["activation"]
            self.prune_plans = self._snapshot["prune_plans"]
            self.restore_receipts = self._snapshot["restore_receipts"]
            self.schema_migrations = self._snapshot["schema_migrations"]
            self.tables = self._snapshot["tables"]
            self.table_catalog = self._snapshot["table_catalog"]
            self.indexes = self._snapshot["indexes"]
            self._snapshot = None

    def close(self) -> None:
        self.closed = True

    # -- helpers ------------------------------------------------------------
    def _generation(self, generation_id: str) -> dict[str, Any]:
        try:
            return self.generations[generation_id]
        except KeyError:
            raise CoreError(
                ErrorCode.INDEX_UNAVAILABLE,
                "postgres generation is not available",
                field_name="index",
                reason="INDEX_UNAVAILABLE",
            ) from None

    def _row_document(self, row: Mapping[str, Any]) -> dict[str, Any]:
        return {column: row.get(column) for column in REQUIRED_DOCUMENT_COLUMNS}

    def _unique_violation(self, table: str) -> None:
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            f"postgres unique constraint violated on {table}",
            field_name="index",
            reason="UNIQUE_VIOLATION",
        )

    def _apply_ddl(self, sql: str) -> None:
        table_match = _TABLE_RE.search(sql)
        if table_match is not None:
            table = table_match.group(1)
            if table not in self.tables:
                config_match = re.search(
                    r"to_tsvector\('([^']+)'::regconfig", sql
                )
                dimensions_match = _VECTOR_RE.search(sql)
                self.table_catalog[table] = {
                    "text_search_config": (
                        config_match.group(1) if config_match else None
                    ),
                    "embedding_dimensions": (
                        int(dimensions_match.group(1))
                        if dimensions_match
                        else None
                    ),
                }
            self.tables.add(table)
            return
        index_match = _INDEX_RE.search(sql)
        if index_match is not None:
            self.indexes.add(index_match.group(1))

    # -- client API ---------------------------------------------------------
    def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        if self.closed:
            raise CoreError(
                ErrorCode.INDEX_UNAVAILABLE,
                "postgres client is closed",
                field_name="index",
                reason="INDEX_UNAVAILABLE",
            )
        tag = _tag(sql)
        if tag in self.fail_on:
            raise RuntimeError(f"injected failure: {tag}")
        expected_casts = _EXPECTED_JSONB_CASTS.get(tag)
        if expected_casts is not None and sql.count("::jsonb") < expected_casts:
            raise RuntimeError(f"missing jsonb cast for {tag}")
        values = tuple(params)
        self.statements.append((tag, values))
        self.raw_statements.append(sql)
        if tag == "apply_ddl":
            self.ddl.append(sql)
            self._apply_ddl(sql)
            return
        if tag == "schema_migration":
            version, applied_at, checksum = values
            self.schema_migrations.setdefault(
                str(version),
                {
                    "version": str(version),
                    "applied_at": applied_at,
                    "checksum": checksum,
                },
            )
            return
        if tag == "create_generation":
            (
                generation_id,
                schema_version,
                state,
                built_at,
                created_at,
                metadata_json,
                chunker_version,
                tokenizer_id,
                document_count,
                chunk_count,
                session_turn_count,
                content_fingerprint,
                coverage_fingerprint,
                content_coverage_fingerprint,
                db_sha256,
            ) = values
            if generation_id in self.generations:
                raise CoreError(
                    ErrorCode.POLICY_VIOLATION,
                    "generation already exists",
                    field_name="generation_id",
                    reason="GENERATION_EXISTS",
                )
            self.generations[generation_id] = {
                "generation_id": generation_id,
                "schema_version": schema_version,
                "state": state,
                "built_at": built_at,
                "created_at": created_at,
                "metadata_json": _decode_jsonb(metadata_json),
                "chunker_version": chunker_version,
                "tokenizer_id": tokenizer_id,
                "document_count": int(document_count),
                "chunk_count": int(chunk_count),
                "session_turn_count": int(session_turn_count),
                "content_fingerprint": content_fingerprint,
                "coverage_fingerprint": coverage_fingerprint,
                "content_coverage_fingerprint": content_coverage_fingerprint,
                "db_sha256": db_sha256,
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
            return
        if tag == "update_generation_hnsw":
            hnsw_name, generation_id = values
            generation = self._generation(generation_id)
            generation["hnsw_index_name"] = hnsw_name
            if hnsw_name is not None:
                generation["hnsw_indexes"].append(hnsw_name)
            return
        if tag == "update_generation_state":
            state, generation_id = values
            self._generation(generation_id)["state"] = state
            return
        if tag == "create_hnsw":
            index_match = _HNSW_RE.search(sql)
            if index_match is not None:
                self.indexes.add(index_match.group(1))
            self.created_hnsw.append(sql)
            return
        if tag == "drop_hnsw":
            self.drop_attempts.append(sql)
            index_match = _DROP_INDEX_RE.search(sql)
            if index_match is not None:
                name = index_match.group(1)
                if name in self.indexes:
                    self.indexes.remove(name)
                    self.dropped_hnsw.append(name)
            return
        if tag == "insert_document":
            generation = self._generation(values[0])
            if any(row["uri"] == values[1] for row in generation["documents"]):
                self._unique_violation("uc_document")
            if any(
                row["source_instance"] == values[6]
                and row["native_id"] == values[7]
                for row in generation["documents"]
            ):
                self._unique_violation("uc_document")
            row = dict(zip(REQUIRED_DOCUMENT_COLUMNS, values))
            for column in (
                "term_frequencies",
                "identifiers",
                "legacy_aliases",
                "metadata",
                "authority",
                "epistemic",
                "reduction",
            ):
                row[column] = _decode_jsonb(row[column])
            generation["documents"].append(row)
            return
        if tag == "insert_alias":
            gen_id, alias, doc_uri, alias_kind, seq = values
            generation = self._generation(gen_id)
            if any(
                row["alias"] == alias and row["doc_uri"] == doc_uri
                for row in generation["aliases"]
            ):
                self._unique_violation("uc_document_alias")
            generation["aliases"].append(
                {
                    "generation_id": gen_id,
                    "alias": alias,
                    "doc_uri": doc_uri,
                    "alias_kind": alias_kind,
                    "seq": seq,
                }
            )
            return
        if tag == "insert_identifier":
            gen_id, identifier, doc_uri, kind, normalized, seq = values
            generation = self._generation(gen_id)
            if any(
                row["identifier"] == identifier
                and row["doc_uri"] == doc_uri
                and row["kind"] == kind
                for row in generation["identifiers"]
            ):
                self._unique_violation("uc_identifier")
            generation["identifiers"].append(
                {
                    "generation_id": gen_id,
                    "identifier": identifier,
                    "doc_uri": doc_uri,
                    "kind": kind,
                    "normalized_value": normalized,
                    "seq": seq,
                }
            )
            return
        if tag == "insert_chunk":
            (
                gen_id,
                chunk_id,
                document_uri,
                ordinal,
                seq,
                text,
                heading,
                token_count,
                term_frequencies,
                content_sha256,
                display_path,
                embedding,
            ) = values
            generation = self._generation(gen_id)
            if any(row["chunk_id"] == chunk_id for row in generation["chunks"]):
                self._unique_violation("uc_chunk")
            if any(
                row["document_uri"] == document_uri
                and int(row["ordinal"]) == int(ordinal)
                for row in generation["chunks"]
            ):
                self._unique_violation("uc_chunk")
            generation["chunks"].append(
                {
                    "generation_id": gen_id,
                    "chunk_id": chunk_id,
                    "document_uri": document_uri,
                    "ordinal": int(ordinal),
                    "seq": int(seq),
                    "text": text,
                    "heading": heading,
                    "token_count": int(token_count),
                    "term_frequencies": _decode_jsonb(term_frequencies),
                    "content_sha256": content_sha256,
                    "display_path": display_path,
                    "embedding": embedding,
                }
            )
            return
        if tag == "insert_turn":
            (
                gen_id,
                uri,
                session_uri,
                schema_version,
                silo,
                session_id,
                turn_index,
                seq,
                timestamp,
                title,
                prompt,
                summary,
                token_count,
                term_frequencies,
                files,
                artifacts,
                low_value,
                interrupted,
                identifiers,
                legacy_aliases,
                content_sha256,
            ) = values
            generation = self._generation(gen_id)
            if any(row["uri"] == uri for row in generation["turns"]):
                self._unique_violation("uc_turn")
            if any(
                row["silo"] == silo
                and row["session_id"] == session_id
                and int(row["turn_index"]) == int(turn_index)
                for row in generation["turns"]
            ):
                self._unique_violation("uc_turn")
            generation["turns"].append(
                {
                    "generation_id": gen_id,
                    "uri": uri,
                    "session_uri": session_uri,
                    "schema_version": schema_version,
                    "silo": silo,
                    "session_id": session_id,
                    "turn_index": int(turn_index),
                    "seq": int(seq),
                    "timestamp": timestamp,
                    "title": title,
                    "prompt": prompt,
                    "summary": summary,
                    "token_count": int(token_count),
                    "term_frequencies": _decode_jsonb(term_frequencies),
                    "files": _decode_jsonb(files),
                    "artifacts": _decode_jsonb(artifacts),
                    "low_value": bool(low_value),
                    "interrupted": bool(interrupted),
                    "identifiers": _decode_jsonb(identifiers),
                    "legacy_aliases": _decode_jsonb(legacy_aliases),
                    "content_sha256": content_sha256,
                }
            )
            return
        if tag == "insert_session":
            gen_id, silo, session_id, session_uri, turn_count, content_sha256 = values
            generation = self._generation(gen_id)
            if any(
                row["silo"] == silo and row["session_id"] == session_id
                for row in generation["sessions"]
            ):
                self._unique_violation("uc_session")
            generation["sessions"].append(
                {
                    "generation_id": gen_id,
                    "silo": silo,
                    "session_id": session_id,
                    "session_uri": session_uri,
                    "turn_count": int(turn_count),
                    "content_sha256": content_sha256,
                }
            )
            return
        if tag == "insert_session_state":
            (
                gen_id,
                silo,
                session_id,
                source_instance,
                producer_id,
                complete,
                turn_count,
                content_sha256,
                source_revision,
                observed_at,
            ) = values
            generation = self._generation(gen_id)
            key = (gen_id, silo, session_id, source_instance, producer_id)
            if any(
                (
                    row["generation_id"],
                    row["silo"],
                    row["session_id"],
                    row["source_instance"],
                    row["producer_id"],
                )
                == key
                for row in generation["session_states"]
            ):
                self._unique_violation("uc_session_state")
            generation["session_states"].append(
                {
                    "generation_id": gen_id,
                    "silo": silo,
                    "session_id": session_id,
                    "source_instance": source_instance,
                    "producer_id": producer_id,
                    "complete": bool(complete),
                    "turn_count": int(turn_count),
                    "content_sha256": content_sha256,
                    "source_revision": source_revision,
                    "observed_at": observed_at,
                }
            )
            return
        if tag == "insert_conflict":
            (
                gen_id,
                silo,
                session_id,
                source_instances,
                producer_ids,
                content_sha256_values,
                reason,
                detected_at,
            ) = values
            generation = self._generation(gen_id)
            if any(
                row["silo"] == silo
                and row["session_id"] == session_id
                and row["reason"] == reason
                for row in generation["conflicts"]
            ):
                self._unique_violation("uc_session_conflict")
            generation["conflicts"].append(
                {
                    "generation_id": gen_id,
                    "silo": silo,
                    "session_id": session_id,
                    "source_instances": _decode_jsonb(source_instances),
                    "producer_ids": _decode_jsonb(producer_ids),
                    "content_sha256_values": _decode_jsonb(content_sha256_values),
                    "reason": reason,
                    "detected_at": detected_at,
                }
            )
            return
        if tag == "insert_source_state":
            gen_id, source_instance, state_json = values
            generation = self._generation(gen_id)
            if any(
                row["source_instance"] == source_instance
                for row in generation["source_states"]
            ):
                self._unique_violation("uc_source_state")
            generation["source_states"].append(
                {
                    "generation_id": gen_id,
                    "source_instance": source_instance,
                    "state_json": _decode_jsonb(state_json),
                }
            )
            return
        if tag == "insert_identity":
            gen_id, uri, parsed_json = values
            generation = self._generation(gen_id)
            if any(row["uri"] == uri for row in generation["identity"]):
                self._unique_violation("uc_identity_map")
            generation["identity"].append(
                {
                    "generation_id": gen_id,
                    "uri": uri,
                    "parsed_json": _decode_jsonb(parsed_json),
                }
            )
            return
        if tag == "insert_tombstone":
            gen_id, tombstone_id, silo, session_id, uri, reason, recorded_at, payload = values
            generation = self._generation(gen_id)
            if any(
                row["tombstone_id"] == tombstone_id
                for row in generation["tombstones"]
            ):
                self._unique_violation("uc_tombstone")
            generation["tombstones"].append(
                {
                    "generation_id": gen_id,
                    "tombstone_id": tombstone_id,
                    "silo": silo,
                    "session_id": session_id,
                    "uri": uri,
                    "reason": reason,
                    "recorded_at": recorded_at,
                    "payload": _decode_jsonb(payload),
                }
            )
            return
        if tag == "upsert_activation":
            active_build_id, previous_build_id, updated_at, pointer_json = values
            self.activation = {
                "id": 1,
                "active_build_id": active_build_id,
                "previous_build_id": previous_build_id,
                "updated_at": updated_at,
                "pointer_json": _decode_jsonb(pointer_json),
            }
            return
        if tag == "upsert_prune_plan":
            build_id, plan_json, first_prune_authorized, updated_at = values
            self.prune_plans[build_id] = {
                "build_id": build_id,
                "plan_json": _decode_jsonb(plan_json),
                "first_prune_authorized": bool(first_prune_authorized),
                "updated_at": updated_at,
            }
            return
        if tag == "insert_restore_receipt":
            receipt_id, payload_json, recorded_at = values
            self.restore_receipts[receipt_id] = {
                "receipt_id": receipt_id,
                "payload_json": _decode_jsonb(payload_json),
                "recorded_at": recorded_at,
            }
            return
        raise NotImplementedError(f"unsupported operation: {tag}")

    def fetchall(
        self, sql: str, params: Sequence[Any] = ()
    ) -> list[Mapping[str, Any]]:
        if self.closed:
            raise CoreError(
                ErrorCode.INDEX_UNAVAILABLE,
                "postgres client is closed",
                field_name="index",
                reason="INDEX_UNAVAILABLE",
            )
        tag = _tag(sql)
        if tag in self.fail_on:
            raise RuntimeError(f"injected failure: {tag}")
        values = tuple(params)
        self.statements.append((tag, values))
        self.raw_statements.append(sql)
        if tag == "list_tables":
            return [{"table_name": name} for name in sorted(self.tables)]
        if tag == "schema_catalog_tsv":
            rows = []
            for table in ("uc_chunk", "uc_document", "uc_turn"):
                catalog = self.table_catalog.get(table)
                if table in self.tables and catalog is not None:
                    config = catalog.get("text_search_config")
                    if config:
                        rows.append(
                            {
                                "table_name": table,
                                "expression": (
                                    f"to_tsvector('{config}'::regconfig, ...)"
                                ),
                            }
                        )
            return rows
        if tag == "schema_catalog_embedding":
            catalog = self.table_catalog.get("uc_chunk")
            if "uc_chunk" in self.tables and catalog is not None:
                dims = catalog.get("embedding_dimensions")
                if dims is not None:
                    return [
                        {
                            "table_name": "uc_chunk",
                            "column_name": "embedding",
                            "data_type": f"vector({dims})",
                        }
                    ]
            return []
        if tag == "select_schema_migration":
            migration = self.schema_migrations.get(str(values[0]))
            return [dict(migration)] if migration is not None else []
        if tag == "select_generation":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            return [
                {
                    key: generation[key]
                    for key in (
                        "generation_id",
                        "schema_version",
                        "state",
                        "built_at",
                        "metadata_json",
                        "chunker_version",
                        "tokenizer_id",
                        "document_count",
                        "chunk_count",
                        "session_turn_count",
                        "content_fingerprint",
                        "coverage_fingerprint",
                        "content_coverage_fingerprint",
                        "db_sha256",
                        "hnsw_index_name",
                    )
                }
            ]
        if tag == "select_first_prune_history":
            return [
                {"build_id": build_id}
                for build_id, plan in sorted(self.prune_plans.items())
                if plan.get("first_prune_authorized")
            ]
        if tag == "select_activation":
            return [dict(self.activation)] if self.activation is not None else []
        if tag == "select_prune_plan":
            plan = self.prune_plans.get(str(values[0]))
            return [dict(plan)] if plan is not None else []
        if tag == "select_restore_receipt":
            receipt = self.restore_receipts.get(str(values[0]))
            return [dict(receipt)] if receipt is not None else []
        if tag == "select_generations":
            return [
                {
                    "generation_id": generation["generation_id"],
                    "state": generation["state"],
                    "schema_version": generation["schema_version"],
                }
                for generation in sorted(
                    self.generations.values(), key=lambda item: item["generation_id"]
                )
            ]
        if tag == "select_document":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            uri = str(values[1])
            return [
                self._row_document(row)
                for row in generation["documents"]
                if row["uri"] == uri
            ]
        if tag == "select_documents_by_uris":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            uris = set(values[1])
            return [
                self._row_document(row)
                for row in generation["documents"]
                if row["uri"] in uris
            ]
        if tag == "select_all_documents":
            generation = self._generation(str(values[0]))
            return [
                self._row_document(row)
                for row in sorted(generation["documents"], key=lambda item: item["seq"])
            ]
        if tag == "select_alias_uris":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            _, alias, silo, _silo_again = values
            documents = {row["uri"]: row for row in generation["documents"]}
            uris = sorted(
                {
                    row["doc_uri"]
                    for row in generation["aliases"]
                    if row["alias"] == alias
                    and (
                        silo is None
                        or documents.get(row["doc_uri"], {}).get("silo") == silo
                    )
                }
            )
            return [{"doc_uri": uri} for uri in uris]
        if tag == "identifier_search":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            _, identifier, silo, _silo_again, limit = values
            documents = {row["uri"]: row for row in generation["documents"]}
            matches = [
                row
                for row in generation["identifiers"]
                if row["identifier"] == identifier
                and (
                    silo is None
                    or documents.get(row["doc_uri"], {}).get("silo") == silo
                )
            ]
            matches.sort(key=lambda item: item["seq"])
            seen: list[str] = []
            for row in matches:
                if row["doc_uri"] not in seen:
                    seen.append(row["doc_uri"])
                if len(seen) >= int(limit):
                    break
            return [{"doc_uri": uri} for uri in seen]
        if tag == "lexical_tsv_candidates":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            _, _config, query_text, limit = values
            terms = _tsquery_terms(str(query_text))
            rows = [
                self._row_document(row)
                for row in sorted(generation["documents"], key=lambda item: item["seq"])
                if terms and terms.issubset(_stems(_row_tsv_text(row)))
            ]
            return rows[: int(limit)]
        if tag == "lexical_fallback_candidates":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            _, wanted_terms, limit = values
            wanted = set(wanted_terms)
            rows = [
                self._row_document(row)
                for row in sorted(generation["documents"], key=lambda item: item["seq"])
                if wanted.intersection(_terms(row["term_frequencies"]))
            ]
            return rows[: int(limit)]
        if tag == "chunk_tsv_candidates":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            _, _config, query_text, limit = values
            terms = _tsquery_terms(str(query_text))
            rows = [
                dict(row)
                for row in sorted(generation["chunks"], key=lambda item: item["seq"])
                if terms and terms.issubset(_stems(_row_tsv_text(row)))
            ]
            return rows[: int(limit)]
        if tag == "chunk_fallback_candidates":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            _, wanted_terms, limit = values
            wanted = set(wanted_terms)
            rows = [
                dict(row)
                for row in sorted(generation["chunks"], key=lambda item: item["seq"])
                if wanted.intersection(_terms(row["term_frequencies"]))
            ]
            return rows[: int(limit)]
        if tag == "select_chunks_for_document":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            document_uri = str(values[1])
            rows = [
                dict(row)
                for row in generation["chunks"]
                if row["document_uri"] == document_uri
            ]
            rows.sort(key=lambda item: item["ordinal"])
            return rows
        if tag == "select_all_chunks":
            generation = self._generation(str(values[0]))
            rows = [dict(row) for row in generation["chunks"]]
            rows.sort(key=lambda item: item["seq"])
            return rows
        if tag == "phrase_terms":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            wanted = set(values[1])
            return [
                self._row_document(row)
                for row in sorted(generation["documents"], key=lambda item: item["seq"])
                if wanted.issubset(_terms(row["term_frequencies"]))
            ]
        if tag == "chunk_phrase_terms":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            wanted = set(values[1])
            return [
                dict(row)
                for row in sorted(generation["chunks"], key=lambda item: item["seq"])
                if wanted.issubset(_terms(row["term_frequencies"]))
            ]
        if tag == "corpus_stats":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            docs = generation["documents"]
            count = len(docs)
            avg = (
                sum(int(row["token_count"]) for row in docs) / count
                if count
                else 0.0
            )
            return [
                {"document_count": count, "average_document_length": avg}
            ]
        if tag == "chunk_corpus_stats":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            chunks = generation["chunks"]
            count = len(chunks)
            avg = (
                sum(int(row["token_count"]) for row in chunks) / count
                if count
                else 0.0
            )
            return [
                {"document_count": count, "average_document_length": avg}
            ]
        if tag == "term_stats":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            wanted = set(values[1])
            df: dict[str, int] = {term: 0 for term in wanted}
            cf: dict[str, int] = {term: 0 for term in wanted}
            for row in generation["documents"]:
                frequencies = _terms(row["term_frequencies"])
                for term in wanted:
                    count = frequencies.get(term, 0)
                    if count:
                        df[term] += 1
                        cf[term] += count
            return [
                {"term": term, "df": df[term], "cf": cf[term]}
                for term in sorted(wanted)
            ]
        if tag == "chunk_term_stats":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            wanted = set(values[1])
            df: dict[str, int] = {term: 0 for term in wanted}
            cf: dict[str, int] = {term: 0 for term in wanted}
            for row in generation["chunks"]:
                frequencies = _terms(row["term_frequencies"])
                for term in wanted:
                    count = frequencies.get(term, 0)
                    if count:
                        df[term] += 1
                        cf[term] += count
            return [
                {"term": term, "df": df[term], "cf": cf[term]}
                for term in sorted(wanted)
            ]
        if tag == "select_turns":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            _, silo, session_id, turn_index, _turn_index_again = values
            rows = [
                dict(row)
                for row in generation["turns"]
                if row["silo"] == silo
                and row["session_id"] == session_id
                and (turn_index is None or row["turn_index"] == int(turn_index))
            ]
            rows.sort(key=lambda item: item["turn_index"])
            return rows
        if tag == "select_all_turns":
            generation = self._generation(str(values[0]))
            rows = [dict(row) for row in generation["turns"]]
            rows.sort(key=lambda item: item["seq"])
            return rows
        if tag == "select_conflicts":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            rows = [dict(row) for row in generation["conflicts"]]
            rows.sort(key=lambda item: (item["silo"], item["session_id"]))
            return rows
        if tag == "select_session_states":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            return [dict(row) for row in generation["session_states"]]
        if tag == "select_tombstones":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            return [dict(row) for row in generation["tombstones"]]
        if tag == "validate_counts":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []

            def _tsv_count(rows: list[dict[str, Any]]) -> int:
                return sum(
                    1 for row in rows if row.get("tsv", "<generated>") is not None
                )

            return [
                {
                    "document_count": len(generation["documents"]),
                    "chunk_count": len(generation["chunks"]),
                    "session_turn_count": len(generation["turns"]),
                    "alias_count": len(
                        {row["doc_uri"] for row in generation["aliases"]}
                    ),
                    "fts_document_count": _tsv_count(generation["documents"]),
                    "fts_chunk_count": _tsv_count(generation["chunks"]),
                    "session_fts_count": _tsv_count(generation["turns"]),
                    "generation_document_count": generation["document_count"],
                    "generation_chunk_count": generation["chunk_count"],
                    "generation_turn_count": generation["session_turn_count"],
                }
            ]
        if tag == "validate_foreign_keys":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            doc_uris = {row["uri"] for row in generation["documents"]}
            dangling_aliases = sum(
                1 for row in generation["aliases"] if row["doc_uri"] not in doc_uris
            )
            dangling_identifiers = sum(
                1
                for row in generation["identifiers"]
                if row["doc_uri"] not in doc_uris
            )
            dangling_chunks = sum(
                1
                for row in generation["chunks"]
                if row["document_uri"] not in doc_uris
            )
            session_keys = {
                (row["silo"], row["session_id"]) for row in generation["sessions"]
            }
            dangling_turns = sum(
                1
                for row in generation["turns"]
                if (row["silo"], row["session_id"]) not in session_keys
            )

            def _orphan_rows(rows: Sequence[Mapping[str, Any]]) -> int:
                return sum(
                    1
                    for row in rows
                    if row.get("generation_id") not in self.generations
                )

            return [
                {
                    "dangling_aliases": dangling_aliases,
                    "dangling_identifiers": dangling_identifiers,
                    "dangling_chunks": dangling_chunks,
                    "dangling_turns": dangling_turns,
                    "orphan_document_rows": _orphan_rows(
                        generation["documents"]
                    ),
                    "orphan_document_alias_rows": _orphan_rows(
                        generation["aliases"]
                    ),
                    "orphan_identifier_rows": _orphan_rows(
                        generation["identifiers"]
                    ),
                    "orphan_chunk_rows": _orphan_rows(generation["chunks"]),
                    "orphan_source_state_rows": _orphan_rows(
                        generation["source_states"]
                    ),
                    "orphan_identity_map_rows": _orphan_rows(
                        generation["identity"]
                    ),
                    "orphan_tombstone_rows": _orphan_rows(
                        generation["tombstones"]
                    ),
                    "orphan_session_rows": _orphan_rows(
                        generation["sessions"]
                    ),
                    "orphan_turn_rows": _orphan_rows(generation["turns"]),
                    "orphan_session_conflict_rows": _orphan_rows(
                        generation["conflicts"]
                    ),
                    "orphan_session_state_rows": _orphan_rows(
                        generation["session_states"]
                    ),
                }
            ]
        if tag == "validate_read_query":
            generation = self.generations.get(str(values[0]))
            if generation is None:
                return []
            documents = sorted(
                generation["documents"], key=lambda item: item["seq"]
            )
            title = str(documents[0].get("title", "")) if documents else ""
            terms = _tsquery_terms(title)
            chunk_hits = sum(
                1
                for row in generation["chunks"]
                if terms and terms.issubset(_stems(_row_tsv_text(row)))
            )
            return [
                {
                    "document_count": len(documents),
                    "chunk_hits": chunk_hits,
                }
            ]
        if tag == "vector_candidates":
            generation = self.generations.get(str(values[1]))
            if generation is None:
                return []
            query_vector = _parse_vector(values[0])
            limit = int(values[3])
            if query_vector is None:
                return []
            scored: list[tuple[float, int, str]] = []
            for row in generation["chunks"]:
                stored = _parse_vector(row.get("embedding"))
                if stored is None:
                    continue
                distance = _cosine_distance(query_vector, stored)
                scored.append((distance, int(row["seq"]), str(row["document_uri"])))
            scored.sort(key=lambda item: (item[0], item[1]))
            return [
                {"uri": uri, "distance": distance}
                for distance, _, uri in scored[:limit]
            ]
        if tag == "select_session":
            return []
        raise NotImplementedError(f"unsupported operation: {tag}")

    def fetchone(
        self, sql: str, params: Sequence[Any] = ()
    ) -> Mapping[str, Any] | None:
        rows = self.fetchall(sql, params)
        return rows[0] if rows else None


__all__ = ["MemoryPostgresClient", "REQUIRED_DOCUMENT_COLUMNS"]
