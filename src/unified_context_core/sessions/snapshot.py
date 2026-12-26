"""Hardened snapshot v2 envelopes and legacy compatibility boundary.

V2 framing is exact and normative (§12.1).  V1 framing/digest behavior is
*not* implemented here: callers inject a legacy adapter codec, and unmapped
v1 producers are rejected before any body read.  Snapshots are redacted
retrieval projections, never canonical full-fidelity archives.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Iterable, Mapping, Protocol, Sequence
import uuid

from .._version import SNAPSHOT_SCHEMA_VERSION
from ..errors import CoreError, ErrorCode
from ..identity import (
    MAX_SESSION_ID_CHARS,
    validate_native_id,
    validate_silo,
)
from ..models import Identifier, Turn
from .models import canonical_json, canonical_json_bytes

SNAPSHOT_ENVELOPE = "unified-context-snapshot"
V1_SCHEMA_VERSION = "1.0.0"
V2_FILENAME_RE = re.compile(
    r"^([a-z0-9][a-z0-9._-]{0,62})~([a-z0-9][a-z0-9._-]{0,62})\.jsonl$"
)
V1_FILENAME_RE = re.compile(r"^([a-z0-9][a-z0-9._-]{0,62})\.jsonl$")
DEFAULT_MAX_HEADER_BYTES = 64 * 1024
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _reject(reason: str, message: str, *, field_name: str = "snapshot") -> None:
    raise CoreError(
        ErrorCode.SNAPSHOT_INVALID,
        message,
        field_name=field_name,
        reason=reason,
    )


def v2_filename(silo: str, producer_id: str) -> str:
    """Construct the injective v2 basename; never split a filename to map it."""

    validate_silo(silo, field_name="snapshot.silo")
    validate_native_id(producer_id, field_name="snapshot.producer_id")
    if "~" in silo or "~" in producer_id:
        raise ValueError("snapshot IDs must not contain '~'")
    return f"{silo}~{producer_id}.jsonl"


def v1_filename(silo: str) -> str:
    validate_silo(silo, field_name="snapshot.silo")
    return f"{silo}.jsonl"


def is_version_shaped_filename(name: str) -> bool:
    return bool(V2_FILENAME_RE.fullmatch(name) or V1_FILENAME_RE.fullmatch(name))


@dataclass(frozen=True)
class SnapshotHeader:
    envelope: str
    schema_version: str
    snapshot_id: str
    silo: str
    producer_id: str
    created_at: str
    record_count: int
    body_sha256: str
    hash_algorithm: str = "sha256"
    policy_fingerprint: str = ""
    parser_fingerprint: str = ""
    previous_snapshot_id: str | None = None
    signature: str | None = None

    def __post_init__(self) -> None:
        if self.envelope != SNAPSHOT_ENVELOPE:
            raise ValueError("snapshot.envelope is invalid")
        if self.schema_version != SNAPSHOT_SCHEMA_VERSION:
            raise ValueError("snapshot.schema_version is unsupported")
        try:
            uuid.UUID(self.snapshot_id)
        except (ValueError, AttributeError):
            raise ValueError("snapshot.snapshot_id must be a UUID") from None
        if self.previous_snapshot_id is not None:
            try:
                uuid.UUID(self.previous_snapshot_id)
            except (ValueError, AttributeError):
                raise ValueError(
                    "snapshot.previous_snapshot_id must be a UUID"
                ) from None
        validate_silo(self.silo, field_name="snapshot.silo")
        validate_native_id(
            self.producer_id, field_name="snapshot.producer_id"
        )
        if not isinstance(self.created_at, str) or not self.created_at:
            raise ValueError("snapshot.created_at is required")
        parsed = datetime.fromisoformat(self.created_at)
        if parsed.tzinfo is None:
            raise ValueError("snapshot.created_at must include a timezone")
        if (
            isinstance(self.record_count, bool)
            or not isinstance(self.record_count, int)
            or self.record_count < 0
        ):
            raise ValueError("snapshot.record_count must be non-negative")
        if re.fullmatch(r"[0-9a-f]{64}", self.body_sha256) is None:
            raise ValueError("snapshot.body_sha256 must be SHA-256")
        if self.hash_algorithm != "sha256":
            raise ValueError("snapshot.hash_algorithm must be sha256")
        for name in ("policy_fingerprint", "parser_fingerprint"):
            value = getattr(self, name)
            if re.fullmatch(r"[0-9a-f]{64}", value) is None:
                raise ValueError(f"snapshot.{name} must be SHA-256")
        if self.signature is not None and not isinstance(self.signature, str):
            raise ValueError("snapshot.signature must be a string")

    def to_dict(self) -> dict[str, object]:
        result: dict[str, object] = {
            "envelope": self.envelope,
            "schema_version": self.schema_version,
            "snapshot_id": self.snapshot_id,
            "silo": self.silo,
            "producer_id": self.producer_id,
            "created_at": self.created_at,
            "record_count": self.record_count,
            "body_sha256": self.body_sha256,
            "hash_algorithm": self.hash_algorithm,
            "policy_fingerprint": self.policy_fingerprint,
            "parser_fingerprint": self.parser_fingerprint,
        }
        if self.previous_snapshot_id is not None:
            result["previous_snapshot_id"] = self.previous_snapshot_id
        if self.signature is not None:
            result["signature"] = self.signature
        return result

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> "SnapshotHeader":
        return cls(
            envelope=str(value.get("envelope", "")),
            schema_version=str(value.get("schema_version", "")),
            snapshot_id=str(value.get("snapshot_id", "")),
            silo=str(value.get("silo", "")),
            producer_id=str(value.get("producer_id", "")),
            created_at=str(value.get("created_at", "")),
            record_count=value.get("record_count", -1),  # type: ignore[arg-type]
            body_sha256=str(value.get("body_sha256", "")),
            hash_algorithm=str(value.get("hash_algorithm", "")),
            policy_fingerprint=str(value.get("policy_fingerprint", "")),
            parser_fingerprint=str(value.get("parser_fingerprint", "")),
            previous_snapshot_id=(
                str(value["previous_snapshot_id"])
                if value.get("previous_snapshot_id") is not None
                else None
            ),
            signature=(
                str(value["signature"])
                if value.get("signature") is not None
                else None
            ),
        )


@dataclass(frozen=True)
class SnapshotPreflight:
    path: str
    exists: bool
    regular: bool
    symlink: bool
    file_mode: str | None
    parent_mode: str | None
    owner_uid: int | None
    parent_owner_uid: int | None
    expected_uid: int | None
    file_mode_0600: bool
    parent_mode_0700: bool
    owner_ok: bool
    parent_owner_ok: bool

    @property
    def ok(self) -> bool:
        return (
            self.exists
            and self.regular
            and not self.symlink
            and self.file_mode_0600
            and self.parent_mode_0700
            and self.owner_ok
            and self.parent_owner_ok
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "exists": self.exists,
            "regular": self.regular,
            "symlink": self.symlink,
            "file_mode": self.file_mode,
            "parent_mode": self.parent_mode,
            "owner_uid": self.owner_uid,
            "parent_owner_uid": self.parent_owner_uid,
            "expected_uid": self.expected_uid,
            "file_mode_0600": self.file_mode_0600,
            "parent_mode_0700": self.parent_mode_0700,
            "owner_ok": self.owner_ok,
            "parent_owner_ok": self.parent_owner_ok,
            "ok": self.ok,
        }


@dataclass(frozen=True)
class SnapshotValidation:
    valid: bool
    status: str
    reason: str | None = None
    version: str | None = None
    silo: str | None = None
    producer_id: str | None = None
    header: SnapshotHeader | None = None
    turns: tuple[Turn, ...] = ()
    body_sha256: str | None = None
    record_count: int = 0
    body_read: bool = False
    preflight: SnapshotPreflight | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "valid": self.valid,
            "status": self.status,
            "reason": self.reason,
            "version": self.version,
            "silo": self.silo,
            "producer_id": self.producer_id,
            "snapshot_id": self.header.snapshot_id if self.header else None,
            "previous_snapshot_id": (
                self.header.previous_snapshot_id if self.header else None
            ),
            "record_count": self.record_count,
            "body_sha256": self.body_sha256,
            "body_read": self.body_read,
            "preflight": self.preflight.to_dict() if self.preflight else None,
        }


@dataclass(frozen=True)
class SnapshotExport:
    path: Path
    header: SnapshotHeader
    body_sha256: str
    record_count: int
    previous_snapshot_id: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "path": str(self.path),
            "snapshot_id": self.header.snapshot_id,
            "previous_snapshot_id": self.previous_snapshot_id,
            "silo": self.header.silo,
            "producer_id": self.header.producer_id,
            "record_count": self.record_count,
            "body_sha256": self.body_sha256,
            "schema_version": self.header.schema_version,
        }


class LegacySnapshotCodec(Protocol):
    """Adapter-owned v1 framing/digest implementation."""

    def verify_v1(
        self,
        path: Path,
        *,
        header: Mapping[str, object],
        max_bytes: int,
        max_records: int,
    ) -> Sequence[Mapping[str, object]]:
        """Validate v1 framing/count/digest and return body records."""


class SnapshotTransport(Protocol):
    """Adapter-owned transport; core defines no host or remote path."""

    def send(self, artifact: Path, *, silo: str, producer_id: str) -> object: ...

    def verify(self, artifact: Path, *, silo: str, producer_id: str) -> object: ...

    def publish(self, artifact: Path, *, silo: str, producer_id: str) -> object: ...


def preflight_snapshot(
    path: str | Path, *, expected_uid: int | None = None
) -> SnapshotPreflight:
    """Read-only mode/owner/symlink inspection.  Never chmod/chown."""

    target = Path(path)
    uid = os.getuid() if expected_uid is None and os.name == "posix" else expected_uid
    try:
        info = target.lstat()
    except OSError:
        return SnapshotPreflight(
            path=str(target),
            exists=False,
            regular=False,
            symlink=False,
            file_mode=None,
            parent_mode=None,
            owner_uid=None,
            parent_owner_uid=None,
            expected_uid=uid,
            file_mode_0600=False,
            parent_mode_0700=False,
            owner_ok=False,
            parent_owner_ok=False,
        )
    symlink = stat.S_ISLNK(info.st_mode)
    regular = stat.S_ISREG(info.st_mode)
    try:
        parent_info = target.parent.lstat()
        parent_mode = stat.S_IMODE(parent_info.st_mode)
        parent_owner = parent_info.st_uid
        parent_is_dir = stat.S_ISDIR(parent_info.st_mode)
    except OSError:
        parent_mode = None
        parent_owner = None
        parent_is_dir = False
    file_mode = stat.S_IMODE(info.st_mode)
    return SnapshotPreflight(
        path=str(target),
        exists=True,
        regular=regular,
        symlink=symlink,
        file_mode=f"{file_mode:04o}",
        parent_mode=f"{parent_mode:04o}" if parent_mode is not None else None,
        owner_uid=info.st_uid,
        parent_owner_uid=parent_owner,
        expected_uid=uid,
        file_mode_0600=file_mode == 0o600,
        parent_mode_0700=parent_is_dir and parent_mode == 0o700,
        owner_ok=(uid is None or info.st_uid == uid),
        parent_owner_ok=(uid is None or parent_owner == uid),
    )


def read_bounded_header(
    path: str | Path,
    *,
    max_bytes: int = DEFAULT_MAX_HEADER_BYTES,
    require_secure: bool = True,
) -> tuple[dict[str, object], bytes]:
    """Read only the bounded header line, before producer/body access."""

    target = Path(path)
    if require_secure:
        preflight = preflight_snapshot(target)
        if not preflight.ok:
            _reject(
                "SNAPSHOT_PREFLIGHT_FAILED",
                "snapshot file or parent mode/owner is unsafe",
            )
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(target, flags)
    try:
        chunks = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(descriptor, min(remaining, 65536))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    finally:
        os.close(descriptor)
    data = b"".join(chunks)
    newline = data.find(b"\n")
    if newline < 0:
        _reject("SNAPSHOT_HEADER_UNBOUNDED", "snapshot header is not bounded")
    if newline > max_bytes:
        _reject("SNAPSHOT_HEADER_TOO_LARGE", "snapshot header exceeds its limit")
    raw_header = data[: newline + 1]
    try:
        header = json.loads(raw_header.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        _reject("SNAPSHOT_HEADER_INVALID", "snapshot header is not valid JSON")
    if not isinstance(header, dict):
        _reject("SNAPSHOT_HEADER_INVALID", "snapshot header must be an object")
    return header, raw_header


def _turn_from_mapping(value: Mapping[str, object]) -> Turn:
    identifiers_raw = value.get("identifiers", ()) or ()
    identifiers = []
    if isinstance(identifiers_raw, (list, tuple)):
        for item in identifiers_raw:
            if isinstance(item, Mapping):
                identifiers.append(
                    Identifier(
                        value=str(item.get("value", "")),
                        kind=str(item.get("kind", "")),
                        normalized_value=(
                            str(item["normalized_value"])
                            if item.get("normalized_value") is not None
                            else None
                        ),
                    )
                )
            else:
                raise ValueError("turn identifiers must be objects")
    return Turn(
        schema_version=value.get("schema_version"),  # type: ignore[arg-type]
        uri=value.get("uri"),  # type: ignore[arg-type]
        session_uri=value.get("session_uri"),  # type: ignore[arg-type]
        silo=value.get("silo"),  # type: ignore[arg-type]
        session_id=value.get("session_id"),  # type: ignore[arg-type]
        turn_index=value.get("turn_index"),  # type: ignore[arg-type]
        timestamp=value.get("timestamp"),  # type: ignore[arg-type]
        title=value.get("title", ""),  # type: ignore[arg-type]
        prompt=value.get("prompt", ""),  # type: ignore[arg-type]
        summary=value.get("summary", ""),  # type: ignore[arg-type]
        files=value.get("files", ()),  # type: ignore[arg-type]
        artifacts=value.get("artifacts", ()),  # type: ignore[arg-type]
        low_value=value.get("low_value", False),  # type: ignore[arg-type]
        interrupted=value.get("interrupted", False),  # type: ignore[arg-type]
        identifiers=tuple(identifiers),
        legacy_aliases=value.get("legacy_aliases", ()),  # type: ignore[arg-type]
        content_sha256=value.get("content_sha256", ""),  # type: ignore[arg-type]
        turn_id=value.get("turn_id"),  # type: ignore[arg-type]
    )


def _validate_turn_records(
    records: Sequence[Mapping[str, object]],
    *,
    silo: str,
    denylist: frozenset[tuple[str, str]],
    leak_scanner: object,
) -> tuple[Turn, ...]:
    turns: list[Turn] = []
    seen: set[tuple[str, str, int]] = set()
    seen_uris: set[str] = set()
    for record in records:
        try:
            turn = _turn_from_mapping(record)
        except (CoreError, ValueError, TypeError, KeyError) as exc:
            raise CoreError(
                ErrorCode.SNAPSHOT_INVALID,
                "snapshot turn failed schema validation",
                field_name="snapshot.body",
                reason="TURN_SCHEMA_INVALID",
            ) from exc
        if turn.silo != silo:
            _reject(
                "SNAPSHOT_SILO_MISMATCH",
                "snapshot body silo does not match its header",
                field_name="snapshot.body",
            )
        key = (turn.silo, turn.session_id, turn.turn_index)
        if key in seen or turn.uri in seen_uris:
            _reject(
                "SNAPSHOT_DUPLICATE_TURN",
                "snapshot contains a duplicate turn",
                field_name="snapshot.body",
            )
        seen.add(key)
        seen_uris.add(turn.uri)
        if (turn.silo, turn.session_id) in denylist:
            _reject(
                "SNAPSHOT_DENIED_SESSION",
                "snapshot contains a denied session",
                field_name="snapshot.body",
            )
        if callable(leak_scanner):
            try:
                leaked = leak_scanner(turn)
            except Exception as exc:
                raise CoreError(
                    ErrorCode.SNAPSHOT_INVALID,
                    "snapshot leak scan failed",
                    field_name="snapshot.body",
                    reason="LEAK_SCAN_FAILED",
                ) from exc
            if leaked:
                _reject(
                    "SNAPSHOT_LEAK_DETECTED",
                    "snapshot contains a policy leak",
                    field_name="snapshot.body",
                )
        turns.append(turn)
    return tuple(turns)


def _read_body_bounded(
    path: Path, *, max_bytes: int, max_records: int
) -> bytes:
    info = path.stat()
    if info.st_size > max_bytes:
        _reject("SNAPSHOT_TOO_LARGE", "snapshot exceeds its byte limit")
    data = path.read_bytes()
    if len(data) > max_bytes:
        _reject("SNAPSHOT_TOO_LARGE", "snapshot exceeds its byte limit")
    # The bounded header line is not part of the body digest.
    newline = data.find(b"\n")
    body = data[newline + 1:] if newline >= 0 else b""
    if not body:
        return body
    if not body.endswith(b"\n"):
        _reject(
            "SNAPSHOT_FINAL_NEWLINE_MISSING",
            "snapshot body must end with a newline",
        )
    lines = body.split(b"\n")[:-1]
    if len(lines) > max_records:
        _reject("SNAPSHOT_TOO_MANY_RECORDS", "snapshot exceeds its record limit")
    if any(line == b"" for line in lines):
        _reject("SNAPSHOT_BLANK_LINE", "snapshot body contains a blank line")
    return body


def validate_snapshot(
    path: str | Path,
    *,
    expected_silo: str | None = None,
    expected_producer_id: str | None = None,
    authorized_producers: Iterable[tuple[str, str]] = (),
    legacy_v1_producers: Iterable[tuple[str, str]] = (),
    legacy_codec: LegacySnapshotCodec | None = None,
    denylist: Iterable[tuple[str, str]] = (),
    leak_scanner: object = None,
    limits: object = None,
    require_secure: bool = True,
) -> SnapshotValidation:
    """Validate current/last-good with the full §12.2 gate.

    Producer authorization and bounded header parsing always precede body
    access.  The same function is used for current and last-good files.
    """

    target = Path(path)
    preflight = preflight_snapshot(target)
    if require_secure and not preflight.ok:
        return SnapshotValidation(
            valid=False,
            status="FAILED",
            reason="SNAPSHOT_PREFLIGHT_FAILED",
            preflight=preflight,
        )
    if not preflight.exists:
        return SnapshotValidation(
            valid=False,
            status="FAILED",
            reason="SNAPSHOT_NOT_FOUND",
            preflight=preflight,
        )
    max_bytes = int(getattr(limits, "max_snapshot_bytes", 256 * 1024 * 1024))
    max_records = int(getattr(limits, "max_snapshot_records", 100_000))
    try:
        header_map, raw_header = read_bounded_header(
            target, require_secure=require_secure
        )
    except CoreError as exc:
        return SnapshotValidation(
            valid=False,
            status="FAILED",
            reason=exc.reason or "SNAPSHOT_HEADER_INVALID",
            preflight=preflight,
        )
    schema = str(header_map.get("schema_version", ""))
    denied = frozenset(denylist)
    if schema == SNAPSHOT_SCHEMA_VERSION:
        try:
            canonical_header = canonical_json_bytes(header_map) + b"\n"
        except ValueError:
            return SnapshotValidation(
                valid=False,
                status="FAILED",
                reason="SNAPSHOT_NON_CANONICAL",
                version="v2",
                preflight=preflight,
            )
        if canonical_header != raw_header:
            return SnapshotValidation(
                valid=False,
                status="FAILED",
                reason="SNAPSHOT_NON_CANONICAL",
                version="v2",
                preflight=preflight,
            )
        try:
            header = SnapshotHeader.from_dict(header_map)
        except (ValueError, TypeError):
            return SnapshotValidation(
                valid=False,
                status="FAILED",
                reason="SNAPSHOT_HEADER_INVALID",
                version="v2",
                preflight=preflight,
            )
        silo = expected_silo or header.silo
        producer = expected_producer_id or header.producer_id
        if (silo, producer) not in set(authorized_producers):
            return SnapshotValidation(
                valid=False,
                status="FAILED",
                reason="PRODUCER_NOT_AUTHORIZED",
                version="v2",
                silo=silo,
                producer_id=producer,
                preflight=preflight,
            )
        try:
            expected_name = v2_filename(silo, producer)
        except ValueError:
            return SnapshotValidation(
                valid=False,
                status="FAILED",
                reason="SNAPSHOT_FILENAME_INVALID",
                version="v2",
                silo=silo,
                producer_id=producer,
                preflight=preflight,
            )
        if target.name != expected_name:
            return SnapshotValidation(
                valid=False,
                status="FAILED",
                reason="SNAPSHOT_FILENAME_MISMATCH",
                version="v2",
                silo=silo,
                producer_id=producer,
                preflight=preflight,
            )
        if header.silo != silo or header.producer_id != producer:
            return SnapshotValidation(
                valid=False,
                status="FAILED",
                reason="SNAPSHOT_FILENAME_MISMATCH",
                version="v2",
                silo=silo,
                producer_id=producer,
                preflight=preflight,
            )
        try:
            body = _read_body_bounded(
                target, max_bytes=max_bytes, max_records=max_records
            )
        except CoreError as exc:
            return SnapshotValidation(
                valid=False,
                status="FAILED",
                reason=exc.reason or "SNAPSHOT_BODY_INVALID",
                version="v2",
                silo=silo,
                producer_id=producer,
                header=header,
                body_read=True,
                preflight=preflight,
            )
        digest = hashlib.sha256(body).hexdigest()
        lines = body.split(b"\n")[:-1] if body else []
        if len(lines) != header.record_count:
            return SnapshotValidation(
                valid=False,
                status="FAILED",
                reason="SNAPSHOT_COUNT_MISMATCH",
                version="v2",
                silo=silo,
                producer_id=producer,
                header=header,
                body_read=True,
                preflight=preflight,
            )
        if digest != header.body_sha256:
            return SnapshotValidation(
                valid=False,
                status="FAILED",
                reason="SNAPSHOT_DIGEST_MISMATCH",
                version="v2",
                silo=silo,
                producer_id=producer,
                header=header,
                body_read=True,
                preflight=preflight,
            )
        records: list[Mapping[str, object]] = []
        for line in lines:
            try:
                decoded = line.decode("utf-8", errors="strict")
                record = json.loads(decoded)
            except (UnicodeDecodeError, ValueError):
                return SnapshotValidation(
                    valid=False,
                    status="FAILED",
                    reason="SNAPSHOT_RECORD_INVALID",
                    version="v2",
                    silo=silo,
                    producer_id=producer,
                    header=header,
                    body_read=True,
                    preflight=preflight,
                )
            if not isinstance(record, Mapping):
                return SnapshotValidation(
                    valid=False,
                    status="FAILED",
                    reason="SNAPSHOT_RECORD_INVALID",
                    version="v2",
                    silo=silo,
                    producer_id=producer,
                    header=header,
                    body_read=True,
                    preflight=preflight,
                )
            try:
                canonical = canonical_json_bytes(record) + b"\n"
            except ValueError:
                return SnapshotValidation(
                    valid=False,
                    status="FAILED",
                    reason="SNAPSHOT_NON_CANONICAL",
                    version="v2",
                    silo=silo,
                    producer_id=producer,
                    header=header,
                    body_read=True,
                    preflight=preflight,
                )
            if canonical != line + b"\n":
                return SnapshotValidation(
                    valid=False,
                    status="FAILED",
                    reason="SNAPSHOT_NON_CANONICAL",
                    version="v2",
                    silo=silo,
                    producer_id=producer,
                    header=header,
                    body_read=True,
                    preflight=preflight,
                )
            records.append(record)
        try:
            turns = _validate_turn_records(
                records,
                silo=silo,
                denylist=denied,
                leak_scanner=leak_scanner,
            )
        except CoreError as exc:
            return SnapshotValidation(
                valid=False,
                status="FAILED",
                reason=exc.reason or "SNAPSHOT_BODY_INVALID",
                version="v2",
                silo=silo,
                producer_id=producer,
                header=header,
                body_read=True,
                preflight=preflight,
            )
        return SnapshotValidation(
            valid=True,
            status="OK",
            version="v2",
            silo=silo,
            producer_id=producer,
            header=header,
            turns=turns,
            body_sha256=digest,
            record_count=len(turns),
            body_read=True,
            preflight=preflight,
        )

    if schema == V1_SCHEMA_VERSION:
        # V1 has no producer field.  The local adapter must supply an
        # explicitly configured compatibility producer before body access.
        header_silo = str(header_map.get("silo", ""))
        if expected_silo is not None and header_silo != expected_silo:
            return SnapshotValidation(
                valid=False,
                status="FAILED",
                reason="SNAPSHOT_SILO_MISMATCH",
                version="v1",
                silo=header_silo or None,
                producer_id=expected_producer_id,
                preflight=preflight,
            )
        try:
            expected_name = v1_filename(header_silo)
        except ValueError:
            return SnapshotValidation(
                valid=False,
                status="FAILED",
                reason="SNAPSHOT_FILENAME_INVALID",
                version="v1",
                silo=header_silo or None,
                producer_id=expected_producer_id,
                preflight=preflight,
            )
        if target.name != expected_name:
            return SnapshotValidation(
                valid=False,
                status="FAILED",
                reason="SNAPSHOT_FILENAME_MISMATCH",
                version="v1",
                silo=header_silo,
                producer_id=expected_producer_id,
                preflight=preflight,
            )
        silo = header_silo
        producer = expected_producer_id
        if producer is None or (silo, producer) not in set(legacy_v1_producers):
            return SnapshotValidation(
                valid=False,
                status="FAILED",
                reason="LEGACY_PRODUCER_NOT_MAPPED",
                version="v1",
                silo=silo or None,
                producer_id=producer,
                preflight=preflight,
            )
        if legacy_codec is None:
            return SnapshotValidation(
                valid=False,
                status="FAILED",
                reason="LEGACY_CODEC_UNAVAILABLE",
                version="v1",
                silo=silo,
                producer_id=producer,
                preflight=preflight,
            )
        try:
            raw_records = legacy_codec.verify_v1(
                target,
                header=header_map,
                max_bytes=max_bytes,
                max_records=max_records,
            )
        except CoreError as exc:
            return SnapshotValidation(
                valid=False,
                status="FAILED",
                reason=exc.reason or "SNAPSHOT_BODY_INVALID",
                version="v1",
                silo=silo,
                producer_id=producer,
                body_read=True,
                preflight=preflight,
            )
        except (OSError, ValueError, TypeError):
            return SnapshotValidation(
                valid=False,
                status="FAILED",
                reason="SNAPSHOT_BODY_INVALID",
                version="v1",
                silo=silo,
                producer_id=producer,
                body_read=True,
                preflight=preflight,
            )
        try:
            turns = _validate_turn_records(
                tuple(raw_records),
                silo=silo,
                denylist=denied,
                leak_scanner=leak_scanner,
            )
        except CoreError as exc:
            return SnapshotValidation(
                valid=False,
                status="FAILED",
                reason=exc.reason or "SNAPSHOT_BODY_INVALID",
                version="v1",
                silo=silo,
                producer_id=producer,
                body_read=True,
                preflight=preflight,
            )
        return SnapshotValidation(
            valid=True,
            status="OK",
            version="v1",
            silo=silo,
            producer_id=producer,
            turns=turns,
            body_sha256=str(header_map.get("sha256", "")) or None,
            record_count=len(turns),
            body_read=True,
            preflight=preflight,
        )

    return SnapshotValidation(
        valid=False,
        status="FAILED",
        reason="SNAPSHOT_SCHEMA_UNSUPPORTED",
        preflight=preflight,
    )


def detect_duplicate_pairs(
    paths: Iterable[str | Path],
    *,
    legacy_v1_producers: Iterable[tuple[str, str]] = (),
    require_secure: bool = True,
) -> dict[tuple[str, str], list[str]]:
    """Group bounded-header claims by ``(silo, producer_id)`` before bodies."""

    legacy = set(legacy_v1_producers)
    grouped: dict[tuple[str, str], list[str]] = {}
    for raw in paths:
        path = Path(raw)
        try:
            header, _ = read_bounded_header(path, require_secure=require_secure)
        except (CoreError, OSError):
            continue
        schema = str(header.get("schema_version", ""))
        if schema == SNAPSHOT_SCHEMA_VERSION:
            silo = str(header.get("silo", ""))
            producer = str(header.get("producer_id", ""))
        elif schema == V1_SCHEMA_VERSION:
            silo = str(header.get("silo", ""))
            matches = [producer for (ls, producer) in legacy if ls == silo]
            if len(matches) != 1:
                continue
            producer = matches[0]
        else:
            continue
        grouped.setdefault((silo, producer), []).append(str(path))
    return {
        pair: sorted(values)
        for pair, values in grouped.items()
        if len(values) > 1
    }


def _ensure_private_directory(path: Path) -> None:
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("snapshot directory must be a real directory")
        if os.name == "posix":
            if info.st_uid not in {os.getuid(), 0}:
                raise ValueError("snapshot directory has an untrusted owner")
            if stat.S_IMODE(info.st_mode) != 0o700:
                raise ValueError("snapshot directory mode must be 0700")
        return
    missing = []
    cursor = path
    while not cursor.exists() and cursor != cursor.parent:
        missing.append(cursor)
        cursor = cursor.parent
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        for directory in missing:
            os.chmod(directory, 0o700)
        info = path.lstat()
        if info.st_uid not in {os.getuid(), 0}:
            raise ValueError("snapshot directory has an untrusted owner")
        os.chmod(path, 0o700)


def write_v2_snapshot(
    turns: Sequence[Turn],
    directory: str | Path,
    *,
    silo: str,
    producer_id: str,
    previous_snapshot_id: str | None = None,
    policy_fingerprint: str | None = None,
    parser_fingerprint: str | None = None,
    snapshot_id: str | None = None,
    created_at: str | None = None,
    denylist: Iterable[tuple[str, str]] = (),
    leak_scanner: object = None,
    limits: object = None,
) -> SnapshotExport:
    """Write a new validated v2 envelope and atomically install it.

    Existing files are never edited in place: a new envelope with a new ID,
    count, digest, and ``previous_snapshot_id`` is written to a temporary
    file, fully validated, then atomically renamed.
    """

    target_dir = Path(directory)
    _ensure_private_directory(target_dir)
    ordered = tuple(
        sorted(turns, key=lambda turn: (turn.silo, turn.session_id, turn.turn_index))
    )
    denied = frozenset(denylist)
    for turn in ordered:
        if turn.silo != silo:
            raise ValueError("turn silo does not match snapshot silo")
        if (turn.silo, turn.session_id) in denied:
            raise ValueError("refusing to export a tombstoned session")
        if callable(leak_scanner) and leak_scanner(turn):
            raise ValueError("refusing to export a policy leak")
    body = b"".join(
        canonical_json_bytes(turn.to_dict()) + b"\n" for turn in ordered
    )
    max_bytes = int(getattr(limits, "max_snapshot_bytes", 256 * 1024 * 1024))
    max_records = int(getattr(limits, "max_snapshot_records", 100_000))
    if len(body) > max_bytes:
        raise ValueError("snapshot exceeds its byte limit")
    if len(ordered) > max_records:
        raise ValueError("snapshot exceeds its record limit")
    digest = hashlib.sha256(body).hexdigest()
    header = SnapshotHeader(
        envelope=SNAPSHOT_ENVELOPE,
        REDACTED,
        snapshot_id=snapshot_id or str(uuid.uuid4()),
        silo=silo,
        producer_id=producer_id,
        created_at=created_at or _now(),
        record_count=len(ordered),
        body_sha256=digest,
        hash_algorithm="sha256",
        policy_fingerprint=policy_fingerprint or hashlib.sha256(b"").hexdigest(),
        parser_fingerprint=parser_fingerprint or hashlib.sha256(b"").hexdigest(),
        previous_snapshot_id=previous_snapshot_id,
    )
    filename = v2_filename(silo, producer_id)
    target = target_dir / filename
    temporary_dir = target_dir / f".snapshot-tmp-{os.getpid()}-{os.urandom(4).hex()}"
    temporary = temporary_dir / filename
    old_bytes: bytes | None = None
    if target.exists() and not target.is_symlink():
        old_bytes = target.read_bytes()
    try:
        _ensure_private_directory(temporary_dir)
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(canonical_json_bytes(header.to_dict()) + b"\n")
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        validation = validate_snapshot(
            temporary,
            expected_silo=silo,
            expected_producer_id=producer_id,
            authorized_producers=((silo, producer_id),),
            denylist=denied,
            leak_scanner=leak_scanner,
            limits=limits,
        )
        if not validation.valid:
            raise ValueError(
                f"new snapshot failed validation: {validation.reason}"
            )
        os.replace(temporary, target)
        if os.name == "posix":
            dir_fd = os.open(target_dir, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except Exception:
        # The original remains byte-identical if the replacement never
        # passed validation.  A successful os.replace is atomic.
        if old_bytes is not None and not target.exists():
            target.write_bytes(old_bytes)
            os.chmod(target, 0o600)
        raise
    finally:
        if temporary.exists():
            temporary.unlink()
        if temporary_dir.exists():
            try:
                temporary_dir.rmdir()
            except OSError:
                pass
    return SnapshotExport(
        path=target,
        header=header,
        body_sha256=digest,
        record_count=len(ordered),
        previous_snapshot_id=previous_snapshot_id,
    )


def rewrite_snapshot_without(
    path: str | Path,
    *,
    silo: str,
    producer_id: str,
    remove_sessions: Iterable[tuple[str, str]],
    previous_snapshot_id: str | None = None,
    policy_fingerprint: str | None = None,
    parser_fingerprint: str | None = None,
    denylist: Iterable[tuple[str, str]] = (),
    leak_scanner: object = None,
    limits: object = None,
) -> SnapshotExport:
    """Rewrite a validated v2 snapshot as a new filtered envelope."""

    validation = validate_snapshot(
        path,
        expected_silo=silo,
        expected_producer_id=producer_id,
        authorized_producers=((silo, producer_id),),
        denylist=denylist,
        leak_scanner=leak_scanner,
        limits=limits,
    )
    if not validation.valid:
        raise ValueError(f"cannot rewrite invalid snapshot: {validation.reason}")
    remove = set(remove_sessions)
    kept = tuple(
        turn
        for turn in validation.turns
        if (turn.silo, turn.session_id) not in remove
    )
    previous = previous_snapshot_id or (
        validation.header.snapshot_id if validation.header else None
    )
    return write_v2_snapshot(
        kept,
        Path(path).parent,
        silo=silo,
        producer_id=producer_id,
        previous_snapshot_id=previous,
        policy_fingerprint=policy_fingerprint,
        parser_fingerprint=parser_fingerprint,
        denylist=denylist,
        leak_scanner=leak_scanner,
        limits=limits,
    )


class SnapshotStore:
    """Managed current/last-good snapshot layout for one silo."""

    def __init__(
        self,
        root: str | Path,
        *,
        silo: str,
        producer_id: str,
        authorized_producers: Iterable[tuple[str, str]] = (),
        legacy_v1_producers: Iterable[tuple[str, str]] = (),
        legacy_codec: LegacySnapshotCodec | None = None,
        limits: object = None,
        denylist: Iterable[tuple[str, str]] = (),
        leak_scanner: object = None,
        policy_fingerprint: str | None = None,
        parser_fingerprint: str | None = None,
    ) -> None:
        self.root = Path(root)
        self.silo = silo
        self.producer_id = producer_id
        self.authorized_producers = tuple(authorized_producers) or (
            (silo, producer_id),
        )
        self.legacy_v1_producers = tuple(legacy_v1_producers)
        self.legacy_codec = legacy_codec
        self.limits = limits
        self.denylist = tuple(denylist)
        self.leak_scanner = leak_scanner
        self.policy_fingerprint = policy_fingerprint
        self.parser_fingerprint = parser_fingerprint

    @property
    def current_path(self) -> Path:
        return self.root / v2_filename(self.silo, self.producer_id)

    @property
    def last_good_dir(self) -> Path:
        return self.root / "last_good"

    @property
    def last_good_path(self) -> Path:
        return self.last_good_dir / v2_filename(self.silo, self.producer_id)

    def _duplicate_pair_failure(
        self, directory: Path
    ) -> SnapshotValidation | None:
        """Reject multiple v2 current (or last-good) files for this pair.

        The bounded header scan runs before any body read.  V1 compatibility
        originals may intentionally coexist with a re-exported v2 file, so
        they are not treated as duplicate v2 envelopes.
        """

        v2_paths = []
        if directory.is_dir() and not directory.is_symlink():
            for path in sorted(directory.glob("*.jsonl")):
                try:
                    header, _ = read_bounded_header(
                        path, require_secure=False
                    )
                except (CoreError, OSError, ValueError):
                    continue
                if header.get("schema_version") == SNAPSHOT_SCHEMA_VERSION:
                    v2_paths.append(path)
        duplicates = detect_duplicate_pairs(
            v2_paths,
            legacy_v1_producers=self.legacy_v1_producers,
            require_secure=False,
        )
        if (self.silo, self.producer_id) not in duplicates:
            return None
        return SnapshotValidation(
            valid=False,
            status="FAILED",
            reason="SNAPSHOT_DUPLICATE_PAIR",
            silo=self.silo,
            producer_id=self.producer_id,
            body_read=False,
        )

    def validate_current(self) -> SnapshotValidation:
        duplicate = self._duplicate_pair_failure(self.root)
        if duplicate is not None:
            return duplicate
        return validate_snapshot(
            self.current_path,
            expected_silo=self.silo,
            expected_producer_id=self.producer_id,
            authorized_producers=self.authorized_producers,
            legacy_v1_producers=self.legacy_v1_producers,
            legacy_codec=self.legacy_codec,
            denylist=self.denylist,
            leak_scanner=self.leak_scanner,
            limits=self.limits,
        )

    def validate_last_good(self) -> SnapshotValidation:
        duplicate = self._duplicate_pair_failure(self.last_good_dir)
        if duplicate is not None:
            return duplicate
        return validate_snapshot(
            self.last_good_path,
            expected_silo=self.silo,
            expected_producer_id=self.producer_id,
            authorized_producers=self.authorized_producers,
            legacy_v1_producers=self.legacy_v1_producers,
            legacy_codec=self.legacy_codec,
            denylist=self.denylist,
            leak_scanner=self.leak_scanner,
            limits=self.limits,
        )

    def load_active(self) -> SnapshotValidation:
        """Serve current, else last-good through the identical full gate.

        A failed current never yields an empty successful history.  If both
        current and last-good fail, the result is ``FAILED`` with no turns.
        """

        current_duplicate = self._duplicate_pair_failure(self.root)
        current = (
            current_duplicate
            if current_duplicate is not None
            else self.validate_current()
        )
        if current.valid:
            return current
        last_good = self.validate_last_good()
        if last_good.valid:
            return SnapshotValidation(
                valid=True,
                status="STALE",
                reason=current.reason,
                version=last_good.version,
                silo=last_good.silo,
                producer_id=last_good.producer_id,
                header=last_good.header,
                turns=last_good.turns,
                body_sha256=last_good.body_sha256,
                record_count=last_good.record_count,
                body_read=True,
                preflight=last_good.preflight,
            )
        return SnapshotValidation(
            valid=False,
            status="FAILED",
            reason=(
                current.reason
                if current.reason == "SNAPSHOT_DUPLICATE_PAIR"
                else (last_good.reason or current.reason)
            ),
            version=last_good.version or current.version,
            silo=self.silo,
            producer_id=self.producer_id,
            preflight=last_good.preflight or current.preflight,
        )

    # Explicit alias used by callers/tests.
    load_current_or_last_good = load_active

    def export(
        self,
        turns: Sequence[Turn],
        *,
        previous_snapshot_id: str | None = None,
    ) -> SnapshotExport:
        return write_v2_snapshot(
            turns,
            self.root,
            silo=self.silo,
            producer_id=self.producer_id,
            previous_snapshot_id=previous_snapshot_id,
            policy_fingerprint=self.policy_fingerprint,
            parser_fingerprint=self.parser_fingerprint,
            denylist=self.denylist,
            leak_scanner=self.leak_scanner,
            limits=self.limits,
        )

    def install_last_good(
        self,
        turns: Sequence[Turn],
        *,
        previous_snapshot_id: str | None = None,
    ) -> SnapshotExport:
        _ensure_private_directory(self.root)
        return write_v2_snapshot(
            turns,
            self.last_good_dir,
            silo=self.silo,
            producer_id=self.producer_id,
            previous_snapshot_id=previous_snapshot_id,
            policy_fingerprint=self.policy_fingerprint,
            parser_fingerprint=self.parser_fingerprint,
            denylist=self.denylist,
            leak_scanner=self.leak_scanner,
            limits=self.limits,
        )

    def rewrite_current_without(
        self, remove_sessions: Iterable[tuple[str, str]]
    ) -> SnapshotExport:
        current = self.validate_current()
        if not current.valid:
            raise ValueError(f"current snapshot is invalid: {current.reason}")
        return rewrite_snapshot_without(
            self.current_path,
            silo=self.silo,
            producer_id=self.producer_id,
            remove_sessions=remove_sessions,
            previous_snapshot_id=(
                current.header.snapshot_id if current.header else None
            ),
            policy_fingerprint=self.policy_fingerprint,
            parser_fingerprint=self.parser_fingerprint,
            denylist=self.denylist,
            leak_scanner=self.leak_scanner,
            limits=self.limits,
        )

    def rewrite_last_good_without(
        self, remove_sessions: Iterable[tuple[str, str]]
    ) -> SnapshotExport:
        last_good = self.validate_last_good()
        if not last_good.valid:
            raise ValueError(f"last-good snapshot is invalid: {last_good.reason}")
        return rewrite_snapshot_without(
            self.last_good_path,
            silo=self.silo,
            producer_id=self.producer_id,
            remove_sessions=remove_sessions,
            previous_snapshot_id=(
                last_good.header.snapshot_id if last_good.header else None
            ),
            policy_fingerprint=self.policy_fingerprint,
            parser_fingerprint=self.parser_fingerprint,
            denylist=self.denylist,
            leak_scanner=self.leak_scanner,
            limits=self.limits,
        )

    def preflight(self) -> dict[str, object]:
        return {
            "current": preflight_snapshot(self.current_path).to_dict(),
            "last_good": preflight_snapshot(self.last_good_path).to_dict(),
        }


__all__ = [
    "DEFAULT_MAX_HEADER_BYTES",
    "EMPTY_SHA256",
    "SNAPSHOT_ENVELOPE",
    "V1_SCHEMA_VERSION",
    "LegacySnapshotCodec",
    "SnapshotExport",
    "SnapshotHeader",
    "SnapshotPreflight",
    "SnapshotStore",
    "SnapshotTransport",
    "SnapshotValidation",
    "canonical_json",
    "canonical_json_bytes",
    "detect_duplicate_pairs",
    "is_version_shaped_filename",
    "preflight_snapshot",
    "read_bounded_header",
    "rewrite_snapshot_without",
    "v1_filename",
    "v2_filename",
    "validate_snapshot",
    "write_v2_snapshot",
]