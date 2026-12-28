"""Non-destructive side-by-side migration of legacy v1/v2 SQLite indexes.

Legacy inputs are inventoried and read through read-only connections only.
Byte copies are made before parsing, and the originals are never opened in
write mode.  Migrated records live in a new v3 generation with preserved
identifiers, sessions, aliases, and an explicit collision report.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
from typing import Mapping, Sequence
from urllib.parse import quote

from .._version import STORAGE_SCHEMA_VERSION
from ..connectors.base import (
    FULL_SNAPSHOT,
    ConnectorBatch,
    fingerprint_json,
)
from ..errors import CoreError, ErrorCode
from ..identity import (
    document_uri,
    parse_legacy_session_alias,
    parse_uri,
    session_uri,
    turn_uri,
    validate_silo,
)
from ..models import (
    Completeness,
    Document,
    Identifier,
    PruneOutcome,
    RunCounters,
    SessionConflict,
    SessionSourceState,
    SourceState,
    Turn,
)
from .base import LegacyInventory, MigrationReport
from .build_planner import StorageBuildPlanner, metadata_for_plan
from .sqlite import (
    DB_FILENAME,
    SQLiteIndexWriter,
    _ensure_private_dir,
    _json,
    _secure_file,
    file_sha256,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connect_read_only(path: Path) -> sqlite3.Connection:
    uri = f"file:{quote(path.resolve().as_posix(), safe='/')}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    return connection


def _tables(connection: sqlite3.Connection) -> tuple[str, ...]:
    return tuple(
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view') "
            "ORDER BY name"
        )
    )


def _columns(connection: sqlite3.Connection, table: str) -> tuple[str, ...]:
    return tuple(
        str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")
    )


def _legacy_version(connection: sqlite3.Connection) -> str:
    try:
        row = connection.execute(
            "SELECT value FROM index_meta WHERE key='schema_version'"
        ).fetchone()
    except sqlite3.DatabaseError:
        return "1.0.0"
    return str(row[0]) if row else "1.0.0"


def inspect_legacy(path: str | Path, *, label: str) -> LegacyInventory:
    """Inventory a legacy DB read-only; never write-mode open it."""

    source = Path(path)
    digest = file_sha256(source)
    connection = _connect_read_only(source)
    try:
        version = _legacy_version(connection)
        tables = _tables(connection)
        quick = connection.execute("PRAGMA quick_check").fetchone()
        integrity = str(quick[0]) if quick else "FAIL"
        document_count = (
            int(connection.execute("SELECT count(*) FROM kb_docs").fetchone()[0])
            if "kb_docs" in tables
            else 0
        )
        identifier_count = (
            int(connection.execute("SELECT count(*) FROM identifiers").fetchone()[0])
            if "identifiers" in tables
            else 0
        )
        session_turn_count = (
            int(
                connection.execute("SELECT count(*) FROM session_turns").fetchone()[0]
            )
            if "session_turns" in tables
            else 0
        )
        session_identifier_count = (
            int(
                connection.execute(
                    "SELECT count(*) FROM session_identifiers"
                ).fetchone()[0]
            )
            if "session_identifiers" in tables
            else 0
        )
    finally:
        connection.close()
    return LegacyInventory(
        label=label,
        path=str(source),
        sha256=digest,
        schema_version=version,
        document_count=document_count,
        identifier_count=identifier_count,
        session_turn_count=session_turn_count,
        session_identifier_count=session_identifier_count,
        integrity_check=integrity,
        tables=tables,
    )


def _copy_legacy(source: Path, destination_dir: Path, label: str) -> Path:
    _ensure_private_dir(destination_dir)
    target = destination_dir / f"{label}.db"
    shutil.copyfile(source, target)
    _secure_file(target)
    # Copy sidecars so a read-only open of the copy sees the same state.  The
    # original DB and its sidecars are never opened for writing.
    for suffix in ("-wal", "-shm"):
        sidecar = source.with_name(source.name + suffix)
        if sidecar.exists():
            copied = target.with_name(target.name + suffix)
            shutil.copyfile(sidecar, copied)
            _secure_file(copied)
    return target


def _legacy_timestamp(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    candidate = text
    if candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        # Date-only or naive legacy values are preserved raw in metadata; they
        # are not promoted to a fabricated timezone-aware updated_at.
        return None
    return parsed.isoformat()


def _source_kind(value: object) -> str:
    text = str(value or "kb")
    return text if text in {"kb", "git", "workstream", "session"} else "kb"


def _native_id(source_kind: str, path: str, identifiers: Sequence[tuple[str, str]]) -> str:
    if source_kind == "git":
        for value, kind in identifiers:
            if kind == "commit" and len(value) == 40:
                try:
                    int(value, 16)
                except ValueError:
                    continue
                return value.lower()
    return path


def _document_content_hash(payload: Mapping[str, object]) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    ).hexdigest()


def _turn_content_hash(payload: Mapping[str, object]) -> str:
    return _document_content_hash(payload)


def _session_sequence_hash(turns: Sequence[Turn]) -> str:
    return fingerprint_json(
        {
            "turn_count": len(turns),
            "turns": [turn.to_dict() for turn in turns],
        }
    )


def _split_legacy_list(value: object, separator: str) -> tuple[str, ...]:
    if value is None:
        return ()
    text = str(value)
    if not text:
        return ()
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, list):
            return tuple(str(item) for item in parsed)
    return tuple(item for item in (part.strip() for part in text.split(separator)) if item)


def _canonical_turn_uri(
    raw_uri: object, silo: str, session_id: str, turn_index: int
) -> tuple[str, tuple[str, ...]]:
    aliases: list[str] = []
    if isinstance(raw_uri, str) and raw_uri:
        aliases.append(raw_uri)
        if raw_uri.startswith("session://"):
            try:
                parsed = parse_legacy_session_alias(raw_uri)
                return str(parsed), tuple(aliases)
            except Exception:
                pass
        elif raw_uri.startswith("ucturn:v1:"):
            try:
                parsed_uri = parse_uri(raw_uri)
                return str(parsed_uri), tuple(aliases)
            except Exception:
                pass
    return turn_uri(silo, session_id, turn_index), tuple(aliases)


def _read_legacy(
    path: Path,
    *,
    label: str,
    silo: str,
    observed_at: str,
    alias_map: Mapping[str, str] | None,
) -> tuple[
    list[Document],
    list[Turn],
    list[SessionSourceState],
    list[SessionConflict],
    dict[str, object],
]:
    connection = _connect_read_only(path)
    documents: list[Document] = []
    turns: list[Turn] = []
    session_states: list[SessionSourceState] = []
    conflicts: list[SessionConflict] = []
    doc_uri_by_key: dict[tuple[str, int], str] = {}
    alias_targets: dict[str, set[str]] = {}
    report: dict[str, object] = {
        "label": label,
        "documents": 0,
        "identifiers": 0,
        "session_turns": 0,
        "session_identifiers": 0,
        "aliases": 0,
        "duplicate_sessions": [],
    }
    try:
        tables = set(_tables(connection))
        doc_columns = set(_columns(connection, "kb_docs")) if "kb_docs" in tables else set()
        identifier_rows = []
        if "identifiers" in tables:
            identifier_rows = connection.execute(
                "SELECT identifier, doc_id, kind FROM identifiers ORDER BY rowid"
            ).fetchall()
        identifiers_by_doc: dict[int, list[tuple[str, str]]] = {}
        for row in identifier_rows:
            identifiers_by_doc.setdefault(int(row["doc_id"]), []).append(
                (str(row["identifier"]), str(row["kind"]))
            )
        report["identifiers"] = len(identifier_rows)
        if "kb_docs" in tables:
            rows = connection.execute(
                "SELECT * FROM kb_docs ORDER BY id"
            ).fetchall()
            for row in rows:
                row_map = {key: row[key] for key in row.keys()}
                source_kind = _source_kind(row_map.get("source"))
                source_instance = f"{label}-{source_kind}"
                old_path = str(row_map.get("path") or row_map["id"])
                old_identifiers = identifiers_by_doc.get(int(row_map["id"]), [])
                native_id = _native_id(source_kind, old_path, old_identifiers)
                uri = document_uri(silo, source_kind, source_instance, native_id)
                doc_uri_by_key[(source_kind, int(row_map["id"]))] = uri
                aliases: list[str] = []
                for candidate in (old_path, str(row_map.get("path") or "")):
                    if candidate and candidate not in aliases:
                        aliases.append(candidate)
                if alias_map:
                    mapped = alias_map.get(old_path)
                    if mapped:
                        aliases.append(mapped)
                raw_updated = row_map.get("updated")
                updated_at = _legacy_timestamp(raw_updated)
                temporal = str(row_map.get("temporal") or "") or "unknown"
                status = str(row_map.get("status") or "") or "unknown"
                metadata = {
                    "legacy_label": label,
                    "legacy_row_id": int(row_map["id"]),
                    "legacy_path": old_path,
                }
                if raw_updated not in (None, "") and updated_at is None:
                    metadata["legacy_updated_raw"] = str(raw_updated)
                content_payload = {
                    "uri": uri,
                    "silo": silo,
                    "source_kind": source_kind,
                    "source_instance": source_instance,
                    "native_id": native_id,
                    "title": str(row_map.get("title") or ""),
                    "body": str(row_map.get("body") or ""),
                    "temporal": temporal,
                    "status": status,
                    "updated_at": updated_at,
                    "identifiers": [
                        {"value": value, "kind": kind}
                        for value, kind in old_identifiers
                    ],
                    "display_path": old_path,
                    "legacy_aliases": aliases,
                    "metadata": metadata,
                }
                document = Document(
                    schema_version="1.0.0",
                    uri=uri,
                    silo=silo,
                    source_kind=source_kind,
                    source_instance=source_instance,
                    native_id=native_id,
                    title=str(row_map.get("title") or ""),
                    body=str(row_map.get("body") or ""),
                    temporal=temporal,
                    status=status,
                    updated_at=updated_at,
                    observed_at=observed_at,
                    identifiers=tuple(
                        Identifier(value=value, kind=kind)
                        for value, kind in old_identifiers
                    ),
                    display_path=old_path,
                    legacy_aliases=tuple(aliases),
                    metadata=metadata,
                    content_sha256=_document_content_hash(content_payload),
                    redaction_count=int(row_map.get("redactions") or 0)
                    if "redactions" in doc_columns
                    else 0,
                )
                documents.append(document)
                for alias in aliases:
                    alias_targets.setdefault(alias, set()).add(uri)
        # Session identifier rows are read before turns so they can be
        # attached to the canonical turn URI.
        session_identifier_rows = []
        if "session_identifiers" in tables:
            session_identifier_rows = connection.execute(
                "SELECT identifier, turn_id, kind FROM session_identifiers "
                "ORDER BY rowid"
            ).fetchall()
        session_identifiers_by_turn: dict[int, list[tuple[str, str]]] = {}
        for row in session_identifier_rows:
            session_identifiers_by_turn.setdefault(int(row["turn_id"]), []).append(
                (str(row["identifier"]), str(row["kind"]))
            )
        report["session_identifiers"] = len(session_identifier_rows)
        seen_turn_keys: set[tuple[str, str, int]] = set()
        if "session_turns" in tables:
            turn_columns = set(_columns(connection, "session_turns"))
            rows = connection.execute(
                "SELECT * FROM session_turns ORDER BY id"
            ).fetchall()
            for row in rows:
                row_map = {key: row[key] for key in row.keys()}
                turn_silo = str(row_map.get("silo") or silo)
                try:
                    validate_silo(turn_silo)
                except Exception:
                    turn_silo = silo
                session_id = str(row_map.get("session_id") or "legacy-session")
                turn_index = int(row_map.get("turn_index") or 0)
                key = (turn_silo, session_id, turn_index)
                uri, aliases = _canonical_turn_uri(
                    row_map.get("uri"), turn_silo, session_id, turn_index
                )
                if key in seen_turn_keys:
                    cast_conflicts = list(report["duplicate_sessions"])
                    cast_conflicts.append(
                        {
                            "silo": turn_silo,
                            "session_id": session_id,
                            "turn_index": turn_index,
                            "preserved_uri": uri,
                            "duplicate_uri": str(row_map.get("uri") or ""),
                        }
                    )
                    report["duplicate_sessions"] = cast_conflicts
                    continue
                seen_turn_keys.add(key)
                turn_identifiers = session_identifiers_by_turn.get(
                    int(row_map["id"]), []
                )
                timestamp = _legacy_timestamp(
                    row_map.get("ts") if "ts" in turn_columns else row_map.get("timestamp")
                )
                summary = str(
                    row_map.get("summary")
                    or row_map.get("agent_summary")
                    or ""
                )
                files = _split_legacy_list(row_map.get("files"), " ")
                artifacts = _split_legacy_list(row_map.get("artifacts"), ",")
                turn_payload = {
                    "uri": uri,
                    "session_uri": session_uri(turn_silo, session_id),
                    "silo": turn_silo,
                    "session_id": session_id,
                    "turn_index": turn_index,
                    "timestamp": timestamp,
                    "title": str(row_map.get("title") or ""),
                    "prompt": str(row_map.get("prompt") or ""),
                    "summary": summary,
                    "files": list(files),
                    "artifacts": list(artifacts),
                    "low_value": bool(row_map.get("low_value")),
                    "interrupted": bool(row_map.get("interrupted")),
                    "identifiers": [
                        {"value": value, "kind": kind}
                        for value, kind in turn_identifiers
                    ],
                    "legacy_aliases": list(aliases),
                }
                turn = Turn(
                    schema_version="1.0.0",
                    uri=uri,
                    session_uri=session_uri(turn_silo, session_id),
                    silo=turn_silo,
                    session_id=session_id,
                    turn_index=turn_index,
                    timestamp=timestamp,
                    title=str(row_map.get("title") or ""),
                    prompt=str(row_map.get("prompt") or ""),
                    summary=summary,
                    files=files,
                    artifacts=artifacts,
                    low_value=bool(row_map.get("low_value")),
                    interrupted=bool(row_map.get("interrupted")),
                    identifiers=tuple(
                        Identifier(value=value, kind=kind)
                        for value, kind in turn_identifiers
                    ),
                    legacy_aliases=aliases,
                    content_sha256=_turn_content_hash(turn_payload),
                )
                turns.append(turn)
                for alias in aliases:
                    alias_targets.setdefault(alias, set()).add(uri)
        turns.sort(key=lambda item: (item.silo, item.session_id, item.turn_index))
        grouped: dict[tuple[str, str], list[Turn]] = {}
        for turn in turns:
            grouped.setdefault((turn.silo, turn.session_id), []).append(turn)
        for (turn_silo, session_id), session_turns in sorted(grouped.items()):
            source_instance = f"{label}-session"
            session_states.append(
                SessionSourceState(
                    silo=turn_silo,
                    session_id=session_id,
                    source_instance=source_instance,
                    producer_id="legacy-import",
                    complete=True,
                    turn_count=len(session_turns),
                    content_sha256=_session_sequence_hash(session_turns),
                    source_revision=None,
                    observed_at=observed_at,
                )
            )
        collisions = [
            {"alias": alias, "uris": sorted(uris)}
            for alias, uris in sorted(alias_targets.items())
            if len(uris) > 1
        ]
        report["documents"] = len(documents)
        report["session_turns"] = len(turns)
        report["aliases"] = sum(len(value) for value in alias_targets.values())
        report["alias_collisions"] = collisions
    finally:
        connection.close()
    return documents, turns, session_states, conflicts, report


def _default_config(work_dir: Path, silo: str) -> object:
    from ..config import CoreConfig  # noqa: F401  (import surface check)
    from ..models import CoreConfig as CoreConfigModel
    from ..models import IndexConfig, PolicyConfig, SourceConfig

    return CoreConfigModel(
        config_version="1.0.0",
        silo=silo,
        index=IndexConfig(path=work_dir / DB_FILENAME),
        sources=(SourceConfig(id="legacy-import", kind="kb"),),
        policy_scopes={"default": PolicyConfig(builtin="generic-v1")},
        default_policy_ref="default",
    )


def migrate_legacy_databases(
    *,
    legacy_v1: str | Path | None,
    legacy_v2: str | Path | None,
    work_dir: str | Path,
    silo: str = "legacy",
    config: object = None,
    policy: object = None,
    alias_map: Mapping[str, str] | None = None,
    clock: object = None,
) -> MigrationReport:
    """Copy legacy inputs aside and build one v3 generation side-by-side."""

    if legacy_v1 is None and legacy_v2 is None:
        raise CoreError(
            ErrorCode.INVALID_ARGUMENT,
            "at least one legacy database is required",
            field_name="legacy",
            reason="LEGACY_INPUT_REQUIRED",
        )
    work = Path(work_dir)
    _ensure_private_dir(work)
    observed_at = clock.now().isoformat() if clock is not None else _now()
    if config is None:
        config = _default_config(work, silo)
    if policy is None:
        from ..conformance.runner import load_profile

        policy = load_profile("generic-v1").policy
    policy_fingerprint = policy.describe().fingerprint
    legacy_dir = work / "legacy-sources"
    inventories: list[LegacyInventory] = []
    all_documents: list[Document] = []
    all_turns: list[Turn] = []
    all_session_states: list[SessionSourceState] = []
    all_conflicts: list[SessionConflict] = []
    reports: list[dict[str, object]] = []
    sources: list[tuple[str, str | Path | None]] = [
        ("legacy-v1", legacy_v1),
        ("legacy-v2", legacy_v2),
    ]
    for label, source in sources:
        if source is None:
            continue
        original = Path(source)
        inventories.append(inspect_legacy(original, label=label))
        copied = _copy_legacy(original, legacy_dir, label)
        documents, turns, session_states, conflicts, report = _read_legacy(
            copied,
            label=label,
            silo=silo,
            observed_at=observed_at,
            alias_map=alias_map,
        )
        all_documents.extend(documents)
        all_turns.extend(turns)
        all_session_states.extend(session_states)
        all_conflicts.extend(conflicts)
        reports.append(report)

    build_id = "migrate-" + datetime.now(timezone.utc).strftime(
        "%Y%m%dT%H%M%SZ"
    ) + "-" + hashlib.sha256(
        "".join(item.sha256 for item in inventories).encode()
    ).hexdigest()[:12]
    batches: list[ConnectorBatch] = []
    by_source: dict[str, list[Document]] = {}
    for document in all_documents:
        by_source.setdefault(document.source_instance, []).append(document)
    for source_id in sorted(by_source):
        source_documents = tuple(by_source[source_id])
        state = SourceState(
            source_instance=source_id,
            connector="legacy.migration",
            connector_version="1.0.0",
            status="OK",
            started_at=observed_at,
            completed_at=observed_at,
            watermark=None,
            checkpoint_fingerprint=None,
            record_count=len(source_documents),
            error_codes=(),
            refresh_owner=None,
            expected_refresh_seconds=None,
            freshness_deadline=None,
            policy_fingerprint=policy_fingerprint,
            resolved_revision=None,
            dirty=False,
            completeness=Completeness(complete=True, coverage="full"),
            counters=RunCounters(
                scanned=len(source_documents), indexed=len(source_documents)
            ),
            prune_outcome=PruneOutcome("NOT_REQUESTED"),
        )
        batches.append(
            ConnectorBatch(
                documents=source_documents,
                turns=(),
                state=state,
                mode=FULL_SNAPSHOT,
                stats={"required": 1, "complete": 1},
                completeness=state.completeness,
                counters=state.counters,
            )
        )
    planner = StorageBuildPlanner(silo=silo)
    plan = planner.plan(
        (),
        tuple(batches),
        sources=getattr(config, "sources", None),
    )
    if plan.prune_plan is not None:
        plan = replace(
            plan,
            prune_plan=replace(plan.prune_plan, build_id=build_id),
        )
    plan = replace(
        plan,
        turns=tuple(all_turns),
        session_states=tuple(all_session_states),
        session_conflicts=tuple(all_conflicts),
    )
    metadata = metadata_for_plan(
        build_id=build_id,
        built_at=observed_at,
        config=config,
        policy_fingerprint=policy_fingerprint,
        plan=plan,
        documents=plan.documents,
        turns=plan.turns,
    )
    generation_dir = work / "generations" / build_id
    writer = SQLiteIndexWriter(policy=policy)
    receipt = writer.build(
        plan, plan.documents, plan.turns, metadata, generation_dir
    )
    preserved = {
        "legacy_documents": sum(item.document_count for item in inventories),
        "migrated_documents": len(all_documents),
        "legacy_identifiers": sum(item.identifier_count for item in inventories),
        "legacy_session_turns": sum(
            item.session_turn_count for item in inventories
        ),
        "migrated_session_turns": len(all_turns),
        "legacy_session_identifiers": sum(
            item.session_identifier_count for item in inventories
        ),
        "source_hashes_unchanged": all(
            file_sha256(item.path) == item.sha256 for item in inventories
        ),
        "old_write_mode_opened": False,
        "per_source": reports,
    }
    global_alias_targets: dict[str, set[str]] = {}
    for document in all_documents:
        for alias in document.legacy_aliases:
            global_alias_targets.setdefault(alias, set()).add(document.uri)
    for turn in all_turns:
        for alias in turn.legacy_aliases:
            global_alias_targets.setdefault(alias, set()).add(turn.uri)
    collisions: list[Mapping[str, object]] = [
        {"alias": alias, "uris": sorted(uris)}
        for alias, uris in sorted(global_alias_targets.items())
        if len(uris) > 1
    ]
    aliases = {
        "total": sum(len(value) for value in global_alias_targets.values()),
        "legacy_paths": sorted(
            {
                alias
                for document in all_documents
                for alias in document.legacy_aliases
            }
        ),
        "session_aliases": sorted(
            {
                alias
                for turn in all_turns
                for alias in turn.legacy_aliases
            }
        ),
        "ambiguous_count": len(collisions),
    }
    return MigrationReport(
        build_id=receipt.build_id,
        generation_dir=receipt.generation_dir,
        index_path=receipt.index_path,
        source_modes=receipt.source_modes,
        additions=receipt.additions,
        updates=receipt.updates,
        absence_candidates=receipt.absence_candidates,
        explicit_deletions=receipt.explicit_deletions,
        carry_forward=receipt.carry_forward,
        content_fingerprint=receipt.content_fingerprint,
        coverage_fingerprint=receipt.coverage_fingerprint,
        content_coverage_fingerprint=receipt.content_coverage_fingerprint,
        prune_plan=receipt.prune_plan,
        legacy_sources=tuple(inventories),
        preserved=preserved,
        aliases=aliases,
        collisions=tuple(collisions),
        db_sha256=receipt.db_sha256,
        manifest_path=receipt.manifest_path,
    )


__all__ = [
    "STORAGE_SCHEMA_VERSION",
    "inspect_legacy",
    "migrate_legacy_databases",
]