"""Canonical conversation archive connector (``conversation-archive-v1``).

The connector reads only ``manifest.json`` and the canonical JSONL shards it
lists under ``canonical/``.  Raw export directories, export archives, and any
file outside the manifest-declared canonical shards are never opened.

Mapping (U-02 resolution):

* session identity is ``ucsession:v1:<silo>:<encoded archive source_id>``
  (silo plus archive conversation id);
* turn identity is ``ucturn:v1:<silo>:<encoded session_id>:id=<encoded turn_id>``
  using the canonical ``turn_id``;
* ``content_sha256`` on every emitted turn and session state is the canonical
  record ``content_hash``, verified against the canonical turn content;
* no legacy ``session://`` alias is emitted;
* the manifest sha256 is the revision pin recorded in the source state
  watermark/checkpoint and in each archive citation.

All failures are fail-closed :class:`CoreError` values with sanitized
messages and stable reason codes.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
from typing import Mapping
import unicodedata

from .._version import TURN_SCHEMA_VERSION
from ..archive_reduction import (
    REDUCTION_POLICY_OPTION,
    filter_archive_batch,
)
from ..errors import CoreError, ErrorCode
from ..identity import (
    MAX_SESSION_ID_CHARS,
    MAX_TURN_ID_CHARS,
    session_uri,
    turn_uri,
)
from ..models import (
    Completeness,
    ConnectorDescriptor,
    Identifier,
    PruneOutcome,
    RunCounters,
    SessionSourceState,
    SourceState,
    Turn,
)
from ..policy.reduction import load_reduction_rule_pack
from ..screening import (
    ScreeningSettings,
    call_policy_scan,
    resolve_screening_settings,
)
from .base import (
    BUILD_MODES,
    DELTA,
    FULL_SNAPSHOT,
    CollectRequest,
    ConnectorBatch,
    fingerprint_json,
    is_tombstoned,
    network_guard,
)

ARCHIVE_SCHEMA_VERSION = "conversation-archive-v1"
CONNECTOR_ID = "builtin.conversation-archive"
CONNECTOR_VERSION = "1.0.0"
MANIFEST_NAME = "manifest.json"
CANONICAL_DIR = "canonical"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_RAW_EXPORT_NAME_RE = re.compile(r"^conversations(?:-[0-9]+)?\.json$")
_ROLE_FALLBACK = "unknown"
_CITATION_SEPARATORS = frozenset({";", "=", "#"})
_REQUIRED_MANIFEST_COUNTS = (
    "assistant_turns",
    "attachments_referenced",
    "attachments_resolved",
    "attachments_unresolved",
    "canonical_conversations",
    "context_turns",
    "duplicate_source_ids",
    "raw_conversations",
    "skipped_missing_id",
    "turns_total",
    "user_turns",
)


def _safe_text(value: object, *, max_chars: int) -> bool:
    if not isinstance(value, str) or not value or len(value) > max_chars:
        return False
    if unicodedata.normalize("NFC", value) != value:
        return False
    for char in value:
        if unicodedata.category(char) in {"Cc", "Cs"}:
            return False
        if char in _CITATION_SEPARATORS:
            return False
    return True


@dataclass(frozen=True)
class ArchiveShard:
    """One manifest-declared canonical shard."""

    file: str
    sha256: str
    records: int

    def to_dict(self) -> dict[str, object]:
        return {
            "file": self.file,
            "sha256": self.sha256,
            "records": self.records,
        }


@dataclass(frozen=True)
class ArchiveCitation:
    """archive citation: manifest path, shard sha256, record identifier.

    The manifest path is archive-relative (``manifest.json`` by default), not
    a host path, so core stays silo-portable.
    """

    manifest_path: str
    manifest_sha256: str
    shard_path: str
    shard_sha256: str
    record_id: str
    turn_id: str | None = None

    def __post_init__(self) -> None:
        for field_name, value in (
            ("manifest_path", self.manifest_path),
            ("shard_path", self.shard_path),
            ("record_id", self.record_id),
            ("turn_id", self.turn_id),
        ):
            if field_name == "turn_id" and value is None:
                continue
            if not _safe_text(value, max_chars=MAX_TURN_ID_CHARS if field_name == "turn_id" else 8_192):
                raise ValueError(f"archive citation {field_name} is invalid")
        if _HEX64_RE.fullmatch(self.manifest_sha256) is None:
            raise ValueError("archive citation manifest_sha256 must be SHA-256")
        if _HEX64_RE.fullmatch(self.shard_sha256) is None:
            raise ValueError("archive citation shard_sha256 must be SHA-256")

    def format(self) -> str:
        parts = [
            f"{self.manifest_path}#sha256={self.manifest_sha256}",
            f"{self.shard_path}#sha256={self.shard_sha256}",
            f"record={self.record_id}",
        ]
        if self.turn_id:
            parts.append(f"turn={self.turn_id}")
        return ";".join(parts)

    def to_dict(self) -> dict[str, object]:
        result: dict[str, object] = {
            "manifest_path": self.manifest_path,
            "manifest_sha256": self.manifest_sha256,
            "shard_path": self.shard_path,
            "shard_sha256": self.shard_sha256,
            "record_id": self.record_id,
        }
        if self.turn_id is not None:
            result["turn_id"] = self.turn_id
        return result

    @classmethod
    def parse(cls, text: str) -> "ArchiveCitation":
        """Parse the canonical archive citation form emitted by this connector.

        All path/identifier fields reject the citation separators (``;``,
        ``=``, ``#``) and control characters, so the form is unambiguous.
        """

        if not isinstance(text, str) or not text:
            raise ValueError("archive citation is invalid")
        parts = text.split(";")
        if len(parts) not in {3, 4}:
            raise ValueError("archive citation has invalid field count")

        def _split_hash(segment: str, prefix: str) -> tuple[str, str]:
            marker = "#sha256="
            if not segment.startswith(prefix) or marker not in segment:
                raise ValueError("archive citation path is invalid")
            path_value, digest = segment.split(marker, 1)
            if not path_value or _HEX64_RE.fullmatch(digest) is None:
                raise ValueError("archive citation path is invalid")
            return path_value, digest

        manifest_path, manifest_sha256 = _split_hash(parts[0], "")
        shard_path, shard_sha256 = _split_hash(parts[1], "")
        if not parts[2].startswith("record="):
            raise ValueError("archive citation record is invalid")
        record_id = parts[2][len("record=") :]
        turn_id = None
        if len(parts) == 4:
            if not parts[3].startswith("turn="):
                raise ValueError("archive citation turn is invalid")
            turn_id = parts[3][len("turn=") :]
        return cls(
            manifest_path=manifest_path,
            manifest_sha256=manifest_sha256,
            shard_path=shard_path,
            shard_sha256=shard_sha256,
            record_id=record_id,
            turn_id=turn_id,
        )


def _error(
    reason: str,
    message: str,
    *,
    field_name: str | None = None,
    code: ErrorCode = ErrorCode.POLICY_VIOLATION,
    source_instance: str | None = None,
) -> CoreError:
    return CoreError(
        code,
        message,
        field_name=field_name,
        reason=reason,
        source_instance=source_instance,
    )


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_timestamp(value: object, *, field_name: str, source_instance: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise _error(
            "ARCHIVE_RECORD_INVALID",
            "archive record timestamp is invalid",
            field_name=field_name,
            source_instance=source_instance,
        )
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise _error(
            "ARCHIVE_RECORD_INVALID",
            "archive record timestamp is invalid",
            field_name=field_name,
            source_instance=source_instance,
        ) from None
    if parsed.tzinfo is None:
        raise _error(
            "ARCHIVE_RECORD_INVALID",
            "archive record timestamp must include a timezone",
            field_name=field_name,
            source_instance=source_instance,
        )
    return value


def _raw_export_markers(root: Path) -> tuple[str, ...]:
    markers: list[str] = []
    try:
        children = sorted(root.iterdir(), key=lambda item: item.name)
    except OSError:
        return ()
    for child in children:
        if not child.is_file():
            continue
        if _RAW_EXPORT_NAME_RE.fullmatch(child.name) or child.suffix.lower() in {
            ".zip",
        }:
            markers.append(child.name)
    return tuple(markers)


def _read_bounded(
    path: Path,
    *,
    root: Path,
    max_bytes: int,
    source_instance: str,
    field_name: str,
) -> bytes:
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise _error(
            "MANIFEST_MISSING" if path.name == MANIFEST_NAME else "SHARD_MISSING",
            "conversation archive file is missing",
            field_name=field_name,
            code=ErrorCode.SOURCE_UNAVAILABLE,
            source_instance=source_instance,
        ) from None
    except OSError:
        raise _error(
            "SOURCE_UNAVAILABLE",
            "conversation archive file is unreadable",
            field_name=field_name,
            code=ErrorCode.SOURCE_UNAVAILABLE,
            source_instance=source_instance,
        ) from None
    if path.is_symlink():
        raise _error(
            "SOURCE_CONTAINMENT",
            "conversation archive file must not be a symlink",
            field_name=field_name,
            source_instance=source_instance,
        )
    if not path.is_file():
        raise _error(
            "SOURCE_CONTAINMENT",
            "conversation archive file must be a regular file",
            field_name=field_name,
            source_instance=source_instance,
        )
    resolved = path.resolve(strict=True)
    if not _within(resolved, root):
        raise _error(
            "SOURCE_CONTAINMENT",
            "conversation archive file escapes the configured source root",
            field_name=field_name,
            source_instance=source_instance,
        )
    if info.st_size > max_bytes:
        raise _error(
            "FILE_TOO_LARGE",
            "conversation archive file exceeds its size limit",
            field_name=field_name,
            source_instance=source_instance,
        )
    try:
        with path.open("rb") as handle:
            data = handle.read(max_bytes + 1)
    except OSError:
        raise _error(
            "SOURCE_UNAVAILABLE",
            "conversation archive file is unreadable",
            field_name=field_name,
            code=ErrorCode.SOURCE_UNAVAILABLE,
            source_instance=source_instance,
        ) from None
    if len(data) > max_bytes:
        raise _error(
            "FILE_TOO_LARGE",
            "conversation archive file exceeds its size limit",
            field_name=field_name,
            source_instance=source_instance,
        )
    return data


def _parse_manifest(
    raw: bytes,
    *,
    source_instance: str,
) -> tuple[dict[str, object], tuple[ArchiveShard, ...]]:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise _error(
            "MANIFEST_INVALID",
            "conversation archive manifest is not valid UTF-8 JSON",
            field_name="manifest",
            source_instance=source_instance,
        ) from None
    if not isinstance(payload, dict):
        raise _error(
            "MANIFEST_INVALID",
            "conversation archive manifest must be a JSON object",
            field_name="manifest",
            source_instance=source_instance,
        )
    if payload.get("schema_version") != ARCHIVE_SCHEMA_VERSION:
        raise _error(
            "ARCHIVE_SCHEMA_UNSUPPORTED",
            "conversation archive schema version is unsupported",
            field_name="manifest.schema_version",
            source_instance=source_instance,
        )
    raw_shards = payload.get("shards")
    if not isinstance(raw_shards, list) or not raw_shards:
        raise _error(
            "MANIFEST_INVALID",
            "conversation archive manifest must declare canonical shards",
            field_name="manifest.shards",
            source_instance=source_instance,
        )
    shards: list[ArchiveShard] = []
    seen_files: set[str] = set()
    shard_root = PurePosixPath(CANONICAL_DIR)
    for index, item in enumerate(raw_shards):
        field_name = f"manifest.shards[{index}]"
        if not isinstance(item, Mapping):
            raise _error(
                "MANIFEST_INVALID",
                "conversation archive shard entry must be an object",
                field_name=field_name,
                source_instance=source_instance,
            )
        file_value = item.get("file")
        sha_value = item.get("sha256")
        records_value = item.get("records")
        if not isinstance(file_value, str) or not file_value:
            raise _error(
                "SHARD_PATH_INVALID",
                "conversation archive shard path is missing",
                field_name=f"{field_name}.file",
                source_instance=source_instance,
            )
        if "\\" in file_value or file_value.startswith("/"):
            raise _error(
                "SHARD_PATH_INVALID",
                "conversation archive shard path must be relative POSIX",
                field_name=f"{field_name}.file",
                source_instance=source_instance,
            )
        parts = PurePosixPath(file_value).parts
        if (
            not parts
            or any(part in {"", ".", ".."} for part in parts)
            or parts[0] != shard_root.parts[0]
            or len(parts) < 2
            or not parts[-1].endswith(".jsonl")
        ):
            raise _error(
                "SHARD_PATH_INVALID",
                "conversation archive shards must live under canonical/ as JSONL",
                field_name=f"{field_name}.file",
                source_instance=source_instance,
            )
        if PurePosixPath(*parts).as_posix() != file_value:
            raise _error(
                "SHARD_PATH_INVALID",
                "conversation archive shard path is not canonical",
                field_name=f"{field_name}.file",
                source_instance=source_instance,
            )
        if file_value in seen_files:
            raise _error(
                "DUPLICATE_SHARD_PATH",
                "conversation archive manifest lists a shard twice",
                field_name=f"{field_name}.file",
                source_instance=source_instance,
            )
        seen_files.add(file_value)
        if not isinstance(sha_value, str) or _HEX64_RE.fullmatch(sha_value) is None:
            raise _error(
                "MANIFEST_INVALID",
                "conversation archive shard sha256 is invalid",
                field_name=f"{field_name}.sha256",
                source_instance=source_instance,
            )
        if not _is_int(records_value) or int(records_value) < 0:
            raise _error(
                "MANIFEST_INVALID",
                "conversation archive shard record count is invalid",
                field_name=f"{field_name}.records",
                source_instance=source_instance,
            )
        shards.append(
            ArchiveShard(
                file=file_value,
                sha256=sha_value,
                records=int(records_value),
            )
        )
    counts = payload.get("counts")
    if not isinstance(counts, Mapping):
        raise _error(
            "MANIFEST_INVALID",
            "conversation archive manifest counts are missing",
            field_name="manifest.counts",
            source_instance=source_instance,
        )
    for key in _REQUIRED_MANIFEST_COUNTS:
        value = counts.get(key)
        if not _is_int(value) or int(value) < 0:
            raise _error(
                "MANIFEST_INVALID",
                "conversation archive manifest count is invalid",
                field_name=f"manifest.counts.{key}",
                source_instance=source_instance,
            )
    raw_roles = counts.get("roles")
    if not isinstance(raw_roles, Mapping):
        raise _error(
            "MANIFEST_INVALID",
            "conversation archive manifest roles are missing",
            field_name="manifest.counts.roles",
            source_instance=source_instance,
        )
    for role, count in raw_roles.items():
        if (
            not isinstance(role, str)
            or not role
            or not _is_int(count)
            or int(count) < 0
        ):
            raise _error(
                "MANIFEST_INVALID",
                "conversation archive manifest roles are invalid",
                field_name="manifest.counts.roles",
                source_instance=source_instance,
            )
    raw_duplicates = payload.get("duplicate_source_ids")
    if not isinstance(raw_duplicates, list):
        raise _error(
            "MANIFEST_INVALID",
            "conversation archive manifest duplicate_source_ids is invalid",
            field_name="manifest.duplicate_source_ids",
            source_instance=source_instance,
        )
    if any(not isinstance(item, str) or not item for item in raw_duplicates):
        raise _error(
            "MANIFEST_INVALID",
            "conversation archive manifest duplicate_source_ids is invalid",
            field_name="manifest.duplicate_source_ids",
            source_instance=source_instance,
        )
    duplicate_count = int(counts["duplicate_source_ids"])
    if len(raw_duplicates) != min(duplicate_count, 50):
        raise _error(
            "MANIFEST_COUNT_MISMATCH",
            "conversation archive duplicate_source_ids disagrees with manifest counts",
            field_name="manifest.duplicate_source_ids",
            source_instance=source_instance,
        )
    referenced = int(counts["attachments_referenced"])
    if int(counts["attachments_resolved"]) + int(
        counts["attachments_unresolved"]
    ) != referenced:
        raise _error(
            "MANIFEST_COUNT_MISMATCH",
            "conversation archive attachment counts disagree",
            field_name="manifest.counts.attachments_unresolved",
            source_instance=source_instance,
        )
    declared_records = sum(shard.records for shard in shards)
    if declared_records != int(counts["canonical_conversations"]):
        raise _error(
            "MANIFEST_COUNT_MISMATCH",
            "conversation archive shard records disagree with manifest counts",
            field_name="manifest.counts.canonical_conversations",
            source_instance=source_instance,
        )
    return payload, tuple(shards)


def _record_identifier(value: str, kind: str) -> Identifier:
    return Identifier(value=value, kind=kind)


def _canonical_record_id(
    value: object,
    *,
    field_name: str,
    max_chars: int,
    source_instance: str,
) -> str:
    if not _safe_text(value, max_chars=max_chars):
        raise _error(
            "ARCHIVE_RECORD_INVALID",
            "conversation archive record identifier is invalid",
            field_name=field_name,
            source_instance=source_instance,
        )
    return value  # type: ignore[return-value]


def redact_turn_fields(
    policy: object,
    secrets: object,
    *,
    silo: str,
    source_instance: str,
    field_name: str,
    payload: Mapping[str, object],
    screening: ScreeningSettings | None = None,
) -> Mapping[str, object] | None:
    """Fail-closed policy redaction for session turn text fields.

    Shared by the conversation archive connector and first-party session
    adapters.  Returns ``None`` when ``strict`` screening excludes the
    conversation.
    """

    from ..policy.base import RedactionContext

    effective = screening or ScreeningSettings()
    redact = getattr(policy, "redact", None)
    if not callable(redact):
        raise _error(
            "POLICY_REDACTION_UNAVAILABLE",
            "policy pack does not provide archive turn redaction",
            field_name=field_name,
            source_instance=source_instance,
        )
    result = redact(
        payload,
        RedactionContext(
            silo=silo,
            source_instance=source_instance,
            source_kind="session",
            field_path=field_name,
            screening_preset=effective.preset,
            permissive_acknowledged=effective.permissive_acknowledged,
        ),
    )
    if bool(getattr(result, "excluded", False)):
        return None
    redacted = dict(result.record)
    if not bool(getattr(result, "safe", False)):
        raise _error(
            "POLICY_UNSAFE_RECORD",
            "policy marked the redacted archive turn unsafe",
            field_name=field_name,
            source_instance=source_instance,
        )
    scan = getattr(policy, "scan", None)
    if callable(scan) and call_policy_scan(scan, redacted, secrets, effective):
        raise _error(
            "POLICY_LEAK_DETECTED",
            "redacted archive turn failed the policy scan",
            field_name=field_name,
            source_instance=source_instance,
        )
    return redacted


def _redacted_string(
    record: Mapping[str, object],
    key: str,
    *,
    field_name: str,
    source_instance: str,
) -> str:
    value = record.get(key)
    if not isinstance(value, str):
        raise _error(
            "POLICY_REDACTION_INVALID",
            "policy redaction produced an invalid archive turn field",
            field_name=field_name,
            source_instance=source_instance,
        )
    return value


def _redacted_string_tuple(
    record: Mapping[str, object],
    key: str,
    *,
    field_name: str,
    source_instance: str,
) -> tuple[str, ...]:
    value = record.get(key)
    if not isinstance(value, (list, tuple)) or not all(
        isinstance(item, str) for item in value
    ):
        raise _error(
            "POLICY_REDACTION_INVALID",
            "policy redaction produced an invalid archive turn field",
            field_name=field_name,
            source_instance=source_instance,
        )
    return tuple(value)


def _record_attachments(
    record: Mapping[str, object],
    *,
    source_instance: str,
) -> tuple[str, ...]:
    raw = record.get("attachments")
    if not isinstance(raw, list):
        raise _error(
            "ARCHIVE_RECORD_INVALID",
            "conversation archive record attachments must be an array",
            field_name="records.attachments",
            source_instance=source_instance,
        )
    refs: list[str] = []
    for index, item in enumerate(raw):
        field_name = f"records.attachments[{index}]"
        if not isinstance(item, Mapping):
            raise _error(
                "ARCHIVE_RECORD_INVALID",
                "conversation archive attachment must be an object",
                field_name=field_name,
                source_instance=source_instance,
            )
        ref = _canonical_record_id(
            item.get("ref"),
            field_name=f"{field_name}.ref",
            max_chars=MAX_TURN_ID_CHARS,
            source_instance=source_instance,
        )
        for optional in ("asset_pointer", "scheme"):
            if optional in item and (
                not isinstance(item[optional], str) or not item[optional]
            ):
                raise _error(
                    "ARCHIVE_RECORD_INVALID",
                    "conversation archive attachment field is invalid",
                    field_name=f"{field_name}.{optional}",
                    source_instance=source_instance,
                )
        refs.append(ref)
    return tuple(refs)


class ConversationArchiveConnector:
    """Read a ``conversation-archive-v1`` manifest and canonical shards."""

    def __init__(self, connector_id: str = CONNECTOR_ID) -> None:
        self.connector_id = connector_id

    def describe(self) -> ConnectorDescriptor:
        return ConnectorDescriptor(
            id=self.connector_id,
            version=CONNECTOR_VERSION,
            source_kinds=("session",),
            document_schema_versions=("1.0.0",),
            turn_schema_versions=(TURN_SCHEMA_VERSION,),
            capabilities=frozenset(
                {
                    "full_snapshot",
                    "revision_pin",
                    "manifest_mapping",
                    "containment_safe_shards",
                    "tombstone_filtered",
                }
            ),
            network_access=False,
            mutates_sources=False,
        )

    def collect(self, request: CollectRequest) -> ConnectorBatch:
        descriptor = self.describe()
        with network_guard(descriptor.network_access) as guard:
            source = request.source
            started_at = request.clock.now().isoformat()
            options = dict(source.options)
            screening = resolve_screening_settings(options, field_name="source.options")
            mode = str(options.get("mode", FULL_SNAPSHOT))
            if mode not in BUILD_MODES:
                raise _error(
                    "SOURCE_MODE_INVALID",
                    "conversation archive source mode is invalid",
                    field_name="source.options.mode",
                    source_instance=source.id,
                )
            if mode == DELTA:
                raise _error(
                    "SOURCE_MODE_UNSUPPORTED",
                    "conversation archive source mode is not supported",
                    field_name="source.options.mode",
                    source_instance=source.id,
                )
            reduction_policy: object | None = None
            reduction_policy_fingerprint: str | None = None
            if REDUCTION_POLICY_OPTION in options:
                raw_policy_path = options.get(REDUCTION_POLICY_OPTION)
                policy_field = f"source.options.{REDUCTION_POLICY_OPTION}"
                if not isinstance(raw_policy_path, str) or not raw_policy_path.strip():
                    raise _error(
                        "REDUCTION_POLICY_INVALID",
                        "conversation archive reduction policy must be a non-empty path",
                        field_name=policy_field,
                        source_instance=source.id,
                    )
                try:
                    reduction_policy = load_reduction_rule_pack(raw_policy_path)
                except CoreError as exc:
                    reason = (
                        exc.reason
                        if isinstance(exc.reason, str) and exc.reason
                        else "REDUCTION_POLICY_INVALID"
                    )
                    raise _error(
                        reason,
                        "conversation archive reduction policy is invalid",
                        field_name=policy_field,
                        source_instance=source.id,
                    ) from None
                reduction_policy_fingerprint = (
                    reduction_policy.describe().fingerprint  # type: ignore[attr-defined]
                )
            try:
                root = Path(source.root).resolve(strict=True)
            except (FileNotFoundError, OSError):
                raise _error(
                    "SOURCE_UNAVAILABLE",
                    "conversation archive root is unavailable",
                    field_name="root",
                    code=ErrorCode.SOURCE_UNAVAILABLE,
                    source_instance=source.id,
                ) from None
            if not root.is_dir():
                raise _error(
                    "SOURCE_UNAVAILABLE",
                    "conversation archive root must be a directory",
                    field_name="root",
                    code=ErrorCode.SOURCE_UNAVAILABLE,
                    source_instance=source.id,
                )
            max_file_bytes = int(
                getattr(request.limits, "max_file_bytes", 10 * 1024 * 1024)
            )
            max_conversations = int(
                getattr(request.limits, "max_documents_per_source", 100_000)
            )
            max_turns = int(
                getattr(request.limits, "max_snapshot_records", 100_000)
            )

            manifest_path = root / MANIFEST_NAME
            if not manifest_path.exists():
                markers = _raw_export_markers(root)
                if markers:
                    raise _error(
                        "RAW_EXPORT_REFUSED",
                        "raw export directories are not a conversation archive",
                        field_name="root",
                        source_instance=source.id,
                    )
                raise _error(
                    "MANIFEST_MISSING",
                    "conversation archive manifest is missing",
                    field_name="manifest",
                    code=ErrorCode.SOURCE_UNAVAILABLE,
                    source_instance=source.id,
                )
            manifest_raw = _read_bounded(
                manifest_path,
                root=root,
                max_bytes=max_file_bytes,
                source_instance=source.id,
                field_name="manifest",
            )
            manifest_sha256 = hashlib.sha256(manifest_raw).hexdigest()
            _manifest, shards = _parse_manifest(
                manifest_raw, source_instance=source.id
            )

            canonical_root = (root / CANONICAL_DIR).resolve(strict=True) if (
                root / CANONICAL_DIR
            ).exists() else root / CANONICAL_DIR
            if not canonical_root.is_dir() or not _within(canonical_root, root):
                raise _error(
                    "SOURCE_CONTAINMENT",
                    "conversation archive canonical directory is invalid",
                    field_name="canonical",
                    source_instance=source.id,
                )

            turns_out: list[Turn] = []
            states_out: list[SessionSourceState] = []
            seen_conversations: set[str] = set()
            conversation_count = 0
            total_turns = 0
            tombstoned_sessions = 0
            screening_excluded_conversations = 0
            role_counts: Counter[str] = Counter()
            total_attachments = 0

            for shard in shards:
                request.cancellation.check()
                parts = PurePosixPath(shard.file).parts
                candidate = root.joinpath(*parts)
                # Reject symlinked parents as well as a symlinked shard.
                current = root
                for part in parts:
                    current = current / part
                    if current.is_symlink():
                        raise _error(
                            "SOURCE_CONTAINMENT",
                            "conversation archive shard path contains a symlink",
                            field_name="shards.file",
                            source_instance=source.id,
                        )
                if not candidate.exists():
                    raise _error(
                        "SHARD_MISSING",
                        "conversation archive shard is missing",
                        field_name="shards.file",
                        code=ErrorCode.SOURCE_UNAVAILABLE,
                        source_instance=source.id,
                    )
                resolved_shard = candidate.resolve(strict=True)
                if not _within(resolved_shard, root) or not _within(
                    resolved_shard, canonical_root
                ):
                    raise _error(
                        "SOURCE_CONTAINMENT",
                        "conversation archive shard escapes canonical/",
                        field_name="shards.file",
                        source_instance=source.id,
                    )
                shard_raw = _read_bounded(
                    resolved_shard,
                    root=root,
                    max_bytes=max_file_bytes,
                    source_instance=source.id,
                    field_name="shards.file",
                )
                if hashlib.sha256(shard_raw).hexdigest() != shard.sha256:
                    raise _error(
                        "SHARD_HASH_MISMATCH",
                        "conversation archive shard sha256 does not match manifest",
                        field_name="shards.sha256",
                        source_instance=source.id,
                    )
                try:
                    text = shard_raw.decode("utf-8")
                except UnicodeDecodeError:
                    raise _error(
                        "ARCHIVE_RECORD_INVALID",
                        "conversation archive shard is not valid UTF-8",
                        field_name="shards.file",
                        source_instance=source.id,
                    ) from None
                lines = [line for line in text.splitlines() if line.strip()]
                if len(lines) != shard.records:
                    raise _error(
                        "SHARD_RECORD_COUNT_MISMATCH",
                        "conversation archive shard record count does not match manifest",
                        field_name="shards.records",
                        source_instance=source.id,
                    )
                for line in lines:
                    request.cancellation.check()
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        raise _error(
                            "ARCHIVE_RECORD_INVALID",
                            "conversation archive record is not valid JSON",
                            field_name="records",
                            source_instance=source.id,
                        ) from None
                    if not isinstance(record, Mapping):
                        raise _error(
                            "ARCHIVE_RECORD_INVALID",
                            "conversation archive record must be an object",
                            field_name="records",
                            source_instance=source.id,
                        )
                    source_id = _canonical_record_id(
                        record.get("source_id"),
                        field_name="records.source_id",
                        max_chars=MAX_SESSION_ID_CHARS,
                        source_instance=source.id,
                    )
                    conversation_count += 1
                    if conversation_count > max_conversations:
                        raise _error(
                            "DOCUMENT_LIMIT",
                            "conversation archive exceeds its conversation limit",
                            field_name="limits.max_documents_per_source",
                            source_instance=source.id,
                        )
                    if source_id in seen_conversations:
                        raise _error(
                            "AMBIGUOUS_ARCHIVE_ID",
                            "conversation archive contains a duplicate conversation id",
                            field_name="records.source_id",
                            source_instance=source.id,
                        )
                    seen_conversations.add(source_id)

                    if is_tombstoned(
                        request.tombstones, request.silo, source_id
                    ):
                        tombstoned_sessions += 1
                        # Manifest totals describe the canonical archive; gather
                        # tolerant metadata for the skipped record without
                        # validating its payload fields.
                        tomb_turns = record.get("turns")
                        if isinstance(tomb_turns, list):
                            total_turns += len(tomb_turns)
                            if total_turns > max_turns:
                                raise _error(
                                    "DOCUMENT_LIMIT",
                                    "conversation archive exceeds its turn limit",
                                    field_name="limits.max_snapshot_records",
                                    source_instance=source.id,
                                )
                            for tomb_turn in tomb_turns:
                                if isinstance(tomb_turn, Mapping):
                                    raw_role = tomb_turn.get("role")
                                    role_value = (
                                        raw_role
                                        if isinstance(raw_role, str) and raw_role
                                        else _ROLE_FALLBACK
                                    )
                                else:
                                    role_value = _ROLE_FALLBACK
                                role_counts[role_value] += 1
                        tomb_attachments = record.get("attachments")
                        if isinstance(tomb_attachments, list):
                            total_attachments += len(tomb_attachments)
                        continue

                    if record.get("schema_version") != ARCHIVE_SCHEMA_VERSION:
                        raise _error(
                            "ARCHIVE_RECORD_INVALID",
                            "conversation archive record schema is invalid",
                            field_name="records.schema_version",
                            source_instance=source.id,
                        )
                    content_hash = record.get("content_hash")
                    if (
                        not isinstance(content_hash, str)
                        or _HEX64_RE.fullmatch(content_hash) is None
                    ):
                        raise _error(
                            "ARCHIVE_CONTENT_HASH_INVALID",
                            "conversation archive record content_hash is invalid",
                            field_name="records.content_hash",
                            source_instance=source.id,
                        )
                    raw_turns = record.get("turns")
                    if not isinstance(raw_turns, list):
                        raise _error(
                            "ARCHIVE_RECORD_INVALID",
                            "conversation archive record turns must be an array",
                            field_name="records.turns",
                            source_instance=source.id,
                        )
                    total_turns += len(raw_turns)
                    if total_turns > max_turns:
                        raise _error(
                            "DOCUMENT_LIMIT",
                            "conversation archive exceeds its turn limit",
                            field_name="limits.max_snapshot_records",
                            source_instance=source.id,
                        )
                    attachment_refs = _record_attachments(
                        record, source_instance=source.id
                    )
                    total_attachments += len(attachment_refs)
                    title_value = record.get("title")
                    if not isinstance(title_value, str):
                        raise _error(
                            "ARCHIVE_RECORD_INVALID",
                            "conversation archive record title is invalid",
                            field_name="records.title",
                            source_instance=source.id,
                        )
                    title = title_value.strip() or "Untitled"
                    record_time = _valid_timestamp(
                        record.get("create_time"),
                        field_name="records.create_time",
                        source_instance=source.id,
                    )

                    conversation_turns: list[Turn] = []
                    conversation_sensitive = False
                    seen_turn_ids: set[str] = set()
                    record_roles: Counter[str] = Counter()
                    record_user_chars = 0
                    record_assistant_chars = 0
                    content_digest = hashlib.sha256()
                    session_uri_value = session_uri(request.silo, source_id)
                    for index, raw_turn in enumerate(raw_turns):
                        request.cancellation.check()
                        field_name = f"records.turns[{index}]"
                        if not isinstance(raw_turn, Mapping):
                            raise _error(
                                "ARCHIVE_RECORD_INVALID",
                                "conversation archive turn must be an object",
                                field_name=field_name,
                                source_instance=source.id,
                            )
                        turn_id = _canonical_record_id(
                            raw_turn.get("turn_id"),
                            field_name=f"{field_name}.turn_id",
                            max_chars=MAX_TURN_ID_CHARS,
                            source_instance=source.id,
                        )
                        if turn_id in seen_turn_ids:
                            raise _error(
                                "DUPLICATE_ARCHIVE_TURN_ID",
                                "conversation archive contains a duplicate turn_id",
                                field_name=f"{field_name}.turn_id",
                                source_instance=source.id,
                            )
                        seen_turn_ids.add(turn_id)
                        role = raw_turn.get("role")
                        if not isinstance(role, str) or not role:
                            role = _ROLE_FALLBACK
                        text = raw_turn.get("text")
                        if not isinstance(text, str):
                            raise _error(
                                "ARCHIVE_RECORD_INVALID",
                                "conversation archive turn text is invalid",
                                field_name=f"{field_name}.text",
                                source_instance=source.id,
                            )
                        timestamp = _valid_timestamp(
                            raw_turn.get("create_time"),
                            field_name=f"{field_name}.create_time",
                            source_instance=source.id,
                        )
                        if timestamp is None:
                            timestamp = record_time
                        citation = ArchiveCitation(
                            manifest_path=MANIFEST_NAME,
                            manifest_sha256=manifest_sha256,
                            shard_path=shard.file,
                            shard_sha256=shard.sha256,
                            record_id=source_id,
                            turn_id=turn_id,
                        )
                        if role == "user":
                            raw_prompt = text
                            raw_summary = ""
                            record_user_chars += len(text)
                        else:
                            raw_prompt = ""
                            raw_summary = text
                            if role == "assistant":
                                record_assistant_chars += len(text)
                        record_roles[role] += 1
                        role_counts[role] += 1
                        content_digest.update(role.encode("utf-8"))
                        content_digest.update(b"\0")
                        content_digest.update(text.encode("utf-8"))
                        content_digest.update(b"\0")
                        identifiers = (
                            _record_identifier(source_id, "archive_record_id"),
                            _record_identifier(turn_id, "archive_turn_id"),
                            _record_identifier(turn_id, "turn_id"),
                            _record_identifier(citation.format(), "archive_citation"),
                        )
                        # Canonical metadata (char counts, content_hash, citation)
                        # is computed from raw archive text; only the emitted
                        # Turn text-bearing fields pass through policy redaction.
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
                                "artifacts": list(attachment_refs),
                                "files": [],
                            },
                            screening=screening,
                        )
                        if redacted_fields is None:
                            conversation_sensitive = True
                            continue
                        if conversation_sensitive:
                            continue
                        conversation_turns.append(
                            Turn(
                                schema_version = TURN_SCHEMA_VERSION,
                                uri=turn_uri(
                                    request.silo, source_id, turn_id=turn_id
                                ),
                                session_uri=session_uri_value,
                                silo=request.silo,
                                session_id=source_id,
                                turn_index=index,
                                timestamp=timestamp,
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
                                files=_redacted_string_tuple(
                                    redacted_fields,
                                    "files",
                                    field_name=f"{field_name}.files",
                                    source_instance=source.id,
                                ),
                                artifacts=_redacted_string_tuple(
                                    redacted_fields,
                                    "artifacts",
                                    field_name=f"{field_name}.artifacts",
                                    source_instance=source.id,
                                ),
                                low_value=role not in {"user", "assistant"},
                                interrupted=False,
                                identifiers=identifiers,
                                legacy_aliases=(),
                                content_sha256=content_hash,
                                turn_id=turn_id,
                            )
                        )

                    record_turn_count = record.get("turn_count")
                    expected_message_turns = record_roles.get(
                        "user", 0
                    ) + record_roles.get("assistant", 0)
                    if not _is_int(record_turn_count) or int(record_turn_count) < 0:
                        raise _error(
                            "ARCHIVE_RECORD_INVALID",
                            "conversation archive record turn_count is invalid",
                            field_name="records.turn_count",
                            source_instance=source.id,
                        )
                    if int(record_turn_count) != expected_message_turns:
                        raise _error(
                            "ARCHIVE_RECORD_METADATA_MISMATCH",
                            "conversation archive record turn_count disagrees with its turns",
                            field_name="records.turn_count",
                            source_instance=source.id,
                        )
                    for metadata_key, expected_chars in (
                        ("user_text_chars", record_user_chars),
                        ("assistant_text_chars", record_assistant_chars),
                        (
                            "text_chars",
                            record_user_chars + record_assistant_chars,
                        ),
                    ):
                        metadata_value = record.get(metadata_key)
                        if (
                            not _is_int(metadata_value)
                            or int(metadata_value) < 0
                        ):
                            raise _error(
                                "ARCHIVE_RECORD_INVALID",
                                "conversation archive record text count is invalid",
                                field_name=f"records.{metadata_key}",
                                source_instance=source.id,
                            )
                        if int(metadata_value) != expected_chars:
                            raise _error(
                                "ARCHIVE_RECORD_METADATA_MISMATCH",
                                "conversation archive record text count disagrees with its turns",
                                field_name=f"records.{metadata_key}",
                                source_instance=source.id,
                            )
                    if content_digest.hexdigest() != content_hash:
                        raise _error(
                            "ARCHIVE_CONTENT_HASH_MISMATCH",
                            "conversation archive record content_hash does not match its turns",
                            field_name="records.content_hash",
                            source_instance=source.id,
                        )

                    if conversation_sensitive:
                        screening_excluded_conversations += 1
                        continue

                    turns_out.extend(conversation_turns)
                    states_out.append(
                        SessionSourceState(
                            silo=request.silo,
                            session_id=source_id,
                            source_instance=source.id,
                            producer_id=source.id,
                            complete=True,
                            turn_count=len(conversation_turns),
                            content_sha256=content_hash,
                            source_revision=manifest_sha256,
                            observed_at=started_at,
                        )
                    )

            counts = _manifest["counts"]
            if conversation_count != int(counts["canonical_conversations"]):
                # Defensive reconciliation: shard records were already counted
                # above, so this branch only fires if manifest counts drifted.
                raise _error(
                    "MANIFEST_COUNT_MISMATCH",
                    "conversation archive conversation count disagrees with manifest",
                    field_name="manifest.counts.canonical_conversations",
                    source_instance=source.id,
                )
            if total_turns != int(counts["turns_total"]):
                raise _error(
                    "MANIFEST_COUNT_MISMATCH",
                    "conversation archive turn count disagrees with manifest",
                    field_name="manifest.counts.turns_total",
                    source_instance=source.id,
                )
            declared_roles = {
                str(role): int(value) for role, value in counts["roles"].items()
            }
            if declared_roles != dict(role_counts):
                raise _error(
                    "MANIFEST_COUNT_MISMATCH",
                    "conversation archive role counts disagree with manifest",
                    field_name="manifest.counts.roles",
                    source_instance=source.id,
                )
            for role_name, count_key in (
                ("assistant", "assistant_turns"),
                ("user", "user_turns"),
                ("context", "context_turns"),
            ):
                if int(counts[count_key]) != role_counts.get(role_name, 0):
                    raise _error(
                        "MANIFEST_COUNT_MISMATCH",
                        "conversation archive role turn count disagrees with manifest",
                        field_name=f"manifest.counts.{count_key}",
                        source_instance=source.id,
                    )
            if total_attachments != int(counts["attachments_referenced"]):
                raise _error(
                    "MANIFEST_COUNT_MISMATCH",
                    "conversation archive attachment count disagrees with manifest",
                    field_name="manifest.counts.attachments_referenced",
                    source_instance=source.id,
                )

            completed_at = request.clock.now().isoformat()
            policy_fingerprint = request.policy.describe().fingerprint
            counters = RunCounters(
                scanned=conversation_count,
                indexed=len(turns_out),
                skipped=tombstoned_sessions + screening_excluded_conversations,
            )
            completeness = Completeness(complete=True, coverage="full")
            checkpoint_payload: dict[str, object] = {
                "source": source.id,
                "connector": descriptor.id,
                "connector_version": descriptor.version,
                "policy": policy_fingerprint,
                "root": str(root),
                "options": options,
                "manifest_sha256": manifest_sha256,
                "shards": [shard.to_dict() for shard in shards],
            }
            if reduction_policy_fingerprint is not None:
                checkpoint_payload["reduction_policy_fingerprint"] = (
                    reduction_policy_fingerprint
                )
            state = SourceState(
                source_instance=source.id,
                connector=descriptor.id,
                connector_version=descriptor.version,
                status="OK",
                started_at=started_at,
                completed_at=completed_at,
                watermark=manifest_sha256,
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
                prune_outcome=PruneOutcome("NOT_REQUESTED"),
            )
            warnings = (
                ("TOMBSTONED_SESSION_SKIPPED",) if tombstoned_sessions else ()
            )
            batch = ConnectorBatch(
                documents=(),
                turns=tuple(turns_out),
                state=state,
                warnings=warnings,
                stats={
                    "manifest_sha256": manifest_sha256,
                    "shards": len(shards),
                    "conversations_scanned": conversation_count,
                    "conversations": len(states_out),
                    "turns": len(turns_out),
                    "tombstoned_sessions": tombstoned_sessions,
                    "screening_preset": screening.preset,
                    "screening_excluded_conversations": (
                        screening_excluded_conversations
                    ),
                    "network_attempts": guard.attempts,
                    "required": 1 if source.required else 0,
                },
                completeness=completeness,
                counters=counters,
                prune=PruneOutcome("NOT_REQUESTED"),
                mode=mode,
                session_states=tuple(states_out),
            )
            if reduction_policy is not None:
                outcome = filter_archive_batch(
                    batch,
                    reduction_policy,
                    silo=request.silo,
                    source_instance=source.id,
                )
                reduced_stats = dict(outcome.batch.stats)
                reduced_stats["reduction_enforced"] = 1
                reduced_stats["reduction_policy_fingerprint"] = (
                    reduction_policy_fingerprint or ""
                )
                batch = replace(outcome.batch, stats=reduced_stats)
            return batch


__all__ = [
    "ARCHIVE_SCHEMA_VERSION",
    "CONNECTOR_ID",
    "CONNECTOR_VERSION",
    "ArchiveCitation",
    "ArchiveShard",
    "ConversationArchiveConnector",
    "redact_turn_fields",
]
