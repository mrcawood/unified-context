"""Codex rollout adapter (``firstparty.codex``).

Reads a read-only Codex state root shaped as::

    <root>/sessions/<YYYY>/<MM>/<DD>/rollout-*.jsonl

Only regular non-dot ``*.jsonl`` files recursively beneath ``<root>/sessions``
are read.  Other Codex stores (auth, config, plugins, SQLite state/log/memory/
goals, caches, and history indexes) are never inspected.  Non-jsonl files and
dotfiles are ignored consistently.

Each rollout is a JSONL event stream with a top-level ``type``, optional
object ``payload``, optional ISO-8601 timezone-bearing ``timestamp``, and
optional integer ``ordinal``.  ``session_meta`` records provide the session id
and CLI version; ``response_item`` records with ``payload.type == "message"``
provide conversation content.  All other known and unknown record/payload or
block types are ignored and counted rather than guessed.  Malformed JSON,
malformed known record shapes, invalid timestamps, non-UTF-8 files, symlink
escapes, and oversized inputs fail closed with content-safe diagnostics.  No
source file is ever modified and no network access is attempted.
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

CONNECTOR_ID = "firstparty.codex"
CONNECTOR_VERSION = ADAPTER_VERSION
SESSIONS_DIR = "sessions"
SUPPORTED_CLI_PREFIXES = ("0.177.", "0.178.", "0.179.")
MESSAGE_TEXT_BLOCK_TYPES = frozenset({"input_text", "output_text", "text"})
CONVERSATION_ROLES = frozenset({"user", "assistant"})
ALLOWED_OPTIONS = frozenset(
    {
        "mode",
        "screening_preset",
        "screening_permissive_acknowledged",
    }
)

REASON_RECORD_INVALID = "CODEX_RECORD_INVALID"
REASON_LAYOUT_INVALID = "CODEX_LAYOUT_INVALID"
REASON_DUPLICATE_SESSION = "CODEX_SESSION_DUPLICATE"
REASON_VERSION_UNSUPPORTED = "CODEX_VERSION_UNSUPPORTED"
REASON_OPTION_UNSUPPORTED = "SOURCE_OPTION_UNSUPPORTED"
REASON_MODE_INVALID = "SOURCE_MODE_INVALID"
REASON_MODE_UNSUPPORTED = "SOURCE_MODE_UNSUPPORTED"

WARNING_TOMBSTONED = "TOMBSTONED_SESSION_SKIPPED"
WARNING_NON_TEXT_BLOCKS = "CODEX_NON_TEXT_BLOCKS_SKIPPED"
WARNING_EMPTY_RECORDS = "CODEX_EMPTY_RECORDS_SKIPPED"
WARNING_NON_MESSAGE_RECORDS = "CODEX_NON_MESSAGE_RECORDS_SKIPPED"


def _codex_error(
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
class RolloutSpec:
    relative_path: str


@dataclass(frozen=True)
class ParsedMessage:
    index: int
    role: str
    text: str
    timestamp: str | None


@dataclass(frozen=True)
class ParsedRollout:
    session_id: str
    cli_version: str
    messages: tuple[ParsedMessage, ...]
    skipped_blocks: int
    skipped_records: int
    non_message_records_skipped: int


@dataclass(frozen=True)
class _ParseState:
    session_id: str | None = None
    cli_version: str | None = None


def _not_requested() -> PruneOutcome:
    return PruneOutcome("NOT_REQUESTED")


def _raise_source_unavailable(*, field_name: str, source_instance: str) -> NoReturn:
    raise _codex_error(
        "codex source path is unavailable",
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


def _require_contained_components(
    path: Path, root: Path, *, source_instance: str, field_name: str
) -> None:
    try:
        relative = path.relative_to(root)
    except ValueError:
        raise _codex_error(
            "codex rollout path escapes the configured source root",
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
            raise _codex_error(
                "codex rollout path contains a symlink",
                reason="SOURCE_CONTAINMENT",
                field_name=field_name,
                source_instance=source_instance,
            )


def _scan_rollouts(
    root: Path,
    *,
    source_instance: str,
    cancellation: CancellationToken,
) -> tuple[RolloutSpec, ...]:
    """Discover rollout files deterministically without reading contents."""

    cancellation.check()
    sessions_dir = root / SESSIONS_DIR
    sessions_info = _lstat_optional(
        sessions_dir,
        field_name="sessions",
        source_instance=source_instance,
    )
    if sessions_info is None:
        raise _codex_error(
            "codex rollout layout is unsupported",
            reason=REASON_LAYOUT_INVALID,
            field_name="sessions",
            source_instance=source_instance,
        )
    if stat.S_ISLNK(sessions_info.st_mode):
        raise _codex_error(
            "codex sessions directory must not be a symlink",
            reason="SOURCE_CONTAINMENT",
            field_name="sessions",
            source_instance=source_instance,
        )
    if not stat.S_ISDIR(sessions_info.st_mode):
        raise _codex_error(
            "codex rollout layout is unsupported",
            reason=REASON_LAYOUT_INVALID,
            field_name="sessions",
            source_instance=source_instance,
        )

    specs: list[RolloutSpec] = []

    def _on_walk_error(_error: OSError) -> NoReturn:
        _raise_source_unavailable(
            field_name="sessions", source_instance=source_instance
        )

    for dirpath, dirnames, filenames in os.walk(
        sessions_dir, followlinks=False, onerror=_on_walk_error
    ):
        cancellation.check()
        current = Path(dirpath)
        dirnames[:] = sorted(
            name for name in dirnames if not name.startswith(".")
        )
        for name in dirnames:
            cancellation.check()
            child = current / name
            info = _lstat_required(
                child, field_name="sessions", source_instance=source_instance
            )
            if stat.S_ISLNK(info.st_mode):
                raise _codex_error(
                    "codex rollout directory contains a symlink",
                    reason="SOURCE_CONTAINMENT",
                    field_name="sessions",
                    source_instance=source_instance,
                )
        for name in sorted(filenames):
            cancellation.check()
            if name.startswith("."):
                continue
            child = current / name
            info = _lstat_required(
                child, field_name="rollout", source_instance=source_instance
            )
            if stat.S_ISLNK(info.st_mode):
                raise _codex_error(
                    "codex rollout file must not be a symlink",
                    reason="SOURCE_CONTAINMENT",
                    field_name="rollout",
                    source_instance=source_instance,
                )
            if not name.endswith(".jsonl"):
                continue
            if not stat.S_ISREG(info.st_mode):
                raise _codex_error(
                    "codex rollout must be a regular file",
                    reason="SOURCE_CONTAINMENT",
                    field_name="rollout",
                    source_instance=source_instance,
                )
            _require_contained_components(
                child,
                root,
                source_instance=source_instance,
                field_name="rollout",
            )
            try:
                resolved = child.resolve(strict=True)
            except OSError:
                _raise_source_unavailable(
                    field_name="rollout", source_instance=source_instance
                )
            if not resolved.is_relative_to(root):
                raise _codex_error(
                    "codex rollout escapes the configured source root",
                    reason="SOURCE_CONTAINMENT",
                    field_name="rollout",
                    source_instance=source_instance,
                )
            specs.append(
                RolloutSpec(relative_path=child.relative_to(root).as_posix())
            )
    return tuple(sorted(specs, key=lambda item: item.relative_path))


def _record_timestamp(
    record: Mapping[str, object],
    *,
    field_name: str,
    source_instance: str,
) -> str | None:
    if "timestamp" not in record:
        return None
    value = record.get("timestamp")
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise _codex_error(
            "codex rollout timestamp is invalid",
            reason=REASON_RECORD_INVALID,
            field_name=f"{field_name}.timestamp",
            source_instance=source_instance,
        )
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise _codex_error(
            "codex rollout timestamp is invalid",
            reason=REASON_RECORD_INVALID,
            field_name=f"{field_name}.timestamp",
            source_instance=source_instance,
        ) from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise _codex_error(
            "codex rollout timestamp must include a timezone",
            reason=REASON_RECORD_INVALID,
            field_name=f"{field_name}.timestamp",
            source_instance=source_instance,
        )
    return value


def _record_ordinal(
    record: Mapping[str, object],
    *,
    field_name: str,
    source_instance: str,
) -> None:
    if "ordinal" not in record:
        return
    value = record.get("ordinal")
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise _codex_error(
            "codex rollout ordinal is invalid",
            reason=REASON_RECORD_INVALID,
            field_name=f"{field_name}.ordinal",
            source_instance=source_instance,
        )


def _session_meta_id(
    payload: Mapping[str, object],
    *,
    field_name: str,
    source_instance: str,
) -> str:
    raw = payload["session_id"] if "session_id" in payload else payload.get("id")
    return safe_name(
        raw,
        field_name=f"{field_name}.payload.session_id",
        reason=REASON_RECORD_INVALID,
        max_chars=MAX_SESSION_ID_CHARS,
        source_instance=source_instance,
    )


def _cli_version(
    payload: Mapping[str, object],
    *,
    field_name: str,
    source_instance: str,
) -> str:
    value = payload.get("cli_version")
    if not isinstance(value, str) or not value:
        raise _codex_error(
            "codex rollout cli version is invalid",
            reason=REASON_RECORD_INVALID,
            field_name=f"{field_name}.payload.cli_version",
            source_instance=source_instance,
        )
    if not value.startswith(SUPPORTED_CLI_PREFIXES):
        raise _codex_error(
            "codex rollout cli version is not supported",
            reason=REASON_VERSION_UNSUPPORTED,
            field_name=f"{field_name}.payload.cli_version",
            source_instance=source_instance,
        )
    return value


def _parse_content_blocks(
    content: object,
    *,
    field_name: str,
    source_instance: str,
) -> tuple[list[str], int]:
    text_blocks: list[str] = []
    skipped_blocks = 0
    if isinstance(content, str):
        if content:
            text_blocks.append(content)
        return text_blocks, skipped_blocks
    if not isinstance(content, list):
        raise _codex_error(
            "codex rollout message content is invalid",
            reason=REASON_RECORD_INVALID,
            field_name=f"{field_name}.content",
            source_instance=source_instance,
        )
    for block_index, block in enumerate(content):
        block_field = f"{field_name}.content[{block_index}]"
        if not isinstance(block, Mapping):
            raise _codex_error(
                "codex rollout content block must be an object",
                reason=REASON_RECORD_INVALID,
                field_name=block_field,
                source_instance=source_instance,
            )
        block_type = block.get("type")
        if not isinstance(block_type, str) or not block_type:
            raise _codex_error(
                "codex rollout content block type is invalid",
                reason=REASON_RECORD_INVALID,
                field_name=f"{block_field}.type",
                source_instance=source_instance,
            )
        if block_type in MESSAGE_TEXT_BLOCK_TYPES:
            block_text = block.get("text")
            if not isinstance(block_text, str):
                raise _codex_error(
                    "codex rollout text block is invalid",
                    reason=REASON_RECORD_INVALID,
                    field_name=f"{block_field}.text",
                    source_instance=source_instance,
                )
            if block_text:
                text_blocks.append(block_text)
        else:
            # Thinking, tool, and unknown/future block types are never read
            # for payload content; they are ignored and counted.
            skipped_blocks += 1
    return text_blocks, skipped_blocks


def _parse_response_item(
    payload: Mapping[str, object],
    *,
    field_name: str,
    timestamp: str | None,
    record_index: int,
    source_instance: str,
) -> tuple[ParsedMessage | None, int, int, int]:
    """Return ``(message, skipped_blocks, skipped_records, non_message)``."""

    payload_field = f"{field_name}.payload"
    payload_type = payload.get("type")
    if not isinstance(payload_type, str) or not payload_type:
        raise _codex_error(
            "codex rollout response item type is invalid",
            reason=REASON_RECORD_INVALID,
            field_name=f"{payload_field}.type",
            source_instance=source_instance,
        )
    if payload_type != "message":
        return None, 0, 0, 1
    role = safe_name(
        payload.get("role"),
        field_name=f"{payload_field}.role",
        reason=REASON_RECORD_INVALID,
        max_chars=64,
        source_instance=source_instance,
    )
    if role not in CONVERSATION_ROLES:
        return None, 0, 1, 0
    content = payload.get("content")
    if "content" not in payload:
        raise _codex_error(
            "codex rollout message content is invalid",
            reason=REASON_RECORD_INVALID,
            field_name=f"{payload_field}.content",
            source_instance=source_instance,
        )
    text_blocks, skipped_blocks = _parse_content_blocks(
        content,
        field_name=payload_field,
        source_instance=source_instance,
    )
    joined = "\n\n".join(text_blocks)
    if not joined.strip():
        return None, skipped_blocks, 1, 0
    message = ParsedMessage(
        index=record_index,
        role=role,
        text=joined,
        timestamp=timestamp,
    )
    return message, skipped_blocks, 0, 0


def _parse_rollout(
    raw: bytes,
    *,
    source_instance: str,
    cancellation: CancellationToken,
) -> ParsedRollout:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise _codex_error(
            "codex rollout is not valid UTF-8",
            reason=REASON_RECORD_INVALID,
            field_name="rollout",
            source_instance=source_instance,
        ) from None
    state = _ParseState()
    messages: list[ParsedMessage] = []
    skipped_blocks_total = 0
    skipped_records_total = 0
    non_message_records_skipped = 0
    record_index = 0
    # Split on LF only.  ``str.splitlines`` also splits on Unicode line
    # separators that are valid inside JSON strings.
    for line_number, raw_line in enumerate(text.split("\n"), 1):
        cancellation.check()
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if not line.strip():
            continue
        field_name = f"records[{line_number}]"
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            raise _codex_error(
                "codex rollout record is not valid JSON",
                reason=REASON_RECORD_INVALID,
                field_name=field_name,
                source_instance=source_instance,
            ) from None
        if not isinstance(record, Mapping):
            raise _codex_error(
                "codex rollout record must be an object",
                reason=REASON_RECORD_INVALID,
                field_name=field_name,
                source_instance=source_instance,
            )
        record_type = record.get("type")
        if not isinstance(record_type, str) or not record_type:
            raise _codex_error(
                "codex rollout record type is invalid",
                reason=REASON_RECORD_INVALID,
                field_name=f"{field_name}.type",
                source_instance=source_instance,
            )
        timestamp = _record_timestamp(
            record,
            field_name=field_name,
            source_instance=source_instance,
        )
        _record_ordinal(
            record,
            field_name=field_name,
            source_instance=source_instance,
        )
        if record_type == "session_meta":
            payload = record.get("payload")
            if not isinstance(payload, Mapping):
                raise _codex_error(
                    "codex rollout session metadata payload must be an object",
                    reason=REASON_RECORD_INVALID,
                    field_name=f"{field_name}.payload",
                    source_instance=source_instance,
                )
            session_id = _session_meta_id(
                payload,
                field_name=field_name,
                source_instance=source_instance,
            )
            cli_version = _cli_version(
                payload,
                field_name=field_name,
                source_instance=source_instance,
            )
            if state.session_id is not None and state.session_id != session_id:
                raise _codex_error(
                    "codex rollout session metadata is inconsistent",
                    reason=REASON_RECORD_INVALID,
                    field_name=f"{field_name}.payload.session_id",
                    source_instance=source_instance,
                )
            if (
                state.cli_version is not None
                and state.cli_version != cli_version
            ):
                raise _codex_error(
                    "codex rollout session metadata is inconsistent",
                    reason=REASON_RECORD_INVALID,
                    field_name=f"{field_name}.payload.cli_version",
                    source_instance=source_instance,
                )
            state = _ParseState(
                session_id=session_id,
                cli_version=cli_version,
            )
        elif record_type == "response_item":
            payload = record.get("payload")
            if not isinstance(payload, Mapping):
                raise _codex_error(
                    "codex rollout response item payload must be an object",
                    reason=REASON_RECORD_INVALID,
                    field_name=f"{field_name}.payload",
                    source_instance=source_instance,
                )
            (
                message,
                skipped_blocks,
                skipped_records,
                non_message,
            ) = _parse_response_item(
                payload,
                field_name=field_name,
                timestamp=timestamp,
                record_index=record_index,
                source_instance=source_instance,
            )
            skipped_blocks_total += skipped_blocks
            skipped_records_total += skipped_records
            non_message_records_skipped += non_message
            if message is not None:
                messages.append(message)
        else:
            non_message_records_skipped += 1
        record_index += 1
    if state.session_id is None or state.cli_version is None:
        raise _codex_error(
            "codex rollout is missing session metadata",
            reason=REASON_RECORD_INVALID,
            field_name="rollout",
            source_instance=source_instance,
        )
    return ParsedRollout(
        session_id=state.session_id,
        cli_version=state.cli_version,
        messages=tuple(messages),
        skipped_blocks=skipped_blocks_total,
        skipped_records=skipped_records_total,
        non_message_records_skipped=non_message_records_skipped,
    )


def _probe_session_id(
    raw: bytes,
    *,
    source_instance: str,
    cancellation: CancellationToken,
) -> str | None:
    """Best-effort session id extraction for pre-validation tombstone checks.

    Only the ``session_meta`` identity is decoded; all other record payloads
    and timestamps remain unvalidated so tombstoned rollouts with corrupt
    bodies can still be skipped cleanly.
    """

    for raw_line in raw.split(b"\n"):
        cancellation.check()
        line_bytes = raw_line[:-1] if raw_line.endswith(b"\r") else raw_line
        if not line_bytes.strip():
            continue
        try:
            line = line_bytes.decode("utf-8")
        except UnicodeDecodeError:
            continue
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(record, Mapping):
            continue
        if record.get("type") != "session_meta":
            continue
        payload = record.get("payload")
        if not isinstance(payload, Mapping):
            continue
        try:
            return _session_meta_id(
                payload,
                field_name="rollout",
                source_instance=source_instance,
            )
        except CoreError:
            return None
    return None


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
        raise _codex_error(
            "policy redaction produced an invalid turn field",
            reason="POLICY_REDACTION_INVALID",
            field_name=field_name,
            source_instance=source_instance,
        )
    return value


class CodexRolloutAdapter(FirstPartyAdapter):
    """Read-only Codex rollout adapter for ``kind: session``."""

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
            raise _codex_error(
                "codex rollout source does not support a reduction policy",
                reason=REASON_OPTION_UNSUPPORTED,
                field_name="source.options.reduction_policy",
                source_instance=source.id,
            )
        screening = resolve_screening_settings(options, field_name="source.options")
        unknown_options = sorted(set(options) - ALLOWED_OPTIONS)
        if unknown_options:
            raise _codex_error(
                "codex rollout source option is not supported",
                reason=REASON_OPTION_UNSUPPORTED,
                field_name="source.options",
                source_instance=source.id,
            )
        mode = str(options.get("mode", FULL_SNAPSHOT))
        if mode not in BUILD_MODES:
            raise _codex_error(
                "codex rollout source mode is invalid",
                reason=REASON_MODE_INVALID,
                field_name="source.options.mode",
                source_instance=source.id,
            )
        if mode == DELTA:
            raise _codex_error(
                "codex rollout source mode is not supported",
                reason=REASON_MODE_UNSUPPORTED,
                field_name="source.options.mode",
                source_instance=source.id,
            )
        try:
            root = Path(source.root).resolve(strict=True)
        except (FileNotFoundError, OSError, RuntimeError):
            raise _codex_error(
                "codex rollout root is unavailable",
                reason="SOURCE_UNAVAILABLE",
                field_name="root",
                source_instance=source.id,
                code=ErrorCode.SOURCE_UNAVAILABLE,
            ) from None
        root_info = _lstat_required(
            root, field_name="root", source_instance=source.id
        )
        if not stat.S_ISDIR(root_info.st_mode):
            raise _codex_error(
                "codex rollout root must be a directory",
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

        specs = _scan_rollouts(
            root,
            source_instance=source.id,
            cancellation=request.cancellation,
        )
        if len(specs) > max_sessions:
            raise _codex_error(
                "codex rollout source exceeds its session limit",
                reason="DOCUMENT_LIMIT",
                field_name="limits.max_documents_per_source",
                source_instance=source.id,
            )

        turns_out: list[Turn] = []
        states_out: list[SessionSourceState] = []
        rollout_watermarks: list[dict[str, str]] = []
        tombstoned_sessions = 0
        screening_excluded_sessions = 0
        skipped_blocks_total = 0
        skipped_records_total = 0
        non_message_records_skipped_total = 0
        seen_sessions: set[str] = set()

        for spec in specs:
            request.cancellation.check()
            candidate = root.joinpath(*PurePosixPath(spec.relative_path).parts)
            raw = read_contained_bytes(
                candidate,
                root=root,
                max_bytes=max_file_bytes,
                field_name="rollout",
                source_instance=source.id,
            )
            probed_session_id = _probe_session_id(
                raw,
                source_instance=source.id,
                cancellation=request.cancellation,
            )
            if probed_session_id is not None and is_tombstoned(
                request.tombstones, request.silo, probed_session_id
            ):
                tombstoned_sessions += 1
                continue
            file_sha = hashlib.sha256(raw).hexdigest()
            rollout_watermarks.append(
                {"path": spec.relative_path, "sha256": file_sha}
            )
            parsed = _parse_rollout(
                raw,
                source_instance=source.id,
                cancellation=request.cancellation,
            )
            if parsed.session_id in seen_sessions:
                raise _codex_error(
                    "codex session id is duplicated across rollouts",
                    reason=REASON_DUPLICATE_SESSION,
                    field_name="session",
                    source_instance=source.id,
                )
            if is_tombstoned(
                request.tombstones, request.silo, parsed.session_id
            ):
                tombstoned_sessions += 1
                continue
            seen_sessions.add(parsed.session_id)
            skipped_blocks_total += parsed.skipped_blocks
            skipped_records_total += parsed.skipped_records
            non_message_records_skipped_total += (
                parsed.non_message_records_skipped
            )
            digest = _session_digest(parsed.messages)
            title = f"codex / {parsed.session_id}"
            session_uri_value = session_uri(request.silo, parsed.session_id)
            session_turns: list[Turn] = []
            session_sensitive = False
            for message in parsed.messages:
                request.cancellation.check()
                if message.role == "user":
                    raw_prompt = message.text
                    raw_summary = ""
                else:
                    raw_prompt = ""
                    raw_summary = message.text
                field_name = f"records[{message.index}]"
                identifiers = (
                    Identifier(
                        value=parsed.session_id, kind="codex_session"
                    ),
                    Identifier(
                        value=spec.relative_path, kind="codex_rollout"
                    ),
                    Identifier(
                        value=str(message.index), kind="codex_record_index"
                    ),
                    Identifier(
                        value=parsed.cli_version, kind="codex_cli_version"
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
                    raise _codex_error(
                        "codex rollout source exceeds its turn limit",
                        reason="DOCUMENT_LIMIT",
                        field_name="limits.max_snapshot_records",
                        source_instance=source.id,
                    )
                session_turns.append(
                    Turn(
                        schema_version = TURN_SCHEMA_VERSION,
                        uri=turn_uri(
                            request.silo,
                            parsed.session_id,
                            turn_index=message.index,
                        ),
                        session_uri=session_uri_value,
                        silo=request.silo,
                        session_id=parsed.session_id,
                        turn_index=message.index,
                        timestamp=message.timestamp,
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
                    session_id=parsed.session_id,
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
        watermark = fingerprint_json(rollout_watermarks)
        descriptor = self.describe()
        checkpoint_payload: dict[str, object] = {
            "source": source.id,
            "connector": descriptor.id,
            "connector_version": descriptor.version,
            "policy": policy_fingerprint,
            "root": str(root),
            "options": options,
            "rollouts": [spec.relative_path for spec in specs],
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
        if skipped_records_total:
            warnings.append(WARNING_EMPTY_RECORDS)
        if non_message_records_skipped_total:
            warnings.append(WARNING_NON_MESSAGE_RECORDS)
        return ConnectorBatch(
            documents=(),
            turns=tuple(turns_out),
            state=state,
            warnings=tuple(warnings),
            stats={
                "rollouts_scanned": len(specs),
                "sessions": len(states_out),
                "turns": len(turns_out),
                "skipped_blocks": skipped_blocks_total,
                "skipped_records": skipped_records_total,
                "non_message_records_skipped": (
                    non_message_records_skipped_total
                ),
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
    "SUPPORTED_CLI_PREFIXES",
    "CodexRolloutAdapter",
    "ParsedMessage",
    "ParsedRollout",
    "RolloutSpec",
]
