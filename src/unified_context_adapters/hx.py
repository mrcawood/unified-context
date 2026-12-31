"""hx shell-history export adapter (``firstparty.hx``).

Reads the read-only JSONL export produced by the hx command
``hx export --format jsonl --all``.  The configured source root contains
top-level regular non-dot ``*.jsonl`` files (normally ``hx-export.jsonl``);
each non-empty line is one full session object with schema version
``1.0.0``.  Live hx databases, WAL files, state directories, configuration,
and artifact blobs are never read.

Each session event is projected to one turn: the screened command text
becomes the prompt and a content-safe outcome summary (exit status and
duration) becomes the summary.  Session hostnames, working directories, and
artifact blob paths are validated but never emitted.  Malformed JSON,
unsupported schema versions, malformed session/event/artifact shapes, invalid
layout, duplicate session IDs, and symlink escapes fail closed with
content-safe errors.  No source file is ever modified and no network access
is attempted.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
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

CONNECTOR_ID = "firstparty.hx"
CONNECTOR_VERSION = ADAPTER_VERSION
EXPORT_SUFFIX = ".jsonl"
SUPPORTED_SCHEMA_VERSION = "1.0.0"
MAX_HOST_CHARS = 255

REASON_RECORD_INVALID = "HX_RECORD_INVALID"
REASON_LAYOUT_INVALID = "HX_LAYOUT_INVALID"
REASON_DUPLICATE_SESSION = "HX_SESSION_DUPLICATE"
REASON_VERSION_UNSUPPORTED = "HX_VERSION_UNSUPPORTED"
REASON_OPTION_UNSUPPORTED = "SOURCE_OPTION_UNSUPPORTED"
REASON_MODE_INVALID = "SOURCE_MODE_INVALID"
REASON_MODE_UNSUPPORTED = "SOURCE_MODE_UNSUPPORTED"

WARNING_TOMBSTONED = "TOMBSTONED_SESSION_SKIPPED"
WARNING_ARTIFACTS_EXCLUDED = "HX_ARTIFACTS_EXCLUDED"

_ALLOWED_OPTIONS = frozenset(
    {"mode", SCREENING_PRESET_OPTION, SCREENING_PERMISSIVE_ACK_OPTION}
)
_OPTION_KEY_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def _hx_error(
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
class ParsedEvent:
    """One parsed hx shell event in deterministic output order."""

    index: int
    event_id: int
    seq: int
    timestamp: str
    cmd: str
    exit_code: int | None
    duration_ms: int | float | None


@dataclass(frozen=True)
class ParsedSession:
    session_id: str
    events: tuple[ParsedEvent, ...]
    artifacts_excluded: int


def _not_requested() -> PruneOutcome:
    return PruneOutcome("NOT_REQUESTED")


def _raise_source_unavailable(*, field_name: str, source_instance: str) -> NoReturn:
    raise _hx_error(
        "hx export source path is unavailable",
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
        raise _hx_error(
            "hx export path escapes the configured source root",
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
            raise _hx_error(
                "hx export path contains a symlink",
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
            raise _hx_error(
                "hx export entry must not be a symlink",
                reason="SOURCE_CONTAINMENT",
                field_name="root",
                source_instance=source_instance,
            )
        if not stat.S_ISREG(info.st_mode):
            raise _hx_error(
                "hx export layout is unsupported",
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
            # Only ``*.jsonl`` export files are read.  Non-export files (for
            # example notes or a database copy placed beside the export) are
            # never opened.
            continue
        _require_contained_components(
            entry, root, source_instance=source_instance, field_name="export"
        )
        exports.append(name)
    return tuple(sorted(exports))


def _finite_number(
    value: object,
    *,
    field_name: str,
    source_instance: str,
    message: str,
) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _hx_error(
            message,
            reason=REASON_RECORD_INVALID,
            field_name=field_name,
            source_instance=source_instance,
        )
    if not math.isfinite(value):
        raise _hx_error(
            message,
            reason=REASON_RECORD_INVALID,
            field_name=field_name,
            source_instance=source_instance,
        )
    return value


def _epoch_to_utc_iso(
    value: object,
    *,
    field_name: str,
    source_instance: str,
    message: str,
) -> str:
    numeric = _finite_number(
        value,
        field_name=field_name,
        source_instance=source_instance,
        message=message,
    )
    try:
        parsed = datetime.fromtimestamp(numeric, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        raise _hx_error(
            message,
            reason=REASON_RECORD_INVALID,
            field_name=field_name,
            source_instance=source_instance,
        ) from None
    return parsed.isoformat()


def _required_int(
    value: object,
    *,
    field_name: str,
    source_instance: str,
    message: str,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _hx_error(
            message,
            reason=REASON_RECORD_INVALID,
            field_name=field_name,
            source_instance=source_instance,
        )
    return value


def _validate_artifacts(
    artifacts_raw: object,
    *,
    field_name: str,
    source_instance: str,
    cancellation: CancellationToken,
) -> int:
    if not isinstance(artifacts_raw, list):
        raise _hx_error(
            "hx session artifacts must be an array",
            reason=REASON_RECORD_INVALID,
            field_name=field_name,
            source_instance=source_instance,
        )
    for artifact_index, artifact_raw in enumerate(artifacts_raw):
        cancellation.check()
        artifact_field = f"{field_name}[{artifact_index}]"
        if not isinstance(artifact_raw, Mapping):
            raise _hx_error(
                "hx artifact must be an object",
                reason=REASON_RECORD_INVALID,
                field_name=artifact_field,
                source_instance=source_instance,
            )
        _required_int(
            artifact_raw.get("artifact_id"),
            field_name=f"{artifact_field}.artifact_id",
            source_instance=source_instance,
            message="hx artifact id is invalid",
        )
        safe_name(
            artifact_raw.get("kind"),
            field_name=f"{artifact_field}.kind",
            reason=REASON_RECORD_INVALID,
            max_chars=64,
            source_instance=source_instance,
        )
        blob_path = artifact_raw.get("blob_path")
        if not isinstance(blob_path, str) or not blob_path:
            raise _hx_error(
                "hx artifact blob path is invalid",
                reason=REASON_RECORD_INVALID,
                field_name=f"{artifact_field}.blob_path",
                source_instance=source_instance,
            )
    return len(artifacts_raw)


def _parse_event(
    payload: object,
    *,
    field_name: str,
    original_index: int,
    source_instance: str,
) -> ParsedEvent:
    if not isinstance(payload, Mapping):
        raise _hx_error(
            "hx event must be an object",
            reason=REASON_RECORD_INVALID,
            field_name=field_name,
            source_instance=source_instance,
        )
    event_id = _required_int(
        payload.get("event_id"),
        field_name=f"{field_name}.event_id",
        source_instance=source_instance,
        message="hx event id is invalid",
    )
    seq = _required_int(
        payload.get("seq"),
        field_name=f"{field_name}.seq",
        source_instance=source_instance,
        message="hx event sequence is invalid",
    )
    started_at = _epoch_to_utc_iso(
        payload.get("started_at"),
        field_name=f"{field_name}.started_at",
        source_instance=source_instance,
        message="hx event timestamp is invalid",
    )
    if "ended_at" in payload and payload.get("ended_at") is not None:
        _epoch_to_utc_iso(
            payload.get("ended_at"),
            field_name=f"{field_name}.ended_at",
            source_instance=source_instance,
            message="hx event timestamp is invalid",
        )
    duration_ms: int | float | None = None
    if "duration_ms" in payload and payload.get("duration_ms") is not None:
        duration_raw = _finite_number(
            payload.get("duration_ms"),
            field_name=f"{field_name}.duration_ms",
            source_instance=source_instance,
            message="hx event duration is invalid",
        )
        if duration_raw < 0:
            raise _hx_error(
                "hx event duration is invalid",
                reason=REASON_RECORD_INVALID,
                field_name=f"{field_name}.duration_ms",
                source_instance=source_instance,
            )
        duration_ms = duration_raw
    exit_code: int | None = None
    if "exit_code" in payload and payload.get("exit_code") is not None:
        exit_raw = payload.get("exit_code")
        if isinstance(exit_raw, bool) or not isinstance(exit_raw, int):
            raise _hx_error(
                "hx event exit code is invalid",
                reason=REASON_RECORD_INVALID,
                field_name=f"{field_name}.exit_code",
                source_instance=source_instance,
            )
        exit_code = exit_raw
    cwd = payload.get("cwd")
    if not isinstance(cwd, str):
        raise _hx_error(
            "hx event working directory is invalid",
            reason=REASON_RECORD_INVALID,
            field_name=f"{field_name}.cwd",
            source_instance=source_instance,
        )
    cmd = payload.get("cmd")
    if not isinstance(cmd, str):
        raise _hx_error(
            "hx event command is invalid",
            reason=REASON_RECORD_INVALID,
            field_name=f"{field_name}.cmd",
            source_instance=source_instance,
        )
    return ParsedEvent(
        index=original_index,
        event_id=event_id,
        seq=seq,
        timestamp=started_at,
        cmd=cmd,
        exit_code=exit_code,
        duration_ms=duration_ms,
    )


def _parse_session_payload(
    payload: Mapping[str, object],
    session_id: str,
    *,
    field_name: str,
    source_instance: str,
    cancellation: CancellationToken,
) -> ParsedSession:
    schema_version = payload.get("schema_version")
    if not isinstance(schema_version, str) or not schema_version:
        raise _hx_error(
            "hx export schema version is invalid",
            reason=REASON_RECORD_INVALID,
            field_name=f"{field_name}.schema_version",
            source_instance=source_instance,
        )
    if schema_version != SUPPORTED_SCHEMA_VERSION:
        raise _hx_error(
            "hx export schema version is not supported",
            reason=REASON_VERSION_UNSUPPORTED,
            field_name=f"{field_name}.schema_version",
            source_instance=source_instance,
        )

    safe_name(
        payload.get("host"),
        field_name=f"{field_name}.host",
        reason=REASON_RECORD_INVALID,
        max_chars=MAX_HOST_CHARS,
        source_instance=source_instance,
    )
    _epoch_to_utc_iso(
        payload.get("started_at"),
        field_name=f"{field_name}.started_at",
        source_instance=source_instance,
        message="hx session timestamp is invalid",
    )
    if "ended_at" in payload and payload.get("ended_at") is not None:
        _epoch_to_utc_iso(
            payload.get("ended_at"),
            field_name=f"{field_name}.ended_at",
            source_instance=source_instance,
            message="hx session timestamp is invalid",
        )

    events_raw = payload.get("events")
    if not isinstance(events_raw, list):
        raise _hx_error(
            "hx session events must be an array",
            reason=REASON_RECORD_INVALID,
            field_name=f"{field_name}.events",
            source_instance=source_instance,
        )
    artifacts_excluded = _validate_artifacts(
        payload.get("artifacts"),
        field_name=f"{field_name}.artifacts",
        source_instance=source_instance,
        cancellation=cancellation,
    )

    parsed_events: list[tuple[int, int, int, ParsedEvent]] = []
    for event_index, event_raw in enumerate(events_raw):
        cancellation.check()
        event = _parse_event(
            event_raw,
            field_name=f"{field_name}.events[{event_index}]",
            original_index=event_index,
            source_instance=source_instance,
        )
        parsed_events.append(
            (event.seq, event.event_id, event_index, event)
        )
    # Deterministic event order by sequence and event id, with the source
    # position as a final tie-breaker for exact duplicates.
    parsed_events.sort(key=lambda item: (item[0], item[1], item[2]))
    events = tuple(
        replace(event, index=output_index)
        for output_index, (_seq, _event_id, _source_index, event) in enumerate(
            parsed_events
        )
    )
    return ParsedSession(
        session_id=session_id,
        events=events,
        artifacts_excluded=artifacts_excluded,
    )


def _format_number(value: int | float) -> str:
    if isinstance(value, int):
        return str(value)
    return format(value, ".15g")


def _outcome_summary(event: ParsedEvent) -> str:
    parts: list[str] = []
    if event.exit_code is None:
        parts.append("exit_code=unknown")
    else:
        parts.append(f"exit_code={event.exit_code}")
    if event.duration_ms is not None:
        parts.append(f"duration_ms={_format_number(event.duration_ms)}")
    return " ".join(parts)


def _session_digest(events: tuple[ParsedEvent, ...]) -> str:
    digest = hashlib.sha256()
    for event in events:
        digest.update(str(event.seq).encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(event.event_id).encode("utf-8"))
        digest.update(b"\0")
        digest.update(event.cmd.encode("utf-8"))
        digest.update(b"\0")
        exit_text = "null" if event.exit_code is None else str(event.exit_code)
        digest.update(exit_text.encode("utf-8"))
        digest.update(b"\0")
        duration_text = (
            "null"
            if event.duration_ms is None
            else _format_number(event.duration_ms)
        )
        digest.update(duration_text.encode("utf-8"))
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
        raise _hx_error(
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
        raise _hx_error(
            "hx source option is not supported",
            reason=REASON_OPTION_UNSUPPORTED,
            field_name=field_name,
            source_instance=source_instance,
        )


class HxTranscriptAdapter(FirstPartyAdapter):
    """Read-only hx shell-session export adapter for ``kind: session``."""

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
            raise _hx_error(
                "hx session source does not support a reduction policy",
                reason=REASON_OPTION_UNSUPPORTED,
                field_name="source.options.reduction_policy",
                source_instance=source.id,
            )
        screening = resolve_screening_settings(options, field_name="source.options")
        _validate_options(options, source_instance=source.id)
        mode = options.get("mode", FULL_SNAPSHOT)
        if not isinstance(mode, str) or mode not in BUILD_MODES:
            raise _hx_error(
                "hx session source mode is invalid",
                reason=REASON_MODE_INVALID,
                field_name="source.options.mode",
                source_instance=source.id,
            )
        if mode == DELTA:
            raise _hx_error(
                "hx session source mode is not supported",
                reason=REASON_MODE_UNSUPPORTED,
                field_name="source.options.mode",
                source_instance=source.id,
            )
        if source.root is None:
            raise _hx_error(
                "hx session root is unavailable",
                reason="SOURCE_UNAVAILABLE",
                field_name="root",
                source_instance=source.id,
                code=ErrorCode.SOURCE_UNAVAILABLE,
            )
        raw_root = Path(source.root)
        raw_info = _lstat_optional(
            raw_root, field_name="root", source_instance=source.id
        )
        if raw_info is None:
            raise _hx_error(
                "hx session root is unavailable",
                reason="SOURCE_UNAVAILABLE",
                field_name="root",
                source_instance=source.id,
                code=ErrorCode.SOURCE_UNAVAILABLE,
            )
        if stat.S_ISLNK(raw_info.st_mode):
            raise _hx_error(
                "hx session root must not be a symlink",
                reason="SOURCE_CONTAINMENT",
                field_name="root",
                source_instance=source.id,
            )
        try:
            root = raw_root.resolve(strict=True)
        except (FileNotFoundError, OSError, TypeError, ValueError):
            raise _hx_error(
                "hx session root is unavailable",
                reason="SOURCE_UNAVAILABLE",
                field_name="root",
                source_instance=source.id,
                code=ErrorCode.SOURCE_UNAVAILABLE,
            ) from None
        root_info = _lstat_required(root, field_name="root", source_instance=source.id)
        if not stat.S_ISDIR(root_info.st_mode):
            raise _hx_error(
                "hx session root must be a directory",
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
        artifacts_excluded_total = 0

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
            export_watermarks.append({"path": relative_path, "sha256": file_sha})
            export_field = f"exports[{export_index}]"
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                raise _hx_error(
                    "hx export is not valid UTF-8",
                    reason=REASON_RECORD_INVALID,
                    field_name=export_field,
                    source_instance=source.id,
                ) from None
            # Split on LF only. Python's str.splitlines() also splits on Unicode
            # line separators (U+2028, U+2029, U+0085) valid inside JSON strings.
            for line_number, raw_line in enumerate(text.split("\n"), 1):
                request.cancellation.check()
                line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
                if not line.strip():
                    continue
                field_name = f"{export_field}.records[{line_number}]"
                try:
                    payload = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    raise _hx_error(
                        "hx export record is not valid JSON",
                        reason=REASON_RECORD_INVALID,
                        field_name=field_name,
                        source_instance=source.id,
                    ) from None
                if not isinstance(payload, Mapping):
                    raise _hx_error(
                        "hx export record must be an object",
                        reason=REASON_RECORD_INVALID,
                        field_name=field_name,
                        source_instance=source.id,
                    )
                session_id = safe_name(
                    payload.get("session_id"),
                    field_name=f"{field_name}.session_id",
                    reason=REASON_RECORD_INVALID,
                    max_chars=MAX_SESSION_ID_CHARS,
                    source_instance=source.id,
                )
                sessions_discovered += 1
                if sessions_discovered > max_sessions:
                    raise _hx_error(
                        "hx session source exceeds its session limit",
                        reason="DOCUMENT_LIMIT",
                        field_name="limits.max_documents_per_source",
                        source_instance=source.id,
                    )
                if session_id in seen_session_ids:
                    raise _hx_error(
                        "hx session id is duplicated across export records",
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
                artifacts_excluded_total += parsed.artifacts_excluded
                digest = _session_digest(parsed.events)
                title = f"hx / {session_id}"
                session_uri_value = session_uri(request.silo, session_id)
                session_turns: list[Turn] = []
                session_sensitive = False
                for event in parsed.events:
                    request.cancellation.check()
                    event_field = f"records[{event.index}]"
                    identifiers = (
                        Identifier(value=session_id, kind="hx_session"),
                        Identifier(value=relative_path, kind="hx_export"),
                        Identifier(value=str(event.seq), kind="hx_event_seq"),
                        Identifier(value=str(event.event_id), kind="hx_event_id"),
                    )
                    redacted_fields = redact_turn_fields(
                        request.policy,
                        request.secrets,
                        silo=request.silo,
                        source_instance=source.id,
                        field_name=event_field,
                        payload={
                            "title": title,
                            "prompt": event.cmd,
                            "summary": _outcome_summary(event),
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
                        raise _hx_error(
                            "hx session source exceeds its turn limit",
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
                                turn_index=event.index,
                            ),
                            session_uri=session_uri_value,
                            silo=request.silo,
                            session_id=session_id,
                            turn_index=event.index,
                            timestamp=event.timestamp,
                            title=_redacted_string(
                                redacted_fields,
                                "title",
                                field_name=f"{event_field}.title",
                                source_instance=source.id,
                            ),
                            prompt=_redacted_string(
                                redacted_fields,
                                "prompt",
                                field_name=f"{event_field}.prompt",
                                source_instance=source.id,
                            ),
                            summary=_redacted_string(
                                redacted_fields,
                                "summary",
                                field_name=f"{event_field}.summary",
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
            skipped=tombstoned_sessions + screening_excluded_sessions,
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
        if artifacts_excluded_total:
            warnings.append(WARNING_ARTIFACTS_EXCLUDED)
        return ConnectorBatch(
            documents=(),
            turns=tuple(turns_out),
            state=state,
            warnings=tuple(warnings),
            stats={
                "exports_scanned": len(exports),
                "sessions": len(states_out),
                "turns": len(turns_out),
                "artifacts_excluded": artifacts_excluded_total,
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
    "SUPPORTED_SCHEMA_VERSION",
    "HxTranscriptAdapter",
    "ParsedEvent",
    "ParsedSession",
]
