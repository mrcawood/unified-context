"""omp agent-session adapter (``firstparty.omp``).

Reads a read-only omp state root shaped as::

    <root>/agent/sessions/<encoded-project>/<session>.jsonl

Only regular non-dot ``*.jsonl`` files one directory level below
``<root>/agent/sessions`` are read.  Nested directories (per-session
``blobs/``, logs, terminal sessions, state databases, caches, config), dotfile
entries, and non-``.jsonl`` files are ignored.  Symlinked files or path
components inside the source tree and paths escaping the configured root fail
closed with ``SOURCE_CONTAINMENT``.

Each JSONL file is a sequence of event objects with a top-level ``type`` and
an optional ISO-8601 ``timestamp`` with timezone.  Exactly one ``session``
record (integer ``version`` 3, non-empty ``id``) is required.  ``message``
records carry a ``message`` object with a ``role`` string and ``content``
string-or-block-list; only ``user`` and ``assistant`` roles are projected and
only ``text`` blocks contribute turn text.  Unknown record types, non-text
blocks (``thinking``, ``toolCall``, future types), and other roles are ignored
and counted; their payloads are never read.  Malformed JSON, malformed known
record/block shapes, invalid timestamps, symlink escapes, and oversized files
fail closed with content-safe errors.  No source file is ever modified and no
network access is attempted.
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
from unified_context_core.screening import (
    SCREENING_PERMISSIVE_ACK_OPTION,
    SCREENING_PRESET_OPTION,
    resolve_screening_settings,
)

from .contract import (
    ADAPTER_VERSION,
    FirstPartyAdapter,
    adapter_error,
    read_contained_bytes,
    safe_name,
    validate_adapter_descriptor,
)

CONNECTOR_ID = "firstparty.omp"
CONNECTOR_VERSION = ADAPTER_VERSION
AGENT_DIR = "agent"
SESSIONS_DIR = "agent/sessions"
SUPPORTED_VERSION = 3

REASON_RECORD_INVALID = "OMP_RECORD_INVALID"
REASON_LAYOUT_INVALID = "OMP_LAYOUT_INVALID"
REASON_DUPLICATE_SESSION = "OMP_SESSION_DUPLICATE"
REASON_VERSION_UNSUPPORTED = "OMP_VERSION_UNSUPPORTED"
REASON_OPTION_UNSUPPORTED = "SOURCE_OPTION_UNSUPPORTED"
REASON_MODE_INVALID = "SOURCE_MODE_INVALID"
REASON_MODE_UNSUPPORTED = "SOURCE_MODE_UNSUPPORTED"

WARNING_TOMBSTONED = "TOMBSTONED_SESSION_SKIPPED"
WARNING_NON_TEXT_BLOCKS = "OMP_NON_TEXT_BLOCKS_SKIPPED"
WARNING_EMPTY_RECORDS = "OMP_EMPTY_RECORDS_SKIPPED"
WARNING_NON_MESSAGE_RECORDS = "OMP_NON_MESSAGE_RECORDS_SKIPPED"

ALLOWED_OPTIONS = frozenset(
    {"mode", SCREENING_PRESET_OPTION, SCREENING_PERMISSIVE_ACK_OPTION}
)


def _omp_error(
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
    file_stem: str
    relative_path: str


@dataclass(frozen=True)
class ParsedRecord:
    index: int
    role: str
    text: str
    timestamp: str | None


def _not_requested() -> PruneOutcome:
    return PruneOutcome("NOT_REQUESTED")


def _raise_source_unavailable(*, field_name: str, source_instance: str) -> NoReturn:
    raise _omp_error(
        "omp session source path is unavailable",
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
        raise _omp_error(
            "omp session path escapes the configured source root",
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
            raise _omp_error(
                "omp session path contains a symlink",
                reason="SOURCE_CONTAINMENT",
                field_name=field_name,
                source_instance=source_instance,
            )


def _scan_transcripts(
    root: Path,
    *,
    source_instance: str,
    cancellation: CancellationToken,
) -> tuple[TranscriptSpec, ...]:
    """Discover omp session JSONL files deterministically without reading."""

    cancellation.check()
    agent_dir = root / AGENT_DIR
    agent_info = _lstat_optional(
        agent_dir, field_name="agent", source_instance=source_instance
    )
    if agent_info is None:
        raise _omp_error(
            "omp source is missing the agent directory",
            reason=REASON_LAYOUT_INVALID,
            field_name="agent",
            source_instance=source_instance,
        )
    if stat.S_ISLNK(agent_info.st_mode):
        raise _omp_error(
            "omp agent path must not be a symlink",
            reason="SOURCE_CONTAINMENT",
            field_name="agent",
            source_instance=source_instance,
        )
    if not stat.S_ISDIR(agent_info.st_mode):
        raise _omp_error(
            "omp agent layout is unsupported",
            reason=REASON_LAYOUT_INVALID,
            field_name="agent",
            source_instance=source_instance,
        )
    sessions_info = _lstat_optional(
        agent_dir / "sessions",
        field_name=SESSIONS_DIR,
        source_instance=source_instance,
    )
    if sessions_info is None:
        raise _omp_error(
            "omp source is missing the agent sessions directory",
            reason=REASON_LAYOUT_INVALID,
            field_name=SESSIONS_DIR,
            source_instance=source_instance,
        )
    if stat.S_ISLNK(sessions_info.st_mode):
        raise _omp_error(
            "omp sessions directory must not be a symlink",
            reason="SOURCE_CONTAINMENT",
            field_name=SESSIONS_DIR,
            source_instance=source_instance,
        )
    if not stat.S_ISDIR(sessions_info.st_mode):
        raise _omp_error(
            "omp sessions layout is unsupported",
            reason=REASON_LAYOUT_INVALID,
            field_name=SESSIONS_DIR,
            source_instance=source_instance,
        )
    sessions_dir = agent_dir / "sessions"
    specs: list[TranscriptSpec] = []
    for project_entry in _iter_directory(
        sessions_dir, field_name=SESSIONS_DIR, source_instance=source_instance
    ):
        cancellation.check()
        project_info = _lstat_required(
            project_entry, field_name=SESSIONS_DIR, source_instance=source_instance
        )
        if stat.S_ISLNK(project_info.st_mode):
            raise _omp_error(
                "omp project entry must not be a symlink",
                reason="SOURCE_CONTAINMENT",
                field_name=SESSIONS_DIR,
                source_instance=source_instance,
            )
        if project_entry.name.startswith("."):
            continue
        if not stat.S_ISDIR(project_info.st_mode):
            # Non-directory entries directly under agent/sessions (for example
            # state indexes or logs) are not project transcript directories.
            continue
        project = safe_name(
            project_entry.name,
            field_name="project",
            reason=REASON_LAYOUT_INVALID,
            max_chars=256,
            source_instance=source_instance,
        )
        _require_contained_components(
            project_entry,
            root,
            source_instance=source_instance,
            field_name="project",
        )
        for file_entry in _iter_directory(
            project_entry, field_name="project", source_instance=source_instance
        ):
            cancellation.check()
            file_info = _lstat_required(
                file_entry, field_name="project", source_instance=source_instance
            )
            if stat.S_ISLNK(file_info.st_mode):
                raise _omp_error(
                    "omp transcript file must not be a symlink",
                    reason="SOURCE_CONTAINMENT",
                    field_name="project",
                    source_instance=source_instance,
                )
            if file_entry.name.startswith("."):
                continue
            if not stat.S_ISREG(file_info.st_mode):
                # Nested directories such as per-session blobs/ and other
                # non-regular entries are ignored, never traversed.
                continue
            if file_entry.suffix != ".jsonl":
                continue
            _require_contained_components(
                file_entry,
                root,
                source_instance=source_instance,
                field_name="transcript",
            )
            try:
                resolved = file_entry.resolve(strict=True)
            except OSError:
                _raise_source_unavailable(
                    field_name="transcript", source_instance=source_instance
                )
            if not resolved.is_relative_to(root):
                raise _omp_error(
                    "omp transcript file escapes the configured source root",
                    reason="SOURCE_CONTAINMENT",
                    field_name="transcript",
                    source_instance=source_instance,
                )
            file_stem = safe_name(
                file_entry.name[: -len(".jsonl")],
                field_name="session",
                reason=REASON_LAYOUT_INVALID,
                max_chars=MAX_SESSION_ID_CHARS,
                source_instance=source_instance,
            )
            specs.append(
                TranscriptSpec(
                    project=project,
                    file_stem=file_stem,
                    relative_path=file_entry.relative_to(root).as_posix(),
                )
            )
    return tuple(
        sorted(specs, key=lambda item: (item.project, item.relative_path))
    )


def _validated_timestamp(
    payload: Mapping[str, object],
    *,
    field_name: str,
    source_instance: str,
) -> str | None:
    if "timestamp" not in payload:
        return None
    value = payload.get("timestamp")
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise _omp_error(
            "omp transcript timestamp is invalid",
            reason=REASON_RECORD_INVALID,
            field_name=f"{field_name}.timestamp",
            source_instance=source_instance,
        )
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise _omp_error(
            "omp transcript timestamp is invalid",
            reason=REASON_RECORD_INVALID,
            field_name=f"{field_name}.timestamp",
            source_instance=source_instance,
        ) from None
    if parsed.tzinfo is None:
        raise _omp_error(
            "omp transcript timestamp must include a timezone",
            reason=REASON_RECORD_INVALID,
            field_name=f"{field_name}.timestamp",
            source_instance=source_instance,
        )
    return value


def _peek_session_id(raw: bytes, *, source_instance: str) -> str | None:
    """Best-effort session id lookup used only for pre-validation tombstones.

    This never raises and never validates the payload: a missing, malformed, or
    invalid header simply returns ``None`` so the full fail-closed parser
    decides the outcome later.
    """

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    for raw_line in text.split("\n"):
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            return None
        if not isinstance(payload, Mapping):
            return None
        if payload.get("type") == "session":
            raw_id = payload.get("id")
            if not isinstance(raw_id, str) or not raw_id:
                return None
            try:
                return safe_name(
                    raw_id,
                    field_name="records.session.id",
                    reason=REASON_RECORD_INVALID,
                    max_chars=MAX_SESSION_ID_CHARS,
                    source_instance=source_instance,
                )
            except CoreError:
                return None
    return None


def _parse_transcript(
    raw: bytes,
    *,
    source_instance: str,
    cancellation: CancellationToken,
) -> tuple[str, tuple[ParsedRecord, ...], int, int, int, int]:
    """Parse one omp session JSONL file.

    Returns ``(session_id, records, skipped_blocks, skipped_records,
    empty_records, non_message_records)``.
    """

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise _omp_error(
            "omp transcript is not valid UTF-8",
            reason=REASON_RECORD_INVALID,
            field_name="transcript",
            source_instance=source_instance,
        ) from None
    session_id: str | None = None
    records: list[ParsedRecord] = []
    skipped_blocks = 0
    skipped_records = 0
    empty_records = 0
    non_message_records = 0
    record_index = 0
    # Split on LF only. Python's str.splitlines() also splits on Unicode line
    # separators (U+2028, U+2029, U+0085) valid inside JSON strings.
    for line_number, raw_line in enumerate(text.split("\n"), 1):
        cancellation.check()
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if not line.strip():
            continue
        field_name = f"records[{line_number}]"
        try:
            payload = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            raise _omp_error(
                "omp transcript record is not valid JSON",
                reason=REASON_RECORD_INVALID,
                field_name=field_name,
                source_instance=source_instance,
            ) from None
        if not isinstance(payload, Mapping):
            raise _omp_error(
                "omp transcript record must be an object",
                reason=REASON_RECORD_INVALID,
                field_name=field_name,
                source_instance=source_instance,
            )
        timestamp = _validated_timestamp(
            payload, field_name=field_name, source_instance=source_instance
        )
        record_type = safe_name(
            payload.get("type"),
            field_name=f"{field_name}.type",
            reason=REASON_RECORD_INVALID,
            max_chars=64,
            source_instance=source_instance,
        )
        if record_type == "session":
            if session_id is not None:
                raise _omp_error(
                    "omp transcript contains multiple session records",
                    reason=REASON_LAYOUT_INVALID,
                    field_name=f"{field_name}.type",
                    source_instance=source_instance,
                )
            version = payload.get("version")
            if (
                isinstance(version, bool)
                or not isinstance(version, int)
                or version != SUPPORTED_VERSION
            ):
                raise _omp_error(
                    "omp transcript session version is not supported",
                    reason=REASON_VERSION_UNSUPPORTED,
                    field_name=f"{field_name}.version",
                    source_instance=source_instance,
                )
            session_id = safe_name(
                payload.get("id"),
                field_name=f"{field_name}.id",
                reason=REASON_RECORD_INVALID,
                max_chars=MAX_SESSION_ID_CHARS,
                source_instance=source_instance,
            )
            record_index += 1
            continue
        if record_type == "message":
            message = payload.get("message")
            if not isinstance(message, Mapping):
                raise _omp_error(
                    "omp transcript record message must be an object",
                    reason=REASON_RECORD_INVALID,
                    field_name=f"{field_name}.message",
                    source_instance=source_instance,
                )
            role = safe_name(
                message.get("role"),
                field_name=f"{field_name}.message.role",
                reason=REASON_RECORD_INVALID,
                max_chars=64,
                source_instance=source_instance,
            )
            if role not in {"user", "assistant"}:
                # Tool results and other roles are skipped without reading
                # their content payloads.
                skipped_records += 1
                record_index += 1
                continue
            content = message.get("content")
            text_blocks: list[str] = []
            if isinstance(content, str):
                if content:
                    text_blocks.append(content)
            elif isinstance(content, list):
                for block_index, block in enumerate(content):
                    block_field = f"{field_name}.message.content[{block_index}]"
                    if not isinstance(block, Mapping):
                        raise _omp_error(
                            "omp transcript content block must be an object",
                            reason=REASON_RECORD_INVALID,
                            field_name=block_field,
                            source_instance=source_instance,
                        )
                    block_type = block.get("type")
                    if not isinstance(block_type, str) or not block_type:
                        raise _omp_error(
                            "omp transcript content block type is invalid",
                            reason=REASON_RECORD_INVALID,
                            field_name=f"{block_field}.type",
                            source_instance=source_instance,
                        )
                    if block_type == "text":
                        block_text = block.get("text")
                        if not isinstance(block_text, str):
                            raise _omp_error(
                                "omp transcript text block is invalid",
                                reason=REASON_RECORD_INVALID,
                                field_name=f"{block_field}.text",
                                source_instance=source_instance,
                            )
                        if block_text:
                            text_blocks.append(block_text)
                    else:
                        # thinking, toolCall, and unknown/future block types
                        # are ignored and counted; payloads are never read.
                        skipped_blocks += 1
            else:
                raise _omp_error(
                    "omp transcript message content is invalid",
                    reason=REASON_RECORD_INVALID,
                    field_name=f"{field_name}.message.content",
                    source_instance=source_instance,
                )
            joined = "\n\n".join(text_blocks)
            if not joined.strip():
                skipped_records += 1
                empty_records += 1
            records.append(
                ParsedRecord(
                    index=record_index,
                    role=role,
                    text=joined,
                    timestamp=timestamp,
                )
            )
            record_index += 1
            continue
        # Every other record type (title, model_change, custom, unknown
        # future types, ...) is ignored and counted without reading payloads.
        non_message_records += 1
        record_index += 1
    if session_id is None:
        raise _omp_error(
            "omp transcript is missing a session record",
            reason=REASON_RECORD_INVALID,
            field_name="records",
            source_instance=source_instance,
        )
    return (
        session_id,
        tuple(records),
        skipped_blocks,
        skipped_records,
        empty_records,
        non_message_records,
    )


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
        raise _omp_error(
            "policy redaction produced an invalid turn field",
            reason="POLICY_REDACTION_INVALID",
            field_name=field_name,
            source_instance=source_instance,
        )
    return value


class OmpTranscriptAdapter(FirstPartyAdapter):
    """Read-only omp agent-session adapter for ``kind: session``."""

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
            raise _omp_error(
                "omp session source does not support a reduction policy",
                reason=REASON_OPTION_UNSUPPORTED,
                field_name="source.options.reduction_policy",
                source_instance=source.id,
            )
        screening = resolve_screening_settings(options, field_name="source.options")
        if set(options) - ALLOWED_OPTIONS:
            raise _omp_error(
                "omp session source contains an unsupported option",
                reason=REASON_OPTION_UNSUPPORTED,
                field_name="source.options",
                source_instance=source.id,
            )
        mode = options.get("mode", FULL_SNAPSHOT)
        if not isinstance(mode, str) or mode not in BUILD_MODES:
            raise _omp_error(
                "omp session source mode is invalid",
                reason=REASON_MODE_INVALID,
                field_name="source.options.mode",
                source_instance=source.id,
            )
        if mode == DELTA:
            raise _omp_error(
                "omp session source mode is not supported",
                reason=REASON_MODE_UNSUPPORTED,
                field_name="source.options.mode",
                source_instance=source.id,
            )
        if source.root is None:
            raise _omp_error(
                "omp session root is unavailable",
                reason="SOURCE_UNAVAILABLE",
                field_name="root",
                source_instance=source.id,
                code=ErrorCode.SOURCE_UNAVAILABLE,
            )
        try:
            root = Path(source.root).resolve(strict=True)
        except (FileNotFoundError, OSError):
            raise _omp_error(
                "omp session root is unavailable",
                reason="SOURCE_UNAVAILABLE",
                field_name="root",
                source_instance=source.id,
                code=ErrorCode.SOURCE_UNAVAILABLE,
            ) from None
        root_info = _lstat_required(root, field_name="root", source_instance=source.id)
        if not stat.S_ISDIR(root_info.st_mode):
            raise _omp_error(
                "omp session root must be a directory",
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

        specs = _scan_transcripts(
            root,
            source_instance=source.id,
            cancellation=request.cancellation,
        )
        if len(specs) > max_sessions:
            raise _omp_error(
                "omp session source exceeds its session limit",
                reason="DOCUMENT_LIMIT",
                field_name="limits.max_documents_per_source",
                source_instance=source.id,
            )

        turns_out: list[Turn] = []
        states_out: list[SessionSourceState] = []
        transcript_watermarks: list[dict[str, str]] = []
        seen_sessions: set[str] = set()
        tombstoned_sessions = 0
        screening_excluded_sessions = 0
        skipped_blocks_total = 0
        skipped_records_total = 0
        empty_records_total = 0
        non_message_records_total = 0

        for spec in specs:
            request.cancellation.check()
            if is_tombstoned(request.tombstones, request.silo, spec.file_stem):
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
            peeked_session_id = _peek_session_id(raw, source_instance=source.id)
            if peeked_session_id is not None and is_tombstoned(
                request.tombstones, request.silo, peeked_session_id
            ):
                tombstoned_sessions += 1
                continue
            (
                session_id,
                records,
                skipped_blocks,
                skipped_records,
                empty_records,
                non_message_records,
            ) = _parse_transcript(
                raw,
                source_instance=source.id,
                cancellation=request.cancellation,
            )
            if is_tombstoned(request.tombstones, request.silo, session_id):
                tombstoned_sessions += 1
                continue
            if session_id in seen_sessions:
                raise _omp_error(
                    "omp session id is duplicated across transcripts",
                    reason=REASON_DUPLICATE_SESSION,
                    field_name="session",
                    source_instance=source.id,
                )
            seen_sessions.add(session_id)
            transcript_watermarks.append(
                {"path": spec.relative_path, "sha256": file_sha}
            )
            skipped_blocks_total += skipped_blocks
            skipped_records_total += skipped_records
            empty_records_total += empty_records
            non_message_records_total += non_message_records
            digest = _session_digest(records)
            title = f"omp / {spec.project} / {session_id}"
            session_uri_value = session_uri(request.silo, session_id)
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
                    Identifier(value=session_id, kind="omp_session"),
                    Identifier(value=spec.project, kind="omp_project"),
                    Identifier(value=spec.relative_path, kind="omp_transcript"),
                    Identifier(value=str(record.index), kind="omp_record_index"),
                    Identifier(
                        value=str(SUPPORTED_VERSION), kind="omp_version"
                    ),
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
                    raise _omp_error(
                        "omp session source exceeds its turn limit",
                        reason="DOCUMENT_LIMIT",
                        field_name="limits.max_snapshot_records",
                        source_instance=source.id,
                    )
                session_turns.append(
                    Turn(
                        schema_version = TURN_SCHEMA_VERSION,
                        uri=turn_uri(
                            request.silo,
                            session_id,
                            turn_index=record.index,
                        ),
                        session_uri=session_uri_value,
                        silo=request.silo,
                        session_id=session_id,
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
            states_out.append(
                SessionSourceState(
                    silo=request.silo,
                    session_id=session_id,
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
                + non_message_records_total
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
        if non_message_records_total:
            warnings.append(WARNING_NON_MESSAGE_RECORDS)
        if skipped_blocks_total:
            warnings.append(WARNING_NON_TEXT_BLOCKS)
        if empty_records_total:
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
                "non_message_records_skipped": non_message_records_total,
                "tombstoned_sessions": tombstoned_sessions,
                "screening_excluded_sessions": screening_excluded_sessions,
                "screening_preset": screening.preset,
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
    "SUPPORTED_VERSION",
    "OmpTranscriptAdapter",
    "ParsedRecord",
    "TranscriptSpec",
]
