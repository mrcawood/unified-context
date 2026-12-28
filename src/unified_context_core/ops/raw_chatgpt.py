"""Reduced raw ChatGPT export ingest tooling (WP-F).

This module is the repository-side tooling for the WP-F reduced raw ChatGPT
export ingest.  It is fail-closed and synthetic-fixture friendly: it never
contains a homelab path, never reads a raw export unless the operator points
it at an approved root, and never opens excluded categories.

Scope and controls:

* only manifest-style raw conversation JSON files (``conversations.json`` or
  ``conversations-<n>.json`` in the export root) are read;
* raw zips, ``User Online Activity``, ``Financial``, and ``User Profile``
  entries are classified and excluded without being opened;
* zip/archive magic bytes in the export root or a candidate conversation file
  fail closed (``RAW_ZIP_REFUSED``);
* the reviewed ChatGPT reduction rule pack (``chatgpt-default-v1``) is
  applied before anything can be emitted; dry-run plans are content-safe;
* a signed, approved PII review artifact is required before any write;
* emitted records are written as a reduced ``conversation-archive-v1``
  archive whose D7 citations (manifest path plus shard sha256 plus record
  identifier) are verified as resolvable before the command succeeds.

All outputs are content-safe: counts, stable tokens, fingerprints, hashes,
and relative archive metadata only.  Conversation titles, prompts, bodies,
identifiers inside text, and raw paths never enter plans or reports.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import unicodedata
from typing import Mapping, Sequence

from ..connectors.conversation_archive import (
    ARCHIVE_SCHEMA_VERSION,
    CONNECTOR_ID as ARCHIVE_CONNECTOR_ID,
    MANIFEST_NAME,
    ArchiveCitation,
    ArchiveShard,
)
from ..errors import CoreError, ErrorCode
from ..identity import MAX_SESSION_ID_CHARS, MAX_TURN_ID_CHARS
from ..policy.reduction import (
    JsonRuleReductionPolicy,
    apply_reduction,
    assert_content_safe_plan,
)
from ..screening import record_sensitivity_rules, validate_screening_selection
from .reduction_review import (
    PENDING_OPERATOR_REVIEW,
    load_reduction_rule_pack,
)

PLAN_KIND = "raw-chatgpt-ingest-plan"
RESULT_KIND = "raw-chatgpt-ingest-result"
PII_REVIEW_KIND = "raw-chatgpt-pii-review"
SCHEMA_VERSION = "1.0.0"
PII_REVIEW_SCOPE = "reduced_raw_chatgpt_ingest"
APPROVED = "APPROVED"
PENDING = PENDING_OPERATOR_REVIEW

EXCLUDED_CATEGORIES = (
    "raw_zip",
    "user_online_activity",
    "financial",
    "user_profile",
)
CATEGORY_LABELS = {
    "raw_zip": "raw_zip",
    "user_online_activity": "user_online_activity",
    "financial": "financial",
    "user_profile": "user_profile",
    "unlisted": "unlisted",
}
_CATEGORY_MAP = {
    "useronlineactivity": "user_online_activity",
    "financial": "financial",
    "userprofile": "user_profile",
    "user": "user_profile",
}
_ALLOWED_CONVERSATION_RE = re.compile(r"^conversations(?:-[0-9]+)?\.json$")
_ZIP_MAGIC = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
_ARCHIVE_MAGIC_OTHER = (b"\x1f\x8b", b"BZh", b"\xfd7zXZ\x00")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_ARCHIVE_MAGIC_PROBE_BYTES = 512
_SAFE_SIGNING_KEY_MODES = frozenset({0o600, 0o400})
_SIGNATURE_PREFIX = "hmac-sha256:"
_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_CITATION_SEPARATORS = frozenset({";", "=", "#"})

DEFAULT_MAX_RAW_FILE_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_CONVERSATIONS = 10_000
DEFAULT_MAX_TURNS_PER_CONVERSATION = 5_000
DEFAULT_MAX_TURN_CHARS = 1_000_000
DEFAULT_SHARD_RECORDS = 50
DEFAULT_MAX_REASON_SAMPLES = 16
MAX_REASON_SAMPLES = 16
MAX_PII_REVIEW_BYTES = 1_048_576
MAX_SIGNING_KEY_BYTES = 4096
MIN_SIGNING_KEY_BYTES = 16
DEFAULT_TTL_SECONDS = 86_400
MAX_TTL_SECONDS = 30 * 86_400
_ALLOWED_CLOCK_SKEW = timedelta(minutes=5)
_MAX_EXPORT_DEPTH = 12
_CODE_KEYWORDS = (
    "```",
    "def ",
    "function ",
    "traceback",
    "error:",
    "bash",
    "yaml",
    "python",
    "sql",
    "git ",
)
_CITATION_SCHEME = {
    "manifest_path": MANIFEST_NAME,
    "manifest_sha256_required": True,
    "shard_path": "canonical/<shard>.jsonl",
    "shard_sha256_required": True,
    "record_identifier": "source_id",
    "turn_identifier": "turn_id",
    "form": (
        "manifest_path#sha256=<manifest_sha256>;"
        "shard_path#sha256=<shard_sha256>;record=<record_id>;turn=<turn_id>"
    ),
}


def _err(
    reason: str,
    message: str,
    *,
    field_name: str | None = None,
    code: ErrorCode = ErrorCode.POLICY_VIOLATION,
) -> CoreError:
    return CoreError(code, message, field_name=field_name, reason=reason)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _parse_time(value: object, *, field_name: str, reason: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise _err(reason, f"{field_name} is invalid", field_name=field_name) from None
    else:
        raise _err(reason, f"{field_name} is invalid", field_name=field_name)
    if parsed.tzinfo is None:
        raise _err(reason, f"{field_name} must include a timezone", field_name=field_name)
    return parsed.astimezone(timezone.utc).replace(microsecond=0)


def _canonical_json_bytes(payload: object) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_identifier(value: object, *, field_name: str, max_chars: int) -> str:
    if not isinstance(value, str) or not value or len(value) > max_chars:
        raise _err("RAW_RECORD_INVALID", "raw record identifier is invalid", field_name=field_name)
    if unicodedata.normalize("NFC", value) != value:
        raise _err("RAW_RECORD_INVALID", "raw record identifier is invalid", field_name=field_name)
    for char in value:
        if unicodedata.category(char) in {"Cc", "Cs"} or char in _CITATION_SEPARATORS:
            raise _err(
                "RAW_RECORD_INVALID",
                "raw record identifier is invalid",
                field_name=field_name,
            )
    return value


def _normalize_component(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _category_for_name(name: str, *, is_dir: bool) -> str | None:
    lowered = name.lower()
    if not is_dir and lowered.endswith(".zip"):
        return "raw_zip"
    stem = name
    if not is_dir and "." in name:
        stem = name.rsplit(".", 1)[0]
    candidates = {_normalize_component(name), _normalize_component(stem)}
    for candidate in candidates:
        if candidate in _CATEGORY_MAP:
            return _CATEGORY_MAP[candidate]
    return None


def _archive_magic(data: bytes) -> str | None:
    if data.startswith(_ZIP_MAGIC):
        return "zip"
    if data.startswith(_ARCHIVE_MAGIC_OTHER):
        return "archive"
    if len(data) >= 262 and data[257:262] == b"ustar":
        return "archive"
    return None


def _read_prefix(path: Path, *, max_bytes: int, field_name: str) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        raise _err(
            "RAW_EXPORT_UNAVAILABLE",
            "raw export file is unavailable",
            field_name=field_name,
            code=ErrorCode.SOURCE_UNAVAILABLE,
        ) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise _err("RAW_EXPORT_CONTAINMENT", "raw export entry must be a regular file", field_name=field_name)
        if info.st_size > max_bytes:
            raise _err("RAW_EXPORT_TOO_LARGE", "raw export file exceeds its size limit", field_name=field_name)
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return handle.read(_ARCHIVE_MAGIC_PROBE_BYTES)
    finally:
        os.close(fd)


def _read_safe_bytes(path: Path, *, max_bytes: int, field_name: str, reason: str) -> bytes:
    if path.is_symlink():
        raise _err("RAW_EXPORT_CONTAINMENT", "raw export entry must not be a symlink", field_name=field_name)
    if not path.is_file():
        raise _err("RAW_EXPORT_CONTAINMENT", "raw export entry must be a regular file", field_name=field_name)
    info = path.stat()
    if info.st_size > max_bytes:
        raise _err("RAW_EXPORT_TOO_LARGE", "raw export file exceeds its size limit", field_name=field_name)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        raise _err(reason, "raw export file is unavailable", field_name=field_name, code=ErrorCode.SOURCE_UNAVAILABLE) from None
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise _err("RAW_EXPORT_CONTAINMENT", "raw export entry must be a regular file", field_name=field_name)
        if opened.st_size > max_bytes:
            raise _err("RAW_EXPORT_TOO_LARGE", "raw export file exceeds its size limit", field_name=field_name)
        chunks: list[bytes] = []
        total = 0
        with os.fdopen(fd, "rb", closefd=False) as handle:
            while True:
                chunk = handle.read(min(1_048_576, max_bytes - total + 1))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > max_bytes:
                    raise _err("RAW_EXPORT_TOO_LARGE", "raw export file exceeds its size limit", field_name=field_name)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _validate_root(root: str | Path) -> Path:
    target = Path(root)
    if target.is_symlink():
        raise _err("RAW_EXPORT_CONTAINMENT", "raw export root must not be a symlink", field_name="root")
    if not target.exists():
        raise _err(
            "RAW_EXPORT_UNAVAILABLE",
            "raw export root is unavailable",
            field_name="root",
            code=ErrorCode.SOURCE_UNAVAILABLE,
        )
    if target.is_file():
        if target.suffix.lower() == ".zip":
            raise _err("RAW_ZIP_REFUSED", "raw zip archives are not an ingest root", field_name="root")
        try:
            prefix = _read_prefix(target, max_bytes=DEFAULT_MAX_RAW_FILE_BYTES, field_name="root")
        except CoreError:
            raise
        kind = _archive_magic(prefix)
        if kind == "zip":
            raise _err("RAW_ZIP_REFUSED", "raw zip archives are not an ingest root", field_name="root")
        if kind == "archive":
            raise _err("RAW_ARCHIVE_REFUSED", "archive files are not an ingest root", field_name="root")
        raise _err("RAW_EXPORT_INVALID", "raw export root must be a directory", field_name="root")
    if target.suffix.lower() == ".zip":
        raise _err("RAW_ZIP_REFUSED", "raw zip archives are not an ingest root", field_name="root")
    try:
        resolved = target.resolve(strict=True)
    except OSError:
        raise _err(
            "RAW_EXPORT_UNAVAILABLE",
            "raw export root is unavailable",
            field_name="root",
            code=ErrorCode.SOURCE_UNAVAILABLE,
        ) from None
    if not resolved.is_dir():
        raise _err("RAW_EXPORT_INVALID", "raw export root must be a directory", field_name="root")
    return resolved


def _preflight(
    root: str | Path,
    *,
    max_file_bytes: int = DEFAULT_MAX_RAW_FILE_BYTES,
) -> tuple[Path, dict[str, object]]:
    resolved = _validate_root(root)
    excluded_counts = {key: 0 for key in (*EXCLUDED_CATEGORIES, "unlisted")}
    conversation_files: list[str] = []
    seen: set[str] = set()

    def visit(directory: Path, relative_parts: tuple[str, ...], depth: int) -> None:
        if depth > _MAX_EXPORT_DEPTH:
            raise _err("RAW_EXPORT_CONTAINMENT", "raw export directory depth limit exceeded", field_name="root")
        try:
            with os.scandir(directory) as iterator:
                entries = sorted(iterator, key=lambda item: item.name)
        except OSError:
            raise _err(
                "RAW_EXPORT_UNAVAILABLE",
                "raw export directory is unavailable",
                field_name="root",
                code=ErrorCode.SOURCE_UNAVAILABLE,
            ) from None
        for entry in entries:
            path = Path(entry.path)
            if entry.is_symlink():
                raise _err("RAW_EXPORT_CONTAINMENT", "raw export entry must not be a symlink", field_name="root")
            is_dir = entry.is_dir(follow_symlinks=False)
            is_file = entry.is_file(follow_symlinks=False)
            if not is_dir and not is_file:
                raise _err(
                    "RAW_EXPORT_CONTAINMENT",
                    "raw export entry must be a regular file or directory",
                    field_name="root",
                )
            category = _category_for_name(entry.name, is_dir=is_dir)
            if category is not None:
                excluded_counts[category] += 1
                # Excluded categories are never opened and never descended into.
                continue
            if is_dir:
                visit(path, relative_parts + (entry.name,), depth + 1)
                continue
            relative = PurePosixPath(*relative_parts, entry.name).as_posix()
            if len(relative_parts) == 0 and _ALLOWED_CONVERSATION_RE.fullmatch(entry.name):
                if relative in seen:
                    raise _err("RAW_EXPORT_INVALID", "duplicate conversation file", field_name="root")
                seen.add(relative)
                info = entry.stat(follow_symlinks=False)
                if info.st_size > max_file_bytes:
                    raise _err("RAW_EXPORT_TOO_LARGE", "raw export file exceeds its size limit", field_name="root")
                prefix = _read_prefix(path, max_bytes=max_file_bytes, field_name="root")
                kind = _archive_magic(prefix)
                if kind == "zip":
                    raise _err("RAW_ZIP_REFUSED", "raw zip bytes are not allowed in an ingest input", field_name="root")
                if kind == "archive":
                    raise _err("RAW_ARCHIVE_REFUSED", "archive bytes are not allowed in an ingest input", field_name="root")
                conversation_files.append(relative)
                continue
            excluded_counts["unlisted"] += 1

    visit(resolved, (), 0)
    if not conversation_files:
        raise _err(
            "RAW_CONVERSATIONS_MISSING",
            "raw export has no conversations.json input",
            field_name="root",
        )
    report = {
        "status": "OK",
        "conversation_files": sorted(conversation_files),
        "excluded_counts": dict(sorted(excluded_counts.items())),
        "excluded_categories": list(EXCLUDED_CATEGORIES),
        "excluded_never_opened": True,
        "raw_zip_present": excluded_counts["raw_zip"] > 0,
        "raw_zip_indexed": False,
        "content_safe": True,
    }
    return resolved, report


def preflight_raw_chatgpt_export(
    root: str | Path,
    *,
    policy_path: str | Path | None = None,
    max_file_bytes: int = DEFAULT_MAX_RAW_FILE_BYTES,
) -> dict[str, object]:
    """Classify a raw export root without reading excluded paths."""

    _root, report = _preflight(root, max_file_bytes=max_file_bytes)
    if policy_path is not None:
        policy = load_reduction_rule_pack(policy_path)
        descriptor = policy.describe()
        report["policy_id"] = descriptor.policy_id
        report["policy_version"] = descriptor.version
        report["policy_fingerprint"] = descriptor.fingerprint
    return report


def _to_iso_timestamp(value: object, *, field_name: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise _err("RAW_RECORD_INVALID", "raw record timestamp is invalid", field_name=field_name)
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            raise _err("RAW_RECORD_INVALID", "raw record timestamp is invalid", field_name=field_name)
        try:
            parsed = datetime.fromtimestamp(float(value), timezone.utc)
        except (OverflowError, OSError, ValueError):
            raise _err("RAW_RECORD_INVALID", "raw record timestamp is invalid", field_name=field_name) from None
        return _iso(parsed)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise _err("RAW_RECORD_INVALID", "raw record timestamp is invalid", field_name=field_name) from None
        if parsed.tzinfo is None:
            raise _err("RAW_RECORD_INVALID", "raw record timestamp must include a timezone", field_name=field_name)
        return _iso(parsed)
    raise _err("RAW_RECORD_INVALID", "raw record timestamp is invalid", field_name=field_name)


def _content_text(content: object, *, field_name: str) -> str | None:
    if not isinstance(content, Mapping):
        return None
    content_type = content.get("content_type")
    if content_type not in {None, "text", "code", "multimodal_text"}:
        # Non-text payloads (images, execution output, browser displays) are
        # not conversation text and are not projected.
        return None
    parts = content.get("parts")
    if isinstance(parts, list):
        values = [part for part in parts if isinstance(part, str)]
        if values:
            return "\n".join(values)
    text = content.get("text")
    if isinstance(text, str):
        return text
    return None


def _mapping_path(raw: Mapping[str, object]) -> list[str]:
    mapping = raw.get("mapping")
    if not isinstance(mapping, Mapping) or not mapping:
        raise _err("RAW_RECORD_INVALID", "raw conversation mapping is invalid", field_name="records.mapping")
    current = raw.get("current_node")
    if isinstance(current, str) and current in mapping:
        path: list[str] = []
        seen: set[str] = set()
        node_id: object = current
        while isinstance(node_id, str) and node_id in mapping:
            if node_id in seen:
                raise _err("RAW_RECORD_INVALID", "raw conversation mapping contains a cycle", field_name="records.mapping")
            seen.add(node_id)
            path.append(node_id)
            node = mapping[node_id]
            if not isinstance(node, Mapping):
                raise _err("RAW_RECORD_INVALID", "raw conversation node is invalid", field_name="records.mapping")
            node_id = node.get("parent")
        path.reverse()
        return path
    roots: list[str] = []
    for node_id, node in mapping.items():
        if not isinstance(node_id, str) or not isinstance(node, Mapping):
            raise _err("RAW_RECORD_INVALID", "raw conversation node is invalid", field_name="records.mapping")
        parent = node.get("parent")
        if parent is None or parent not in mapping:
            roots.append(node_id)
    if len(roots) != 1:
        raise _err("RAW_RECORD_INVALID", "raw conversation root is ambiguous", field_name="records.mapping")
    path = []
    seen = set()
    node_id = sorted(roots)[0]
    while isinstance(node_id, str) and node_id in mapping:
        if node_id in seen:
            raise _err("RAW_RECORD_INVALID", "raw conversation mapping contains a cycle", field_name="records.mapping")
        seen.add(node_id)
        path.append(node_id)
        node = mapping[node_id]
        if not isinstance(node, Mapping):
            raise _err("RAW_RECORD_INVALID", "raw conversation node is invalid", field_name="records.mapping")
        children = node.get("children")
        if isinstance(children, list):
            child_ids = [child for child in children if isinstance(child, str) and child in mapping]
            if not child_ids:
                break
            node_id = child_ids[0]
        else:
            break
    return path


def _has_code_text(text: str) -> bool:
    lowered = text.lower()
    return any(keyword in lowered for keyword in _CODE_KEYWORDS)


def _parse_conversation(
    raw: object,
    *,
    index: int,
    realm: str,
    max_turns: int,
    max_turn_chars: int,
) -> dict[str, object]:
    field_name = f"records[{index}]"
    if not isinstance(raw, Mapping):
        raise _err("RAW_RECORD_INVALID", "raw conversation must be an object", field_name=field_name)
    source_id_value = raw.get("conversation_id") or raw.get("id")
    source_id = _safe_identifier(
        source_id_value,
        field_name=f"{field_name}.id",
        max_chars=MAX_SESSION_ID_CHARS,
    )
    raw_title = raw.get("title")
    if raw_title is None:
        title = "Untitled"
    elif isinstance(raw_title, str):
        title = raw_title.strip() or "Untitled"
    else:
        raise _err("RAW_RECORD_INVALID", "raw conversation title is invalid", field_name=f"{field_name}.title")
    conversation_time = _to_iso_timestamp(
        raw.get("create_time") or raw.get("update_time"),
        field_name=f"{field_name}.create_time",
    )
    update_time = _to_iso_timestamp(
        raw.get("update_time"),
        field_name=f"{field_name}.update_time",
    )

    path = _mapping_path(raw)
    mapping = raw["mapping"]
    assert isinstance(mapping, Mapping)
    turns: list[dict[str, object]] = []
    seen_turn_ids: set[str] = set()
    for node_id in path:
        node = mapping.get(node_id)
        if not isinstance(node, Mapping):
            continue
        message = node.get("message")
        if not isinstance(message, Mapping):
            continue
        author = message.get("author")
        role_value = None
        if isinstance(author, Mapping):
            role_value = author.get("role")
        if role_value is None:
            role_value = message.get("role")
        if role_value not in {"user", "assistant"}:
            continue
        content = message.get("content")
        text = _content_text(content, field_name=f"{field_name}.content")
        if text is None or not text.strip():
            continue
        if len(text) > max_turn_chars:
            raise _err("RAW_EXPORT_TOO_LARGE", "raw turn text exceeds its size limit", field_name=field_name)
        turn_id_value = message.get("id") or node.get("id") or node_id
        turn_id = _safe_identifier(
            turn_id_value,
            field_name=f"{field_name}.turn_id",
            max_chars=MAX_TURN_ID_CHARS,
        )
        if turn_id in seen_turn_ids:
            raise _err("RAW_RECORD_INVALID", "raw conversation contains a duplicate turn id", field_name=field_name)
        seen_turn_ids.add(turn_id)
        timestamp = _to_iso_timestamp(
            message.get("create_time") or message.get("update_time"),
            field_name=f"{field_name}.turn.create_time",
        ) or conversation_time
        parent_id = node.get("parent")
        content_type = None
        if isinstance(content, Mapping):
            content_type = content.get("content_type")
        turns.append(
            {
                "turn_id": turn_id,
                "role": role_value,
                "text": text,
                "create_time": timestamp,
                "parent_id": parent_id if isinstance(parent_id, str) else None,
                "content_type": content_type if isinstance(content_type, str) else "text",
            }
        )
        if len(turns) > max_turns:
            raise _err("RAW_EXPORT_TOO_LARGE", "raw conversation exceeds its turn limit", field_name=field_name)

    user_text_chars = sum(len(turn["text"]) for turn in turns if turn["role"] == "user")
    assistant_text_chars = sum(len(turn["text"]) for turn in turns if turn["role"] == "assistant")
    digest = hashlib.sha256()
    for turn in turns:
        digest.update(str(turn["role"]).encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(turn["text"]).encode("utf-8"))
        digest.update(b"\0")
    content_hash = digest.hexdigest()
    full_text = "\n".join(str(turn["text"]) for turn in turns)
    has_code = _has_code_text(full_text)
    record: dict[str, object] = {
        "schema_version": ARCHIVE_SCHEMA_VERSION,
        "source": "chatgpt_export",
        "source_id": source_id,
        "realm": realm,
        "title": title,
        "create_time": conversation_time,
        "update_time": update_time,
        "turn_count": len(turns),
        "user_text_chars": user_text_chars,
        "assistant_text_chars": assistant_text_chars,
        "text_chars": user_text_chars + assistant_text_chars,
        "content_hash": content_hash,
        "has_code": has_code,
        "attachments": [],
        "turns": turns,
    }
    return record


def _reduction_features(record: Mapping[str, object]) -> dict[str, object]:
    turns = record.get("turns")
    conversation_text = ""
    if isinstance(turns, list):
        conversation_text = "\n".join(
            str(turn.get("text", ""))
            for turn in turns
            if isinstance(turn, Mapping)
        )
    return {
        "source_kind": "chatgpt_export",
        "conversation": conversation_text,
        "has_code": 1 if _has_code_text(conversation_text) else 0,
        "turn_count": int(record.get("turn_count", 0)),
        "user_chars": int(record.get("user_text_chars", 0)),
    }


RAW_SCREENING_PRESET = "strict"


def _screen_raw_records(
    records: Sequence[Mapping[str, object]],
    features: Sequence[Mapping[str, object]],
    *,
    preset: str = RAW_SCREENING_PRESET,
) -> tuple[list[dict[str, object]], list[dict[str, object]], dict[str, object]]:
    """Apply shared screening before relevance reduction on raw records.

    Raw reduced ingest uses ``strict`` screening so records carrying
    credential, secret-shaped, government-id, or payment-card matches are
    excluded from the emitted archive rather than rewritten (canonical
    content hashes and provenance stay bound to the raw export).
    """

    if len(records) != len(features):
        raise _err(
            "RAW_PLAN_INVALID",
            "raw record feature alignment is invalid",
            field_name="screening",
        )
    validate_screening_selection(
        preset,
        False,
        field_name="raw_screening",
    )
    kept_records: list[dict[str, object]] = []
    kept_features: list[dict[str, object]] = []
    excluded = 0
    excluded_by_rule: dict[str, int] = {}
    for record, feature in zip(records, features):
        rules = record_sensitivity_rules(record)
        if rules:
            excluded += 1
            for rule_id in rules:
                excluded_by_rule[rule_id] = excluded_by_rule.get(rule_id, 0) + 1
            continue
        kept_records.append(dict(record))
        kept_features.append(dict(feature))
    report: dict[str, object] = {
        "preset": preset,
        "permissive_acknowledged": False,
        "records_scanned": len(records),
        "records_kept": len(kept_records),
        "records_excluded": excluded,
        "excluded_by_rule": dict(sorted(excluded_by_rule.items())),
    }
    assert_content_safe_plan(report)
    return kept_records, kept_features, report


def _load_raw_records(
    root: Path,
    preflight: Mapping[str, object],
    *,
    realm: str,
    max_file_bytes: int = DEFAULT_MAX_RAW_FILE_BYTES,
    max_conversations: int = DEFAULT_MAX_CONVERSATIONS,
    max_turns: int = DEFAULT_MAX_TURNS_PER_CONVERSATION,
    max_turn_chars: int = DEFAULT_MAX_TURN_CHARS,
) -> tuple[list[dict[str, object]], list[dict[str, object]], dict[str, object]]:
    files = preflight.get("conversation_files")
    if not isinstance(files, list) or not files:
        raise _err("RAW_CONVERSATIONS_MISSING", "raw export has no conversations.json input", field_name="root")
    records: list[dict[str, object]] = []
    source_export_files: list[dict[str, object]] = []
    for relative in files:
        if not isinstance(relative, str):
            raise _err("RAW_EXPORT_INVALID", "raw conversation file list is invalid", field_name="root")
        parts = PurePosixPath(relative).parts
        if not parts or any(part in {"", ".", ".."} for part in parts) or "\\" in relative:
            raise _err("RAW_EXPORT_CONTAINMENT", "raw conversation file path is invalid", field_name="root")
        path = root.joinpath(*parts)
        data = _read_safe_bytes(
            path,
            max_bytes=max_file_bytes,
            field_name="root",
            reason="RAW_EXPORT_UNAVAILABLE",
        )
        kind = _archive_magic(data[:_ARCHIVE_MAGIC_PROBE_BYTES])
        if kind == "zip":
            raise _err("RAW_ZIP_REFUSED", "raw zip bytes are not allowed in an ingest input", field_name="root")
        if kind == "archive":
            raise _err("RAW_ARCHIVE_REFUSED", "archive bytes are not allowed in an ingest input", field_name="root")
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise _err("RAW_CONVERSATIONS_INVALID", "raw conversation file is not valid UTF-8 JSON", field_name="root") from None
        if not isinstance(payload, list):
            raise _err("RAW_CONVERSATIONS_INVALID", "raw conversation file must be a JSON array", field_name="root")
        source_export_files.append(
            {
                "file": relative,
                "bytes": len(data),
                "sha256": _sha256_bytes(data),
            }
        )
        for item in payload:
            if len(records) >= max_conversations:
                raise _err("RAW_EXPORT_TOO_LARGE", "raw export exceeds its conversation limit", field_name="root")
            records.append(
                _parse_conversation(
                    item,
                    index=len(records),
                    realm=realm,
                    max_turns=max_turns,
                    max_turn_chars=max_turn_chars,
                )
            )
    seen_ids: set[str] = set()
    for record in records:
        source_id = str(record["source_id"])
        if source_id in seen_ids:
            raise _err("RAW_RECORD_INVALID", "raw export contains a duplicate conversation id", field_name="records")
        seen_ids.add(source_id)
    features = [_reduction_features(record) for record in records]
    return records, features, {
        "files": source_export_files,
        "records": len(records),
        "bytes": sum(int(item["bytes"]) for item in source_export_files),
    }


def _record_content_digest(record: Mapping[str, object]) -> str:
    return _sha256_bytes(_canonical_json_bytes(record))


def _build_input_commitment(
    records: Sequence[Mapping[str, object]],
    source_export: Mapping[str, object],
) -> dict[str, object]:
    raw_files = source_export.get("files")
    files: list[dict[str, object]] = []
    if isinstance(raw_files, Sequence) and not isinstance(raw_files, (str, bytes)):
        for item in raw_files:
            if not isinstance(item, Mapping):
                raise _err("RAW_PLAN_INVALID", "raw export file commitment is invalid", field_name="root")
            files.append(
                {
                    "file": str(item.get("file")),
                    "bytes": int(item.get("bytes", 0)),
                    "sha256": str(item.get("sha256")),
                }
            )
    files.sort(key=lambda entry: str(entry["file"]))
    committed_records = [
        {
            "record_sha256": _record_content_digest(record),
            "content_hash": str(record.get("content_hash")),
            "turn_count": int(record.get("turn_count", 0)),
        }
        for record in records
    ]
    return {
        "schema_version": SCHEMA_VERSION,
        "files": files,
        "records": committed_records,
        "record_count": len(committed_records),
        "total_bytes": sum(int(entry["bytes"]) for entry in files),
    }


def _input_commitment_sha256(commitment: object) -> str:
    if not isinstance(commitment, Mapping):
        raise _err("RAW_PLAN_INVALID", "plan input commitment is invalid", field_name="report")
    return _sha256_bytes(_canonical_json_bytes(dict(commitment)))


def _counts_from_plan_report(report: Mapping[str, object]) -> dict[str, object]:
    reduction = report.get("reduction_plan")
    if not isinstance(reduction, Mapping):
        raise _err("PII_REVIEW_INVALID", "report plan section is invalid", field_name="report")
    return {
        "total_records": reduction.get("total_records"),
        "eligible_records": reduction.get("eligible_records"),
        "excluded_records": reduction.get("excluded_records"),
        "reason_counts": reduction.get("reason_counts"),
    }


def _plan_binding_payload(report: Mapping[str, object]) -> dict[str, object]:
    preflight = report.get("preflight")
    reduction = report.get("reduction_plan")
    if not isinstance(preflight, Mapping) or not isinstance(reduction, Mapping):
        raise _err("PII_REVIEW_INVALID", "report plan sections are invalid", field_name="report")
    return {
        "schema_version": report.get("schema_version"),
        "kind": report.get("kind"),
        "policy_id": report.get("policy_id"),
        "policy_version": report.get("policy_version"),
        "policy_fingerprint": report.get("policy_fingerprint"),
        "raw_zip_indexed": report.get("raw_zip_indexed"),
        "excluded_categories": report.get("excluded_categories"),
        "excluded_counts": report.get("excluded_counts"),
        "preflight": {
            "conversation_files": preflight.get("conversation_files"),
            "excluded_counts": preflight.get("excluded_counts"),
            "excluded_categories": preflight.get("excluded_categories"),
            "excluded_never_opened": preflight.get("excluded_never_opened"),
            "raw_zip_present": preflight.get("raw_zip_present"),
            "raw_zip_indexed": preflight.get("raw_zip_indexed"),
            "content_safe": preflight.get("content_safe"),
            "policy_fingerprint": preflight.get("policy_fingerprint"),
        },
        "input_commitment": report.get("input_commitment"),
        "screening": report.get("screening"),
        "reduction_plan": {
            "policy_fingerprint": reduction.get("policy_fingerprint"),
            "total_records": reduction.get("total_records"),
            "eligible_records": reduction.get("eligible_records"),
            "excluded_records": reduction.get("excluded_records"),
            "class_counts": reduction.get("class_counts"),
            "reason_counts": reduction.get("reason_counts"),
            "reason_samples": reduction.get("reason_samples"),
        },
    }


def _plan_digest(report: Mapping[str, object]) -> str:
    return _sha256_bytes(_canonical_json_bytes(_plan_binding_payload(report)))


def _plan_payload(
    policy: JsonRuleReductionPolicy,
    features: Sequence[Mapping[str, object]],
    *,
    max_reason_samples: int,
    silo: str = "silo-a",
    source_instance: str = "raw-chatgpt-export",
) -> dict[str, object]:
    _, plan = apply_reduction(
        tuple(features),
        policy,
        enabled=True,
        dry_run=True,
        operator_authorized=False,
        max_reason_samples=max_reason_samples,
        silo=silo,
        source_instance=source_instance,
        source_kind="session",
    )
    payload = plan.to_dict()
    payload.pop("enabled", None)
    assert_content_safe_plan(payload)
    payload["configured_enabled"] = False
    payload["plan_enabled"] = True
    payload["operator_gate_required"] = True
    return payload


def _resolved_live_dry_run(synthetic_only: bool, live_dry_run: str | None) -> str:
    if live_dry_run is not None:
        if not isinstance(live_dry_run, str) or not live_dry_run or len(live_dry_run) > 64:
            raise _err("RAW_PLAN_INVALID", "live_dry_run must be a bounded non-empty string", field_name="live_dry_run")
        return live_dry_run
    return "NOT_RUN" if synthetic_only else "RUN"


def _validate_max_reason_samples(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > MAX_REASON_SAMPLES:
        raise _err(
            "REDUCTION_REASON_LIMIT",
            "max_reason_samples must be in [0,16]",
            field_name="max_reason_samples",
        )
    return value


def _build_plan_report(
    *,
    policy: JsonRuleReductionPolicy,
    preflight: Mapping[str, object],
    records: Sequence[Mapping[str, object]],
    source_export: Mapping[str, object],
    features: Sequence[Mapping[str, object]],
    max_reason_samples: int,
    synthetic_only: bool,
    live_dry_run: str | None,
    status: str = "OK",
) -> dict[str, object]:
    descriptor = policy.describe()
    screened_records, screened_features, screening_report = _screen_raw_records(
        records, features
    )
    reduction_plan = _plan_payload(
        policy,
        screened_features,
        max_reason_samples=max_reason_samples,
    )
    report: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "kind": PLAN_KIND,
        "status": status,
        "policy_id": descriptor.policy_id,
        "policy_version": descriptor.version,
        "policy_fingerprint": descriptor.fingerprint,
        "configured_enabled": False,
        "plan_enabled": True,
        "dry_run": True,
        "enforced": False,
        "operator_gate_required": True,
        "pii_review_required": True,
        "raw_zip_indexed": False,
        "excluded_categories": list(EXCLUDED_CATEGORIES),
        "excluded_counts": preflight.get("excluded_counts"),
        "preflight": dict(preflight),
        "input_commitment": _build_input_commitment(records, source_export),
        "screening": screening_report,
        "reduction_plan": reduction_plan,
        "citation_scheme": dict(_CITATION_SCHEME),
        "synthetic_only": bool(synthetic_only),
        "live_dry_run": _resolved_live_dry_run(synthetic_only, live_dry_run),
        "content_safe": True,
    }
    assert_content_safe_plan(report)
    return report


def plan_raw_chatgpt_ingest(
    root: str | Path,
    policy_path: str | Path,
    *,
    max_reason_samples: int = DEFAULT_MAX_REASON_SAMPLES,
    synthetic_only: bool = False,
    live_dry_run: str | None = None,
    realm: str = "personal",
    max_file_bytes: int = DEFAULT_MAX_RAW_FILE_BYTES,
    max_conversations: int = DEFAULT_MAX_CONVERSATIONS,
    max_turns: int = DEFAULT_MAX_TURNS_PER_CONVERSATION,
    max_turn_chars: int = DEFAULT_MAX_TURN_CHARS,
) -> dict[str, object]:
    """Run a content-safe dry-run plan over a raw export root."""

    samples = _validate_max_reason_samples(max_reason_samples)
    if not isinstance(synthetic_only, bool):
        raise _err("RAW_PLAN_INVALID", "synthetic_only must be boolean", field_name="synthetic_only")
    policy = load_reduction_rule_pack(policy_path)
    resolved, preflight = _preflight(root, max_file_bytes=max_file_bytes)
    records, features, source_export = _load_raw_records(
        resolved,
        preflight,
        realm=realm,
        max_file_bytes=max_file_bytes,
        max_conversations=max_conversations,
        max_turns=max_turns,
        max_turn_chars=max_turn_chars,
    )
    return _build_plan_report(
        policy=policy,
        preflight=preflight,
        records=records,
        source_export=source_export,
        features=features,
        max_reason_samples=samples,
        synthetic_only=synthetic_only,
        live_dry_run=live_dry_run,
    )


def _read_json_object(path: str | Path, *, max_bytes: int, reason: str) -> tuple[Path, dict[str, object]]:
    target = Path(path)
    if target.is_symlink():
        raise _err(reason, "JSON input must not be a symlink", field_name="input")
    if not target.is_file():
        raise _err(reason, "JSON input is unavailable", field_name="input", code=ErrorCode.SOURCE_UNAVAILABLE)
    info = target.stat()
    if info.st_size > max_bytes:
        raise _err(reason, "JSON input exceeds its size limit", field_name="input")
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise _err(reason, "JSON input is not valid JSON", field_name="input") from None
    if not isinstance(raw, Mapping):
        raise _err(reason, "JSON input must be an object", field_name="input")
    return target, dict(raw)


def _load_pii_signing_key(key_file: str | Path) -> bytes:
    target = Path(key_file)
    if target.is_symlink():
        raise _err("PII_REVIEW_KEY_UNAVAILABLE", "PII review key file is unavailable", field_name="key_file")
    if not target.is_file():
        raise _err("PII_REVIEW_KEY_UNAVAILABLE", "PII review key file is unavailable", field_name="key_file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except OSError:
        raise _err("PII_REVIEW_KEY_UNAVAILABLE", "PII review key file is unavailable", field_name="key_file") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise _err("PII_REVIEW_KEY_INVALID", "PII review key file is invalid", field_name="key_file")
        if info.st_size < MIN_SIGNING_KEY_BYTES or info.st_size > MAX_SIGNING_KEY_BYTES:
            raise _err("PII_REVIEW_KEY_INVALID", "PII review key file is invalid", field_name="key_file")
        if os.name == "posix":
            if stat.S_IMODE(info.st_mode) not in _SAFE_SIGNING_KEY_MODES:
                raise _err(
                    "PII_REVIEW_KEY_PERMISSIONS_UNSAFE",
                    "PII review key file permissions are unsafe",
                    field_name="key_file",
                )
            if info.st_uid != os.geteuid():
                raise _err(
                    "PII_REVIEW_KEY_OWNER_UNSAFE",
                    "PII review key file owner is unsafe",
                    field_name="key_file",
                )
        with os.fdopen(fd, "rb", closefd=False) as handle:
            value = handle.read(MAX_SIGNING_KEY_BYTES + 1).strip()
        if len(value) < MIN_SIGNING_KEY_BYTES or len(value) > MAX_SIGNING_KEY_BYTES:
            raise _err("PII_REVIEW_KEY_INVALID", "PII review key file is invalid", field_name="key_file")
        return value
    finally:
        os.close(fd)


def _sign_pii_artifact(artifact: Mapping[str, object], key: bytes) -> str:
    payload = {key_: value for key_, value in artifact.items() if key_ != "signature"}
    canonical = _canonical_json_bytes(payload)
    return _SIGNATURE_PREFIX + hmac.new(key, canonical, hashlib.sha256).hexdigest()


def _verify_pii_signature(artifact: Mapping[str, object], key: bytes) -> bool:
    signature = artifact.get("signature")
    if signature is None:
        return False
    if not isinstance(signature, str) or not signature.startswith(_SIGNATURE_PREFIX):
        return False
    token = signature[len(_SIGNATURE_PREFIX):]
    if _HEX64_RE.fullmatch(token) is None:
        return False
    payload = {key_: value for key_, value in artifact.items() if key_ != "signature"}
    expected = _SIGNATURE_PREFIX + hmac.new(key, _canonical_json_bytes(payload), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def _write_private_bytes(path: Path, data: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        raise _err("RAW_OUTPUT_EXISTS", "output file already exists", field_name="output") from None
    except OSError:
        raise _err("RAW_OUTPUT_INVALID", "output file could not be created", field_name="output") from None
    try:
        with os.fdopen(fd, "wb", closefd=False) as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(path, 0o600)
    finally:
        os.close(fd)


def _write_private_json(path: Path, payload: Mapping[str, object]) -> None:
    if path.is_symlink():
        raise _err("RAW_OUTPUT_INVALID", "output must not be a symlink", field_name="output")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    data = (json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    created = False
    try:
        _write_private_bytes(temp, data)
        created = True
        os.replace(temp, path)
    except Exception:
        if created:
            try:
                temp.unlink()
            except OSError:
                pass
        raise


def _record_pii_review(
    report: Mapping[str, object],
    output_path: str | Path,
    *,
    operator: str,
    approval: str,
    key_file: str | Path,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    note: str = "",
    now: str | datetime | None = None,
    synthetic_only: bool | None = None,
    live_dry_run: str | None = None,
) -> dict[str, object]:
    if report.get("kind") != PLAN_KIND:
        raise _err("PII_REVIEW_INVALID", "report is not a raw ChatGPT ingest plan", field_name="report")
    if report.get("content_safe") is not True:
        raise _err("PII_REVIEW_INVALID", "report must be content-safe", field_name="report")
    if report.get("pii_review_required") is not True or report.get("raw_zip_indexed") is not False:
        raise _err("PII_REVIEW_INVALID", "report is missing ingest controls", field_name="report")
    if approval not in {PENDING, APPROVED}:
        raise _err("PII_REVIEW_INVALID", "approval status is invalid", field_name="approval")
    if not isinstance(operator, str) or not operator.strip() or len(operator) > 256:
        raise _err("PII_REVIEW_INVALID", "operator is required", field_name="operator")
    if any(unicodedata.category(char) in {"Cc", "Cs"} for char in operator):
        raise _err("PII_REVIEW_INVALID", "operator is invalid", field_name="operator")
    if not isinstance(note, str) or len(note) > 512:
        raise _err("PII_REVIEW_INVALID", "note must be a bounded string", field_name="note")
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds < 1 or ttl_seconds > MAX_TTL_SECONDS:
        raise _err("PII_REVIEW_INVALID", "ttl_seconds is invalid", field_name="ttl_seconds")
    if report.get("excluded_categories") != list(EXCLUDED_CATEGORIES):
        raise _err("PII_REVIEW_INVALID", "report exclusions are invalid", field_name="report")
    if report.get("status") not in {"OK", "DRY_RUN"}:
        raise _err("PII_REVIEW_INVALID", "report status is invalid", field_name="report")
    for required_text in ("policy_id", "policy_version"):
        value = report.get(required_text)
        if not isinstance(value, str) or not value:
            raise _err("PII_REVIEW_INVALID", "report policy metadata is invalid", field_name="report")
    policy_fingerprint = report.get("policy_fingerprint")
    if not isinstance(policy_fingerprint, str) or _HEX64_RE.fullmatch(policy_fingerprint) is None:
        raise _err("PII_REVIEW_INVALID", "report policy fingerprint is invalid", field_name="report")
    reduction = report.get("reduction_plan")
    preflight = report.get("preflight")
    if not isinstance(reduction, Mapping) or not isinstance(preflight, Mapping):
        raise _err("PII_REVIEW_INVALID", "report plan sections are invalid", field_name="report")
    total_records = reduction.get("total_records")
    eligible_records = reduction.get("eligible_records")
    excluded_records = reduction.get("excluded_records")
    if any(
        isinstance(value, bool) or not isinstance(value, int) or value < 0
        for value in (total_records, eligible_records, excluded_records)
    ):
        raise _err("PII_REVIEW_INVALID", "report record counts are invalid", field_name="report")
    if int(eligible_records) + int(excluded_records) != int(total_records):
        raise _err("PII_REVIEW_INVALID", "report record counts are inconsistent", field_name="report")
    reason_counts = reduction.get("reason_counts")
    if not isinstance(reason_counts, Mapping) or any(
        not isinstance(key, str)
        or _TOKEN_RE.fullmatch(key) is None
        or isinstance(value, bool)
        or not isinstance(value, int)
        or value < 0
        for key, value in reason_counts.items()
    ):
        raise _err("PII_REVIEW_INVALID", "report reduction reasons are invalid", field_name="report")
    preflight_excluded = preflight.get("excluded_counts")
    if not isinstance(preflight_excluded, Mapping) or any(
        category not in preflight_excluded
        or isinstance(preflight_excluded.get(category), bool)
        or not isinstance(preflight_excluded.get(category), int)
        or int(preflight_excluded[category]) < 0
        for category in EXCLUDED_CATEGORIES
    ):
        raise _err("PII_REVIEW_INVALID", "report excluded counts are invalid", field_name="report")
    if preflight.get("raw_zip_indexed") is not False or preflight.get("excluded_never_opened") is not True:
        raise _err("PII_REVIEW_INVALID", "report excluded controls are invalid", field_name="report")
    input_sha256 = _input_commitment_sha256(report.get("input_commitment"))
    key = _load_pii_signing_key(key_file)
    reviewed = (
        _parse_time(now, field_name="now", reason="PII_REVIEW_TIME_INVALID")
        if now is not None
        else _utc_now()
    )
    expires = reviewed + timedelta(seconds=ttl_seconds)
    report_synthetic = report.get("synthetic_only")
    report_live = report.get("live_dry_run")
    if synthetic_only is not None:
        if not isinstance(synthetic_only, bool):
            raise _err("PII_REVIEW_INVALID", "synthetic_only must be boolean", field_name="synthetic_only")
        resolved_synthetic = synthetic_only
    elif isinstance(report_synthetic, bool):
        resolved_synthetic = report_synthetic
    elif isinstance(report_live, str) and report_live:
        resolved_synthetic = report_live == "NOT_RUN"
    else:
        resolved_synthetic = False
    if live_dry_run is not None:
        if not isinstance(live_dry_run, str) or not live_dry_run or len(live_dry_run) > 64:
            raise _err("PII_REVIEW_INVALID", "live_dry_run is invalid", field_name="live_dry_run")
        resolved_live = live_dry_run
    elif isinstance(report_live, str) and report_live:
        resolved_live = report_live
    else:
        resolved_live = "NOT_RUN" if resolved_synthetic else "RUN"

    reduction = report.get("reduction_plan")
    counts: dict[str, object] = {}
    if isinstance(reduction, Mapping):
        for key_name in (
            "total_records",
            "eligible_records",
            "excluded_records",
            "reason_counts",
        ):
            if key_name in reduction:
                counts[key_name] = reduction[key_name]
    assert_content_safe_plan(counts)
    plan_sha256 = _plan_digest(report)
    artifact: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "kind": PII_REVIEW_KIND,
        "status": approval,
        "operator": operator.strip(),
        "reviewed_at": _iso(reviewed),
        "expires_at": _iso(expires),
        "policy_id": report.get("policy_id"),
        "policy_version": report.get("policy_version"),
        "policy_fingerprint": policy_fingerprint,
        "scope": PII_REVIEW_SCOPE,
        "excluded_categories": list(EXCLUDED_CATEGORIES),
        "excluded_counts": dict(preflight_excluded),
        "excluded_never_opened": True,
        "raw_zip_indexed": False,
        "content_safe": True,
        "synthetic_only": resolved_synthetic,
        "live_dry_run": resolved_live,
        "input_sha256": input_sha256,
        "plan_sha256": plan_sha256,
        "counts": counts,
        "note": note,
    }
    artifact["signature"] = _sign_pii_artifact(artifact, key)
    target = Path(output_path)
    _write_private_json(target, artifact)
    return artifact


def record_raw_chatgpt_pii_review(
    report: Mapping[str, object],
    output_path: str | Path,
    *,
    operator: str,
    approval: str,
    key_file: str | Path,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    note: str = "",
    now: str | datetime | None = None,
    synthetic_only: bool | None = None,
    live_dry_run: str | None = None,
) -> dict[str, object]:
    """Create a signed PII review artifact for a dry-run plan."""

    return _record_pii_review(
        report,
        output_path,
        operator=operator,
        approval=approval,
        key_file=key_file,
        ttl_seconds=ttl_seconds,
        note=note,
        now=now,
        synthetic_only=synthetic_only,
        live_dry_run=live_dry_run,
    )


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def verify_raw_chatgpt_pii_review(
    artifact_path: str | Path,
    policy: JsonRuleReductionPolicy,
    key_file: str | Path,
    *,
    now: str | datetime | None = None,
    require_approved: bool = True,
    require_non_synthetic: bool = True,
) -> dict[str, object]:
    """Verify a signed PII review artifact; fail closed on any gap."""

    if artifact_path is None:
        raise _err("PII_REVIEW_REQUIRED", "signed PII review artifact is required", field_name="pii_review")
    target = Path(artifact_path)
    if target.is_symlink():
        raise _err("PII_REVIEW_UNAVAILABLE", "PII review artifact is unavailable", field_name="pii_review", code=ErrorCode.SOURCE_UNAVAILABLE)
    if not target.is_file():
        raise _err("PII_REVIEW_UNAVAILABLE", "PII review artifact is unavailable", field_name="pii_review", code=ErrorCode.SOURCE_UNAVAILABLE)
    try:
        info = target.stat()
    except OSError:
        raise _err("PII_REVIEW_UNAVAILABLE", "PII review artifact is unavailable", field_name="pii_review", code=ErrorCode.SOURCE_UNAVAILABLE) from None
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_PII_REVIEW_BYTES:
        raise _err("PII_REVIEW_INVALID", "PII review artifact is invalid", field_name="pii_review")
    try:
        raw = json.loads(
            target.read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
        )
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
        raise _err("PII_REVIEW_INVALID", "PII review artifact is not valid JSON", field_name="pii_review") from None
    if not isinstance(raw, Mapping):
        raise _err("PII_REVIEW_INVALID", "PII review artifact must be an object", field_name="pii_review")
    artifact = dict(raw)
    if artifact.get("kind") != PII_REVIEW_KIND or artifact.get("schema_version") != SCHEMA_VERSION:
        raise _err("PII_REVIEW_INVALID", "PII review artifact kind or schema is invalid", field_name="pii_review")
    if artifact.get("scope") != PII_REVIEW_SCOPE:
        raise _err("PII_REVIEW_INVALID", "PII review artifact scope is invalid", field_name="pii_review")
    key = _load_pii_signing_key(key_file)
    if "signature" not in artifact or artifact.get("signature") is None:
        raise _err("PII_REVIEW_UNSIGNED", "PII review artifact is not signed", field_name="pii_review")
    if not _verify_pii_signature(artifact, key):
        raise _err("PII_REVIEW_SIGNATURE_INVALID", "PII review signature is invalid", field_name="pii_review")
    if require_approved and artifact.get("status") != APPROVED:
        raise _err("PII_REVIEW_NOT_APPROVED", "PII review is not approved", field_name="pii_review")
    if artifact.get("status") not in {PENDING, APPROVED}:
        raise _err("PII_REVIEW_INVALID", "PII review status is invalid", field_name="pii_review")
    descriptor = policy.describe()
    if (
        artifact.get("policy_id") != descriptor.policy_id
        or artifact.get("policy_version") != descriptor.version
        or artifact.get("policy_fingerprint") != descriptor.fingerprint
    ):
        raise _err("PII_REVIEW_POLICY_MISMATCH", "PII review does not match the reduction policy", field_name="pii_review")
    if artifact.get("excluded_categories") != list(EXCLUDED_CATEGORIES):
        raise _err("PII_REVIEW_EXCLUSIONS_MISMATCH", "PII review exclusions are invalid", field_name="pii_review")
    if artifact.get("excluded_never_opened") is not True:
        raise _err("PII_REVIEW_EXCLUSIONS_MISMATCH", "PII review exclusions are invalid", field_name="pii_review")
    if artifact.get("raw_zip_indexed") is not False:
        raise _err("PII_REVIEW_RAW_ZIP_CLAIM_INVALID", "PII review raw zip control is invalid", field_name="pii_review")
    if artifact.get("content_safe") is not True:
        raise _err("PII_REVIEW_CONTENT_UNSAFE", "PII review artifact is not content-safe", field_name="pii_review")
    operator = artifact.get("operator")
    if not isinstance(operator, str) or not operator.strip():
        raise _err("PII_REVIEW_INVALID", "PII review operator is invalid", field_name="pii_review")
    reviewed = _parse_time(artifact.get("reviewed_at"), field_name="reviewed_at", reason="PII_REVIEW_TIME_INVALID")
    expires = _parse_time(artifact.get("expires_at"), field_name="expires_at", reason="PII_REVIEW_TIME_INVALID")
    if expires <= reviewed:
        raise _err("PII_REVIEW_TIME_INVALID", "PII review expiry is invalid", field_name="pii_review")
    current = (
        _parse_time(now, field_name="now", reason="PII_REVIEW_TIME_INVALID")
        if now is not None
        else _utc_now()
    )
    if current + _ALLOWED_CLOCK_SKEW < reviewed:
        raise _err("PII_REVIEW_NOT_YET_VALID", "PII review is not yet valid", field_name="pii_review")
    if current >= expires:
        raise _err("PII_REVIEW_EXPIRED", "PII review has expired", field_name="pii_review")
    synthetic_only = artifact.get("synthetic_only")
    live_dry_run = artifact.get("live_dry_run")
    if not isinstance(synthetic_only, bool):
        raise _err("PII_REVIEW_INVALID", "PII review provenance is invalid", field_name="pii_review")
    if not isinstance(live_dry_run, str) or not live_dry_run or len(live_dry_run) > 64:
        raise _err("PII_REVIEW_INVALID", "PII review provenance is invalid", field_name="pii_review")
    if require_non_synthetic and synthetic_only:
        raise _err("PII_REVIEW_SYNTHETIC_ONLY", "synthetic-only review cannot authorize ingest", field_name="pii_review")
    if require_non_synthetic and live_dry_run == "NOT_RUN":
        raise _err("PII_REVIEW_LIVE_DRY_RUN_REQUIRED", "live dry-run provenance is required", field_name="pii_review")
    plan_sha256 = artifact.get("plan_sha256")
    if not isinstance(plan_sha256, str) or _HEX64_RE.fullmatch(plan_sha256) is None:
        raise _err("PII_REVIEW_INVALID", "PII review plan digest is invalid", field_name="pii_review")
    input_sha256 = artifact.get("input_sha256")
    if not isinstance(input_sha256, str) or _HEX64_RE.fullmatch(input_sha256) is None:
        raise _err("PII_REVIEW_INVALID", "PII review input digest is invalid", field_name="pii_review")
    counts = artifact.get("counts")
    if not isinstance(counts, Mapping):
        raise _err("PII_REVIEW_INVALID", "PII review counts are invalid", field_name="pii_review")
    total_records = counts.get("total_records")
    eligible_records = counts.get("eligible_records")
    excluded_records = counts.get("excluded_records")
    if any(
        isinstance(value, bool) or not isinstance(value, int) or value < 0
        for value in (total_records, eligible_records, excluded_records)
    ):
        raise _err("PII_REVIEW_INVALID", "PII review counts are invalid", field_name="pii_review")
    if int(eligible_records) + int(excluded_records) != int(total_records):
        raise _err("PII_REVIEW_INVALID", "PII review counts are inconsistent", field_name="pii_review")
    reason_counts = counts.get("reason_counts")
    if not isinstance(reason_counts, Mapping) or any(
        not isinstance(key, str)
        or _TOKEN_RE.fullmatch(key) is None
        or isinstance(value, bool)
        or not isinstance(value, int)
        or value < 0
        for key, value in reason_counts.items()
    ):
        raise _err("PII_REVIEW_INVALID", "PII review reduction reasons are invalid", field_name="pii_review")
    excluded_counts = artifact.get("excluded_counts")
    if not isinstance(excluded_counts, Mapping) or any(
        category not in excluded_counts
        or isinstance(excluded_counts.get(category), bool)
        or not isinstance(excluded_counts.get(category), int)
        or int(excluded_counts[category]) < 0
        for category in (*EXCLUDED_CATEGORIES, "unlisted")
    ):
        raise _err("PII_REVIEW_INVALID", "PII review excluded counts are invalid", field_name="pii_review")
    return {
        "status": artifact.get("status"),
        "signature_verified": True,
        "operator": operator.strip(),
        "reviewed_at": artifact.get("reviewed_at"),
        "expires_at": artifact.get("expires_at"),
        "policy_id": artifact.get("policy_id"),
        "policy_version": artifact.get("policy_version"),
        "policy_fingerprint": artifact.get("policy_fingerprint"),
        "excluded_categories": artifact.get("excluded_categories"),
        "excluded_never_opened": artifact.get("excluded_never_opened"),
        "raw_zip_indexed": artifact.get("raw_zip_indexed"),
        "synthetic_only": synthetic_only,
        "live_dry_run": live_dry_run,
        "input_sha256": input_sha256,
        "plan_sha256": plan_sha256,
        "counts": dict(counts),
        "excluded_counts": dict(excluded_counts),
    }


def _assert_review_binding(
    review: Mapping[str, object],
    report: Mapping[str, object],
) -> None:
    if (
        review.get("policy_id") != report.get("policy_id")
        or review.get("policy_version") != report.get("policy_version")
        or review.get("policy_fingerprint") != report.get("policy_fingerprint")
    ):
        raise _err(
            "PII_REVIEW_POLICY_MISMATCH",
            "PII review does not match the reduction policy",
            field_name="pii_review",
        )
    preflight = report.get("preflight")
    if not isinstance(preflight, Mapping):
        raise _err("PII_REVIEW_INVALID", "report plan sections are invalid", field_name="report")
    expected_input_sha256 = _input_commitment_sha256(report.get("input_commitment"))
    if review.get("input_sha256") != expected_input_sha256:
        raise _err(
            "PII_REVIEW_INPUT_MISMATCH",
            "PII review input commitment does not match the current raw export",
            field_name="pii_review",
        )
    if (
        review.get("excluded_categories") != report.get("excluded_categories")
        or review.get("excluded_counts") != preflight.get("excluded_counts")
        or review.get("raw_zip_indexed") is not False
    ):
        raise _err(
            "PII_REVIEW_EXCLUSIONS_MISMATCH",
            "PII review exclusions do not match the current raw export",
            field_name="pii_review",
        )
    expected_counts = _counts_from_plan_report(report)
    if review.get("counts") != expected_counts:
        raise _err(
            "PII_REVIEW_COUNTS_MISMATCH",
            "PII review counts do not match the current raw export plan",
            field_name="pii_review",
        )
    expected_plan_sha256 = _plan_digest(report)
    if review.get("plan_sha256") != expected_plan_sha256:
        raise _err(
            "PII_REVIEW_PLAN_MISMATCH",
            "PII review plan digest does not match the current raw export plan",
            field_name="pii_review",
        )


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _write_shard(path: Path, records: Sequence[Mapping[str, object]]) -> bytes:
    lines = "".join(
        json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n"
        for record in records
    )
    data = lines.encode("utf-8")
    _write_private_bytes(path, data)
    return data


def _write_reduced_archive(
    records: Sequence[Mapping[str, object]],
    output: str | Path,
    *,
    realm: str,
    raw_conversations: int,
    source_export: Mapping[str, object],
    binding: Mapping[str, object] | None = None,
    generated_at: str | None = None,
    shard_records: int = DEFAULT_SHARD_RECORDS,
) -> dict[str, object]:
    target = Path(output)
    if target.is_symlink():
        raise _err("RAW_OUTPUT_INVALID", "output must not be a symlink", field_name="output")
    if target.exists():
        raise _err("RAW_OUTPUT_EXISTS", "output path already exists", field_name="output")
    ordered = sorted(records, key=lambda record: str(record.get("source_id")))
    if not ordered:
        raise _err("RAW_INGEST_NO_ELIGIBLE_RECORDS", "no eligible raw conversations remain", field_name="output")
    if shard_records < 1:
        raise _err("RAW_OUTPUT_INVALID", "shard size is invalid", field_name="output")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        try:
            os.mkdir(temp, 0o700)
        except FileExistsError:
            raise _err("RAW_OUTPUT_EXISTS", "temporary output path already exists", field_name="output") from None
        os.chmod(temp, 0o700)
        canonical = temp / "canonical"
        canonical.mkdir(mode=0o700)
        os.chmod(canonical, 0o700)
        shards: list[ArchiveShard] = []
        roles: Counter[str] = Counter()
        total_turns = 0
        timestamps: list[str] = []
        for shard_index, start in enumerate(range(0, len(ordered), shard_records)):
            chunk = ordered[start:start + shard_records]
            relative = f"canonical/conversations-{shard_index:03d}.jsonl"
            shard_path = temp.joinpath(*PurePosixPath(relative).parts)
            data = _write_shard(shard_path, chunk)
            shards.append(
                ArchiveShard(
                    file=relative,
                    sha256=_sha256_bytes(data),
                    records=len(chunk),
                )
            )
            for record in chunk:
                turns = record.get("turns")
                assert isinstance(turns, list)
                total_turns += len(turns)
                for turn in turns:
                    assert isinstance(turn, Mapping)
                    role = str(turn.get("role"))
                    roles[role] += 1
                    timestamp = turn.get("create_time") or record.get("create_time")
                    if isinstance(timestamp, str) and timestamp:
                        timestamps.append(timestamp)
        assistant_turns = roles.get("assistant", 0)
        user_turns = roles.get("user", 0)
        context_turns = roles.get("context", 0)
        declared_roles = {
            role: count
            for role, count in (
                ("assistant", assistant_turns),
                ("user", user_turns),
                ("context", context_turns),
            )
            if count > 0
        }
        manifest: dict[str, object] = {
            "schema_version": ARCHIVE_SCHEMA_VERSION,
            "source": "chatgpt_export",
            "realm": realm,
            "generated_at": generated_at or _iso(_utc_now()),
            "generator": "unified-context-core-raw-chatgpt-reduced",
            "shards": [shard.to_dict() for shard in shards],
            "counts": {
                "assistant_turns": assistant_turns,
                "attachments_referenced": 0,
                "attachments_resolved": 0,
                "attachments_unresolved": 0,
                "canonical_conversations": len(ordered),
                "context_turns": context_turns,
                "duplicate_source_ids": 0,
                "raw_conversations": raw_conversations,
                "skipped_missing_id": 0,
                "turns_total": total_turns,
                "user_turns": user_turns,
                "roles": declared_roles,
            },
            "duplicate_source_ids": [],
            "source_export": dict(source_export),
        }
        if binding is not None:
            manifest["ingest_binding"] = dict(binding)
        if timestamps:
            manifest["date_range"] = {
                "earliest_create_time": min(timestamps),
                "latest_create_time": max(timestamps),
            }
        manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
        manifest_path = temp / MANIFEST_NAME
        _write_private_bytes(manifest_path, manifest_bytes)
        os.replace(temp, target)
        return {
            "manifest_path": MANIFEST_NAME,
            "manifest_sha256": _sha256_bytes(manifest_bytes),
            "shards": [shard.to_dict() for shard in shards],
            "conversations": len(ordered),
            "turns": total_turns,
        }
    except Exception:
        if temp.exists():
            shutil.rmtree(temp, ignore_errors=True)
        raise


def _read_archive_manifest(archive_root: str | Path) -> tuple[Path, bytes, dict[str, object], list[ArchiveShard]]:
    root = Path(archive_root)
    if root.is_symlink() or not root.is_dir():
        raise _err("CITATION_ARCHIVE_UNAVAILABLE", "archive root is unavailable", field_name="archive", code=ErrorCode.SOURCE_UNAVAILABLE)
    manifest_path = root / MANIFEST_NAME
    manifest_bytes = _read_safe_bytes(
        manifest_path,
        max_bytes=16 * 1024 * 1024,
        field_name="archive",
        reason="CITATION_ARCHIVE_UNAVAILABLE",
    )
    try:
        payload = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise _err("CITATION_MANIFEST_INVALID", "archive manifest is not valid JSON", field_name="archive") from None
    if not isinstance(payload, Mapping) or payload.get("schema_version") != ARCHIVE_SCHEMA_VERSION:
        raise _err("CITATION_MANIFEST_INVALID", "archive manifest schema is invalid", field_name="archive")
    raw_shards = payload.get("shards")
    if not isinstance(raw_shards, list) or not raw_shards:
        raise _err("CITATION_MANIFEST_INVALID", "archive manifest has no shards", field_name="archive")
    shards: list[ArchiveShard] = []
    for item in raw_shards:
        if not isinstance(item, Mapping):
            raise _err("CITATION_MANIFEST_INVALID", "archive manifest shard is invalid", field_name="archive")
        file_value = item.get("file")
        sha_value = item.get("sha256")
        records_value = item.get("records")
        if (
            not isinstance(file_value, str)
            or not isinstance(sha_value, str)
            or _HEX64_RE.fullmatch(sha_value) is None
            or not isinstance(records_value, int)
            or isinstance(records_value, bool)
            or records_value < 0
        ):
            raise _err("CITATION_MANIFEST_INVALID", "archive manifest shard is invalid", field_name="archive")
        parts = PurePosixPath(file_value).parts
        if (
            not parts
            or any(part in {"", ".", ".."} for part in parts)
            or parts[0] != "canonical"
            or not file_value.endswith(".jsonl")
        ):
            raise _err("CITATION_MANIFEST_INVALID", "archive manifest shard path is invalid", field_name="archive")
        shards.append(ArchiveShard(file=file_value, sha256=sha_value, records=records_value))
    try:
        resolved_root = root.resolve(strict=True)
    except OSError:
        raise _err("CITATION_ARCHIVE_UNAVAILABLE", "archive root is unavailable", field_name="archive", code=ErrorCode.SOURCE_UNAVAILABLE) from None
    return resolved_root, manifest_bytes, dict(payload), shards


def _resolve_archive_shard(root: Path, shard_file: str) -> Path:
    shard_path = root.joinpath(*PurePosixPath(shard_file).parts)
    if shard_path.is_symlink():
        raise _err("CITATION_SHARD_INVALID", "archive shard must not be a symlink", field_name="citation")
    try:
        resolved = shard_path.resolve(strict=True)
    except OSError:
        raise _err("CITATION_ARCHIVE_UNAVAILABLE", "archive shard is unavailable", field_name="citation", code=ErrorCode.SOURCE_UNAVAILABLE) from None
    canonical_root = (root / "canonical").resolve(strict=True)
    if not _within(resolved, root) or not _within(resolved, canonical_root):
        raise _err("CITATION_SHARD_INVALID", "archive shard escapes the archive root", field_name="citation")
    return resolved


def parse_archive_citation(value: str | Mapping[str, object] | ArchiveCitation) -> ArchiveCitation:
    if isinstance(value, ArchiveCitation):
        return value
    if isinstance(value, Mapping):
        try:
            return ArchiveCitation(
                manifest_path=str(value.get("manifest_path")),
                manifest_sha256=str(value.get("manifest_sha256")),
                shard_path=str(value.get("shard_path")),
                shard_sha256=str(value.get("shard_sha256")),
                record_id=str(value.get("record_id")),
                turn_id=(str(value["turn_id"]) if value.get("turn_id") is not None else None),
            )
        except (TypeError, ValueError):
            raise _err("CITATION_INVALID", "archive citation is invalid", field_name="citation") from None
    if not isinstance(value, str) or not value:
        raise _err("CITATION_INVALID", "archive citation is invalid", field_name="citation")
    parts = value.split(";")
    if len(parts) not in {3, 4}:
        raise _err("CITATION_INVALID", "archive citation is invalid", field_name="citation")
    manifest_part = parts[0]
    shard_part = parts[1]
    record_part = parts[2]
    if "#sha256=" not in manifest_part or "#sha256=" not in shard_part:
        raise _err("CITATION_INVALID", "archive citation is invalid", field_name="citation")
    manifest_path, manifest_sha = manifest_part.rsplit("#sha256=", 1)
    shard_path, shard_sha = shard_part.rsplit("#sha256=", 1)
    if not record_part.startswith("record="):
        raise _err("CITATION_INVALID", "archive citation is invalid", field_name="citation")
    record_id = record_part[len("record="):]
    turn_id: str | None = None
    if len(parts) == 4:
        turn_part = parts[3]
        if not turn_part.startswith("turn="):
            raise _err("CITATION_INVALID", "archive citation is invalid", field_name="citation")
        turn_id = turn_part[len("turn="):]
    try:
        return ArchiveCitation(
            manifest_path=manifest_path,
            manifest_sha256=manifest_sha,
            shard_path=shard_path,
            shard_sha256=shard_sha,
            record_id=record_id,
            turn_id=turn_id,
        )
    except (TypeError, ValueError):
        raise _err("CITATION_INVALID", "archive citation is invalid", field_name="citation") from None


def resolve_archive_citation(
    archive_root: str | Path,
    citation: str | Mapping[str, object] | ArchiveCitation,
) -> dict[str, object]:
    """Resolve a D7 citation against a local ``conversation-archive-v1`` archive."""

    parsed = parse_archive_citation(citation)
    if parsed.manifest_path != MANIFEST_NAME:
        raise _err("CITATION_MANIFEST_PATH_INVALID", "archive citation manifest path is invalid", field_name="citation")
    root, manifest_bytes, _payload, shards = _read_archive_manifest(archive_root)
    manifest_sha256 = _sha256_bytes(manifest_bytes)
    if parsed.manifest_sha256 != manifest_sha256:
        raise _err("CITATION_MANIFEST_MISMATCH", "archive citation manifest sha256 does not match", field_name="citation")
    shard = next((item for item in shards if item.file == parsed.shard_path), None)
    if shard is None:
        raise _err("CITATION_SHARD_MISSING", "archive citation shard is not in the manifest", field_name="citation")
    if shard.sha256 != parsed.shard_sha256:
        raise _err("CITATION_SHARD_MISMATCH", "archive citation shard sha256 does not match the manifest", field_name="citation")
    shard_path = _resolve_archive_shard(root, parsed.shard_path)
    shard_bytes = _read_safe_bytes(
        shard_path,
        max_bytes=64 * 1024 * 1024,
        field_name="citation",
        reason="CITATION_ARCHIVE_UNAVAILABLE",
    )
    if _sha256_bytes(shard_bytes) != shard.sha256:
        raise _err("CITATION_SHARD_MISMATCH", "archive citation shard sha256 does not match its bytes", field_name="citation")
    try:
        lines = [line for line in shard_bytes.decode("utf-8").splitlines() if line.strip()]
    except UnicodeDecodeError:
        raise _err("CITATION_SHARD_INVALID", "archive citation shard is not valid UTF-8", field_name="citation") from None
    if len(lines) != shard.records:
        raise _err("CITATION_SHARD_INVALID", "archive citation shard record count does not match", field_name="citation")
    found = False
    turn_found: bool | None = None if parsed.turn_id is None else False
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            raise _err("CITATION_SHARD_INVALID", "archive citation shard record is invalid", field_name="citation") from None
        if not isinstance(record, Mapping):
            raise _err("CITATION_SHARD_INVALID", "archive citation shard record is invalid", field_name="citation")
        if record.get("source_id") != parsed.record_id:
            continue
        found = True
        if parsed.turn_id is not None:
            turns = record.get("turns")
            if isinstance(turns, list) and any(
                isinstance(turn, Mapping) and turn.get("turn_id") == parsed.turn_id
                for turn in turns
            ):
                turn_found = True
        break
    if not found:
        raise _err("CITATION_RECORD_MISSING", "archive citation record is not in the shard", field_name="citation")
    if parsed.turn_id is not None and not turn_found:
        raise _err("CITATION_TURN_MISSING", "archive citation turn is not in the record", field_name="citation")
    return {
        "resolved": True,
        "manifest_path": parsed.manifest_path,
        "manifest_sha256": manifest_sha256,
        "shard_path": parsed.shard_path,
        "shard_sha256": shard.sha256,
        "record_id": parsed.record_id,
        "turn_id": parsed.turn_id,
        "citation": parsed.format(),
    }


def verify_archive_citations(archive_root: str | Path) -> dict[str, object]:
    """Verify every D7 citation in a local reduced archive is resolvable."""

    root, manifest_bytes, _payload, shards = _read_archive_manifest(archive_root)
    manifest_sha256 = _sha256_bytes(manifest_bytes)
    records = 0
    turns = 0
    all_record_ids: set[str] = set()
    for shard in shards:
        shard_path = _resolve_archive_shard(root, shard.file)
        shard_bytes = _read_safe_bytes(
            shard_path,
            max_bytes=64 * 1024 * 1024,
            field_name="archive",
            reason="CITATION_ARCHIVE_UNAVAILABLE",
        )
        if _sha256_bytes(shard_bytes) != shard.sha256:
            raise _err("CITATION_SHARD_MISMATCH", "archive shard sha256 does not match the manifest", field_name="archive")
        try:
            lines = [line for line in shard_bytes.decode("utf-8").splitlines() if line.strip()]
        except UnicodeDecodeError:
            raise _err("CITATION_SHARD_INVALID", "archive shard is not valid UTF-8", field_name="archive") from None
        if len(lines) != shard.records:
            raise _err("CITATION_SHARD_INVALID", "archive shard record count does not match the manifest", field_name="archive")
        for line in lines:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                raise _err("CITATION_SHARD_INVALID", "archive shard record is invalid", field_name="archive") from None
            if not isinstance(record, Mapping):
                raise _err("CITATION_SHARD_INVALID", "archive shard record is invalid", field_name="archive")
            record_id = record.get("source_id")
            if not isinstance(record_id, str):
                raise _err("CITATION_INVALID", "archive record identifier is invalid", field_name="archive")
            if record_id in all_record_ids:
                raise _err("CITATION_INVALID", "archive record identifier is duplicated", field_name="archive")
            all_record_ids.add(record_id)
            records += 1
            raw_turns = record.get("turns")
            if not isinstance(raw_turns, list):
                raise _err("CITATION_INVALID", "archive record turns are invalid", field_name="archive")
            for turn in raw_turns:
                if not isinstance(turn, Mapping):
                    raise _err("CITATION_INVALID", "archive turn is invalid", field_name="archive")
                turn_id = turn.get("turn_id")
                if not isinstance(turn_id, str):
                    raise _err("CITATION_INVALID", "archive turn identifier is invalid", field_name="archive")
                citation = ArchiveCitation(
                    manifest_path=MANIFEST_NAME,
                    manifest_sha256=manifest_sha256,
                    shard_path=shard.file,
                    shard_sha256=shard.sha256,
                    record_id=record_id,
                    turn_id=turn_id,
                )
                # Exercise the public parser/formatter round-trip as well as the
                # manifest/shard/record binding checked above.
                parsed = parse_archive_citation(citation.format())
                if (
                    parsed.manifest_sha256 != manifest_sha256
                    or parsed.shard_sha256 != shard.sha256
                    or parsed.record_id != record_id
                    or parsed.turn_id != turn_id
                ):
                    raise _err("CITATION_INVALID", "archive citation round-trip is invalid", field_name="archive")
                turns += 1
    return {
        "status": "PASS",
        "manifest_path": MANIFEST_NAME,
        "manifest_sha256": manifest_sha256,
        "shards": [shard.to_dict() for shard in shards],
        "records": records,
        "turns": turns,
        "citations_verified": turns,
        "citation_scheme": dict(_CITATION_SCHEME),
        "content_safe": True,
    }


def ingest_raw_chatgpt_export(
    root: str | Path,
    policy_path: str | Path,
    output: str | Path,
    *,
    apply: bool = False,
    pii_review_path: str | Path | None = None,
    key_file: str | Path | None = None,
    max_reason_samples: int = DEFAULT_MAX_REASON_SAMPLES,
    synthetic_only: bool = False,
    live_dry_run: str | None = None,
    now: str | datetime | None = None,
    realm: str = "personal",
    max_file_bytes: int = DEFAULT_MAX_RAW_FILE_BYTES,
    max_conversations: int = DEFAULT_MAX_CONVERSATIONS,
    max_turns: int = DEFAULT_MAX_TURNS_PER_CONVERSATION,
    max_turn_chars: int = DEFAULT_MAX_TURN_CHARS,
    shard_records: int = DEFAULT_SHARD_RECORDS,
) -> dict[str, object]:
    """Run reduced raw ChatGPT ingest in dry-run or gated apply mode."""

    samples = _validate_max_reason_samples(max_reason_samples)
    if not isinstance(apply, bool):
        raise _err("RAW_INGEST_INVALID", "apply must be boolean", field_name="apply")
    if not isinstance(synthetic_only, bool):
        raise _err("RAW_INGEST_INVALID", "synthetic_only must be boolean", field_name="synthetic_only")
    target_output = Path(output)
    if apply:
        if target_output.is_symlink():
            raise _err("RAW_OUTPUT_INVALID", "output must not be a symlink", field_name="output")
        if target_output.exists():
            raise _err("RAW_OUTPUT_EXISTS", "output path already exists", field_name="output")
    policy = load_reduction_rule_pack(policy_path)
    pii_summary: dict[str, object] | None = None
    if apply:
        if pii_review_path is None:
            raise _err("PII_REVIEW_REQUIRED", "signed PII review artifact is required", field_name="pii_review")
        if key_file is None:
            raise _err("PII_REVIEW_KEY_UNAVAILABLE", "PII review key file is required", field_name="key_file")
        pii_summary = verify_raw_chatgpt_pii_review(
            pii_review_path,
            policy,
            key_file,
            now=now,
            require_approved=True,
            require_non_synthetic=True,
        )
    elif pii_review_path is not None:
        if key_file is None:
            raise _err("PII_REVIEW_KEY_UNAVAILABLE", "PII review key file is required", field_name="key_file")
        pii_summary = verify_raw_chatgpt_pii_review(
            pii_review_path,
            policy,
            key_file,
            now=now,
            require_approved=False,
            require_non_synthetic=False,
        )

    resolved, preflight = _preflight(root, max_file_bytes=max_file_bytes)
    if apply and _within(target_output.resolve(strict=False), resolved):
        raise _err("RAW_OUTPUT_CONTAINMENT", "output must be outside the raw export root", field_name="output")
    records, features, source_export = _load_raw_records(
        resolved,
        preflight,
        realm=realm,
        max_file_bytes=max_file_bytes,
        max_conversations=max_conversations,
        max_turns=max_turns,
        max_turn_chars=max_turn_chars,
    )
    plan_report = _build_plan_report(
        policy=policy,
        preflight=preflight,
        records=records,
        source_export=source_export,
        features=features,
        max_reason_samples=samples,
        synthetic_only=synthetic_only,
        live_dry_run=live_dry_run,
        status="OK" if apply else "DRY_RUN",
    )
    if not apply:
        report = plan_report
        report["ingest_dry_run"] = True
        report["pii_review_required"] = True
        report["pii_review_supplied"] = pii_summary is not None
        report["pii_review_status"] = (
            "VERIFIED" if pii_summary is not None else "NOT_PROVIDED"
        )
        if pii_summary is not None:
            report["pii_review"] = pii_summary
        assert_content_safe_plan(report)
        return report

    assert pii_summary is not None
    # Bind the signed review to the actual loaded export and deterministic
    # plan before any reduction output is written.
    _assert_review_binding(pii_summary, plan_report)
    binding = {
        "plan_sha256": _plan_digest(plan_report),
        "input_sha256": _input_commitment_sha256(plan_report.get("input_commitment")),
        "policy_fingerprint": policy.describe().fingerprint,
    }

    # Enforcement: the signed PII review was verified above; apply_reduction
    # still requires explicit operator_authorized=True before filtering.
    screened_records, screened_features, screening_report = _screen_raw_records(
        records, features
    )
    kept_features, enforced_plan = apply_reduction(
        tuple(screened_features),
        policy,
        enabled=True,
        dry_run=False,
        operator_authorized=True,
        max_reason_samples=samples,
        silo="silo-a",
        source_instance="raw-chatgpt-export",
        source_kind="session",
    )
    kept_ids = {id(feature) for feature in kept_features}
    kept_records = [
        record
        for record, feature in zip(screened_records, screened_features)
        if id(feature) in kept_ids
    ]
    reduction_payload = enforced_plan.to_dict()
    assert_content_safe_plan(reduction_payload)
    reduction_payload["configured_enabled"] = True
    reduction_payload["plan_enabled"] = True
    reduction_payload["operator_gate_required"] = False
    reduction_payload["operator_authorized"] = True
    reduction_payload["pii_review_verified"] = True
    descriptor = policy.describe()
    archive = _write_reduced_archive(
        kept_records,
        output,
        realm=realm,
        raw_conversations=len(records),
        source_export=source_export,
        binding=binding,
        generated_at=_iso(_parse_time(now, field_name="now", reason="RAW_INGEST_TIME_INVALID")) if now is not None else None,
        shard_records=shard_records,
    )
    try:
        citation_report = verify_archive_citations(output)
        if citation_report["status"] != "PASS" or citation_report["citations_verified"] != archive["turns"]:
            raise _err("CITATION_VERIFICATION_FAILED", "archive citations could not be verified", field_name="output")
    except Exception:
        shutil.rmtree(output, ignore_errors=True)
        raise
    report: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "kind": RESULT_KIND,
        "status": "WRITTEN",
        "content_safe": True,
        "dry_run": False,
        "pii_review_required": True,
        "pii_review_verified": True,
        "pii_review": pii_summary,
        "policy_id": descriptor.policy_id,
        "policy_version": descriptor.version,
        "policy_fingerprint": descriptor.fingerprint,
        "preflight": dict(preflight),
        "screening": screening_report,
        "reduction_plan": reduction_payload,
        "excluded_categories": list(EXCLUDED_CATEGORIES),
        "excluded_counts": preflight.get("excluded_counts"),
        "raw_zip_indexed": False,
        "binding": binding,
        "archive": archive,
        "citations": citation_report,
        "citation_scheme": dict(_CITATION_SCHEME),
    }
    assert_content_safe_plan(report)
    return report


__all__ = [
    "APPROVED",
    "EXCLUDED_CATEGORIES",
    "PENDING",
    "PII_REVIEW_KIND",
    "PII_REVIEW_SCOPE",
    "PLAN_KIND",
    "RESULT_KIND",
    "SCHEMA_VERSION",
    "ingest_raw_chatgpt_export",
    "parse_archive_citation",
    "plan_raw_chatgpt_ingest",
    "preflight_raw_chatgpt_export",
    "record_raw_chatgpt_pii_review",
    "resolve_archive_citation",
    "verify_archive_citations",
    "verify_raw_chatgpt_pii_review",
]
