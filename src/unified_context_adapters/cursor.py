"""Cursor agent-transcript adapter (``firstparty.cursor``).

Reads a read-only project tree shaped as::

    <root>/<project>/agent-transcripts/<session-id>/<session-id>.jsonl

Only the main transcript per session is read by default.  Subagent traces
under ``subagents/`` and compaction artifacts under ``compaction/`` are
excluded by default; ``options.include_subagents=true`` promotes synthetic
JSONL subagent traces to separate sessions.  Compaction artifacts are never
read.

Each non-empty JSONL line is expected to be an object with a ``role`` string
and ``message.content`` holding either a string or a list of typed blocks.
``text`` blocks contribute turn text; all other block types (including
unknown or future types) are intentionally ignored and counted.  Malformed
JSON, malformed record/block shapes, invalid timestamps, symlink escapes, and
oversized files fail closed with content-safe errors.  No source file is ever
modified and no network access is attempted.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import stat
from typing import Mapping, NoReturn

from unified_context_core._version import DOCUMENT_SCHEMA_VERSION, TURN_SCHEMA_VERSION
from unified_context_core.connectors.base import (
    BUILD_MODES,
    DELTA,
    FULL_SNAPSHOT,
    CancellationToken,
    CollectRequest,
    ConnectorBatch,
    fingerprint_json,
    is_tombstoned,
)
from unified_context_core.connectors.conversation_archive import redact_turn_fields
from unified_context_core.errors import CoreError, ErrorCode
from unified_context_core.identity import MAX_SESSION_ID_CHARS, session_uri, turn_uri
from unified_context_core.models import (
    Completeness,
    ConnectorDescriptor,
    Identifier,
    PruneOutcome,
    RunCounters,
    SessionSourceState,
    SourceState,
    Turn,
)
from unified_context_core.screening import resolve_screening_settings

from .contract import (
    ADAPTER_VERSION,
    FirstPartyAdapter,
    adapter_error,
    read_contained_bytes,
    safe_name,
    validate_adapter_descriptor,
)

CONNECTOR_ID = "firstparty.cursor"
CONNECTOR_VERSION = ADAPTER_VERSION
TRANSCRIPTS_DIR = "agent-transcripts"
SUBAGENTS_DIR = "subagents"
COMPACTION_DIR = "compaction"
INCLUDE_SUBAGENTS_OPTION = "include_subagents"

REASON_RECORD_INVALID = "CURSOR_RECORD_INVALID"
REASON_LAYOUT_INVALID = "CURSOR_LAYOUT_INVALID"
REASON_DUPLICATE_SESSION = "CURSOR_SESSION_DUPLICATE"
REASON_OPTION_INVALID = "SOURCE_OPTION_INVALID"
REASON_OPTION_UNSUPPORTED = "SOURCE_OPTION_UNSUPPORTED"
REASON_MODE_INVALID = "SOURCE_MODE_INVALID"
REASON_MODE_UNSUPPORTED = "SOURCE_MODE_UNSUPPORTED"

WARNING_TOMBSTONED = "TOMBSTONED_SESSION_SKIPPED"
WARNING_SUBAGENTS_EXCLUDED = "CURSOR_SUBAGENT_TRACES_EXCLUDED"
WARNING_COMPACTION_EXCLUDED = "CURSOR_COMPACTION_ARTIFACTS_EXCLUDED"
WARNING_NON_TEXT_BLOCKS = "CURSOR_NON_TEXT_BLOCKS_SKIPPED"
WARNING_EMPTY_RECORDS = "CURSOR_EMPTY_TEXT_RECORDS_SKIPPED"


def _cursor_error(
    message: str,
    *,
    reason: str,
    field_name: str | None = None,
    source_instance: str | None = None,
    code: ErrorCode = ErrorCode.POLICY_VIOLATION,
) -> CoreError:
    return adapter_error(
        message,
        reason=reason,
        field_name=field_name,
        source_instance=source_instance,
        code=code,
    )


@dataclass(frozen=True)
class TranscriptSpec:
    project: str
    session_id: str
    relative_path: str
    is_subagent: bool = False
    parent_session_id: str | None = None


@dataclass(frozen=True)
class ParsedRecord:
    index: int
    role: str
    text: str
    timestamp: str | None


def _not_requested() -> PruneOutcome:
    return PruneOutcome("NOT_REQUESTED")


def _raise_source_unavailable(*, field_name: str, source_instance: str) -> NoReturn:
    raise _cursor_error(
        "cursor transcript source path is unavailable",
        reason="SOURCE_UNAVAILABLE",
        field_name=field_name,
        source_instance=source_instance,
        code=ErrorCode.SOURCE_UNAVAILABLE,
    )


def _lstat_required(
    path: Path, *, field_name: str, source_instance: str
) -> os.stat_result:
    try:
        return path.lstat()
    except OSError:
        _raise_source_unavailable(
            field_name=field_name, source_instance=source_instance
        )


def _lstat_optional(
    path: Path, *, field_name: str, source_instance: str
) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        _raise_source_unavailable(
            field_name=field_name, source_instance=source_instance
        )


def _iter_directory(
    path: Path, *, field_name: str, source_instance: str
) -> list[Path]:
    try:
        entries = list(path.iterdir())
    except OSError:
        _raise_source_unavailable(
            field_name=field_name, source_instance=source_instance
        )
    return sorted(entries, key=lambda item: item.name)


def _require_contained_components(
    path: Path, root: Path, *, source_instance: str, field_name: str
) -> None:
    try:
        relative = path.relative_to(root)
    except ValueError:
        raise _cursor_error(
            "cursor transcript path escapes the configured source root",
            reason="SOURCE_CONTAINMENT",
            field_name=field_name,
            source_instance=source_instance,
        ) from None
    current = root
    for part in relative.parts:
        current = current / part
        info = _lstat_optional(
            current, field_name=field_name, source_instance=source_instance
        )
        if info is None:
            return
        if stat.S_ISLNK(info.st_mode):
            raise _cursor_error(
                "cursor transcript path contains a symlink",
                reason="SOURCE_CONTAINMENT",
                field_name=field_name,
                source_instance=source_instance,
            )


def _iter_artifacts(
    directory: Path,
    *,
    root: Path,
    source_instance: str,
    field_name: str,
    cancellation: CancellationToken,
) -> tuple[Path, ...]:
    """Deterministically list files under an auxiliary artifact directory.

    Dotfile entries (names beginning with ``.``) are skipped consistently at
    every level, matching project and session discovery.
    """

    found: list[Path] = []
    cancellation.check()

    def _on_walk_error(_error: OSError) -> NoReturn:
        _raise_source_unavailable(
            field_name=field_name, source_instance=source_instance
        )

    for dirpath, dirnames, filenames in os.walk(
        directory, followlinks=False, onerror=_on_walk_error
    ):
        cancellation.check()
        current = Path(dirpath)
        dirnames[:] = sorted(
            name for name in dirnames if not name.startswith(".")
        )
        for name in dirnames:
            child = current / name
            info = _lstat_required(
                child, field_name=field_name, source_instance=source_instance
            )
            if stat.S_ISLNK(info.st_mode):
                raise _cursor_error(
                    "cursor artifact directory contains a symlink",
                    reason="SOURCE_CONTAINMENT",
                    field_name=field_name,
                    source_instance=source_instance,
                )
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            cancellation.check()
            child = current / name
            info = _lstat_required(
                child, field_name=field_name, source_instance=source_instance
            )
            if stat.S_ISLNK(info.st_mode):
                raise _cursor_error(
                    "cursor artifact file must not be a symlink",
                    reason="SOURCE_CONTAINMENT",
                    field_name=field_name,
                    source_instance=source_instance,
                )
            if not stat.S_ISREG(info.st_mode):
                raise _cursor_error(
                    "cursor artifact must be a regular file",
                    reason="SOURCE_CONTAINMENT",
                    field_name=field_name,
                    source_instance=source_instance,
                )
            try:
                resolved = child.resolve(strict=True)
            except OSError:
                _raise_source_unavailable(
                    field_name=field_name, source_instance=source_instance
                )
            if not resolved.is_relative_to(root):
                raise _cursor_error(
                    "cursor artifact escapes the configured source root",
                    reason="SOURCE_CONTAINMENT",
                    field_name=field_name,
                    source_instance=source_instance,
                )
            found.append(child)
    return tuple(sorted(found, key=lambda item: item.as_posix()))


def _scan_transcripts(
    root: Path,
    *,
    include_subagents: bool,
    source_instance: str,
    cancellation: CancellationToken,
) -> tuple[tuple[TranscriptSpec, ...], int, int]:
    """Discover transcript files deterministically without reading contents."""

    specs: list[TranscriptSpec] = []
    subagents_excluded = 0
    compaction_excluded = 0
    cancellation.check()
    for project_entry in _iter_directory(
        root, field_name="root", source_instance=source_instance
    ):
        cancellation.check()
        if project_entry.name.startswith("."):
            continue
        project_info = _lstat_required(
            project_entry, field_name="root", source_instance=source_instance
        )
        if stat.S_ISLNK(project_info.st_mode):
            raise _cursor_error(
                "cursor project entry must not be a symlink",
                reason="SOURCE_CONTAINMENT",
                field_name="root",
                source_instance=source_instance,
            )
        if not stat.S_ISDIR(project_info.st_mode):
            continue
        project = safe_name(
            project_entry.name,
            field_name="project",
            reason=REASON_LAYOUT_INVALID,
            max_chars=256,
            source_instance=source_instance,
        )
        transcripts_dir = project_entry / TRANSCRIPTS_DIR
        transcripts_info = _lstat_optional(
            transcripts_dir,
            field_name="agent-transcripts",
            source_instance=source_instance,
        )
        if transcripts_info is None:
            continue
        if stat.S_ISLNK(transcripts_info.st_mode):
            raise _cursor_error(
                "cursor transcripts directory must not be a symlink",
                reason="SOURCE_CONTAINMENT",
                field_name="agent-transcripts",
                source_instance=source_instance,
            )
        if not stat.S_ISDIR(transcripts_info.st_mode):
            raise _cursor_error(
                "cursor transcript layout is unsupported",
                reason=REASON_LAYOUT_INVALID,
                field_name="agent-transcripts",
                source_instance=source_instance,
            )
        for session_entry in _iter_directory(
            transcripts_dir,
            field_name="agent-transcripts",
            source_instance=source_instance,
        ):
            cancellation.check()
            if session_entry.name.startswith("."):
                continue
            session_info = _lstat_required(
                session_entry,
                field_name="agent-transcripts",
                source_instance=source_instance,
            )
            if stat.S_ISLNK(session_info.st_mode):
                raise _cursor_error(
                    "cursor session directory must not be a symlink",
                    reason="SOURCE_CONTAINMENT",
                    field_name="agent-transcripts",
                    source_instance=source_instance,
                )
            if not stat.S_ISDIR(session_info.st_mode):
                raise _cursor_error(
                    "cursor transcript layout is unsupported",
                    reason=REASON_LAYOUT_INVALID,
                    field_name="agent-transcripts",
                    source_instance=source_instance,
                )
            session_id = safe_name(
                session_entry.name,
                field_name="session",
                reason=REASON_LAYOUT_INVALID,
                max_chars=MAX_SESSION_ID_CHARS,
                source_instance=source_instance,
            )
            main_path = session_entry / f"{session_id}.jsonl"
            _require_contained_components(
                main_path, root, source_instance=source_instance, field_name="transcript"
            )
            main_info = _lstat_optional(
                main_path, field_name="transcript", source_instance=source_instance
            )
            if main_info is None or not stat.S_ISREG(main_info.st_mode):
                raise _cursor_error(
                    "cursor session is missing its main transcript",
                    reason=REASON_LAYOUT_INVALID,
                    field_name="agent-transcripts",
                    source_instance=source_instance,
                )
            specs.append(
                TranscriptSpec(
                    project=project,
                    session_id=session_id,
                    relative_path=main_path.relative_to(root).as_posix(),
                    is_subagent=False,
                )
            )
            subagents_dir = session_entry / SUBAGENTS_DIR
            subagents_info = _lstat_optional(
                subagents_dir,
                field_name="subagents",
                source_instance=source_instance,
            )
            if subagents_info is not None:
                if stat.S_ISLNK(subagents_info.st_mode):
                    raise _cursor_error(
                        "cursor subagent directory must not be a symlink",
                        reason="SOURCE_CONTAINMENT",
                        field_name="subagents",
                        source_instance=source_instance,
                    )
                if not stat.S_ISDIR(subagents_info.st_mode):
                    raise _cursor_error(
                        "cursor subagent layout is unsupported",
                        reason=REASON_LAYOUT_INVALID,
                        field_name="subagents",
                        source_instance=source_instance,
                    )
                subagent_files = _iter_artifacts(
                    subagents_dir,
                    root=root,
                    source_instance=source_instance,
                    field_name="subagents",
                    cancellation=cancellation,
                )
                for subagent_file in subagent_files:
                    cancellation.check()
                    if subagent_file.suffix != ".jsonl":
                        continue
                    if not include_subagents:
                        subagents_excluded += 1
                        continue
                    relative_part = (
                        subagent_file.relative_to(subagents_dir)
                        .with_suffix("")
                        .as_posix()
                    )
                    sub_session_id = safe_name(
                        f"{session_id}/{SUBAGENTS_DIR}/{relative_part}",
                        field_name="subagent_session",
                        reason=REASON_LAYOUT_INVALID,
                        max_chars=MAX_SESSION_ID_CHARS,
                        source_instance=source_instance,
                    )
                    specs.append(
                        TranscriptSpec(
                            project=project,
                            session_id=sub_session_id,
                            relative_path=subagent_file.relative_to(root).as_posix(),
                            is_subagent=True,
                            parent_session_id=session_id,
                        )
                    )
            compaction_dir = session_entry / COMPACTION_DIR
            compaction_info = _lstat_optional(
                compaction_dir,
                field_name="compaction",
                source_instance=source_instance,
            )
            if compaction_info is not None:
                if stat.S_ISLNK(compaction_info.st_mode):
                    raise _cursor_error(
                        "cursor compaction directory must not be a symlink",
                        reason="SOURCE_CONTAINMENT",
                        field_name="compaction",
                        source_instance=source_instance,
                    )
                if not stat.S_ISDIR(compaction_info.st_mode):
                    raise _cursor_error(
                        "cursor compaction layout is unsupported",
                        reason=REASON_LAYOUT_INVALID,
                        field_name="compaction",
                        source_instance=source_instance,
                    )
                compaction_excluded += len(
                    _iter_artifacts(
                        compaction_dir,
                        root=root,
                        source_instance=source_instance,
                        field_name="compaction",
                        cancellation=cancellation,
                    )
                )
    seen_sessions: set[str] = set()
    for spec in specs:
        cancellation.check()
        if spec.session_id in seen_sessions:
            raise _cursor_error(
                "cursor session id is duplicated across transcripts",
                reason=REASON_DUPLICATE_SESSION,
                field_name="session",
                source_instance=source_instance,
            )
        seen_sessions.add(spec.session_id)
    ordered = tuple(
        sorted(
            specs,
            key=lambda item: (item.project, item.session_id, item.relative_path),
        )
    )
    return ordered, subagents_excluded, compaction_excluded


def _record_timestamp(
    record: Mapping[str, object],
    message: Mapping[str, object],
    *,
    field_name: str,
    source_instance: str,
) -> str | None:
    for container, key in (
        (record, "timestamp"),
        (record, "create_time"),
        (message, "timestamp"),
        (message, "create_time"),
    ):
        if key not in container:
            continue
        value = container.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or not value:
            raise _cursor_error(
                "cursor transcript timestamp is invalid",
                reason=REASON_RECORD_INVALID,
                field_name=f"{field_name}.{key}",
                source_instance=source_instance,
            )
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            raise _cursor_error(
                "cursor transcript timestamp is invalid",
                reason=REASON_RECORD_INVALID,
                field_name=f"{field_name}.{key}",
                source_instance=source_instance,
            ) from None
        if parsed.tzinfo is None:
            raise _cursor_error(
                "cursor transcript timestamp must include a timezone",
                reason=REASON_RECORD_INVALID,
                field_name=f"{field_name}.{key}",
                source_instance=source_instance,
            )
        return value
    return None


def _parse_transcript(
    raw: bytes,
    *,
    source_instance: str,
    cancellation: CancellationToken,
) -> tuple[tuple[ParsedRecord, ...], int, int]:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise _cursor_error(
            "cursor transcript is not valid UTF-8",
            reason=REASON_RECORD_INVALID,
            field_name="transcript",
            source_instance=source_instance,
        ) from None
    records: list[ParsedRecord] = []
    skipped_blocks = 0
    skipped_records = 0
    record_index = 0
    # Split on LF only. Python's str.splitlines() also splits on Unicode line
    # separators (U+2028, U+2029, U+0085) that are valid inside JSON strings.
    for line_number, raw_line in enumerate(text.split("\n"), 1):
        cancellation.check()
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if not line.strip():
            continue
        field_name = f"records[{line_number}]"
        try:
            payload = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            raise _cursor_error(
                "cursor transcript record is not valid JSON",
                reason=REASON_RECORD_INVALID,
                field_name=field_name,
                source_instance=source_instance,
            ) from None
        if not isinstance(payload, Mapping):
            raise _cursor_error(
                "cursor transcript record must be an object",
                reason=REASON_RECORD_INVALID,
                field_name=field_name,
                source_instance=source_instance,
            )
        role = safe_name(
            payload.get("role"),
            field_name=f"{field_name}.role",
            reason=REASON_RECORD_INVALID,
            max_chars=64,
            source_instance=source_instance,
        )
        message = payload.get("message")
        if not isinstance(message, Mapping):
            raise _cursor_error(
                "cursor transcript record message must be an object",
                reason=REASON_RECORD_INVALID,
                field_name=f"{field_name}.message",
                source_instance=source_instance,
            )
        content = message.get("content")
        text_blocks: list[str] = []
        if isinstance(content, str):
            if content:
                text_blocks.append(content)
        elif isinstance(content, list):
            for block_index, block in enumerate(content):
                block_field = f"{field_name}.message.content[{block_index}]"
                if not isinstance(block, Mapping):
                    raise _cursor_error(
                        "cursor transcript content block must be an object",
                        reason=REASON_RECORD_INVALID,
                        field_name=block_field,
                        source_instance=source_instance,
                    )
                block_type = block.get("type")
                if not isinstance(block_type, str) or not block_type:
                    raise _cursor_error(
                        "cursor transcript content block type is invalid",
                        reason=REASON_RECORD_INVALID,
                        field_name=f"{block_field}.type",
                        source_instance=source_instance,
                    )
                if block_type == "text":
                    block_text = block.get("text")
                    if not isinstance(block_text, str):
                        raise _cursor_error(
                            "cursor transcript text block is invalid",
                            reason=REASON_RECORD_INVALID,
                            field_name=f"{block_field}.text",
                            source_instance=source_instance,
                        )
                    if block_text:
                        text_blocks.append(block_text)
                else:
                    # Non-text blocks (tool calls, images, etc.) are ignored
                    # by default and counted; their payload is never read.
                    skipped_blocks += 1
        else:
            raise _cursor_error(
                "cursor transcript message content is invalid",
                reason=REASON_RECORD_INVALID,
                field_name=f"{field_name}.message.content",
                source_instance=source_instance,
            )
        timestamp = _record_timestamp(
            payload,
            message,
            field_name=field_name,
            source_instance=source_instance,
        )
        joined = "\n\n".join(text_blocks)
        if not joined.strip():
            skipped_records += 1
        records.append(
            ParsedRecord(
                index=record_index,
                role=role,
                text=joined,
                timestamp=timestamp,
            )
        )
        record_index += 1
    return tuple(records), skipped_blocks, skipped_records


def _session_digest(records: tuple[ParsedRecord, ...]) -> str:
    digest = hashlib.sha256()
    for record in records:
        digest.update(record.role.encode("utf-8"))
        digest.update(b"\0")
        digest.update(record.text.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


def _redacted_string(
    record: Mapping[str, object],
    key: str,
    *,
    field_name: str,
    source_instance: str,
) -> str:
    value = record.get(key)
    if not isinstance(value, str):
        raise _cursor_error(
            "policy redaction produced an invalid turn field",
            reason="POLICY_REDACTION_INVALID",
            field_name=field_name,
            source_instance=source_instance,
        )
    return value


class CursorTranscriptAdapter(FirstPartyAdapter):
    """Read-only Cursor agent-transcript adapter for ``kind: session``."""

    connector_id = CONNECTOR_ID
    version = CONNECTOR_VERSION
    source_kinds = ("session",)
    document_schema_versions = (DOCUMENT_SCHEMA_VERSION,)
    turn_schema_versions = (TURN_SCHEMA_VERSION,)
    capabilities = frozenset(
        {
            "full_snapshot",
            "agent_transcript",
            "containment_safe_transcripts",
            "tombstone_filtered",
            "screening_presets",
        }
    )

    def describe(self) -> ConnectorDescriptor:
        return validate_adapter_descriptor(super().describe())

    def _collect(self, request: CollectRequest, *, guard: object) -> ConnectorBatch:
        source = request.source
        started_at = request.clock.now().isoformat()
        options = dict(source.options)
        if "reduction_policy" in options:
            raise _cursor_error(
                "cursor transcript source does not support a reduction policy",
                reason=REASON_OPTION_UNSUPPORTED,
                field_name="source.options.reduction_policy",
                source_instance=source.id,
            )
        screening = resolve_screening_settings(options, field_name="source.options")
        mode = str(options.get("mode", FULL_SNAPSHOT))
        if mode not in BUILD_MODES:
            raise _cursor_error(
                "cursor transcript source mode is invalid",
                reason=REASON_MODE_INVALID,
                field_name="source.options.mode",
                source_instance=source.id,
            )
        if mode == DELTA:
            raise _cursor_error(
                "cursor transcript source mode is not supported",
                reason=REASON_MODE_UNSUPPORTED,
                field_name="source.options.mode",
                source_instance=source.id,
            )
        include_subagents = options.get(INCLUDE_SUBAGENTS_OPTION, False)
        if not isinstance(include_subagents, bool):
            raise _cursor_error(
                "cursor transcript option is invalid",
                reason=REASON_OPTION_INVALID,
                field_name=f"source.options.{INCLUDE_SUBAGENTS_OPTION}",
                source_instance=source.id,
            )
        try:
            root = Path(source.root).resolve(strict=True)
        except (FileNotFoundError, OSError):
            raise _cursor_error(
                "cursor transcript root is unavailable",
                reason="SOURCE_UNAVAILABLE",
                field_name="root",
                source_instance=source.id,
                code=ErrorCode.SOURCE_UNAVAILABLE,
            ) from None
        root_info = _lstat_required(
            root, field_name="root", source_instance=source.id
        )
        if not stat.S_ISDIR(root_info.st_mode):
            raise _cursor_error(
                "cursor transcript root must be a directory",
                reason="SOURCE_UNAVAILABLE",
                field_name="root",
                source_instance=source.id,
                code=ErrorCode.SOURCE_UNAVAILABLE,
            )
        max_file_bytes = int(
            getattr(request.limits, "max_file_bytes", 10 * 1024 * 1024)
        )
        max_sessions = int(
            getattr(request.limits, "max_documents_per_source", 100_000)
        )
        max_turns = int(getattr(request.limits, "max_snapshot_records", 100_000))

        specs, subagents_excluded, compaction_excluded = _scan_transcripts(
            root,
            include_subagents=include_subagents,
            source_instance=source.id,
            cancellation=request.cancellation,
        )
        if len(specs) > max_sessions:
            raise _cursor_error(
                "cursor transcript source exceeds its session limit",
                reason="DOCUMENT_LIMIT",
                field_name="limits.max_documents_per_source",
                source_instance=source.id,
            )

        turns_out: list[Turn] = []
        states_out: list[SessionSourceState] = []
        transcript_watermarks: list[dict[str, str]] = []
        tombstoned_sessions = 0
        screening_excluded_sessions = 0
        skipped_blocks_total = 0
        skipped_records_total = 0
        subagents_included = 0

        for spec in specs:
            request.cancellation.check()
            if is_tombstoned(request.tombstones, request.silo, spec.session_id) or (
                spec.parent_session_id is not None
                and is_tombstoned(
                    request.tombstones, request.silo, spec.parent_session_id
                )
            ):
                tombstoned_sessions += 1
                continue
            candidate = root.joinpath(*PurePosixPath(spec.relative_path).parts)
            raw = read_contained_bytes(
                candidate,
                root=root,
                max_bytes=max_file_bytes,
                field_name="transcript",
                source_instance=source.id,
            )
            file_sha = hashlib.sha256(raw).hexdigest()
            transcript_watermarks.append(
                {"path": spec.relative_path, "sha256": file_sha}
            )
            records, skipped_blocks, skipped_records = _parse_transcript(
                raw,
                source_instance=source.id,
                cancellation=request.cancellation,
            )
            skipped_blocks_total += skipped_blocks
            skipped_records_total += skipped_records
            digest = _session_digest(records)
            title = f"{spec.project} / {spec.session_id}"
            session_uri_value = session_uri(request.silo, spec.session_id)
            session_turns: list[Turn] = []
            session_sensitive = False
            for record in records:
                request.cancellation.check()
                if not record.text.strip():
                    continue
                if record.role == "user":
                    raw_prompt = record.text
                    raw_summary = ""
                else:
                    raw_prompt = ""
                    raw_summary = record.text
                field_name = f"records[{record.index}]"
                identifiers = (
                    Identifier(value=spec.session_id, kind="cursor_session"),
                    Identifier(value=spec.project, kind="cursor_project"),
                    Identifier(value=spec.relative_path, kind="cursor_transcript"),
                    Identifier(value=str(record.index), kind="cursor_record_index"),
                )
                redacted_fields = redact_turn_fields(
                    request.policy,
                    request.secrets,
                    silo=request.silo,
                    source_instance=source.id,
                    field_name=field_name,
                    payload={
                        "title": title,
                        "prompt": raw_prompt,
                        "summary": raw_summary,
                        "artifacts": [],
                        "files": [],
                    },
                    screening=screening,
                )
                if redacted_fields is None:
                    session_sensitive = True
                    continue
                if session_sensitive:
                    continue
                if len(turns_out) + len(session_turns) + 1 > max_turns:
                    raise _cursor_error(
                        "cursor transcript source exceeds its turn limit",
                        reason="DOCUMENT_LIMIT",
                        field_name="limits.max_snapshot_records",
                        source_instance=source.id,
                    )
                session_turns.append(
                    Turn(
                        schema_version = TURN_SCHEMA_VERSION,
                        uri=turn_uri(
                            request.silo,
                            spec.session_id,
                            turn_index=record.index,
                        ),
                        session_uri=session_uri_value,
                        silo=request.silo,
                        session_id=spec.session_id,
                        turn_index=record.index,
                        timestamp=record.timestamp,
                        title=_redacted_string(
                            redacted_fields,
                            "title",
                            field_name=f"{field_name}.title",
                            source_instance=source.id,
                        ),
                        prompt=_redacted_string(
                            redacted_fields,
                            "prompt",
                            field_name=f"{field_name}.prompt",
                            source_instance=source.id,
                        ),
                        summary=_redacted_string(
                            redacted_fields,
                            "summary",
                            field_name=f"{field_name}.summary",
                            source_instance=source.id,
                        ),
                        files=(),
                        artifacts=(),
                        low_value=record.role not in {"user", "assistant"},
                        interrupted=False,
                        identifiers=identifiers,
                        legacy_aliases=(),
                        content_sha256=digest,
                        turn_id=None,
                    )
                )
            if session_sensitive:
                screening_excluded_sessions += 1
                continue
            turns_out.extend(session_turns)
            if spec.is_subagent:
                subagents_included += 1
            states_out.append(
                SessionSourceState(
                    silo=request.silo,
                    session_id=spec.session_id,
                    source_instance=source.id,
                    producer_id=source.id,
                    complete=True,
                    turn_count=len(session_turns),
                    content_sha256=digest,
                    source_revision=file_sha,
                    observed_at=started_at,
                )
            )

        completed_at = request.clock.now().isoformat()
        policy_fingerprint = request.policy.describe().fingerprint
        counters = RunCounters(
            scanned=len(specs),
            indexed=len(turns_out),
            skipped=(
                tombstoned_sessions
                + screening_excluded_sessions
                + skipped_records_total
            ),
        )
        completeness = Completeness(complete=True, coverage="full")
        watermark = fingerprint_json(transcript_watermarks)
        descriptor = self.describe()
        checkpoint_payload: dict[str, object] = {
            "source": source.id,
            "connector": descriptor.id,
            "connector_version": descriptor.version,
            "policy": policy_fingerprint,
            "root": str(root),
            "options": options,
            "transcripts": [spec.relative_path for spec in specs],
            "include_subagents": include_subagents,
        }
        state = SourceState(
            source_instance=source.id,
            connector=descriptor.id,
            connector_version=descriptor.version,
            status="OK",
            started_at=started_at,
            completed_at=completed_at,
            watermark=watermark,
            checkpoint_fingerprint=fingerprint_json(checkpoint_payload),
            record_count=len(turns_out),
            error_codes=(),
            refresh_owner=None,
            expected_refresh_seconds=source.expected_refresh_seconds,
            freshness_deadline=None,
            policy_fingerprint=policy_fingerprint,
            resolved_revision=None,
            dirty=False,
            completeness=completeness,
            counters=counters,
            prune_outcome=_not_requested(),
        )
        warnings: list[str] = []
        if tombstoned_sessions:
            warnings.append(WARNING_TOMBSTONED)
        if subagents_excluded:
            warnings.append(WARNING_SUBAGENTS_EXCLUDED)
        if compaction_excluded:
            warnings.append(WARNING_COMPACTION_EXCLUDED)
        if skipped_blocks_total:
            warnings.append(WARNING_NON_TEXT_BLOCKS)
        if skipped_records_total:
            warnings.append(WARNING_EMPTY_RECORDS)
        return ConnectorBatch(
            documents=(),
            turns=tuple(turns_out),
            state=state,
            warnings=tuple(warnings),
            stats={
                "transcripts_scanned": len(specs),
                "sessions": len(states_out),
                "turns": len(turns_out),
                "skipped_blocks": skipped_blocks_total,
                "skipped_records": skipped_records_total,
                "subagents_included": subagents_included,
                "subagents_excluded": subagents_excluded,
                "compaction_artifacts_excluded": compaction_excluded,
                "tombstoned_sessions": tombstoned_sessions,
                "screening_excluded_sessions": screening_excluded_sessions,
                "screening_preset": screening.preset,
                "include_subagents": 1 if include_subagents else 0,
                "network_attempts": guard.attempts,
                "required": 1 if source.required else 0,
            },
            completeness=completeness,
            counters=counters,
            prune=_not_requested(),
            mode=mode,
            session_states=tuple(states_out),
        )


__all__ = [
    "CONNECTOR_ID",
    "CONNECTOR_VERSION",
    "INCLUDE_SUBAGENTS_OPTION",
    "CursorTranscriptAdapter",
    "ParsedRecord",
    "TranscriptSpec",
]
