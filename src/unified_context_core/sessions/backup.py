"""Managed backup erasure protocol, local adapter, and operator waiver records.

No backup adapter is implied by core.  Without one, erasure is explicitly
``UNSUPPORTED/UNVERIFIED`` and is delegated to local acceptance; it is never
reported as successful deletion.

Two truthful session-enablement paths exist:

* a configured working adapter (the built-in ``local.session-backup`` adapter
  rewrites a private per-session backup mirror index and verifies absence);
* an explicit operator waiver record (``backup-erasure-waiver``) that requires
  an explicit operator decision and records ``UNSUPPORTED`` status without
  claiming erasure passed.

A documented UNSUPPORTED report alone is never treated as a passed gate.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import stat
from typing import Iterable, Mapping, Protocol

from ..identity import MAX_SESSION_ID_CHARS, validate_native_id, validate_silo
from ..report_auth import (
    ReportAuthenticationError,
    load_report_signing_key,
    verify_keyed_fingerprint,
    with_keyed_fingerprint,
)

PENDING_PRODUCER = "PENDING_PRODUCER"
ACKNOWLEDGED = "ACKNOWLEDGED"
UNSUPPORTED = "UNSUPPORTED"
UNVERIFIED = "UNVERIFIED"
AVAILABLE = "AVAILABLE"
UNAVAILABLE = "UNAVAILABLE"
FAILED = "FAILED"
DELETED = "DELETED"
READY = "READY"
INVALID = "INVALID"

LOCAL_ADAPTER = "local.session-backup"
SUPPORTED_BACKUP_ADAPTERS = frozenset({LOCAL_ADAPTER})
ERASURE_WAIVER_KIND = "backup-erasure-waiver"
ERASURE_WAIVER_SCHEMA_VERSION = "1.0.0"
WAIVE_BACKUP_ERASURE = "WAIVE_BACKUP_ERASURE"
ERASURE_WAIVER_TEXT = (
    "managed backup erasure remains UNSUPPORTED/UNVERIFIED; "
    "operator explicitly accepts residual external copies"
)
_INDEX_NAME = "backup-index.json"
_INDEX_KIND = "session-backup-index"
_INDEX_SCHEMA_VERSION = "1.0.0"


def _is_sha256(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 64:
        return False
    return all(char in "0123456789abcdef" for char in value)


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _with_probe_fingerprint(
    payload: dict[str, object], *, signing_key: bytes
) -> dict[str, object]:
    return with_keyed_fingerprint(
        payload, "probe_fingerprint", signing_key=signing_key
    )


def _resolve_signing_key(
    signing_key: bytes | None,
    key_file: str | Path | None,
) -> bytes:
    if signing_key is not None and key_file is not None:
        raise ValueError("provide signing_key or key_file, not both")
    if key_file is not None:
        return load_report_signing_key(key_file)
    if signing_key is None:
        raise ReportAuthenticationError(
            "REPORT_SIGNING_KEY_REQUIRED",
            "report signing key file is required",
        )
    if not isinstance(signing_key, (bytes, bytearray)) or not bytes(signing_key):
        raise ReportAuthenticationError(
            "REPORT_SIGNING_KEY_INVALID",
            "report signing key is invalid",
        )
    return bytes(signing_key)


@dataclass(frozen=True)
class BackupStoreResult:
    store_id: str
    status: str
    verified: bool
    residual_external_copies: bool
    detail: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "store_id": self.store_id,
            "status": self.status,
            "verified": self.verified,
            "residual_external_copies": self.residual_external_copies,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class BackupInventory:
    store_id: str
    status: str
    sessions: tuple[tuple[str, str], ...] = ()
    residual_external_copies: bool = True

    def to_dict(self) -> dict[str, object]:
        return {
            "store_id": self.store_id,
            "status": self.status,
            "sessions": [
                {"silo": silo, "session_id": session_id}
                for silo, session_id in self.sessions
            ],
            "residual_external_copies": self.residual_external_copies,
        }


class BackupStore(Protocol):
    """Adapter-supplied managed backup erasure contract."""

    def inventory(self) -> BackupInventory: ...

    def delete_or_rewrite(
        self, sessions: Iterable[tuple[str, str]]
    ) -> BackupStoreResult: ...

    def verify(self, sessions: Iterable[tuple[str, str]]) -> BackupStoreResult: ...


class UnsupportedBackupStore:
    """Default when ``sessions.backup_adapter`` is not configured."""

    store_id = "managed-backups"

    def __init__(self, detail: str = UNVERIFIED) -> None:
        self.detail = detail

    def inventory(self) -> BackupInventory:
        return BackupInventory(
            store_id=self.store_id,
            status=UNSUPPORTED,
            sessions=(),
            residual_external_copies=True,
        )

    def delete_or_rewrite(
        self, sessions: Iterable[tuple[str, str]]
    ) -> BackupStoreResult:
        return BackupStoreResult(
            store_id=self.store_id,
            status=UNSUPPORTED,
            verified=False,
            residual_external_copies=True,
            detail=self.detail,
        )

    def verify(self, sessions: Iterable[tuple[str, str]]) -> BackupStoreResult:
        return BackupStoreResult(
            store_id=self.store_id,
            status=UNVERIFIED,
            verified=False,
            residual_external_copies=True,
            detail=UNSUPPORTED,
        )


class _StoreError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _secure_stat(path: Path, *, field_name: str) -> None:
    try:
        info = path.lstat()
    except OSError:
        raise _StoreError(f"{field_name}_UNAVAILABLE") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise _StoreError(f"{field_name}_UNSAFE")
    if os.name == "posix":
        if info.st_uid not in {os.getuid(), 0}:
            raise _StoreError(f"{field_name}_UNTRUSTED_OWNER")
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise _StoreError(f"{field_name}_PERMISSIONS_UNSAFE")


def _resolve_artifact(root: Path, relative: object) -> Path:
    if not isinstance(relative, str) or not relative:
        raise _StoreError("ARTIFACT_PATH_INVALID")
    if "\\" in relative or relative.startswith("/"):
        raise _StoreError("ARTIFACT_PATH_INVALID")
    parts = PurePosixPath(relative).parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise _StoreError("ARTIFACT_PATH_INVALID")
    candidate = root.joinpath(*parts)
    current = root
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise _StoreError("ARTIFACT_PATH_UNSAFE")
    try:
        candidate.resolve(strict=False).relative_to(root.resolve(strict=True))
    except (OSError, ValueError):
        raise _StoreError("ARTIFACT_PATH_UNSAFE") from None
    return candidate


class LocalSessionBackupStore:
    """Working adapter for a private per-session backup mirror directory.

    Layout (all content-free metadata; artifacts are opaque bytes):
      * ``backup-index.json`` (mode 0600) lists ``entries`` with ``silo``,
        ``session_id``, relative ``artifact`` path and ``sha256``;
      * erasure removes the matching artifact files, rewrites the index
        atomically, and verification reloads the index to prove absence.

    This adapter erases only the mirrored session artifacts it owns.  Full
    database dump erasure remains ``UNSUPPORTED/UNVERIFIED`` and requires the
    explicit operator waiver path.
    """

    store_id = "managed-backups"

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def _validate_root(self) -> None:
        root = self.root
        try:
            info = root.lstat()
        except OSError:
            raise _StoreError("BACKUP_ROOT_UNAVAILABLE") from None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise _StoreError("BACKUP_ROOT_UNSAFE")
        if os.name == "posix":
            if info.st_uid not in {os.getuid(), 0}:
                raise _StoreError("BACKUP_ROOT_UNTRUSTED_OWNER")
            if stat.S_IMODE(info.st_mode) & 0o077:
                raise _StoreError("BACKUP_ROOT_PERMISSIONS_UNSAFE")
        try:
            root.resolve(strict=True)
        except OSError:
            raise _StoreError("BACKUP_ROOT_UNAVAILABLE") from None

    def _load_index(self) -> dict[str, object]:
        self._validate_root()
        index_path = self.root / _INDEX_NAME
        _secure_stat(index_path, field_name="BACKUP_INDEX")
        try:
            if index_path.stat().st_size > 4 * 1024 * 1024:
                raise _StoreError("BACKUP_INDEX_TOO_LARGE")
            raw = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raise _StoreError("BACKUP_INDEX_INVALID") from None
        if not isinstance(raw, Mapping):
            raise _StoreError("BACKUP_INDEX_INVALID")
        if raw.get("schema_version") != _INDEX_SCHEMA_VERSION:
            raise _StoreError("BACKUP_INDEX_UNSUPPORTED")
        if raw.get("kind") != _INDEX_KIND:
            raise _StoreError("BACKUP_INDEX_INVALID")
        store_id = raw.get("store_id", self.store_id)
        if not isinstance(store_id, str) or not store_id:
            raise _StoreError("BACKUP_INDEX_INVALID")
        entries_raw = raw.get("entries")
        if not isinstance(entries_raw, list):
            raise _StoreError("BACKUP_INDEX_INVALID")
        entries: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for item in entries_raw:
            if not isinstance(item, Mapping):
                raise _StoreError("BACKUP_INDEX_INVALID")
            if set(item) != {"silo", "session_id", "artifact", "sha256"}:
                raise _StoreError("BACKUP_INDEX_INVALID")
            silo = item.get("silo")
            session_id = item.get("session_id")
            artifact = item.get("artifact")
            digest = item.get("sha256")
            try:
                validate_silo(silo, field_name="backup.silo")
                validate_native_id(
                    session_id,
                    field_name="backup.session_id",
                    max_chars=MAX_SESSION_ID_CHARS,
                )
            except ValueError:
                raise _StoreError("BACKUP_INDEX_INVALID") from None
            if not _is_sha256(digest):
                raise _StoreError("BACKUP_INDEX_INVALID")
            _resolve_artifact(self.root, artifact)
            key = (str(silo), str(session_id))
            if key in seen:
                raise _StoreError("BACKUP_INDEX_DUPLICATE")
            seen.add(key)
            entries.append(
                {
                    "silo": str(silo),
                    "session_id": str(session_id),
                    "artifact": str(artifact),
                    "sha256": str(digest),
                }
            )
        return {"store_id": store_id, "entries": entries}

    def _write_index(self, store_id: str, entries: list[dict[str, str]]) -> None:
        payload = {
            "schema_version": _INDEX_SCHEMA_VERSION,
            "kind": _INDEX_KIND,
            "store_id": store_id,
            "entries": sorted(
                entries, key=lambda item: (item["silo"], item["session_id"])
            ),
        }
        index_path = self.root / _INDEX_NAME
        if index_path.is_symlink():
            raise _StoreError("BACKUP_INDEX_UNSAFE")
        temporary = self.root / (
            f".{_INDEX_NAME}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
        )
        try:
            with open(temporary, "x", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(payload, sort_keys=True, indent=2) + "\n"
                )
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, index_path)
        finally:
            if temporary.exists():
                temporary.unlink()

    def _validate_targets(
        self, sessions: Iterable[tuple[str, str]]
    ) -> tuple[tuple[str, str], ...]:
        targets: list[tuple[str, str]] = []
        for silo, session_id in sessions:
            validate_silo(silo, field_name="backup.silo")
            validate_native_id(
                session_id,
                field_name="backup.session_id",
                max_chars=MAX_SESSION_ID_CHARS,
            )
            targets.append((str(silo), str(session_id)))
        return tuple(dict.fromkeys(targets))

    def inventory(self) -> BackupInventory:
        try:
            loaded = self._load_index()
        except _StoreError:
            return BackupInventory(
                store_id=self.store_id,
                status=UNAVAILABLE,
                sessions=(),
                residual_external_copies=True,
            )
        entries = loaded["entries"]
        assert isinstance(entries, list)
        sessions = tuple(
            sorted((item["silo"], item["session_id"]) for item in entries)
        )
        return BackupInventory(
            store_id=str(loaded["store_id"]),
            status=AVAILABLE,
            sessions=sessions,
            residual_external_copies=False,
        )

    def delete_or_rewrite(
        self, sessions: Iterable[tuple[str, str]]
    ) -> BackupStoreResult:
        try:
            targets = set(self._validate_targets(sessions))
            loaded = self._load_index()
            entries = loaded["entries"]
            assert isinstance(entries, list)
            matched = [
                item
                for item in entries
                if (item["silo"], item["session_id"]) in targets
            ]
            for item in matched:
                artifact_path = _resolve_artifact(self.root, item["artifact"])
                if not artifact_path.exists():
                    continue
                _secure_stat(artifact_path, field_name="BACKUP_ARTIFACT")
                digest = hashlib.sha256(artifact_path.read_bytes()).hexdigest()
                if digest != item["sha256"]:
                    return BackupStoreResult(
                        store_id=str(loaded["store_id"]),
                        status=FAILED,
                        verified=False,
                        residual_external_copies=True,
                        detail="BACKUP_ARTIFACT_HASH_MISMATCH",
                    )
                artifact_path.unlink()
            remaining = [
                item
                for item in entries
                if (item["silo"], item["session_id"]) not in targets
            ]
            self._write_index(str(loaded["store_id"]), remaining)
            return BackupStoreResult(
                store_id=str(loaded["store_id"]),
                status=ACKNOWLEDGED,
                verified=True,
                residual_external_copies=False,
                detail=DELETED if matched else "NOT_PRESENT",
            )
        except _StoreError as exc:
            return BackupStoreResult(
                store_id=self.store_id,
                status=UNAVAILABLE,
                verified=False,
                residual_external_copies=True,
                detail=exc.reason,
            )
        except (OSError, ValueError):
            return BackupStoreResult(
                store_id=self.store_id,
                status=FAILED,
                verified=False,
                residual_external_copies=True,
                detail="BACKUP_ERASURE_FAILED",
            )

    def verify(self, sessions: Iterable[tuple[str, str]]) -> BackupStoreResult:
        try:
            targets = set(self._validate_targets(sessions))
            loaded = self._load_index()
            entries = loaded["entries"]
            assert isinstance(entries, list)
            residue = [
                item
                for item in entries
                if (item["silo"], item["session_id"]) in targets
            ]
            for item in entries:
                artifact_path = _resolve_artifact(self.root, item["artifact"])
                if (item["silo"], item["session_id"]) in targets:
                    if artifact_path.exists():
                        residue.append(item)
            if residue:
                return BackupStoreResult(
                    store_id=str(loaded["store_id"]),
                    status=UNVERIFIED,
                    verified=False,
                    residual_external_copies=True,
                    detail="BACKUP_RESIDUE_PRESENT",
                )
            return BackupStoreResult(
                store_id=str(loaded["store_id"]),
                status=ACKNOWLEDGED,
                verified=True,
                residual_external_copies=False,
                detail="VERIFIED",
            )
        except _StoreError as exc:
            return BackupStoreResult(
                store_id=self.store_id,
                status=UNVERIFIED,
                verified=False,
                residual_external_copies=True,
                detail=exc.reason,
            )
        except (OSError, ValueError):
            return BackupStoreResult(
                store_id=self.store_id,
                status=UNVERIFIED,
                verified=False,
                residual_external_copies=True,
                detail="BACKUP_VERIFICATION_FAILED",
            )


@dataclass(frozen=True)
class BackupErasureReport:
    inventory: BackupInventory
    deletion: BackupStoreResult
    verification: BackupStoreResult
    delegated_to_local_acceptance: bool = True

    def to_dict(self) -> dict[str, object]:
        return {
            "inventory": self.inventory.to_dict(),
            "deletion": self.deletion.to_dict(),
            "verification": self.verification.to_dict(),
            "delegated_to_local_acceptance": self.delegated_to_local_acceptance,
            "status": self.deletion.status,
            "verified": self.verification.verified,
        }


def erase_backup_sessions(
    backup_store: BackupStore | None,
    sessions: Iterable[tuple[str, str]],
) -> BackupErasureReport:
    store = backup_store or UnsupportedBackupStore()
    targets = tuple(sessions)
    inventory = store.inventory()
    deletion = store.delete_or_rewrite(targets)
    verification = store.verify(targets)
    return BackupErasureReport(
        inventory=inventory,
        deletion=deletion,
        verification=verification,
        delegated_to_local_acceptance=not bool(verification.verified),
    )


def resolve_backup_store(
    backup_adapter: str | None,
    options: Mapping[str, object] | None = None,
) -> BackupStore | None:
    """Resolve configured builtin backup adapter; fail truthfully otherwise."""

    if backup_adapter is None:
        return None
    if backup_adapter == LOCAL_ADAPTER:
        root = (options or {}).get("root")
        if not isinstance(root, str) or not root:
            return UnsupportedBackupStore(detail="ADAPTER_ROOT_UNCONFIGURED")
        return LocalSessionBackupStore(Path(root))
    return UnsupportedBackupStore(detail="UNKNOWN_BACKUP_ADAPTER")


def backup_adapter_binding(
    backup_adapter: str | None, options: Mapping[str, object] | None = None
) -> str:
    """Content-safe binding over adapter token and configured root."""

    root = (options or {}).get("root")
    payload = {
        "adapter": backup_adapter,
        "root": str(Path(root).resolve()) if isinstance(root, str) and root else None,
    }
    return _sha256_text(_canonical_json(payload))


def probe_backup_adapter(
    backup_adapter: str | None,
    options: Mapping[str, object] | None = None,
    *,
    key_file: str | Path | None = None,
) -> dict[str, object]:
    """Content-safe probe of a configured backup adapter.

    ``READY`` proves the built-in local session-backup mirror index is readable
    and its adapter methods are present.  It is not an erasure of a live
    session; actual erasure happens on session delete.
    """

    signing_key = _resolve_signing_key(None, key_file)
    base: dict[str, object] = {
        "schema_version": "1.0.0",
        "kind": "backup-adapter-probe",
        "adapter": backup_adapter,
        "input_fingerprint": backup_adapter_binding(backup_adapter, options),
        "store_id": "managed-backups",
        "delete_or_rewrite_supported": False,
        "verify_supported": False,
        "verified_capable": False,
        "content_safe": True,
        "generated_at": datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat(),
    }
    if backup_adapter is None:
        base.update(
            {
                "status": UNSUPPORTED,
                "reason": "BACKUP_ADAPTER_UNCONFIGURED",
                "erasure_status": UNSUPPORTED,
                "erasure_passed": False,
            }
        )
        return _with_probe_fingerprint(base, signing_key=signing_key)
    if backup_adapter not in SUPPORTED_BACKUP_ADAPTERS:
        base.update(
            {
                "status": UNSUPPORTED,
                "reason": "UNKNOWN_BACKUP_ADAPTER",
                "erasure_status": UNSUPPORTED,
                "erasure_passed": False,
            }
        )
        return _with_probe_fingerprint(base, signing_key=signing_key)
    root = (options or {}).get("root")
    if not isinstance(root, str) or not root:
        base.update(
            {
                "status": INVALID,
                "reason": "ADAPTER_ROOT_UNCONFIGURED",
                "erasure_status": UNSUPPORTED,
                "erasure_passed": False,
            }
        )
        return _with_probe_fingerprint(base, signing_key=signing_key)
    store = LocalSessionBackupStore(Path(root))
    try:
        loaded = store._load_index()
    except _StoreError as exc:
        base.update(
            {
                "status": INVALID,
                "reason": exc.reason,
                "erasure_status": UNSUPPORTED,
                "erasure_passed": False,
            }
        )
        return _with_probe_fingerprint(base, signing_key=signing_key)
    entries = loaded["entries"]
    assert isinstance(entries, list)
    base.update(
        {
            "status": READY,
            "reason": "ADAPTER_READY",
            "store_id": str(loaded["store_id"]),
            "session_count": len(entries),
            "delete_or_rewrite_supported": True,
            "verify_supported": True,
            "verified_capable": True,
            "erasure_status": "ADAPTER_READY",
            "erasure_passed": False,
        }
    )
    return _with_probe_fingerprint(base, signing_key=signing_key)


def _validate_operator(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise ValueError("operator is required")
    text = value.strip()
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ValueError("operator contains control characters")
    return text


def _validate_scope(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("scope must be a non-empty token")
    if len(value) > 64 or any(
        not (char.isalnum() or char in "._-") for char in value
    ):
        raise ValueError("scope must be a token")
    return value


def record_backup_erasure_waiver(
    output_path: str | Path,
    *,
    operator: str,
    decision: str,
    note: str = "",
    scope: str = "managed-backups",
    recorded_at: str | None = None,
    acknowledge_unsupported: bool = False,
    key_file: str | Path | None = None,
) -> dict[str, object]:
    """Persist an explicit operator waiver for unsupported backup erasure.

    Recording this artifact records an operator decision and the residual
    external-copy risk.  It never sets ``erasure_passed`` and never claims the
    erasure succeeded or the gate was verified.
    """

    signing_key = _resolve_signing_key(None, key_file)
    if decision != WAIVE_BACKUP_ERASURE:
        raise ValueError(
            "decision must be WAIVE_BACKUP_ERASURE"
        )
    operator_value = _validate_operator(operator)
    scope_value = _validate_scope(scope)
    if not isinstance(note, str) or len(note) > 512:
        raise ValueError("note must be a bounded string")
    if not isinstance(acknowledge_unsupported, bool) or not acknowledge_unsupported:
        raise ValueError("backup erasure unsupported acknowledgement is required")
    stamp = recorded_at or datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    try:
        parsed = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        raise ValueError("recorded_at must be an ISO timestamp") from None
    if parsed.tzinfo is None:
        raise ValueError("recorded_at must include a timezone")
    artifact: dict[str, object] = {
        "schema_version": ERASURE_WAIVER_SCHEMA_VERSION,
        "kind": ERASURE_WAIVER_KIND,
        "decision": WAIVE_BACKUP_ERASURE,
        "operator": operator_value,
        "recorded_at": parsed.astimezone(timezone.utc).replace(microsecond=0).isoformat(),
        "scope": scope_value,
        "erasure_status": UNSUPPORTED,
        "erasure_passed": False,
        "erasure_verified": False,
        "waiver_recorded": True,
        "residual_external_copies": True,
        "acknowledgement": ERASURE_WAIVER_TEXT,
        "note": note,
        "content_safe": True,
    }
    artifact["waiver_fingerprint"] = with_keyed_fingerprint(
        artifact, "waiver_fingerprint", signing_key=signing_key
    )["waiver_fingerprint"]
    target = Path(output_path)
    if target.is_symlink():
        raise ValueError("waiver output must not be a symlink")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        with open(temporary, "x", encoding="utf-8") as handle:
            handle.write(json.dumps(artifact, sort_keys=True, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            temporary.unlink()
    return artifact


def validate_backup_erasure_waiver(
    payload: object,
    *,
    signing_key: bytes | None = None,
    key_file: str | Path | None = None,
) -> dict[str, object]:
    """Validate an operator waiver record and its keyed authentication."""

    resolved_key = _resolve_signing_key(signing_key, key_file)
    if not isinstance(payload, Mapping):
        raise ValueError("backup erasure waiver must be an object")
    if payload.get("schema_version") != ERASURE_WAIVER_SCHEMA_VERSION:
        raise ValueError("backup erasure waiver schema is unsupported")
    if payload.get("kind") != ERASURE_WAIVER_KIND:
        raise ValueError("document is not a backup erasure waiver")
    if payload.get("decision") != WAIVE_BACKUP_ERASURE:
        raise ValueError("backup erasure waiver decision is invalid")
    _validate_operator(payload.get("operator"))
    _validate_scope(payload.get("scope", "managed-backups"))
    recorded_at = payload.get("recorded_at")
    try:
        parsed = datetime.fromisoformat(str(recorded_at))
    except (TypeError, ValueError):
        raise ValueError("backup erasure waiver recorded_at is invalid") from None
    if parsed.tzinfo is None:
        raise ValueError("backup erasure waiver recorded_at must include timezone")
    if payload.get("erasure_status") != UNSUPPORTED:
        raise ValueError("backup erasure waiver status must remain UNSUPPORTED")
    if payload.get("erasure_passed") is not False:
        raise ValueError("backup erasure waiver must not claim erasure passed")
    if payload.get("erasure_verified") is not False:
        raise ValueError("backup erasure waiver must not claim erasure verified")
    if payload.get("waiver_recorded") is not True:
        raise ValueError("backup erasure waiver must record the waiver")
    if payload.get("residual_external_copies") is not True:
        raise ValueError("backup erasure waiver must record residual copies")
    if payload.get("content_safe") is not True:
        raise ValueError("backup erasure waiver must be content-safe")
    supplied = payload.get("waiver_fingerprint")
    if not verify_keyed_fingerprint(
        payload, "waiver_fingerprint", signing_key=resolved_key
    ):
        raise ValueError("backup erasure waiver fingerprint does not match")
    assert isinstance(supplied, str)
    return {
        "valid": True,
        "operator": str(payload.get("operator")),
        "recorded_at": parsed.astimezone(timezone.utc)
        .replace(microsecond=0)
        .isoformat(),
        "scope": str(payload.get("scope", "managed-backups")),
        "decision": WAIVE_BACKUP_ERASURE,
        "erasure_status": UNSUPPORTED,
        "erasure_passed": False,
        "erasure_verified": False,
        "waiver_recorded": True,
        "waiver_fingerprint": supplied,
        "content_safe": True,
    }


def load_backup_erasure_waiver(
    path: str | Path,
    *,
    signing_key: bytes | None = None,
    key_file: str | Path | None = None,
) -> dict[str, object]:
    target = Path(path)
    try:
        info = target.lstat()
    except OSError:
        raise ValueError("backup erasure waiver is unavailable") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError("backup erasure waiver must be a regular file")
    if info.st_size > 1024 * 1024:
        raise ValueError("backup erasure waiver is too large")
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("backup erasure waiver is not valid JSON") from None
    return validate_backup_erasure_waiver(
        payload, signing_key=signing_key, key_file=key_file
    )


__all__ = [
    "ACKNOWLEDGED",
    "AVAILABLE",
    "DELETED",
    "ERASURE_WAIVER_KIND",
    "ERASURE_WAIVER_SCHEMA_VERSION",
    "FAILED",
    "INVALID",
    "LOCAL_ADAPTER",
    "PENDING_PRODUCER",
    "READY",
    "SUPPORTED_BACKUP_ADAPTERS",
    "UNAVAILABLE",
    "UNSUPPORTED",
    "UNVERIFIED",
    "WAIVE_BACKUP_ERASURE",
    "BackupErasureReport",
    "BackupInventory",
    "BackupStore",
    "BackupStoreResult",
    "LocalSessionBackupStore",
    "UnsupportedBackupStore",
    "backup_adapter_binding",
    "erase_backup_sessions",
    "load_backup_erasure_waiver",
    "probe_backup_adapter",
    "record_backup_erasure_waiver",
    "resolve_backup_store",
    "validate_backup_erasure_waiver",
]
