"""Shared read-only shell-history snapshot adapter support.

This module implements the common collection, containment, screening, limit,
tombstone, and provenance contract for opt-in shell-history snapshot adapters
(``firstparty.bash-history`` and ``firstparty.zsh-history``).  Each concrete
adapter supplies its own snapshot suffix, display label, identifiers, and
record parser.

A snapshot root is an operator-provided directory holding exported history
files.  The adapter never falls back to a live host shell-history path, never
writes to the root, and never uses the network.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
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
from unified_context_core.identity import session_uri, turn_uri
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

CONNECTOR_VERSION = ADAPTER_VERSION
MAX_FILENAME_CHARS = 255

REASON_OPTION_UNSUPPORTED = "SOURCE_OPTION_UNSUPPORTED"
REASON_MODE_INVALID = "SOURCE_MODE_INVALID"
REASON_MODE_UNSUPPORTED = "SOURCE_MODE_UNSUPPORTED"

WARNING_TOMBSTONED = "TOMBSTONED_SESSION_SKIPPED"

_ALLOWED_OPTIONS = frozenset(
    {"mode", SCREENING_PRESET_OPTION, SCREENING_PERMISSIVE_ACK_OPTION}
)
_OPTION_KEY_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_DIGITS_RE = re.compile(r"[0-9]+")


def _history_error(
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


def epoch_to_utc_iso(
    value: str,
    *,
    field_name: str,
    source_instance: str,
    error: CoreError,
) -> str:
    """Convert a non-negative decimal epoch string to UTC ISO-8601."""

    if not isinstance(value, str) or _DIGITS_RE.fullmatch(value) is None:
        raise error
    try:
        numeric = int(value)
    except ValueError:
        raise error from None
    if numeric < 0:
        raise error
    try:
        parsed = datetime.fromtimestamp(numeric, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        raise error from None
    return parsed.isoformat()


@dataclass(frozen=True)
class HistoryRecord:
    """One parsed shell-history command in deterministic output order."""

    index: int
    line_number: int
    timestamp: str | None
    command: str


def _not_requested() -> PruneOutcome:
    return PruneOutcome("NOT_REQUESTED")


def _raise_source_unavailable(*, field_name: str, source_instance: str) -> NoReturn:
    raise _history_error(
        "shell history snapshot source path is unavailable",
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
    path: Path, root: Path, *, source_instance: str, field_name: str, reason: str
) -> None:
    try:
        relative = path.relative_to(root)
    except ValueError:
        raise _history_error(
            "shell history snapshot path escapes the configured source root",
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
            raise _history_error(
                "shell history snapshot path contains a symlink",
                reason="SOURCE_CONTAINMENT",
                field_name=field_name,
                source_instance=source_instance,
            )


def _opaque_session_id(relative_path: str) -> str:
    """Return a deterministic opaque session ID for a snapshot filename."""

    return hashlib.sha256(relative_path.encode("utf-8")).hexdigest()


def _session_digest(records: tuple[HistoryRecord, ...]) -> str:
    digest = hashlib.sha256()
    for record in records:
        timestamp = "null" if record.timestamp is None else record.timestamp
        digest.update(timestamp.encode("utf-8"))
        digest.update(b"\0")
        digest.update(record.command.encode("utf-8"))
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
        raise _history_error(
            "policy redaction produced an invalid turn field",
            reason="POLICY_REDACTION_INVALID",
            field_name=field_name,
            source_instance=source_instance,
        )
    return value


class ShellHistoryAdapter(FirstPartyAdapter):
    """Read-only shell-history snapshot adapter for ``kind: session``."""

    connector_id = ""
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

    file_suffix = ""
    shell_name = ""
    label = ""
    reason_record_invalid = ""
    reason_layout_invalid = ""
    identifier_session_kind = ""
    identifier_file_kind = ""
    identifier_line_kind = ""

    def describe(self) -> ConnectorDescriptor:
        return validate_adapter_descriptor(super().describe())

    def _error(
        self,
        message: str,
        *,
        reason: str,
        field_name: str | None = None,
        source_instance: str | None = None,
        code: ErrorCode = ErrorCode.POLICY_VIOLATION,
    ) -> CoreError:
        return _history_error(
            message,
            reason=reason,
            field_name=field_name,
            source_instance=source_instance,
            code=code,
        )

    def _parse_records(
        self,
        raw: bytes,
        *,
        field_name: str,
        source_instance: str,
        cancellation: CancellationToken,
    ) -> tuple[HistoryRecord, ...]:
        raise NotImplementedError

    def _discover_files(
        self,
        root: Path,
        *,
        source_instance: str,
        cancellation: CancellationToken,
    ) -> tuple[str, ...]:
        """Deterministically list top-level matching non-dot snapshot files."""

        cancellation.check()
        files: list[str] = []
        for entry in _iter_directory(
            root, field_name="root", source_instance=source_instance
        ):
            cancellation.check()
            info = _lstat_required(
                entry, field_name="root", source_instance=source_instance
            )
            if stat.S_ISLNK(info.st_mode):
                raise self._error(
                    f"{self.label} snapshot entry must not be a symlink",
                    reason="SOURCE_CONTAINMENT",
                    field_name="root",
                    source_instance=source_instance,
                )
            if entry.name.startswith("."):
                continue
            if not stat.S_ISREG(info.st_mode):
                raise self._error(
                    f"{self.label} snapshot layout is unsupported",
                    reason=self.reason_layout_invalid,
                    field_name="snapshot",
                    source_instance=source_instance,
                )
            if not entry.name.endswith(self.file_suffix):
                # Other top-level regular files are ignored and never opened.
                continue
            name = safe_name(
                entry.name,
                field_name="snapshot",
                reason=self.reason_layout_invalid,
                max_chars=MAX_FILENAME_CHARS,
                source_instance=source_instance,
            )
            _require_contained_components(
                entry,
                root,
                source_instance=source_instance,
                field_name="snapshot",
                reason=self.reason_layout_invalid,
            )
            files.append(name)
        return tuple(sorted(files))

    def _resolve_root(self, raw_root: Path, *, source_instance: str) -> Path:
        """Resolve a root path after rejecting symlinked path components."""

        try:
            absolute = Path(os.path.abspath(os.fspath(raw_root)))
        except (TypeError, ValueError, OSError):
            raise self._error(
                f"{self.label} session root is unavailable",
                reason="SOURCE_UNAVAILABLE",
                field_name="root",
                source_instance=source_instance,
                code=ErrorCode.SOURCE_UNAVAILABLE,
            ) from None
        parts = absolute.parts
        if parts and parts[0] == absolute.anchor:
            parts = parts[1:]
        current = Path(absolute.anchor)
        for part in parts:
            current = current / part
            info = _lstat_optional(
                current, field_name="root", source_instance=source_instance
            )
            if info is None:
                raise self._error(
                    f"{self.label} session root is unavailable",
                    reason="SOURCE_UNAVAILABLE",
                    field_name="root",
                    source_instance=source_instance,
                    code=ErrorCode.SOURCE_UNAVAILABLE,
                )
            if stat.S_ISLNK(info.st_mode):
                raise self._error(
                    f"{self.label} session root path contains a symlink",
                    reason="SOURCE_CONTAINMENT",
                    field_name="root",
                    source_instance=source_instance,
                )
        root_info = _lstat_required(
            absolute, field_name="root", source_instance=source_instance
        )
        if not stat.S_ISDIR(root_info.st_mode):
            raise self._error(
                f"{self.label} session root must be a directory",
                reason="SOURCE_UNAVAILABLE",
                field_name="root",
                source_instance=source_instance,
                code=ErrorCode.SOURCE_UNAVAILABLE,
            )
        try:
            return absolute.resolve(strict=True)
        except (FileNotFoundError, OSError, TypeError, ValueError):
            raise self._error(
                f"{self.label} session root is unavailable",
                reason="SOURCE_UNAVAILABLE",
                field_name="root",
                source_instance=source_instance,
                code=ErrorCode.SOURCE_UNAVAILABLE,
            ) from None

    def _validate_options(
        self, options: Mapping[str, object], *, source_instance: str
    ) -> None:
        for key in options:
            if isinstance(key, str) and key in _ALLOWED_OPTIONS:
                continue
            key_text = str(key)
            field_name = (
                f"source.options.{key_text}"
                if _OPTION_KEY_RE.fullmatch(key_text)
                else "source.options"
            )
            raise self._error(
                f"{self.label} source option is not supported",
                reason=REASON_OPTION_UNSUPPORTED,
                field_name=field_name,
                source_instance=source_instance,
            )

    def _collect(self, request: CollectRequest, *, guard: object) -> ConnectorBatch:
        source = request.source
        started_at = request.clock.now().isoformat()
        options = dict(source.options)
        if "reduction_policy" in options:
            raise self._error(
                f"{self.label} session source does not support a reduction policy",
                reason=REASON_OPTION_UNSUPPORTED,
                field_name="source.options.reduction_policy",
                source_instance=source.id,
            )
        screening = resolve_screening_settings(options, field_name="source.options")
        self._validate_options(options, source_instance=source.id)
        mode = options.get("mode", FULL_SNAPSHOT)
        if not isinstance(mode, str) or mode not in BUILD_MODES:
            raise self._error(
                f"{self.label} session source mode is invalid",
                reason=REASON_MODE_INVALID,
                field_name="source.options.mode",
                source_instance=source.id,
            )
        if mode == DELTA:
            raise self._error(
                f"{self.label} session source mode is not supported",
                reason=REASON_MODE_UNSUPPORTED,
                field_name="source.options.mode",
                source_instance=source.id,
            )
        if source.root is None:
            raise self._error(
                f"{self.label} session root is unavailable",
                reason="SOURCE_UNAVAILABLE",
                field_name="root",
                source_instance=source.id,
                code=ErrorCode.SOURCE_UNAVAILABLE,
            )
        root = self._resolve_root(Path(source.root), source_instance=source.id)
        max_file_bytes = int(
            getattr(request.limits, "max_file_bytes", 10 * 1024 * 1024)
        )
        max_sessions = int(
            getattr(request.limits, "max_documents_per_source", 100_000)
        )
        max_turns = int(getattr(request.limits, "max_snapshot_records", 100_000))

        files = self._discover_files(
            root,
            source_instance=source.id,
            cancellation=request.cancellation,
        )

        turns_out: list[Turn] = []
        states_out: list[SessionSourceState] = []
        file_watermarks: list[dict[str, str]] = []
        snapshots_discovered = 0
        tombstoned_sessions = 0
        screening_excluded_sessions = 0

        for file_index, relative_path in enumerate(files):
            request.cancellation.check()
            candidate = root.joinpath(*PurePosixPath(relative_path).parts)
            session_id = _opaque_session_id(relative_path)
            snapshots_discovered += 1
            if snapshots_discovered > max_sessions:
                raise self._error(
                    f"{self.label} session source exceeds its session limit",
                    reason="DOCUMENT_LIMIT",
                    field_name="limits.max_documents_per_source",
                    source_instance=source.id,
                )
            if is_tombstoned(request.tombstones, request.silo, session_id):
                tombstoned_sessions += 1
                continue
            raw = read_contained_bytes(
                candidate,
                root=root,
                max_bytes=max_file_bytes,
                field_name="snapshot",
                source_instance=source.id,
            )
            file_sha = hashlib.sha256(raw).hexdigest()
            file_watermarks.append({"path": relative_path, "sha256": file_sha})
            records = self._parse_records(
                raw,
                field_name=f"files[{file_index}]",
                source_instance=source.id,
                cancellation=request.cancellation,
            )
            digest = _session_digest(records)
            title = f"{self.shell_name} / {relative_path}"
            session_uri_value = session_uri(request.silo, session_id)
            session_turns: list[Turn] = []
            session_sensitive = False
            for record in records:
                request.cancellation.check()
                record_field = f"files[{file_index}].records[{record.index}]"
                identifiers = (
                    Identifier(value=session_id, kind=self.identifier_session_kind),
                    Identifier(value=session_id, kind=self.identifier_file_kind),
                    Identifier(
                        value=str(record.line_number),
                        kind=self.identifier_line_kind,
                    ),
                )
                redacted_fields = redact_turn_fields(
                    request.policy,
                    request.secrets,
                    silo=request.silo,
                    source_instance=source.id,
                    field_name=record_field,
                    payload={
                        "title": title,
                        "prompt": record.command,
                        "summary": "",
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
                    raise self._error(
                        f"{self.label} session source exceeds its turn limit",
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
                            field_name=f"{record_field}.title",
                            source_instance=source.id,
                        ),
                        prompt=_redacted_string(
                            redacted_fields,
                            "prompt",
                            field_name=f"{record_field}.prompt",
                            source_instance=source.id,
                        ),
                        summary=_redacted_string(
                            redacted_fields,
                            "summary",
                            field_name=f"{record_field}.summary",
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
            scanned=snapshots_discovered,
            indexed=len(turns_out),
            skipped=tombstoned_sessions + screening_excluded_sessions,
        )
        completeness = Completeness(complete=True, coverage="full")
        watermark = fingerprint_json(file_watermarks)
        descriptor = self.describe()
        checkpoint_payload: dict[str, object] = {
            "source": source.id,
            "connector": descriptor.id,
            "connector_version": descriptor.version,
            "policy": policy_fingerprint,
            "root": str(root),
            "options": options,
            "files": list(files),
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
        return ConnectorBatch(
            documents=(),
            turns=tuple(turns_out),
            state=state,
            warnings=tuple(warnings),
            stats={
                "files_scanned": len(files),
                "sessions": len(states_out),
                "turns": len(turns_out),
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
    "CONNECTOR_VERSION",
    "HistoryRecord",
    "MAX_FILENAME_CHARS",
    "REASON_MODE_INVALID",
    "REASON_MODE_UNSUPPORTED",
    "REASON_OPTION_UNSUPPORTED",
    "ShellHistoryAdapter",
    "WARNING_TOMBSTONED",
    "epoch_to_utc_iso",
]
