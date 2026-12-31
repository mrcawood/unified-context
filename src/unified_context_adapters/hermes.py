"""Hermes session export adapter (``firstparty.hermes``).

Reads read-only export files produced by ``hermes sessions export --format
jsonl``.  The configured source root contains top-level regular non-dot
``*.jsonl`` files; each non-empty line is one full session object with an
``id`` and a ``messages`` list.  Live state databases, memories, skills,
configuration, telemetry, and credentials are never read.

Messages with ``user`` and ``assistant`` roles are projected to turns, other
roles are skipped and counted.  ``active``/``compacted`` flags mark rewound or
inactive rows, which are never emitted.  Malformed JSON, non-object records,
malformed message/block shapes, invalid timestamps, invalid layout, duplicate
session IDs, and symlink escapes fail closed with content-safe errors.  No
source file is ever modified and no network access is attempted.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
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

CONNECTOR_ID = "firstparty.hermes"
CONNECTOR_VERSION = ADAPTER_VERSION
EXPORT_SUFFIX = ".jsonl"
DEFAULT_PROJECTED_ROLES = frozenset({"user", "assistant"})
MAX_ROLE_CHARS = 64
MAX_SOURCE_CHARS = 128

REASON_RECORD_INVALID = "HERMES_RECORD_INVALID"
REASON_LAYOUT_INVALID = "HERMES_LAYOUT_INVALID"
REASON_DUPLICATE_SESSION = "HERMES_SESSION_DUPLICATE"
REASON_OPTION_UNSUPPORTED = "SOURCE_OPTION_UNSUPPORTED"
REASON_MODE_INVALID = "SOURCE_MODE_INVALID"
REASON_MODE_UNSUPPORTED = "SOURCE_MODE_UNSUPPORTED"

WARNING_TOMBSTONED = "TOMBSTONED_SESSION_SKIPPED"
WARNING_NON_TEXT_BLOCKS = "HERMES_NON_TEXT_BLOCKS_SKIPPED"
WARNING_EMPTY_RECORDS = "HERMES_EMPTY_RECORDS_SKIPPED"
WARNING_INACTIVE_RECORDS = "HERMES_INACTIVE_RECORDS_SKIPPED"

_ALLOWED_OPTIONS = frozenset(
    {"mode", SCREENING_PRESET_OPTION, SCREENING_PERMISSIVE_ACK_OPTION}
)
_OPTION_KEY_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def _hermes_error(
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
class ParsedMessage:
    """One parsed Hermes message row in positional order."""

    index: int
    role: str
    text: str
    timestamp: str | None
    skip_reason: str | None


@dataclass(frozen=True)
class ParsedSession:
    session_id: str
    title: str
    source: str | None
    messages: tuple[ParsedMessage, ...]
    skipped_blocks: int
    skipped_records: int
    empty_records: int
    inactive_records: int


def _not_requested() -> PruneOutcome:
    return PruneOutcome("NOT_REQUESTED")


def _raise_source_unavailable(*, field_name: str, source_instance: str) -> NoReturn:
    raise _hermes_error(
        "hermes export source path is unavailable",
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
        raise _hermes_error(
            "hermes export path escapes the configured source root",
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
            raise _hermes_error(
                "hermes export path contains a symlink",
                reason="SOURCE_CONTAINMENT",
                field_name=field_name,
                source_instance=source_instance,
            )


def _discover_exports(
    root: Path,
    *,
    source_instance: str,
    cancellation: CancellationToken,
) -> tuple[str, ...]:
    """Deterministically list top-level non-dot ``*.jsonl`` export files."""

    cancellation.check()
    exports: list[str] = []
    for entry in _iter_directory(
        root, field_name="root", source_instance=source_instance
    ):
        cancellation.check()
        if entry.name.startswith("."):
            continue
        info = _lstat_required(
            entry, field_name="root", source_instance=source_instance
        )
        if stat.S_ISLNK(info.st_mode):
            raise _hermes_error(
                "hermes export entry must not be a symlink",
                reason="SOURCE_CONTAINMENT",
                field_name="root",
                source_instance=source_instance,
            )
        if not stat.S_ISREG(info.st_mode):
            raise _hermes_error(
                "hermes export layout is unsupported",
                reason=REASON_LAYOUT_INVALID,
                field_name="root",
                source_instance=source_instance,
            )
        name = safe_name(
            entry.name,
            field_name="export",
            reason=REASON_LAYOUT_INVALID,
            max_chars=255,
            source_instance=source_instance,
        )
        if not name.endswith(EXPORT_SUFFIX):
            # Only ``*.jsonl`` export files are read.  Other top-level files
            # (for example a live state database or notes) are never opened.
            continue
        _require_contained_components(
            entry, root, source_instance=source_instance, field_name="export"
        )
        exports.append(name)
    return tuple(sorted(exports))


def _message_content_text(
    content: object,
    *,
    field_name: str,
    source_instance: str,
) -> tuple[str, int]:
    """Return ``(joined_text, skipped_blocks)`` for one message content value."""

    if isinstance(content, str):
        return content, 0
    if not isinstance(content, list):
        raise _hermes_error(
            "hermes message content is invalid",
            reason=REASON_RECORD_INVALID,
            field_name=field_name,
            source_instance=source_instance,
        )
    parts: list[str] = []
    skipped_blocks = 0
    for block_index, block in enumerate(content):
        block_field = f"{field_name}[{block_index}]"
        if not isinstance(block, Mapping):
            raise _hermes_error(
                "hermes message content block must be an object",
                reason=REASON_RECORD_INVALID,
                field_name=block_field,
                source_instance=source_instance,
            )
        block_type = block.get("type")
        if not isinstance(block_type, str) or not block_type:
            raise _hermes_error(
                "hermes message content block type is invalid",
                reason=REASON_RECORD_INVALID,
                field_name=f"{block_field}.type",
                source_instance=source_instance,
            )
        if block_type == "text":
            block_text = block.get("text")
            if not isinstance(block_text, str):
                raise _hermes_error(
                    "hermes message text block is invalid",
                    reason=REASON_RECORD_INVALID,
                    field_name=f"{block_field}.text",
                    source_instance=source_instance,
                )
            if block_text:
                parts.append(block_text)
        else:
            # Non-text blocks (tool calls, images, unknown future types) are
            # ignored and counted; their payload is never read.
            skipped_blocks += 1
    return "\n\n".join(parts), skipped_blocks


def _message_active(
    message: Mapping[str, object],
    *,
    field_name: str,
    source_instance: str,
) -> bool:
    """Return whether a message row is active (not rewound/undone).

    ``active`` and ``compacted`` are optional boolean/integer flags.  A row is
    included when either flag is truthy or when both keys are absent; a row is
    skipped when any explicit flag is present and none is truthy.
    """

    states: dict[str, bool] = {}
    for key in ("active", "compacted"):
        if key not in message:
            continue
        value = message.get(key)
        if value is None:
            continue
        if isinstance(value, bool):
            states[key] = value
        elif isinstance(value, int):
            states[key] = value != 0
        else:
            raise _hermes_error(
                "hermes message activity flag is invalid",
                reason=REASON_RECORD_INVALID,
                field_name=f"{field_name}.{key}",
                source_instance=source_instance,
            )
    if not states:
        return True
    return any(states.values())


def _message_timestamp(
    message: Mapping[str, object],
    *,
    field_name: str,
    source_instance: str,
) -> str | None:
    if "timestamp" not in message:
        return None
    value = message.get("timestamp")
    if value is None:
        return None
    timestamp_field = f"{field_name}.timestamp"
    if isinstance(value, bool):
        raise _hermes_error(
            "hermes message timestamp is invalid",
            reason=REASON_RECORD_INVALID,
            field_name=timestamp_field,
            source_instance=source_instance,
        )
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise _hermes_error(
                "hermes message timestamp is invalid",
                reason=REASON_RECORD_INVALID,
                field_name=timestamp_field,
                source_instance=source_instance,
            )
        try:
            parsed_epoch = datetime.fromtimestamp(value, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            raise _hermes_error(
                "hermes message timestamp is invalid",
                reason=REASON_RECORD_INVALID,
                field_name=timestamp_field,
                source_instance=source_instance,
            ) from None
        return parsed_epoch.isoformat()
    if isinstance(value, str):
        if not value:
            raise _hermes_error(
                "hermes message timestamp is invalid",
                reason=REASON_RECORD_INVALID,
                field_name=timestamp_field,
                source_instance=source_instance,
            )
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            raise _hermes_error(
                "hermes message timestamp is invalid",
                reason=REASON_RECORD_INVALID,
                field_name=timestamp_field,
                source_instance=source_instance,
            ) from None
        if parsed.tzinfo is None:
            raise _hermes_error(
                "hermes message timestamp must include a timezone",
                reason=REASON_RECORD_INVALID,
                field_name=timestamp_field,
                source_instance=source_instance,
            )
        return value
    raise _hermes_error(
        "hermes message timestamp is invalid",
        reason=REASON_RECORD_INVALID,
        field_name=timestamp_field,
        source_instance=source_instance,
    )


def _parse_session_payload(
    payload: Mapping[str, object],
    session_id: str,
    *,
    field_name: str,
    source_instance: str,
    cancellation: CancellationToken,
) -> ParsedSession:
    title_value = payload.get("title")
    if title_value is None:
        title = f"hermes / {session_id}"
    elif isinstance(title_value, str):
        title = title_value if title_value else f"hermes / {session_id}"
    else:
        raise _hermes_error(
            "hermes session title is invalid",
            reason=REASON_RECORD_INVALID,
            field_name=f"{field_name}.title",
            source_instance=source_instance,
        )

    source_value = payload.get("source")
    source_identifier: str | None = None
    if source_value is not None:
        if not isinstance(source_value, str):
            raise _hermes_error(
                "hermes session source is invalid",
                reason=REASON_RECORD_INVALID,
                field_name=f"{field_name}.source",
                source_instance=source_instance,
            )
        if source_value:
            source_identifier = safe_name(
                source_value,
                field_name=f"{field_name}.source",
                reason=REASON_RECORD_INVALID,
                max_chars=MAX_SOURCE_CHARS,
                source_instance=source_instance,
            )

    for key in ("started_at", "ended_at"):
        if key not in payload:
            continue
        value = payload.get(key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise _hermes_error(
                "hermes session timestamp field is invalid",
                reason=REASON_RECORD_INVALID,
                field_name=f"{field_name}.{key}",
                source_instance=source_instance,
            )
        if not math.isfinite(value):
            raise _hermes_error(
                "hermes session timestamp field is invalid",
                reason=REASON_RECORD_INVALID,
                field_name=f"{field_name}.{key}",
                source_instance=source_instance,
            )

    messages_raw = payload.get("messages")
    if not isinstance(messages_raw, list):
        raise _hermes_error(
            "hermes session messages must be an array",
            reason=REASON_RECORD_INVALID,
            field_name=f"{field_name}.messages",
            source_instance=source_instance,
        )

    messages: list[ParsedMessage] = []
    skipped_blocks = 0
    skipped_records = 0
    empty_records = 0
    inactive_records = 0
    for message_index, message_raw in enumerate(messages_raw):
        cancellation.check()
        message_field = f"{field_name}.messages[{message_index}]"
        if not isinstance(message_raw, Mapping):
            raise _hermes_error(
                "hermes message must be an object",
                reason=REASON_RECORD_INVALID,
                field_name=message_field,
                source_instance=source_instance,
            )
        role = safe_name(
            message_raw.get("role"),
            field_name=f"{message_field}.role",
            reason=REASON_RECORD_INVALID,
            max_chars=MAX_ROLE_CHARS,
            source_instance=source_instance,
        )
        text, block_count = _message_content_text(
            message_raw.get("content"),
            field_name=f"{message_field}.content",
            source_instance=source_instance,
        )
        skipped_blocks += block_count
        active = _message_active(
            message_raw,
            field_name=message_field,
            source_instance=source_instance,
        )
        timestamp = _message_timestamp(
            message_raw,
            field_name=message_field,
            source_instance=source_instance,
        )
        skip_reason: str | None = None
        if role not in DEFAULT_PROJECTED_ROLES:
            skip_reason = "role"
            skipped_records += 1
        elif not active:
            skip_reason = "inactive"
            inactive_records += 1
        elif not text.strip():
            skip_reason = "empty"
            skipped_records += 1
            empty_records += 1
        messages.append(
            ParsedMessage(
                index=message_index,
                role=role,
                text=text,
                timestamp=timestamp,
                skip_reason=skip_reason,
            )
        )
    return ParsedSession(
        session_id=session_id,
        title=title,
        source=source_identifier,
        messages=tuple(messages),
        skipped_blocks=skipped_blocks,
        skipped_records=skipped_records,
        empty_records=empty_records,
        inactive_records=inactive_records,
    )


def _session_digest(messages: tuple[ParsedMessage, ...]) -> str:
    digest = hashlib.sha256()
    for message in messages:
        digest.update(message.role.encode("utf-8"))
        digest.update(b"\0")
        digest.update(message.text.encode("utf-8"))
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
        raise _hermes_error(
            "policy redaction produced an invalid turn field",
            reason="POLICY_REDACTION_INVALID",
            field_name=field_name,
            source_instance=source_instance,
        )
    return value


def _validate_options(options: Mapping[str, object], *, source_instance: str) -> None:
    for key in options:
        if isinstance(key, str) and key in _ALLOWED_OPTIONS:
            continue
        key_text = str(key)
        field_name = (
            f"source.options.{key_text}"
            if _OPTION_KEY_RE.fullmatch(key_text)
            else "source.options"
        )
        raise _hermes_error(
            "hermes source option is not supported",
            reason=REASON_OPTION_UNSUPPORTED,
            field_name=field_name,
            source_instance=source_instance,
        )


class HermesTranscriptAdapter(FirstPartyAdapter):
    """Read-only Hermes session-export adapter for ``kind: session``."""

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
            raise _hermes_error(
                "hermes session source does not support a reduction policy",
                reason=REASON_OPTION_UNSUPPORTED,
                field_name="source.options.reduction_policy",
                source_instance=source.id,
            )
        screening = resolve_screening_settings(options, field_name="source.options")
        _validate_options(options, source_instance=source.id)
        mode = str(options.get("mode", FULL_SNAPSHOT))
        if mode not in BUILD_MODES:
            raise _hermes_error(
                "hermes session source mode is invalid",
                reason=REASON_MODE_INVALID,
                field_name="source.options.mode",
                source_instance=source.id,
            )
        if mode == DELTA:
            raise _hermes_error(
                "hermes session source mode is not supported",
                reason=REASON_MODE_UNSUPPORTED,
                field_name="source.options.mode",
                source_instance=source.id,
            )
        try:
            root = Path(source.root).resolve(strict=True)
        except (FileNotFoundError, OSError, TypeError, ValueError):
            raise _hermes_error(
                "hermes session root is unavailable",
                reason="SOURCE_UNAVAILABLE",
                field_name="root",
                source_instance=source.id,
                code=ErrorCode.SOURCE_UNAVAILABLE,
            ) from None
        root_info = _lstat_required(
            root, field_name="root", source_instance=source.id
        )
        if not stat.S_ISDIR(root_info.st_mode):
            raise _hermes_error(
                "hermes session root must be a directory",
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

        exports = _discover_exports(
            root,
            source_instance=source.id,
            cancellation=request.cancellation,
        )

        turns_out: list[Turn] = []
        states_out: list[SessionSourceState] = []
        export_watermarks: list[dict[str, str]] = []
        seen_session_ids: set[str] = set()
        sessions_discovered = 0
        tombstoned_sessions = 0
        screening_excluded_sessions = 0
        skipped_blocks_total = 0
        skipped_records_total = 0
        empty_records_total = 0
        inactive_records_total = 0

        for export_index, relative_path in enumerate(exports):
            request.cancellation.check()
            candidate = root.joinpath(*PurePosixPath(relative_path).parts)
            raw = read_contained_bytes(
                candidate,
                root=root,
                max_bytes=max_file_bytes,
                field_name="export",
                source_instance=source.id,
            )
            file_sha = hashlib.sha256(raw).hexdigest()
            export_watermarks.append(
                {"path": relative_path, "sha256": file_sha}
            )
            export_field = f"exports[{export_index}]"
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                raise _hermes_error(
                    "hermes export is not valid UTF-8",
                    reason=REASON_RECORD_INVALID,
                    field_name=export_field,
                    source_instance=source.id,
                ) from None
            # Split on LF only. Python's str.splitlines() also splits on Unicode
            # line separators (U+2028, U+2029, U+0085) that are valid inside
            # JSON strings.
            for line_number, raw_line in enumerate(text.split("\n"), 1):
                request.cancellation.check()
                line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
                if not line.strip():
                    continue
                field_name = f"{export_field}.records[{line_number}]"
                try:
                    payload = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    raise _hermes_error(
                        "hermes export record is not valid JSON",
                        reason=REASON_RECORD_INVALID,
                        field_name=field_name,
                        source_instance=source.id,
                    ) from None
                if not isinstance(payload, Mapping):
                    raise _hermes_error(
                        "hermes export record must be an object",
                        reason=REASON_RECORD_INVALID,
                        field_name=field_name,
                        source_instance=source.id,
                    )
                session_id = safe_name(
                    payload.get("id"),
                    field_name=f"{field_name}.id",
                    reason=REASON_RECORD_INVALID,
                    max_chars=MAX_SESSION_ID_CHARS,
                    source_instance=source.id,
                )
                sessions_discovered += 1
                if sessions_discovered > max_sessions:
                    raise _hermes_error(
                        "hermes session source exceeds its session limit",
                        reason="DOCUMENT_LIMIT",
                        field_name="limits.max_documents_per_source",
                        source_instance=source.id,
                    )
                if session_id in seen_session_ids:
                    raise _hermes_error(
                        "hermes session id is duplicated across export records",
                        reason=REASON_DUPLICATE_SESSION,
                        field_name="session",
                        source_instance=source.id,
                    )
                seen_session_ids.add(session_id)
                if is_tombstoned(request.tombstones, request.silo, session_id):
                    tombstoned_sessions += 1
                    continue
                parsed = _parse_session_payload(
                    payload,
                    session_id,
                    field_name=field_name,
                    source_instance=source.id,
                    cancellation=request.cancellation,
                )
                skipped_blocks_total += parsed.skipped_blocks
                skipped_records_total += parsed.skipped_records
                empty_records_total += parsed.empty_records
                inactive_records_total += parsed.inactive_records
                digest = _session_digest(parsed.messages)
                session_uri_value = session_uri(request.silo, session_id)
                session_turns: list[Turn] = []
                session_sensitive = False
                for message in parsed.messages:
                    request.cancellation.check()
                    if message.skip_reason is not None:
                        continue
                    if message.role == "user":
                        raw_prompt = message.text
                        raw_summary = ""
                    else:
                        raw_prompt = ""
                        raw_summary = message.text
                    message_field = f"records[{message.index}]"
                    identifiers_list = [
                        Identifier(value=session_id, kind="hermes_session"),
                        Identifier(value=relative_path, kind="hermes_export"),
                        Identifier(
                            value=str(message.index),
                            kind="hermes_message_index",
                        ),
                    ]
                    if parsed.source is not None:
                        identifiers_list.append(
                            Identifier(value=parsed.source, kind="hermes_source")
                        )
                    identifiers = tuple(identifiers_list)
                    redacted_fields = redact_turn_fields(
                        request.policy,
                        request.secrets,
                        silo=request.silo,
                        source_instance=source.id,
                        field_name=message_field,
                        payload={
                            "title": parsed.title,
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
                        raise _hermes_error(
                            "hermes session source exceeds its turn limit",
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
                                turn_index=message.index,
                            ),
                            session_uri=session_uri_value,
                            silo=request.silo,
                            session_id=session_id,
                            turn_index=message.index,
                            timestamp=message.timestamp,
                            title=_redacted_string(
                                redacted_fields,
                                "title",
                                field_name=f"{message_field}.title",
                                source_instance=source.id,
                            ),
                            prompt=_redacted_string(
                                redacted_fields,
                                "prompt",
                                field_name=f"{message_field}.prompt",
                                source_instance=source.id,
                            ),
                            summary=_redacted_string(
                                redacted_fields,
                                "summary",
                                field_name=f"{message_field}.summary",
                                source_instance=source.id,
                            ),
                            files=(),
                            artifacts=(),
                            low_value=False,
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
            scanned=sessions_discovered,
            indexed=len(turns_out),
            skipped=(
                tombstoned_sessions
                + screening_excluded_sessions
                + skipped_records_total
                + inactive_records_total
            ),
        )
        completeness = Completeness(complete=True, coverage="full")
        watermark = fingerprint_json(export_watermarks)
        descriptor = self.describe()
        checkpoint_payload: dict[str, object] = {
            "source": source.id,
            "connector": descriptor.id,
            "connector_version": descriptor.version,
            "policy": policy_fingerprint,
            "root": str(root),
            "options": options,
            "exports": list(exports),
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
        if skipped_blocks_total:
            warnings.append(WARNING_NON_TEXT_BLOCKS)
        if empty_records_total:
            warnings.append(WARNING_EMPTY_RECORDS)
        if inactive_records_total:
            warnings.append(WARNING_INACTIVE_RECORDS)
        return ConnectorBatch(
            documents=(),
            turns=tuple(turns_out),
            state=state,
            warnings=tuple(warnings),
            stats={
                "exports_scanned": len(exports),
                "sessions": len(states_out),
                "turns": len(turns_out),
                "skipped_blocks": skipped_blocks_total,
                "skipped_records": skipped_records_total,
                "inactive_records_skipped": inactive_records_total,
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
    "EXPORT_SUFFIX",
    "HermesTranscriptAdapter",
    "ParsedMessage",
    "ParsedSession",
]
