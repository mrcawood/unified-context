"""SQLite schema-v3 reference storage backend.

The backend is deliberately a *realization* of the core storage/retrieval
SPI: it stores normalized records and returns candidate URIs/features, while
core owns lexical scoring, RRF, and reduction policy.  Builds are private
generations; activation lives in :mod:`unified_context_core.storage.activation`.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
from typing import Any, Mapping, Sequence
from urllib.parse import quote

from .._version import (
    BACKEND_CONTRACT_VERSION,
    CORE_VERSION,
    IDENTITY_MAP_VERSION,
    STORAGE_SCHEMA_VERSION,
)
from ..chunking import (
    Chunk,
    ChunkCandidate,
    ChunkingPolicy,
    chunk_document,
    chunk_id as _chunk_id,
    count_tokens as _count_chunk_tokens,
)
from ..connectors.base import (
    DELTA,
    FULL_SNAPSHOT,
    BuildPlan,
    EmptySecretProvider,
    fingerprint_json,
)
from ..errors import AmbiguousAliasError, CoreError, ErrorCode
from ..identity import document_uri, parse_uri, session_uri, turn_uri
from ..models import (
    AuthorityAnnotation,
    Completeness,
    Document,
    EmbedderBinding,
    Identifier,
    IndexMetadata,
    PruneOutcome,
    PrunePlan,
    ReductionDecision,
    ResolvedRevision,
    RetrievalLegState,
    RunCounters,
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
    phrase_offsets,
    tokenize_text,
)
from ..screening import (
    ScreeningSettings,
    call_policy_scan,
    turn_screening_settings,
)
from ..sessions.models import (
    _blocked_by_tombstones,
    filter_session_conflicts,
    filter_session_states,
    filter_session_turns,
)
from .base import (
    ActivationResult,
    BuildReceipt,
    IndexAdmin,
    IndexReader,
    IndexWriter,
    LegacyInventory,
    MigrationReport,
    ValidationReport,
)

SCHEMA_VERSION = STORAGE_SCHEMA_VERSION
SCHEMA_MAJOR = 3
DB_FILENAME = "context_index.db"
MANIFEST_FILENAME = "build-manifest.json"

DDL = """
CREATE TABLE schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL,
    checksum TEXT NOT NULL
);
CREATE TABLE index_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE kb_docs (
    id INTEGER PRIMARY KEY,
    uri TEXT NOT NULL UNIQUE,
    silo TEXT NOT NULL,
    source TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    source_instance TEXT NOT NULL,
    native_id TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    temporal TEXT NOT NULL,
    status TEXT NOT NULL,
    updated_at TEXT,
    observed_at TEXT NOT NULL,
    identifiers TEXT NOT NULL,
    display_path TEXT NOT NULL,
    legacy_aliases TEXT NOT NULL,
    metadata TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    redaction_count INTEGER NOT NULL,
    authority TEXT,
    epistemic TEXT,
    reduction TEXT,
    UNIQUE (silo, source_instance, native_id)
);
CREATE INDEX kb_docs_source_instance ON kb_docs(source_instance);
CREATE INDEX kb_docs_native_id ON kb_docs(native_id);
CREATE TABLE document_aliases (
    alias TEXT NOT NULL,
    doc_uri TEXT NOT NULL,
    alias_kind TEXT NOT NULL
);
CREATE INDEX document_aliases_alias ON document_aliases(alias);
CREATE INDEX document_aliases_doc_uri ON document_aliases(doc_uri);
CREATE TABLE identifiers (
    identifier TEXT NOT NULL,
    doc_uri TEXT NOT NULL,
    kind TEXT NOT NULL,
    normalized_value TEXT,
    UNIQUE (identifier, doc_uri, kind)
);
CREATE INDEX identifiers_lookup ON identifiers(identifier);
CREATE TABLE session_turns (
    id INTEGER PRIMARY KEY,
    uri TEXT NOT NULL UNIQUE,
    session_uri TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    silo TEXT NOT NULL,
    session_id TEXT NOT NULL,
    turn_index INTEGER NOT NULL,
    timestamp TEXT,
    title TEXT NOT NULL,
    prompt TEXT NOT NULL,
    summary TEXT NOT NULL,
    files TEXT NOT NULL,
    artifacts TEXT NOT NULL,
    low_value INTEGER NOT NULL,
    interrupted INTEGER NOT NULL,
    identifiers TEXT NOT NULL,
    legacy_aliases TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    UNIQUE (silo, session_id, turn_index)
);
CREATE INDEX session_turns_session ON session_turns(silo, session_id);
CREATE INDEX session_turns_session_uri ON session_turns(session_uri);
CREATE TABLE session_identifiers (
    identifier TEXT NOT NULL,
    turn_uri TEXT NOT NULL,
    kind TEXT NOT NULL,
    normalized_value TEXT,
    UNIQUE (identifier, turn_uri, kind)
);
CREATE INDEX session_identifiers_lookup ON session_identifiers(identifier);
CREATE TABLE session_source_state (
    silo TEXT NOT NULL,
    session_id TEXT NOT NULL,
    source_instance TEXT NOT NULL,
    producer_id TEXT NOT NULL,
    complete INTEGER NOT NULL,
    turn_count INTEGER NOT NULL,
    content_sha256 TEXT NOT NULL,
    source_revision TEXT,
    observed_at TEXT NOT NULL,
    PRIMARY KEY (silo, session_id, source_instance, producer_id)
);
CREATE TABLE session_conflicts (
    silo TEXT NOT NULL,
    session_id TEXT NOT NULL,
    source_instances TEXT NOT NULL,
    producer_ids TEXT NOT NULL,
    content_sha256_values TEXT NOT NULL,
    reason TEXT NOT NULL,
    detected_at TEXT NOT NULL,
    PRIMARY KEY (silo, session_id, reason)
);
CREATE TABLE source_state (
    source_instance TEXT PRIMARY KEY,
    state_json TEXT NOT NULL
);
CREATE TABLE identity_map (
    uri TEXT PRIMARY KEY,
    parsed_json TEXT NOT NULL
);
CREATE VIRTUAL TABLE context_fts USING fts5(
    title,
    body,
    source,
    content='kb_docs',
    content_rowid='id'
);
CREATE TRIGGER kb_docs_ai AFTER INSERT ON kb_docs BEGIN
    INSERT INTO context_fts(rowid, title, body, source)
    VALUES (new.id, new.title, new.body, new.source);
END;
CREATE TRIGGER kb_docs_ad AFTER DELETE ON kb_docs BEGIN
    INSERT INTO context_fts(context_fts, rowid, title, body, source)
    VALUES ('delete', old.id, old.title, old.body, old.source);
END;
CREATE TRIGGER kb_docs_au AFTER UPDATE ON kb_docs BEGIN
    INSERT INTO context_fts(context_fts, rowid, title, body, source)
    VALUES ('delete', old.id, old.title, old.body, old.source);
    INSERT INTO context_fts(rowid, title, body, source)
    VALUES (new.id, new.title, new.body, new.source);
END;
CREATE VIRTUAL TABLE session_fts USING fts5(
    title,
    prompt,
    summary,
    files,
    content='session_turns',
    content_rowid='id'
);
CREATE TRIGGER session_turns_ai AFTER INSERT ON session_turns BEGIN
    INSERT INTO session_fts(rowid, title, prompt, summary, files)
    VALUES (new.id, new.title, new.prompt, new.summary, new.files);
END;
CREATE TRIGGER session_turns_ad AFTER DELETE ON session_turns BEGIN
    INSERT INTO session_fts(session_fts, rowid, title, prompt, summary, files)
    VALUES ('delete', old.id, old.title, old.prompt, old.summary, old.files);
END;
CREATE TRIGGER session_turns_au AFTER UPDATE ON session_turns BEGIN
    INSERT INTO session_fts(session_fts, rowid, title, prompt, summary, files)
    VALUES ('delete', old.id, old.title, old.prompt, old.summary, old.files);
    INSERT INTO session_fts(rowid, title, prompt, summary, files)
    VALUES (new.id, new.title, new.prompt, new.summary, new.files);
END;
CREATE TABLE uc_chunks (
    id INTEGER PRIMARY KEY,
    chunk_id TEXT NOT NULL UNIQUE,
    document_uri TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    text TEXT NOT NULL,
    heading TEXT NOT NULL,
    token_count INTEGER NOT NULL,
    content_sha256 TEXT NOT NULL,
    UNIQUE (document_uri, ordinal)
);
CREATE INDEX uc_chunks_document ON uc_chunks(document_uri);
CREATE VIRTUAL TABLE chunk_fts USING fts5(
    text,
    heading,
    content='uc_chunks',
    content_rowid='id'
);
CREATE TRIGGER uc_chunks_ai AFTER INSERT ON uc_chunks BEGIN
    INSERT INTO chunk_fts(rowid, text, heading)
    VALUES (new.id, new.text, new.heading);
END;
CREATE TRIGGER uc_chunks_ad AFTER DELETE ON uc_chunks BEGIN
    INSERT INTO chunk_fts(chunk_fts, rowid, text, heading)
    VALUES ('delete', old.id, old.text, old.heading);
END;
CREATE TRIGGER uc_chunks_au AFTER UPDATE ON uc_chunks BEGIN
    INSERT INTO chunk_fts(chunk_fts, rowid, text, heading)
    VALUES ('delete', old.id, old.text, old.heading);
    INSERT INTO chunk_fts(rowid, text, heading)
    VALUES (new.id, new.text, new.heading);
END;
"""

DDL_CHECKSUM = hashlib.sha256(DDL.encode("utf-8")).hexdigest()

_DOCUMENT_COLUMNS = (
    "id, uri, silo, source, source_kind, source_instance, native_id, "
    "schema_version, title, body, temporal, status, updated_at, observed_at, "
    "identifiers, display_path, legacy_aliases, metadata, content_sha256, "
    "redaction_count, authority, epistemic, reduction"
)
_TURN_COLUMNS = (
    "id, uri, session_uri, schema_version, silo, session_id, turn_index, "
    "timestamp, title, prompt, summary, files, artifacts, low_value, "
    "interrupted, identifiers, legacy_aliases, content_sha256"
)
_CHUNK_COLUMNS = (
    "chunk_id, document_uri, ordinal, text, heading, token_count, "
    "content_sha256"
)


def _resolve_chunking_policy(policy: object | None) -> ChunkingPolicy:
    if policy is None:
        return ChunkingPolicy()
    getter = getattr(policy, "chunking_profile", None)
    if callable(getter):
        value = getter()
        if isinstance(value, ChunkingPolicy):
            return value
    return ChunkingPolicy()


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _ensure_private_dir(path: Path) -> Path:
    if path.is_symlink():
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "storage directory must not be a symlink",
            field_name="work_dir",
            reason="STORAGE_PATH_UNSAFE",
        )
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        info = path.lstat()
        if info.st_uid not in {os.getuid(), 0}:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "storage directory has an untrusted owner",
                field_name="work_dir",
                reason="STORAGE_PATH_UNSAFE",
            )
        if info.st_mode & 0o022:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "storage directory must not be group/world writable",
                field_name="work_dir",
                reason="STORAGE_PATH_UNSAFE",
            )
        if stat.S_IMODE(info.st_mode) != 0o700:
            os.chmod(path, 0o700)
    return path


def _secure_file(path: Path) -> None:
    if os.name == "posix":
        os.chmod(path, 0o600)


def _fsync_directory(path: Path) -> None:
    if os.name != "posix":  # pragma: no cover - POSIX-only campaign
        return
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _authority(value: Mapping[str, Any] | None) -> AuthorityAnnotation | None:
    if value is None:
        return None
    return AuthorityAnnotation(
        authority_tier=value.get("authority_tier"),
        epistemic_status=value.get("epistemic_status"),
        warning_code=value.get("warning_code"),
        ranking_weight=value.get("ranking_weight", 1.0),
        presentation_label=value.get("presentation_label"),
    )


def _reduction(value: Mapping[str, Any] | None) -> ReductionDecision | None:
    if value is None:
        return None
    return ReductionDecision(
        index_eligible=value["index_eligible"],
        artifact_class=value["artifact_class"],
        content_class=value["content_class"],
        risk_class=value["risk_class"],
        reasons=tuple(value.get("reasons", ())),
        policy_id=value["policy_id"],
        policy_version=value["policy_version"],
        policy_fingerprint=value["policy_fingerprint"],
    )


def _chunk_from_row(row: sqlite3.Row) -> Chunk:
    return Chunk(
        chunk_id=str(row["chunk_id"]),
        document_uri=str(row["document_uri"]),
        ordinal=int(row["ordinal"]),
        text=str(row["text"]),
        heading=str(row["heading"]),
        token_count=int(row["token_count"]),
        content_sha256=str(row["content_sha256"]),
    )


def _document_from_row(row: sqlite3.Row) -> Document:
    identifiers = tuple(
        Identifier(
            value=str(item["value"]),
            kind=str(item["kind"]),
            normalized_value=(
                str(item["normalized_value"])
                if item.get("normalized_value") is not None
                else None
            ),
        )
        for item in json.loads(row["identifiers"])
    )
    return Document(
        schema_version=row["schema_version"],
        uri=row["uri"],
        silo=row["silo"],
        source_kind=row["source_kind"],
        source_instance=row["source_instance"],
        native_id=row["native_id"],
        title=row["title"],
        body=row["body"],
        temporal=row["temporal"],
        status=row["status"],
        updated_at=row["updated_at"],
        observed_at=row["observed_at"],
        identifiers=identifiers,
        display_path=row["display_path"],
        legacy_aliases=tuple(json.loads(row["legacy_aliases"])),
        metadata=json.loads(row["metadata"]),
        content_sha256=row["content_sha256"],
        redaction_count=int(row["redaction_count"]),
        authority=_authority(
            json.loads(row["authority"]) if row["authority"] else None
        ),
        epistemic=_authority(
            json.loads(row["epistemic"]) if row["epistemic"] else None
        ),
        reduction=_reduction(
            json.loads(row["reduction"]) if row["reduction"] else None
        ),
    )


def _turn_from_row(row: sqlite3.Row) -> Turn:
    identifiers = tuple(
        Identifier(
            value=str(item["value"]),
            kind=str(item["kind"]),
            normalized_value=(
                str(item["normalized_value"])
                if item.get("normalized_value") is not None
                else None
            ),
        )
        for item in json.loads(row["identifiers"])
    )
    return Turn(
        schema_version=row["schema_version"],
        uri=row["uri"],
        session_uri=row["session_uri"],
        silo=row["silo"],
        session_id=row["session_id"],
        turn_index=int(row["turn_index"]),
        timestamp=row["timestamp"],
        title=row["title"],
        prompt=row["prompt"],
        summary=row["summary"],
        files=tuple(json.loads(row["files"])),
        artifacts=tuple(json.loads(row["artifacts"])),
        low_value=bool(row["low_value"]),
        interrupted=bool(row["interrupted"]),
        identifiers=identifiers,
        legacy_aliases=tuple(json.loads(row["legacy_aliases"])),
        content_sha256=row["content_sha256"],
    )


def _completeness(value: Mapping[str, Any]) -> Completeness:
    return Completeness(
        complete=bool(value["complete"]),
        coverage=str(value["coverage"]),
        missing_scopes=tuple(value.get("missing_scopes", ())),
        reason_codes=tuple(value.get("reason_codes", ())),
    )


def _counters(value: Mapping[str, Any]) -> RunCounters:
    return RunCounters(
        scanned=int(value.get("scanned", 0)),
        indexed=int(value.get("indexed", 0)),
        skipped=int(value.get("skipped", 0)),
        removed=int(value.get("removed", 0)),
        embed_errors=int(value.get("embed_errors", 0)),
        pruned=int(value.get("pruned", 0)),
    )


def _prune_outcome(value: Mapping[str, Any]) -> PruneOutcome:
    return PruneOutcome(
        status=str(value["status"]),
        reason_codes=tuple(value.get("reason_codes", ())),
        restore_receipt_id=value.get("restore_receipt_id"),
        restore_receipt_expires_at=value.get("restore_receipt_expires_at"),
        first_prune_authorized=bool(value.get("first_prune_authorized", False)),
    )


def _prune_plan(value: Mapping[str, Any]) -> PrunePlan:
    return PrunePlan(
        build_id=str(value["build_id"]),
        additions=int(value["additions"]),
        updates=int(value["updates"]),
        absence_candidates=int(value["absence_candidates"]),
        absence_candidate_uris=tuple(value.get("absence_candidate_uris", ())),
        explicit_deletions=int(value["explicit_deletions"]),
        explicit_deletion_uris=tuple(value.get("explicit_deletion_uris", ())),
        carry_forward=int(value["carry_forward"]),
        content_fingerprint=str(value["content_fingerprint"]),
        coverage_fingerprint=str(value["coverage_fingerprint"]),
        content_coverage_fingerprint=str(value["content_coverage_fingerprint"]),
        required_store_ids=tuple(value.get("required_store_ids", ())),
        required_realm_ids=tuple(value.get("required_realm_ids", ())),
        first_prune_required=bool(value.get("first_prune_required", False)),
        outcome=_prune_outcome(value.get("outcome", {"status": "NOT_REQUESTED"})),
    )


def _source_state(value: Mapping[str, Any]) -> SourceState:
    revision = value.get("resolved_revision")
    return SourceState(
        source_instance=str(value["source_instance"]),
        connector=str(value["connector"]),
        connector_version=str(value["connector_version"]),
        status=str(value["status"]),
        started_at=str(value["started_at"]),
        completed_at=value.get("completed_at"),
        watermark=value.get("watermark"),
        checkpoint_fingerprint=value.get("checkpoint_fingerprint"),
        record_count=int(value["record_count"]),
        error_codes=tuple(value.get("error_codes", ())),
        refresh_owner=value.get("refresh_owner"),
        expected_refresh_seconds=value.get("expected_refresh_seconds"),
        freshness_deadline=value.get("freshness_deadline"),
        policy_fingerprint=str(value["policy_fingerprint"]),
        resolved_revision=(
            ResolvedRevision(
                vcs=str(revision["vcs"]),
                commit=str(revision["commit"]),
                dirty=bool(revision["dirty"]),
                observed_at=str(revision["observed_at"]),
            )
            if revision is not None
            else None
        ),
        dirty=value.get("dirty"),
        completeness=_completeness(value["completeness"]),
        counters=_counters(value.get("counters", {})),
        prune_outcome=_prune_outcome(
            value.get("prune_outcome", {"status": "NOT_REQUESTED"})
        ),
    )


def _embedder_binding(value: Mapping[str, Any]) -> EmbedderBinding:
    return EmbedderBinding(
        id=str(value["id"]),
        version=str(value["version"]),
        fingerprint=str(value["fingerprint"]),
        dimensions=int(value["dimensions"]),
        normalization=str(value["normalization"]),
    )


def metadata_from_dict(value: Mapping[str, Any]) -> IndexMetadata:
    try:
        return _metadata_from_dict(value)
    except (AttributeError, IndexError) as exc:
        raise ValueError("index metadata is structurally invalid") from exc


def _metadata_from_dict(value: Mapping[str, Any]) -> IndexMetadata:
    legs = value["retrieval_legs"]
    return IndexMetadata(
        index_build_id=str(value["index_build_id"]),
        built_at=str(value["built_at"]),
        core_version=str(value["core_version"]),
        contract_version=str(value["contract_version"]),
        storage_schema_version=str(value["storage_schema_version"]),
        backend_id=str(value["backend_id"]),
        config_fingerprint=str(value["config_fingerprint"]),
        policy_fingerprint=str(value["policy_fingerprint"]),
        source_states=tuple(
            _source_state(item) for item in value.get("source_states", ())
        ),
        document_count=int(value["document_count"]),
        session_turn_count=int(value["session_turn_count"]),
        redaction_count=int(value["redaction_count"]),
        identity_map_version=str(value["identity_map_version"]),
        retrieval_legs=RetrievalLegState(
            required=tuple(legs.get("required", ("lexical",))),
            optional=tuple(legs.get("optional", ())),
            configured=tuple(legs.get("configured", ("lexical",))),
        ),
        reduction_policy_fingerprint=value.get("reduction_policy_fingerprint"),
        embedder_bindings=tuple(
            _embedder_binding(item) for item in value.get("embedder_bindings", ())
        ),
        build_modes=dict(value.get("build_modes", {})),
        prune_plan=_prune_plan(value["prune_plan"]),
        content_fingerprint=str(value["content_fingerprint"]),
        coverage_fingerprint=str(value["coverage_fingerprint"]),
        content_coverage_fingerprint=str(
            value["content_coverage_fingerprint"]
        ),
        publishable=value["publishable"],
        degraded=value["degraded"],
        warnings=tuple(value["warnings"]),
        source_requirements=dict(value["source_requirements"]),
        source_completeness={
            str(source_id): _completeness(item)
            for source_id, item in value["source_completeness"].items()
        },
        chunk_count=int(value.get("chunk_count", 0)),
        chunker_version=str(value.get("chunker_version", "chunker-v1")),
        tokenizer_id=str(value.get("tokenizer_id", "core-lexemes-v1")),
    )


def _index_metadata_values(metadata: IndexMetadata) -> dict[str, str]:
    return {
        "schema_version": SCHEMA_VERSION,
        "index_build_id": metadata.index_build_id,
        "built_at": metadata.built_at,
        "core_version": metadata.core_version,
        "contract_version": metadata.contract_version,
        "backend_id": metadata.backend_id,
        "config_fingerprint": metadata.config_fingerprint,
        "policy_fingerprint": metadata.policy_fingerprint,
        "document_count": str(metadata.document_count),
        "session_turn_count": str(metadata.session_turn_count),
        "chunk_count": str(metadata.chunk_count),
        "chunker_version": metadata.chunker_version,
        "tokenizer_id": metadata.tokenizer_id,
        "redaction_count": str(metadata.redaction_count),
        "identity_map_version": metadata.identity_map_version,
        "retrieval_legs": _json(metadata.retrieval_legs.to_dict()),
        "reduction_policy_fingerprint": metadata.reduction_policy_fingerprint or "",
        "embedder_bindings": _json(
            [binding.to_dict() for binding in metadata.embedder_bindings]
        ),
        "build_modes": _json(dict(metadata.build_modes)),
        "prune_plan": _json(metadata.prune_plan.to_dict()),
        "content_fingerprint": metadata.content_fingerprint,
        "coverage_fingerprint": metadata.coverage_fingerprint,
        "content_coverage_fingerprint": metadata.content_coverage_fingerprint,
        "metadata_json": _json(metadata.to_dict()),
        "backend_contract_version": BACKEND_CONTRACT_VERSION,
        "storage_schema_version": metadata.storage_schema_version,
    }


def _connect_read_only(path: Path) -> sqlite3.Connection:
    if not path.exists():
        raise CoreError(
            ErrorCode.INDEX_UNAVAILABLE,
            "index does not exist",
            field_name="index",
            reason="INDEX_UNAVAILABLE",
        )
    # ``mode=ro`` never creates a database.  Generations use a rollback
    # journal (not WAL), so read-only opens create no sidecar files.
    uri = f"file:{quote(path.resolve().as_posix(), safe='/')}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    connection.execute("PRAGMA busy_timeout=5000")
    return connection


_REQUIRED_TABLES = frozenset(
    {
        "schema_migrations",
        "index_meta",
        "kb_docs",
        "context_fts",
        "document_aliases",
        "identifiers",
        "session_turns",
        "session_fts",
        "session_identifiers",
        "session_source_state",
        "session_conflicts",
        "source_state",
        "identity_map",
        "uc_chunks",
        "chunk_fts",
    }
)


def _schema_version(connection: sqlite3.Connection) -> str | None:
    try:
        row = connection.execute(
            "SELECT value FROM index_meta WHERE key='schema_version'"
        ).fetchone()
    except sqlite3.ProgrammingError:
        # Cross-thread/closed-connection misuse is a caller bug, not an
        # unsupported index schema.  Never mask it as INDEX_SCHEMA_UNSUPPORTED.
        raise
    except sqlite3.OperationalError as exc:
        # Only a genuinely missing schema table maps to "no schema version".
        if "no such table" in str(exc).lower():
            return None
        raise
    except sqlite3.DatabaseError:
        return None
    return str(row[0]) if row else None


class SQLiteIndexWriter:
    """Build a private v3 generation from normalized connector output."""

    def __init__(self, *, policy: object = None) -> None:
        self.policy = policy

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
        destination = Path(destination)
        if destination.suffix == ".db":
            generation_dir = destination.parent
            db_path = destination
        else:
            generation_dir = destination
            db_path = destination / DB_FILENAME
        if generation_dir.exists() and any(generation_dir.iterdir()):
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "generation destination is not empty",
                field_name="generation_dir",
                reason="GENERATION_EXISTS",
            )
        _ensure_private_dir(generation_dir)
        if dict(metadata.build_modes) != dict(plan.source_modes):
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "metadata build_modes must equal the complete BuildPlan map",
                field_name="build_modes",
                reason="BUILD_MODE_MISMATCH",
            )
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
        chunking_policy = _resolve_chunking_policy(self.policy)
        if chunks is None:
            generated_chunks: list[Chunk] = []
            for document in eligible_documents:
                generated_chunks.extend(
                    chunk_document(document, policy=self.policy)
                )
            chunk_records = tuple(generated_chunks)
        else:
            chunk_records = tuple(chunks)
            eligible_uris = {document.uri for document in eligible_documents}
            documents_with_chunks: set[str] = set()
            exempt_short_documents: set[str] = set()
            for document in eligible_documents:
                generated = chunk_document(document, policy=self.policy)
                if generated:
                    documents_with_chunks.add(document.uri)
                if not generated or any(
                    generated_chunk.token_count < chunking_policy.min_tokens
                    for generated_chunk in generated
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
                expected_chunk_id = _chunk_id(chunk.document_uri, chunk.ordinal)
                if chunk.chunk_id != expected_chunk_id:
                    raise CoreError(
                        ErrorCode.POLICY_VIOLATION,
                        "chunk_id must match document_uri and ordinal",
                        field_name="chunks",
                        reason="CHUNK_INPUT_INVALID",
                    )
                if (
                    chunk.content_sha256
                    != hashlib.sha256(chunk.text.encode()).hexdigest()
                ):
                    raise CoreError(
                        ErrorCode.POLICY_VIOLATION,
                        "chunk content_sha256 does not match text",
                        field_name="chunks",
                        reason="CHUNK_INPUT_INVALID",
                    )
                if chunk.token_count != _count_chunk_tokens(
                    chunk.text,
                    tokenizer_id=chunking_policy.tokenizer_id,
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
                if chunk.chunk_id in seen_chunk_ids or chunk.ordinal in ordinals_by_document.get(
                    chunk.document_uri, []
                ):
                    raise CoreError(
                        ErrorCode.POLICY_VIOLATION,
                        "duplicate chunk identity or ordinal",
                        field_name="chunks",
                        reason="CHUNK_IDENTITY_DUPLICATE",
                    )
                seen_chunk_ids.add(chunk.chunk_id)
                ordinals_by_document.setdefault(chunk.document_uri, []).append(
                    chunk.ordinal
                )
            for ordinals in ordinals_by_document.values():
                if sorted(ordinals) != list(range(len(ordinals))):
                    raise CoreError(
                        ErrorCode.POLICY_VIOLATION,
                        "chunk ordinals must be contiguous from zero",
                        field_name="chunks",
                        reason="CHUNK_INPUT_INVALID",
                    )
            missing_documents = sorted(
                uri
                for uri in documents_with_chunks
                if uri not in ordinals_by_document
            )
            if missing_documents:
                raise CoreError(
                    ErrorCode.POLICY_VIOLATION,
                    "explicit chunks must cover every eligible document",
                    field_name="chunks",
                    reason="CHUNK_INPUT_INVALID",
                )
        metadata = replace(
            metadata,
            document_count=len(eligible_documents),
            session_turn_count=len(eligible_turns),
            chunk_count=len(chunk_records),
            chunker_version=chunking_policy.chunker_version,
            tokenizer_id=chunking_policy.tokenizer_id,
            redaction_count=sum(
                document.redaction_count for document in eligible_documents
            ),
        )
        connection = sqlite3.connect(db_path)
        try:
            _secure_file(db_path)
            connection.execute("PRAGMA journal_mode=DELETE")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("PRAGMA foreign_keys=ON")
            connection.executescript(DDL)
            connection.execute(
                "INSERT INTO schema_migrations(version, applied_at, checksum) "
                "VALUES (?, ?, ?)",
                (SCHEMA_VERSION, metadata.built_at, DDL_CHECKSUM),
            )
            for key, value in _index_metadata_values(metadata).items():
                connection.execute(
                    "INSERT INTO index_meta(key, value) VALUES (?, ?)",
                    (key, value),
                )
            for state in metadata.source_states:
                connection.execute(
                    "INSERT INTO source_state(source_instance, state_json) "
                    "VALUES (?, ?)",
                    (state.source_instance, _json(state.to_dict())),
                )
            for document in eligible_documents:
                self._insert_document(connection, document)
            for turn in eligible_turns:
                self._insert_turn(connection, turn)
            for chunk in chunk_records:
                self._insert_chunk(connection, chunk)
            for session_state in getattr(plan, "session_states", ()):
                connection.execute(
                    "INSERT INTO session_source_state(silo, session_id, "
                    "source_instance, producer_id, complete, turn_count, "
                    "content_sha256, source_revision, observed_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        session_state.silo,
                        session_state.session_id,
                        session_state.source_instance,
                        session_state.producer_id,
                        1 if session_state.complete else 0,
                        session_state.turn_count,
                        session_state.content_sha256,
                        session_state.source_revision,
                        session_state.observed_at,
                    ),
                )
            for conflict in getattr(plan, "session_conflicts", ()):
                connection.execute(
                    "INSERT INTO session_conflicts(silo, session_id, "
                    "source_instances, producer_ids, content_sha256_values, "
                    "reason, detected_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        conflict.silo,
                        conflict.session_id,
                        _json(list(conflict.source_instances)),
                        _json(list(conflict.producer_ids)),
                        _json(list(conflict.content_sha256_values)),
                        conflict.reason,
                        conflict.detected_at,
                    ),
                )
            connection.commit()
            self._post_build_checks(
                connection, eligible_documents, eligible_turns, chunk_records, plan
            )
        except Exception:
            connection.close()
            try:
                if db_path.exists():
                    db_path.unlink()
            finally:
                pass
            raise
        else:
            connection.close()
        if os.name == "posix":
            os.chmod(db_path, 0o400)
        else:  # pragma: no cover - non-POSIX development hosts
            _secure_file(db_path)
        for suffix in ("-wal", "-shm"):
            sidecar = db_path.with_name(db_path.name + suffix)
            if sidecar.exists():
                sidecar.unlink()
        _fsync_directory(generation_dir)
        db_hash = file_sha256(db_path)
        manifest = {
            "build_id": metadata.index_build_id,
            "schema_version": SCHEMA_VERSION,
            "backend_id": metadata.backend_id,
            "core_version": metadata.core_version,
            "contract_version": metadata.contract_version,
            "config_fingerprint": metadata.config_fingerprint,
            "policy_fingerprint": metadata.policy_fingerprint,
            "built_at": metadata.built_at,
            "build_modes": dict(metadata.build_modes),
            "source_modes": dict(metadata.build_modes),
            "document_count": metadata.document_count,
            "session_turn_count": metadata.session_turn_count,
            "chunk_count": metadata.chunk_count,
            "chunker_version": metadata.chunker_version,
            "tokenizer_id": metadata.tokenizer_id,
            "redaction_count": metadata.redaction_count,
            "additions": plan.additions,
            "updates": plan.updates,
            "absence_candidates": plan.absence_candidates,
            "explicit_deletions": plan.explicit_deletions,
            "carry_forward": plan.carry_forward,
            "content_fingerprint": metadata.content_fingerprint,
            "coverage_fingerprint": metadata.coverage_fingerprint,
            "content_coverage_fingerprint": (
                metadata.content_coverage_fingerprint
            ),
            "embedder_bindings": [
                binding.to_dict() for binding in metadata.embedder_bindings
            ],
            "prune_plan": metadata.prune_plan.to_dict(),
            "publishable": metadata.publishable,
            "degraded": metadata.degraded,
            "warnings": list(metadata.warnings),
            "source_requirements": dict(metadata.source_requirements),
            "source_completeness": {
                source_id: completeness.to_dict()
                for source_id, completeness in metadata.source_completeness.items()
            },
            "db_sha256": db_hash,
            "artifact_sha256": _sha256_bytes(
                _json(metadata.to_dict()).encode("utf-8")
            ),
        }
        manifest_path = generation_dir / MANIFEST_FILENAME
        manifest_path.write_text(
            json.dumps(manifest, sort_keys=True, indent=2, allow_nan=False) + "\n"
        )
        _secure_file(manifest_path)
        _fsync_directory(generation_dir)
        return BuildReceipt(
            build_id=metadata.index_build_id,
            generation_dir=str(generation_dir),
            index_path=str(db_path),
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
            degraded=bool(getattr(plan, "degraded", False)),
            warnings=tuple(plan.warnings),
            source_requirements=dict(
                getattr(plan, "source_requirements", {})
            ),
            source_completeness={
                state.source_instance: state.completeness
                for state in metadata.source_states
            },
        )

    def _insert_document(
        self, connection: sqlite3.Connection, document: Document
    ) -> None:
        identifiers_payload = [item.to_dict() for item in document.identifiers]
        connection.execute(
            f"INSERT INTO kb_docs({_DOCUMENT_COLUMNS}) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, ?, ?)",
            (
                None,
                document.uri,
                document.silo,
                document.source_kind,
                document.source_kind,
                document.source_instance,
                document.native_id,
                document.schema_version,
                document.title,
                document.body,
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
            ),
        )
        alias_values: list[tuple[str, str]] = []
        for alias in document.legacy_aliases:
            alias_values.append((alias, "legacy_alias"))
        collection_aliases = document.metadata.get("collection_aliases", ())
        if isinstance(collection_aliases, (list, tuple)):
            for alias in collection_aliases:
                if isinstance(alias, str):
                    alias_values.append((alias, "collection_alias"))
        for alias, kind in alias_values:
            connection.execute(
                "INSERT INTO document_aliases(alias, doc_uri, alias_kind) "
                "VALUES (?, ?, ?)",
                (alias, document.uri, kind),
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
            connection.execute(
                "INSERT OR IGNORE INTO identifiers(identifier, doc_uri, kind, "
                "normalized_value) VALUES (?, ?, ?, ?)",
                (identifier, document.uri, kind, normalized),
            )
        parsed = parse_uri(document.uri)
        connection.execute(
            "INSERT OR REPLACE INTO identity_map(uri, parsed_json) VALUES (?, ?)",
            (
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

    def _insert_turn(self, connection: sqlite3.Connection, turn: Turn) -> None:
        connection.execute(
            f"INSERT INTO session_turns({_TURN_COLUMNS}) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                None,
                turn.uri,
                turn.session_uri,
                turn.schema_version,
                turn.silo,
                turn.session_id,
                turn.turn_index,
                turn.timestamp,
                turn.title,
                turn.prompt,
                turn.summary,
                _json(list(turn.files)),
                _json(list(turn.artifacts)),
                1 if turn.low_value else 0,
                1 if turn.interrupted else 0,
                _json([item.to_dict() for item in turn.identifiers]),
                _json(list(turn.legacy_aliases)),
                turn.content_sha256,
            ),
        )
        for identifier in turn.identifiers:
            connection.execute(
                "INSERT OR IGNORE INTO session_identifiers(identifier, turn_uri, "
                "kind, normalized_value) VALUES (?, ?, ?, ?)",
                (
                    identifier.value,
                    turn.uri,
                    identifier.kind,
                    identifier.normalized_value,
                ),
            )
        for alias in turn.legacy_aliases:
            connection.execute(
                "INSERT OR IGNORE INTO session_identifiers(identifier, turn_uri, "
                "kind, normalized_value) VALUES (?, ?, ?, ?)",
                (alias, turn.uri, "legacy_alias", None),
            )
        parsed = parse_uri(turn.uri)
        parsed_payload: dict[str, object] = {
            "kind": type(parsed).__name__,
            "silo": parsed.silo,
            "session_id": parsed.session_id,
            "turn_index": parsed.turn_index,
        }
        if parsed.turn_id is not None:
            parsed_payload["turn_id"] = parsed.turn_id
        connection.execute(
            "INSERT OR REPLACE INTO identity_map(uri, parsed_json) VALUES (?, ?)",
            (
                turn.uri,
                _json(parsed_payload),
            ),
        )

    def _insert_chunk(
        self, connection: sqlite3.Connection, chunk: Chunk
    ) -> None:
        connection.execute(
            "INSERT INTO uc_chunks(chunk_id, document_uri, ordinal, text, "
            "heading, token_count, content_sha256) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                chunk.chunk_id,
                chunk.document_uri,
                chunk.ordinal,
                chunk.text,
                chunk.heading,
                chunk.token_count,
                chunk.content_sha256,
            ),
        )

    def _post_build_checks(
        self,
        connection: sqlite3.Connection,
        documents: Sequence[Document],
        turns: Sequence[Turn],
        chunks: Sequence[Chunk],
        plan: BuildPlan | None = None,
    ) -> None:
        quick = connection.execute("PRAGMA quick_check").fetchone()
        if quick is None or str(quick[0]).lower() != "ok":
            raise CoreError(
                ErrorCode.INDEX_CORRUPT,
                "new generation failed quick_check",
                field_name="index",
                reason="INTEGRITY_CHECK_FAILED",
            )
        if connection.execute("PRAGMA foreign_key_check").fetchall():
            raise CoreError(
                ErrorCode.INDEX_CORRUPT,
                "new generation failed foreign_key_check",
                field_name="index",
                reason="FOREIGN_KEY_CHECK_FAILED",
            )
        document_count = int(
            connection.execute("SELECT count(*) FROM kb_docs").fetchone()[0]
        )
        fts_count = int(
            connection.execute("SELECT count(*) FROM context_fts").fetchone()[0]
        )
        turn_count = int(
            connection.execute("SELECT count(*) FROM session_turns").fetchone()[0]
        )
        session_fts_count = int(
            connection.execute("SELECT count(*) FROM session_fts").fetchone()[0]
        )
        chunk_count = int(
            connection.execute("SELECT count(*) FROM uc_chunks").fetchone()[0]
        )
        chunk_fts_count = int(
            connection.execute("SELECT count(*) FROM chunk_fts").fetchone()[0]
        )
        if (chunk_count, chunk_fts_count) != (len(chunks), len(chunks)):
            raise CoreError(
                ErrorCode.INDEX_CORRUPT,
                "chunk/FTS counts disagree",
                field_name="index",
                reason="CHUNK_FTS_COUNT_MISMATCH",
            )
        if (document_count, fts_count) != (len(documents), len(documents)):
            raise CoreError(
                ErrorCode.INDEX_CORRUPT,
                "document/FTS counts disagree",
                field_name="index",
                reason="FTS_COUNT_MISMATCH",
            )
        if (turn_count, session_fts_count) != (len(turns), len(turns)):
            raise CoreError(
                ErrorCode.INDEX_CORRUPT,
                "session/FTS counts disagree",
                field_name="index",
                reason="SESSION_FTS_COUNT_MISMATCH",
            )
        scan = getattr(self.policy, "scan", None)
        if callable(scan):
            secrets = EmptySecretProvider()
            source_screening = dict(
                getattr(plan, "source_screening", {}) or {}
            )
            turn_screening = dict(getattr(plan, "turn_screening", {}) or {})
            if turns and not turn_screening:
                turn_screening = turn_screening_settings(
                    turns,
                    tuple(getattr(plan, "session_states", ()) or ()),
                    source_screening,
                )
            for document in documents:
                settings = source_screening.get(
                    document.source_instance, ScreeningSettings()
                )
                if call_policy_scan(scan, document.to_dict(), secrets, settings):
                    raise CoreError(
                        ErrorCode.POLICY_VIOLATION,
                        "new generation failed the post-build leak scan",
                        field_name="index",
                        reason="POLICY_LEAK_DETECTED",
                    )
            for turn in turns:
                settings = turn_screening.get(
                    turn.uri, ScreeningSettings()
                )
                if call_policy_scan(scan, turn.to_dict(), secrets, settings):
                    raise CoreError(
                        ErrorCode.POLICY_VIOLATION,
                        "new generation failed the post-build leak scan",
                        field_name="index",
                        reason="POLICY_LEAK_DETECTED",
                    )


@dataclass(frozen=True)
class _TokenIndex:
    tokens: dict[str, tuple[str, ...]]
    postings: dict[str, tuple[str, ...]]
    uri_index: dict[str, int]
    document_count: int
    average_document_length: float
    document_frequency: dict[str, int]
    collection_frequency: dict[str, int]
    term_frequencies: dict[str, tuple[TermFrequency, ...]]


_TOKEN_CACHE: OrderedDict[tuple[object, ...], _TokenIndex] = OrderedDict()
_TOKEN_CACHE_MAX_ENTRIES = 2
_TOKEN_CACHE_LOCK = threading.RLock()


def _token_cache_key(reader: "SQLiteIndexReader") -> tuple[object, ...] | None:
    """Return a generation/policy/file-identity-bound key for the cache."""
    try:
        metadata = reader.metadata()
        describe = getattr(reader.policy, "describe", None)
        descriptor = describe() if callable(describe) else None
        policy_fingerprint = str(getattr(descriptor, "fingerprint", ""))
        return (
            str(reader.path),
            metadata.index_build_id,
            metadata.content_fingerprint,
            policy_fingerprint,
            getattr(reader, "_connection_identity", None),
        )
    except Exception:
        return None


def _build_token_index(tokens_by_uri: dict[str, tuple[str, ...]]) -> _TokenIndex:
    postings: dict[str, list[str]] = {}
    document_frequency: dict[str, int] = {}
    collection_frequency: dict[str, int] = {}
    term_frequencies: dict[str, tuple[TermFrequency, ...]] = {}
    total_length = 0
    for uri, tokens in tokens_by_uri.items():
        total_length += len(tokens)
        counts: dict[str, int] = {}
        for token in tokens:
            counts[token] = counts.get(token, 0) + 1
        term_frequencies[uri] = tuple(
            TermFrequency(term=term, frequency=counts[term])
            for term in sorted(counts)
        )
        for term, count in counts.items():
            document_frequency[term] = document_frequency.get(term, 0) + 1
            collection_frequency[term] = collection_frequency.get(term, 0) + count
            postings.setdefault(term, []).append(uri)
    document_count = len(tokens_by_uri)
    average = (total_length / document_count) if document_count else 0.0
    return _TokenIndex(
        tokens=tokens_by_uri,
        postings={term: tuple(uris) for term, uris in postings.items()},
        uri_index={uri: index for index, uri in enumerate(tokens_by_uri)},
        document_count=document_count,
        average_document_length=average,
        document_frequency=document_frequency,
        collection_frequency=collection_frequency,
        term_frequencies=term_frequencies,
    )


class _LazyDocuments:
    def __init__(self, reader: "SQLiteIndexReader") -> None:
        self.reader = reader
        self._index: _TokenIndex | None = None

    def token_index(self) -> _TokenIndex:
        if self._index is None:
            cache_key = _token_cache_key(self.reader)
            if cache_key is not None:
                with _TOKEN_CACHE_LOCK:
                    cached = _TOKEN_CACHE.get(cache_key)
                    if cached is not None:
                        _TOKEN_CACHE.move_to_end(cache_key)
                        self._index = cached
                        return self._index
            tokenize = getattr(self.reader.policy, "tokenize", None)
            tokens_by_uri: dict[str, tuple[str, ...]] = {}
            for document in self.reader.all_documents():
                text = f"{document.title}\n{document.body}"
                tokens_by_uri[document.uri] = (
                    tuple(tokenize(text))
                    if callable(tokenize)
                    else tokenize_text(text)
                )
            self._index = _build_token_index(tokens_by_uri)
            if cache_key is not None:
                with _TOKEN_CACHE_LOCK:
                    _TOKEN_CACHE[cache_key] = self._index
                    _TOKEN_CACHE.move_to_end(cache_key)
                    while len(_TOKEN_CACHE) > _TOKEN_CACHE_MAX_ENTRIES:
                        _TOKEN_CACHE.popitem(last=False)
        return self._index

    def tokens(self) -> dict[str, tuple[str, ...]]:
        return self.token_index().tokens


class SQLiteIndexReader:
    """Read-only generation reader; constructing/querying creates no files."""

    def __init__(
        self,
        path: str | Path,
        *,
        policy: object = None,
        lazy: bool = False,
        silo: str | None = None,
        tombstones: object = None,
    ) -> None:
        self.path = Path(path)
        self.policy = policy
        self.silo = silo
        self.tombstones = tombstones
        self._connection: sqlite3.Connection | None = None
        self._connection_identity: tuple[int, int, int, int] | None = None
        self._metadata: IndexMetadata | None = None
        self._documents: tuple[Document, ...] | None = None
        self._chunks: tuple[Chunk, ...] | None = None
        self._chunk_tokens_by_id: dict[str, tuple[str, ...]] | None = None
        self._chunk_token_index: _TokenIndex | None = None
        self._resolved_silo: str | None = silo
        self._silo_resolved = silo is not None
        self._lazy_documents = _LazyDocuments(self)
        if not lazy:
            self._connect()

    def _current_file_identity(self) -> tuple[int, int, int, int] | None:
        try:
            info = os.stat(self.path)
        except OSError:
            return None
        return (
            int(info.st_dev),
            int(info.st_ino),
            int(info.st_mtime_ns),
            int(info.st_size),
        )

    def _invalidate(self) -> None:
        if self._connection is not None:
            try:
                self._connection.close()
            except Exception:
                pass
            self._connection = None
        self._connection_identity = None
        self._metadata = None
        self._documents = None
        self._chunks = None
        self._chunk_tokens_by_id = None
        self._chunk_token_index = None
        self._resolved_silo = self.silo
        self._silo_resolved = self.silo is not None
        self._lazy_documents = _LazyDocuments(self)

    def _connect(self) -> sqlite3.Connection:
        if self._connection is not None:
            current = self._current_file_identity()
            if current == self._connection_identity and current is not None:
                return self._connection
            # The active generation was replaced/removed underneath this
            # long-lived reader: drop the old connection and every
            # generation-derived cache before reopening.
            self._invalidate()
        self._connection = _connect_read_only(self.path)
        self._connection_identity = self._current_file_identity()
        return self._connection

    def _ensure_current(self) -> None:
        if self._connection is not None:
            self._connect()

    def close(self) -> None:
        self._invalidate()

    def __enter__(self) -> "SQLiteIndexReader":
        self._connect()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _require_v3(self) -> sqlite3.Connection:
        connection = self._connect()
        version = _schema_version(connection)
        if version != SCHEMA_VERSION:
            raise CoreError(
                ErrorCode.INDEX_SCHEMA_UNSUPPORTED,
                "index schema version is not supported",
                field_name="index",
                reason="INDEX_SCHEMA_UNSUPPORTED",
            )
        present = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
            ).fetchall()
        }
        if not _REQUIRED_TABLES <= present:
            raise CoreError(
                ErrorCode.INDEX_CORRUPT,
                "index schema is missing required tables",
                field_name="index",
                reason="INDEX_CORRUPT",
            )
        return connection

    def all_documents(self) -> tuple[Document, ...]:
        self._ensure_current()
        if self._documents is None:
            connection = self._require_v3()
            rows = connection.execute(
                f"SELECT {_DOCUMENT_COLUMNS} FROM kb_docs ORDER BY id"
            ).fetchall()
            self._documents = tuple(_document_from_row(row) for row in rows)
        return self._documents

    def all_chunks(self) -> tuple[Chunk, ...]:
        self._ensure_current()
        if self._chunks is None:
            connection = self._require_v3()
            rows = connection.execute(
                f"SELECT {_CHUNK_COLUMNS} FROM uc_chunks ORDER BY id"
            ).fetchall()
            self._chunks = tuple(_chunk_from_row(row) for row in rows)
        return self._chunks

    def chunks_for_document(self, document_uri: str) -> tuple[Chunk, ...]:
        if not isinstance(document_uri, str) or not document_uri:
            return ()
        connection = self._require_v3()
        rows = connection.execute(
            f"SELECT {_CHUNK_COLUMNS} FROM uc_chunks "
            "WHERE document_uri = ? ORDER BY ordinal",
            (document_uri,),
        ).fetchall()
        return tuple(_chunk_from_row(row) for row in rows)

    def _chunk_fts_candidate_ids(
        self, query_terms: set[str], limit: int
    ) -> list[str]:
        if not query_terms:
            return []
        fts_query = " OR ".join(
            f'"{term.replace(chr(34), chr(34) * 2)}"'
            for term in sorted(query_terms)
        )
        try:
            connection = self._require_v3()
            rows = connection.execute(
                "SELECT uc_chunks.chunk_id FROM uc_chunks "
                "JOIN chunk_fts ON uc_chunks.id = chunk_fts.rowid "
                "WHERE chunk_fts MATCH ? "
                "ORDER BY bm25(chunk_fts), uc_chunks.id LIMIT ?",
                (fts_query, limit),
            ).fetchall()
        except sqlite3.Error as exc:
            raise CoreError(
                ErrorCode.INDEX_CORRUPT,
                "chunk FTS query failed",
                field_name="index",
                reason="INDEX_CORRUPT",
            ) from exc
        return [str(row[0]) for row in rows]

    def _chunk_token_data(self) -> tuple[_TokenIndex, dict[str, tuple[str, ...]]]:
        if self._chunk_token_index is None or self._chunk_tokens_by_id is None:
            chunks = self.all_chunks()
            tokenize = getattr(self.policy, "tokenize", None)
            tokens_by_id = {
                chunk.chunk_id: (
                    tuple(tokenize(chunk.text))
                    if callable(tokenize)
                    else tokenize_text(chunk.text)
                )
                for chunk in chunks
            }
            self._chunk_tokens_by_id = tokens_by_id
            self._chunk_token_index = _build_token_index(tokens_by_id)
        return self._chunk_token_index, self._chunk_tokens_by_id

    def chunk_candidates(
        self, query: object, limit: int
    ) -> tuple[ChunkCandidate, ...]:
        from ..retrieval.lexical import scorer_for

        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("chunk limit must be a positive integer")
        self._require_v3()
        query_terms = set(getattr(query, "term_values", ()) or ())
        if not query_terms:
            return ()
        chunks = self.all_chunks()
        if not chunks:
            return ()
        by_id = {chunk.chunk_id: chunk for chunk in chunks}
        token_index, _tokens_by_id = self._chunk_token_data()
        unique_terms = tuple(sorted(query_terms))
        stats = CorpusStatistics(
            document_count=token_index.document_count,
            average_document_length=token_index.average_document_length,
            document_frequency=tuple(
                TermFrequency(
                    term=term,
                    frequency=token_index.document_frequency.get(term, 0),
                )
                for term in unique_terms
            ),
            collection_frequency=tuple(
                TermFrequency(
                    term=term,
                    frequency=token_index.collection_frequency.get(term, 0),
                )
                for term in unique_terms
            ),
        )
        all_ids: set[str] = set()
        for term in query_terms:
            all_ids.update(token_index.postings.get(term, ()))
        valid_ids = set(token_index.uri_index)
        all_ids &= valid_ids
        candidate_ids = [
            chunk_id_value
            for chunk_id_value in self._chunk_fts_candidate_ids(
                query_terms, limit
            )
            if chunk_id_value in valid_ids
        ]
        if len(candidate_ids) < limit:
            seen = set(candidate_ids)
            for chunk_id_value in sorted(
                all_ids, key=token_index.uri_index.__getitem__
            ):
                if chunk_id_value in seen:
                    continue
                candidate_ids.append(chunk_id_value)
                if len(candidate_ids) >= limit:
                    break
        candidate_ids.sort(key=token_index.uri_index.__getitem__)
        lexical_candidates: list[LexicalCandidate] = []
        for chunk_id_value in candidate_ids:
            tokens = token_index.tokens.get(chunk_id_value)
            if tokens is None:
                continue
            lexical_candidates.append(
                LexicalCandidate(
                    uri=chunk_id_value,
                    features=LexicalFeatures(
                        term_frequencies=token_index.term_frequencies[
                            chunk_id_value
                        ],
                        document_length=len(tokens),
                        phrase_offsets=phrase_offsets(
                            tokens, getattr(query, "phrases", ())
                        ),
                        corpus_statistics=stats,
                    ),
                )
            )
            if len(lexical_candidates) >= limit:
                break
        lexical_profile = None
        profile_getter = getattr(self.policy, "lexical_profile", None)
        if callable(profile_getter):
            lexical_profile = profile_getter()
        scorer_id = getattr(
            lexical_profile, "scorer_id", "portable-bm25-v1"
        )
        ordered_ids = scorer_for(scorer_id).score(
            query, tuple(lexical_candidates), lexical_profile
        )
        features_by_id = {
            candidate.uri: candidate.features
            for candidate in lexical_candidates
        }
        result: list[ChunkCandidate] = []
        for chunk_id_value in ordered_ids:
            chunk = by_id.get(chunk_id_value)
            if chunk is None:
                continue
            result.append(
                ChunkCandidate(
                    chunk_id=chunk.chunk_id,
                    document_uri=chunk.document_uri,
                    ordinal=chunk.ordinal,
                    features=features_by_id[chunk_id_value],
                )
            )
            if len(result) >= limit:
                break
        return tuple(result)

    def get_document(self, uri: str) -> Document | None:
        return self.get_document_by_uri(uri)

    def get_document_by_uri(self, uri: str) -> Document | None:
        if not isinstance(uri, str) or not uri:
            return None
        connection = self._require_v3()
        row = connection.execute(
            f"SELECT {_DOCUMENT_COLUMNS} FROM kb_docs WHERE uri = ?",
            (uri,),
        ).fetchone()
        return _document_from_row(row) if row is not None else None

    def get_documents(self, uris: Sequence[str]) -> tuple[Document, ...]:
        """Batch-fetch documents while preserving the requested URI order."""
        requested = [uri for uri in uris if isinstance(uri, str) and uri]
        if not requested:
            return ()
        connection = self._require_v3()
        placeholders = ",".join("?" for _ in requested)
        rows = connection.execute(
            f"SELECT {_DOCUMENT_COLUMNS} FROM kb_docs "
            f"WHERE uri IN ({placeholders})",
            tuple(requested),
        ).fetchall()
        by_uri = {
            document.uri: document
            for document in (_document_from_row(row) for row in rows)
        }
        return tuple(
            by_uri[uri] for uri in requested if uri in by_uri
        )

    def get_document_by_alias(self, alias: str) -> Document | None:
        if not isinstance(alias, str) or not alias:
            return None
        connection = self._require_v3()
        silo = self._silo_scope()
        if silo is not None:
            rows = connection.execute(
                "SELECT DISTINCT a.doc_uri FROM document_aliases a "
                "JOIN kb_docs d ON d.uri = a.doc_uri "
                "WHERE a.alias = ? AND d.silo = ? ORDER BY a.doc_uri",
                (alias, silo),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT DISTINCT doc_uri FROM document_aliases WHERE alias = ? "
                "ORDER BY doc_uri",
                (alias,),
            ).fetchall()
        if not rows:
            return None
        uris = tuple(str(row[0]) for row in rows)
        if len(uris) > 1:
            raise AmbiguousAliasError(alias, uris, field_name="alias")
        return self.get_document_by_uri(uris[0])

    def _silo_scope(self) -> str | None:
        self._ensure_current()
        if not self._silo_resolved:
            connection = self._require_v3()
            rows = connection.execute(
                "SELECT DISTINCT silo FROM kb_docs"
            ).fetchall()
            self._resolved_silo = (
                str(rows[0][0]) if len(rows) == 1 else None
            )
            self._silo_resolved = True
        return self._resolved_silo

    def identifier_search(self, value: str, limit: int) -> tuple[str, ...]:
        if not isinstance(value, str) or not value:
            return ()
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("identifier limit must be a positive integer")
        connection = self._require_v3()
        silo = self._silo_scope()
        if silo is not None:
            rows = connection.execute(
                "SELECT i.doc_uri FROM identifiers i "
                "JOIN kb_docs d ON d.uri = i.doc_uri "
                "WHERE i.identifier = ? AND d.silo = ? ORDER BY i.rowid",
                (value, silo),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT doc_uri FROM identifiers WHERE identifier = ? "
                "ORDER BY rowid",
                (value,),
            ).fetchall()
        seen: list[str] = []
        for row in rows:
            uri = str(row[0])
            if uri not in seen:
                seen.append(uri)
            if len(seen) >= limit:
                break
        return tuple(seen)

    def lexical_candidates(
        self, query: object, limit: int
    ) -> tuple[LexicalCandidate, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("lexical limit must be a positive integer")
        self._require_v3()
        query_terms = set(getattr(query, "term_values"))
        if not query_terms:
            return ()
        token_index = self._lazy_documents.token_index()
        unique_terms = tuple(sorted(query_terms))
        stats = CorpusStatistics(
            document_count=token_index.document_count,
            average_document_length=token_index.average_document_length,
            document_frequency=tuple(
                TermFrequency(
                    term=term,
                    frequency=token_index.document_frequency.get(term, 0),
                )
                for term in unique_terms
            ),
            collection_frequency=tuple(
                TermFrequency(
                    term=term,
                    frequency=token_index.collection_frequency.get(term, 0),
                )
                for term in unique_terms
            ),
        )
        all_candidate_uris: set[str] = set()
        for term in query_terms:
            all_candidate_uris.update(token_index.postings.get(term, ()))
        candidate_uris = self._fts_candidate_uris(query_terms, limit)
        if len(candidate_uris) < limit:
            seen = set(candidate_uris)
            for uri in sorted(
                all_candidate_uris, key=token_index.uri_index.__getitem__
            ):
                if uri in seen:
                    continue
                candidate_uris.append(uri)
                if len(candidate_uris) >= limit:
                    break
        candidate_uris.sort(key=token_index.uri_index.__getitem__)
        candidates: list[LexicalCandidate] = []
        for uri in candidate_uris:
            tokens = token_index.tokens.get(uri)
            if tokens is None:
                continue
            candidates.append(
                LexicalCandidate(
                    uri=uri,
                    features=LexicalFeatures(
                        term_frequencies=token_index.term_frequencies[uri],
                        document_length=len(tokens),
                        phrase_offsets=phrase_offsets(
                            tokens, getattr(query, "phrases", ())
                        ),
                        corpus_statistics=stats,
                    ),
                )
            )
            if len(candidates) >= limit:
                break
        return tuple(candidates)

    def _fts_candidate_uris(
        self, query_terms: set[str], limit: int
    ) -> list[str]:
        """Use the generation FTS index to avoid document-order truncation."""
        if not query_terms:
            return []
        fts_query = " OR ".join(
            f'"{term.replace(chr(34), chr(34) * 2)}"'
            for term in sorted(query_terms)
        )
        try:
            connection = self._require_v3()
            rows = connection.execute(
                "SELECT kb_docs.uri FROM kb_docs "
                "JOIN context_fts ON kb_docs.id = context_fts.rowid "
                "WHERE context_fts MATCH ? "
                "ORDER BY bm25(context_fts), kb_docs.id LIMIT ?",
                (fts_query, limit),
            ).fetchall()
        except sqlite3.Error as exc:
            raise CoreError(
                ErrorCode.INDEX_CORRUPT,
                "document FTS query failed",
                field_name="index",
                reason="INDEX_CORRUPT",
            ) from exc
        return [str(row[0]) for row in rows]

    def phrase_candidates(
        self, phrase_terms: tuple[str, ...], limit: int
    ) -> tuple[str, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("phrase limit must be a positive integer")
        self._require_v3()
        if not phrase_terms:
            return ()
        token_index = self._lazy_documents.token_index()
        candidate_uris: set[str] | None = None
        for term in set(phrase_terms):
            term_uris = set(token_index.postings.get(term, ()))
            candidate_uris = (
                term_uris
                if candidate_uris is None
                else candidate_uris.intersection(term_uris)
            )
        if not candidate_uris:
            return ()

        class _Phrase:
            terms = tuple(phrase_terms)
            position = 0

        hits: list[tuple[int, int, int, str]] = []
        for uri in sorted(candidate_uris, key=token_index.uri_index.__getitem__):
            tokens = token_index.tokens[uri]
            offsets = phrase_offsets(tokens, (_Phrase(),))
            positions = offsets[0].offsets if offsets else ()
            if positions:
                hits.append(
                    (
                        -len(positions),
                        positions[0],
                        token_index.uri_index[uri],
                        uri,
                    )
                )
        hits.sort(key=lambda item: (item[0], item[1], item[2]))
        return tuple(uri for _, _, _, uri in hits[:limit])

    def get_session(
        self, silo: str, session_id: str, turn_index: int | None = None
    ) -> tuple[Turn, ...]:
        if _blocked_by_tombstones(self.tombstones, silo, session_id):
            return ()
        connection = self._require_v3()
        if turn_index is not None:
            rows = connection.execute(
                f"SELECT {_TURN_COLUMNS} FROM session_turns "
                "WHERE silo = ? AND session_id = ? AND turn_index = ? "
                "ORDER BY turn_index",
                (silo, session_id, turn_index),
            ).fetchall()
        else:
            rows = connection.execute(
                f"SELECT {_TURN_COLUMNS} FROM session_turns "
                "WHERE silo = ? AND session_id = ? ORDER BY turn_index",
                (silo, session_id),
            ).fetchall()
        return tuple(_turn_from_row(row) for row in rows)

    def session_conflicts(self) -> tuple[SessionConflict, ...]:
        connection = self._require_v3()
        rows = connection.execute(
            "SELECT silo, session_id, source_instances, producer_ids, "
            "content_sha256_values, reason, detected_at FROM session_conflicts "
            "ORDER BY silo, session_id"
        ).fetchall()
        conflicts = tuple(
            SessionConflict(
                silo=str(row["silo"]),
                session_id=str(row["session_id"]),
                source_instances=tuple(json.loads(row["source_instances"])),
                producer_ids=tuple(json.loads(row["producer_ids"])),
                content_sha256_values=tuple(
                    json.loads(row["content_sha256_values"])
                ),
                reason=str(row["reason"]),
                detected_at=str(row["detected_at"]),
            )
            for row in rows
        )
        return filter_session_conflicts(conflicts, self.tombstones)

    def metadata(self) -> IndexMetadata:
        self._ensure_current()
        if self._metadata is None:
            connection = self._require_v3()
            row = connection.execute(
                "SELECT value FROM index_meta WHERE key='metadata_json'"
            ).fetchone()
            if row is None:
                raise CoreError(
                    ErrorCode.INDEX_CORRUPT,
                    "index metadata is missing",
                    field_name="index",
                    reason="INDEX_METADATA_MISSING",
                )
            self._metadata = metadata_from_dict(json.loads(row[0]))
        return self._metadata

    def source_states(self) -> tuple[SourceState, ...]:
        return self.metadata().source_states

    def all_turns(self) -> tuple[Turn, ...]:
        connection = self._require_v3()
        rows = connection.execute(
            f"SELECT {_TURN_COLUMNS} FROM session_turns ORDER BY id"
        ).fetchall()
        turns = tuple(_turn_from_row(row) for row in rows)
        return filter_session_turns(turns, self.tombstones)

    def session_search(
        self,
        query: str,
        limit: int = 10,
        *,
        silos: Sequence[str] | None = None,
    ) -> tuple[Turn, ...]:
        """Rank session turns with the generation's FTS index."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("session search limit must be a positive integer")
        self._require_v3()
        terms = [
            token
            for token in re.findall(r"[A-Za-z0-9_./:-]+", query)
            if len(token) > 1
        ]
        if not terms:
            return ()
        # Quote each term so user punctuation cannot become FTS syntax.  OR
        # keeps recall high; bm25 supplies relevance ordering.
        fts_query = " OR ".join(
            f'"{term.replace(chr(34), chr(34) * 2)}"' for term in terms[:32]
        )
        sql = (
            "SELECT "
            + ", ".join(
                f"session_turns.{column.strip()}"
                for column in _TURN_COLUMNS.split(",")
            )
            + " FROM session_turns "
            "JOIN session_fts ON session_turns.id = session_fts.rowid "
            "WHERE session_fts MATCH ?"
        )
        params: list[object] = [fts_query]
        if silos:
            placeholders = ",".join("?" for _ in silos)
            sql += f" AND session_turns.silo IN ({placeholders})"
            params.extend(silos)
        sql += " ORDER BY bm25(session_fts), session_turns.id LIMIT ?"
        params.append(max(limit * 8, limit))
        connection = self._require_v3()
        rows = connection.execute(sql, params).fetchall()
        turns = tuple(_turn_from_row(row) for row in rows)
        return filter_session_turns(turns, self.tombstones)[:limit]

    def session_identifier_search(
        self, value: str, limit: int = 20
    ) -> tuple[str, ...]:
        if not isinstance(value, str) or not value:
            return ()
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("identifier limit must be a positive integer")
        connection = self._require_v3()
        rows = connection.execute(
            "SELECT i.turn_uri, t.silo, t.session_id "
            "FROM session_identifiers i "
            "JOIN session_turns t ON t.uri = i.turn_uri "
            "WHERE i.identifier = ? ORDER BY i.rowid",
            (value,),
        ).fetchall()
        seen: list[str] = []
        for row in rows:
            if _blocked_by_tombstones(
                self.tombstones, str(row["silo"]), str(row["session_id"])
            ):
                continue
            uri = str(row["turn_uri"])
            if uri not in seen:
                seen.append(uri)
            if len(seen) >= limit:
                break
        return tuple(seen)

    def get_turn_by_alias(self, alias: str) -> Turn | None:
        uris = self.session_identifier_search(alias, 2)
        if not uris:
            return None
        if len(uris) > 1:
            raise AmbiguousAliasError(alias, uris, field_name="alias")
        connection = self._require_v3()
        row = connection.execute(
            f"SELECT {_TURN_COLUMNS} FROM session_turns WHERE uri = ?",
            (uris[0],),
        ).fetchone()
        turn = _turn_from_row(row) if row is not None else None
        if turn is not None and _blocked_by_tombstones(
            self.tombstones, turn.silo, turn.session_id
        ):
            return None
        return turn

    def session_source_states(self) -> tuple[SessionSourceState, ...]:
        connection = self._require_v3()
        rows = connection.execute(
            "SELECT silo, session_id, source_instance, producer_id, complete, "
            "turn_count, content_sha256, source_revision, observed_at "
            "FROM session_source_state ORDER BY silo, session_id, "
            "source_instance, producer_id"
        ).fetchall()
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
        return filter_session_states(states, self.tombstones)

    def document_count(self) -> int:
        connection = self._require_v3()
        return int(
            connection.execute("SELECT count(*) FROM kb_docs").fetchone()[0]
        )


class SQLiteIndexAdmin:
    """Read-only validation and migration entry points."""

    def __init__(self, *, policy: object = None) -> None:
        self.policy = policy

    def validate(self, path: str | Path) -> ValidationReport:
        raw = Path(path)
        try:
            resolved = raw.resolve(strict=True)
        except OSError:
            return ValidationReport(
                valid=False,
                build_id=None,
                index_path=str(raw),
                schema_version=None,
                integrity_check="FAIL",
                foreign_key_check="FAIL",
                document_count=0,
                fts_document_count=0,
                session_turn_count=0,
                session_fts_count=0,
                alias_count=0,
                source_modes={},
                build_modes={},
                checks={"exists": False},
                errors=("INDEX_UNAVAILABLE",),
            )
        checks: dict[str, bool] = {"exists": True}
        errors: list[str] = []
        warnings: list[str] = []
        schema_version: str | None = None
        build_id: str | None = None
        source_modes: dict[str, str] = {}
        build_modes: dict[str, str] = {}
        document_count = fts_count = turn_count = session_fts_count = 0
        chunk_count = chunk_fts_count = 0
        alias_count = 0
        integrity = "FAIL"
        foreign_keys = "FAIL"
        db_hash: str | None = None
        manifest_hash: str | None = None
        try:
            db_hash = file_sha256(resolved)
        except OSError:
            errors.append("INDEX_UNAVAILABLE")
        if os.name == "posix":
            try:
                info = resolved.stat()
                checks["file_mode_0400"] = stat.S_IMODE(info.st_mode) == 0o400
                parent_info = resolved.parent.stat()
                checks["directory_mode_0700"] = (
                    stat.S_IMODE(parent_info.st_mode) == 0o700
                )
                if not checks["file_mode_0400"]:
                    errors.append("FILE_MODE_UNSAFE")
                if not checks["directory_mode_0700"]:
                    errors.append("DIRECTORY_MODE_UNSAFE")
            except OSError:
                errors.append("STAT_FAILED")
        connection: sqlite3.Connection | None = None
        schema_error = False
        try:
            connection = _connect_read_only(resolved)
            schema_version = _schema_version(connection)
            checks["schema_version_3"] = schema_version == SCHEMA_VERSION
            if schema_version != SCHEMA_VERSION:
                errors.append("INDEX_SCHEMA_UNSUPPORTED")
                schema_error = True
                raise ValueError("unsupported schema")
            present = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type IN ('table', 'view')"
                ).fetchall()
            }
            checks["schema_tables"] = _REQUIRED_TABLES <= present
            if not _REQUIRED_TABLES <= present:
                errors.append("INDEX_CORRUPT")
                schema_error = True
                raise ValueError("missing required tables")
            quick = connection.execute("PRAGMA quick_check").fetchone()
            integrity = str(quick[0]) if quick else "FAIL"
            checks["quick_check"] = integrity.lower() == "ok"
            if not checks["quick_check"]:
                errors.append("INTEGRITY_CHECK_FAILED")
            fk_rows = connection.execute("PRAGMA foreign_key_check").fetchall()
            foreign_keys = "PASS" if not fk_rows else "FAIL"
            checks["foreign_key_check"] = not fk_rows
            if fk_rows:
                errors.append("FOREIGN_KEY_CHECK_FAILED")
            migration = connection.execute(
                "SELECT version FROM schema_migrations WHERE version = ?",
                (SCHEMA_VERSION,),
            ).fetchone()
            checks["schema_migrations"] = migration is not None
            if migration is None:
                errors.append("SCHEMA_MIGRATION_MISSING")
            document_count = int(
                connection.execute("SELECT count(*) FROM kb_docs").fetchone()[0]
            )
            fts_count = int(
                connection.execute("SELECT count(*) FROM context_fts").fetchone()[0]
            )
            turn_count = int(
                connection.execute("SELECT count(*) FROM session_turns").fetchone()[0]
            )
            session_fts_count = int(
                connection.execute("SELECT count(*) FROM session_fts").fetchone()[0]
            )
            chunk_count = int(
                connection.execute("SELECT count(*) FROM uc_chunks").fetchone()[0]
            )
            chunk_fts_count = int(
                connection.execute("SELECT count(*) FROM chunk_fts").fetchone()[0]
            )
            alias_count = int(
                connection.execute(
                    "SELECT count(*) FROM document_aliases"
                ).fetchone()[0]
            )
            checks["document_fts_count"] = document_count == fts_count
            checks["session_fts_count"] = turn_count == session_fts_count
            checks["chunk_fts_count"] = chunk_count == chunk_fts_count
            if not checks["document_fts_count"]:
                errors.append("FTS_COUNT_MISMATCH")
            if not checks["session_fts_count"]:
                errors.append("SESSION_FTS_COUNT_MISMATCH")
            if not checks["chunk_fts_count"]:
                errors.append("CHUNK_FTS_COUNT_MISMATCH")
            dangling_aliases = int(
                connection.execute(
                    "SELECT count(*) FROM document_aliases a "
                    "LEFT JOIN kb_docs d ON d.uri = a.doc_uri "
                    "WHERE d.uri IS NULL"
                ).fetchone()[0]
            )
            dangling_identifiers = int(
                connection.execute(
                    "SELECT count(*) FROM identifiers i "
                    "LEFT JOIN kb_docs d ON d.uri = i.doc_uri "
                    "WHERE d.uri IS NULL"
                ).fetchone()[0]
            )
            dangling_turn_identifiers = int(
                connection.execute(
                    "SELECT count(*) FROM session_identifiers i "
                    "LEFT JOIN session_turns t ON t.uri = i.turn_uri "
                    "WHERE t.uri IS NULL"
                ).fetchone()[0]
            )
            checks["aliases_resolve"] = dangling_aliases == 0
            checks["identifiers_resolve"] = dangling_identifiers == 0
            checks["session_identifiers_resolve"] = (
                dangling_turn_identifiers == 0
            )
            if dangling_aliases:
                errors.append("DANGLING_ALIAS")
            if dangling_identifiers:
                errors.append("DANGLING_IDENTIFIER")
            if dangling_turn_identifiers:
                errors.append("DANGLING_SESSION_IDENTIFIER")
            metadata_row = connection.execute(
                "SELECT value FROM index_meta WHERE key='metadata_json'"
            ).fetchone()
            checks["metadata_present"] = metadata_row is not None
            if metadata_row is None:
                errors.append("INDEX_METADATA_MISSING")
            else:
                try:
                    metadata = metadata_from_dict(json.loads(metadata_row[0]))
                except (
                    ValueError,
                    TypeError,
                    KeyError,
                    IndexError,
                    AttributeError,
                    json.JSONDecodeError,
                ):
                    errors.append("INDEX_METADATA_INVALID")
                    checks["metadata_valid"] = False
                else:
                    checks["metadata_valid"] = True
                    build_id = metadata.index_build_id
                    build_modes = dict(metadata.build_modes)
                    source_modes = dict(metadata.build_modes)
                    state_ids = {
                        state.source_instance for state in metadata.source_states
                    }
                    checks["build_modes_complete"] = set(build_modes) == state_ids
                    checks["metadata_counts"] = (
                        metadata.document_count == document_count
                        and metadata.session_turn_count == turn_count
                        and metadata.chunk_count == chunk_count
                    )
                    if not checks["build_modes_complete"]:
                        errors.append("BUILD_MODES_INCOMPLETE")
                    if not checks["metadata_counts"]:
                        errors.append("METADATA_COUNT_MISMATCH")
                    if metadata.storage_schema_version != SCHEMA_VERSION:
                        errors.append("METADATA_SCHEMA_MISMATCH")
                        checks["metadata_schema"] = False
                    else:
                        checks["metadata_schema"] = True
            sidecars = [
                resolved.with_name(resolved.name + suffix)
                for suffix in ("-wal", "-shm")
            ]
            checks["no_wal_shm"] = not any(item.exists() for item in sidecars)
            if not checks["no_wal_shm"]:
                errors.append("TRANSIENT_SIDECAR_PRESENT")
        except ValueError:
            if not schema_error:
                errors.append("INDEX_CORRUPT")
            checks["readable"] = False
        except (sqlite3.DatabaseError, CoreError, KeyError, TypeError):
            errors.append("INDEX_CORRUPT")
            checks["readable"] = False
        finally:
            if connection is not None:
                connection.close()
        manifest_path = resolved.parent / MANIFEST_FILENAME
        if manifest_path.is_file():
            try:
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
                checks["manifest_hash"] = manifest_hash == db_hash
                if not checks["manifest_hash"]:
                    errors.append("MANIFEST_HASH_MISMATCH")
                manifest_modes = manifest.get("build_modes")
                checks["manifest_modes"] = manifest_modes == build_modes
                if not checks["manifest_modes"]:
                    errors.append("MANIFEST_MODES_MISMATCH")
                checks["manifest_build_id"] = (
                    manifest.get("build_id") == build_id
                )
                if not checks["manifest_build_id"]:
                    errors.append("MANIFEST_BUILD_ID_MISMATCH")
                checks["manifest_schema"] = (
                    manifest.get("schema_version") == SCHEMA_VERSION
                )
                if not checks["manifest_schema"]:
                    errors.append("MANIFEST_SCHEMA_MISMATCH")
                checks["manifest_publishable"] = isinstance(
                    manifest.get("publishable"), bool
                )
            except (OSError, ValueError, TypeError):
                errors.append("MANIFEST_INVALID")
                checks["manifest_hash"] = False
        else:
            errors.append("MANIFEST_MISSING")
            checks["manifest_hash"] = False
        valid = not errors
        return ValidationReport(
            valid=valid,
            build_id=build_id,
            index_path=str(resolved),
            schema_version=schema_version,
            integrity_check=integrity,
            foreign_key_check=foreign_keys,
            document_count=document_count,
            fts_document_count=fts_count,
            session_turn_count=turn_count,
            session_fts_count=session_fts_count,
            alias_count=alias_count,
            source_modes=source_modes,
            build_modes=build_modes,
            db_sha256=db_hash,
            manifest_db_sha256=manifest_hash,
            checks=checks,
            errors=tuple(errors),
            warnings=tuple(warnings),
        )

    def migrate_side_by_side(
        self,
        source: str | Path,
        destination: str | Path,
        alias_map: Mapping[str, str] | None = None,
    ) -> MigrationReport:
        from .migrations import migrate_legacy_databases

        return migrate_legacy_databases(
            legacy_v1=source,
            legacy_v2=None,
            work_dir=destination,
            alias_map=alias_map,
        )


class SQLiteBackend:
    """The four-part backend tuple returned by ``builtin:sqlite``."""

    def __init__(
        self,
        *,
        config: object,
        policy: object = None,
        work_dir: str | Path | None = None,
        clock: object = None,
    ) -> None:
        self.config = config
        self.policy = policy
        index_path = getattr(getattr(config, "index", None), "path", None)
        self.work_dir = Path(work_dir or (
            Path(index_path).parent if index_path is not None else Path.cwd()
        ))
        self.reader = SQLiteIndexReader(index_path or self.work_dir / DB_FILENAME,
                                        policy=policy, lazy=True,
                                        silo=getattr(config, "silo", None))
        self.writer = SQLiteIndexWriter(policy=policy)
        self.admin = SQLiteIndexAdmin(policy=policy)
        from .activation import SQLiteActivation

        self.activation = SQLiteActivation(
            config, self.work_dir, policy=policy, clock=clock
        )

    def __iter__(self):
        return iter((self.reader, self.writer, self.admin, self.activation))

    def as_tuple(self) -> tuple[IndexReader, IndexWriter, IndexAdmin, object]:
        return (self.reader, self.writer, self.admin, self.activation)


__all__ = [
    "DB_FILENAME",
    "DDL",
    "DDL_CHECKSUM",
    "MANIFEST_FILENAME",
    "SCHEMA_MAJOR",
    "SCHEMA_VERSION",
    "SQLiteBackend",
    "SQLiteIndexAdmin",
    "SQLiteIndexReader",
    "SQLiteIndexWriter",
    "file_sha256",
    "metadata_from_dict",
]