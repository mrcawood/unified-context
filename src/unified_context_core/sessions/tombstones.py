"""Durable tombstones: the session deletion/reimport barrier.

Tombstones are local, content-free records keyed by ``(silo, session_id)``.
They are applied before parsing, before snapshot/index/cache writes, and on
read/query paths.  Producer acknowledgements never remove the barrier.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
from typing import Iterable, Mapping, Protocol

from ..identity import MAX_SESSION_ID_CHARS, validate_native_id, validate_silo

TOMBSTONE_SCHEMA_VERSION = "1.0.0"
PENDING_PRODUCER = "PENDING_PRODUCER"
ACKNOWLEDGED = "ACKNOWLEDGED"
UNSUPPORTED = "UNSUPPORTED"
UNVERIFIED = "UNVERIFIED"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def reason_fingerprint(reason: str) -> str:
    """Non-reversible fingerprint for a local deletion reason."""

    if not isinstance(reason, str):
        raise ValueError("tombstone reason must be a string")
    return hashlib.sha256(reason.encode("utf-8", errors="strict")).hexdigest()


@dataclass(frozen=True)
class Tombstone:
    silo: str
    session_id: str
    deleted_at: str
    reason_fingerprint: str
    producer_status: str = PENDING_PRODUCER
    required_producers: tuple[str, ...] = ()
    acknowledged_producers: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        validate_silo(self.silo, field_name="tombstone.silo")
        validate_native_id(
            self.session_id,
            field_name="tombstone.session_id",
            max_chars=MAX_SESSION_ID_CHARS,
        )
        if not isinstance(self.deleted_at, str) or not self.deleted_at:
            raise ValueError("tombstone.deleted_at is required")
        datetime.fromisoformat(self.deleted_at)
        if (
            not isinstance(self.reason_fingerprint, str)
            or len(self.reason_fingerprint) != 64
        ):
            raise ValueError("tombstone.reason_fingerprint must be SHA-256")
        if self.producer_status not in {PENDING_PRODUCER, ACKNOWLEDGED, "NOT_REQUIRED"}:
            raise ValueError("tombstone.producer_status is invalid")
        required = tuple(sorted(set(self.required_producers)))
        acknowledged = tuple(sorted(set(self.acknowledged_producers)))
        if not set(acknowledged) <= set(required):
            raise ValueError("acknowledged producer is not required")
        object.__setattr__(self, "required_producers", required)
        object.__setattr__(self, "acknowledged_producers", acknowledged)

    @property
    def key(self) -> tuple[str, str]:
        return (self.silo, self.session_id)

    @property
    def pending_producer(self) -> bool:
        return self.producer_status == PENDING_PRODUCER

    def with_acknowledgement(self, producer_id: str) -> "Tombstone":
        if producer_id not in self.required_producers:
            raise ValueError("producer is not required for this tombstone")
        acknowledged = tuple(sorted({*self.acknowledged_producers, producer_id}))
        status = (
            ACKNOWLEDGED
            if set(acknowledged) >= set(self.required_producers)
            else PENDING_PRODUCER
        )
        return Tombstone(
            silo=self.silo,
            session_id=self.session_id,
            deleted_at=self.deleted_at,
            reason_fingerprint=self.reason_fingerprint,
            producer_status=status,
            required_producers=self.required_producers,
            acknowledged_producers=acknowledged,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "silo": self.silo,
            "session_id": self.session_id,
            "deleted_at": self.deleted_at,
            "reason_fingerprint": self.reason_fingerprint,
            "producer_status": self.producer_status,
            "required_producers": list(self.required_producers),
            "acknowledged_producers": list(self.acknowledged_producers),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> "Tombstone":
        return cls(
            silo=str(value.get("silo", "")),
            session_id=str(value.get("session_id", "")),
            deleted_at=str(value.get("deleted_at", "")),
            reason_fingerprint=str(value.get("reason_fingerprint", "")),
            producer_status=str(value.get("producer_status", PENDING_PRODUCER)),
            required_producers=tuple(
                str(item) for item in value.get("required_producers", ()) or ()
            ),
            acknowledged_producers=tuple(
                str(item)
                for item in value.get("acknowledged_producers", ()) or ()
            ),
        )


class TombstoneView(Protocol):
    """Read-only tombstone view used by ingestion/index/read paths."""

    def contains(self, silo: str, session_id: str) -> bool: ...

    def keys(self) -> tuple[tuple[str, str], ...]: ...


class TombstoneStore:
    """Atomic, owner-only durable tombstone store."""

    def __init__(
        self,
        path: str | Path | None,
        *,
        required_producers: Iterable[str] = (),
    ) -> None:
        self.path = Path(path) if path is not None else None
        self.required_producers = tuple(sorted(set(required_producers)))
        self._records: dict[tuple[str, str], Tombstone] = {}
        self._loaded = False

    # -- loading/persistence -------------------------------------------
    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if self.path is None or not self.path.exists():
            return
        info = self.path.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise ValueError("tombstone store must be a regular non-symlink file")
        if os.name == "posix":
            if info.st_uid not in {os.getuid(), 0}:
                raise ValueError("tombstone store has an untrusted owner")
            if stat.S_IMODE(info.st_mode) != 0o600:
                raise ValueError("tombstone store mode must be 0600")
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError("tombstone store is unreadable") from exc
        if not isinstance(payload, Mapping):
            raise ValueError("tombstone store must be an object")
        if payload.get("schema_version") != TOMBSTONE_SCHEMA_VERSION:
            raise ValueError("tombstone store schema is unsupported")
        records = payload.get("tombstones", [])
        if not isinstance(records, list):
            raise ValueError("tombstone store records must be an array")
        for value in records:
            if not isinstance(value, Mapping):
                raise ValueError("tombstone record must be an object")
            tombstone = Tombstone.from_dict(value)
            if tombstone.key in self._records:
                raise ValueError("duplicate tombstone key")
            self._records[tombstone.key] = tombstone

    def _persist(self) -> None:
        if self.path is None:
            return
        parent = self.path.parent
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name == "posix":
            os.chmod(parent, 0o700)
        payload = {
            "schema_version": TOMBSTONE_SCHEMA_VERSION,
            "updated_at": _now(),
            "tombstones": [
                self._records[key].to_dict() for key in sorted(self._records)
            ],
        }
        temporary = self.path.with_name(
            f".{self.path.name}.tmp-{os.getpid()}-{os.urandom(4).hex()}"
        )
        try:
            descriptor = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, sort_keys=True, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
            if os.name == "posix":
                directory_fd = os.open(parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        finally:
            if temporary.exists():
                temporary.unlink()

    # -- public API ------------------------------------------------------
    def add(
        self,
        silo: str,
        session_id: str,
        *,
        reason: str = "deleted",
        deleted_at: str | None = None,
        required_producers: Iterable[str] | None = None,
    ) -> Tombstone:
        self._load()
        required = self.required_producers if required_producers is None else tuple(
            sorted(set(required_producers))
        )
        existing = self._records.get((silo, session_id))
        # Keep the original deletion time and acknowledgements on re-delete.
        tombstone = Tombstone(
            silo=silo,
            session_id=session_id,
            deleted_at=existing.deleted_at if existing else (deleted_at or _now()),
            reason_fingerprint=(
                existing.reason_fingerprint
                if existing
                else reason_fingerprint(reason)
            ),
            producer_status=(
                existing.producer_status
                if existing
                else (PENDING_PRODUCER if required else "NOT_REQUIRED")
            ),
            required_producers=(
                existing.required_producers if existing else required
            ),
            acknowledged_producers=(
                existing.acknowledged_producers if existing else ()
            ),
        )
        self._records[tombstone.key] = tombstone
        self._persist()
        return tombstone

    def acknowledge(self, silo: str, session_id: str, producer_id: str) -> Tombstone:
        self._load()
        try:
            tombstone = self._records[(silo, session_id)]
        except KeyError:
            raise KeyError("tombstone not found") from None
        updated = tombstone.with_acknowledgement(producer_id)
        self._records[updated.key] = updated
        self._persist()
        return updated

    def contains(self, silo: str, session_id: str) -> bool:
        self._load()
        return (silo, session_id) in self._records

    def keys(self) -> tuple[tuple[str, str], ...]:
        self._load()
        return tuple(sorted(self._records))

    def get(self, silo: str, session_id: str) -> Tombstone | None:
        self._load()
        return self._records.get((silo, session_id))

    def all(self) -> tuple[Tombstone, ...]:
        self._load()
        return tuple(self._records[key] for key in sorted(self._records))

    def __iter__(self):
        return iter(self.keys())

    def __len__(self) -> int:
        self._load()
        return len(self._records)

    # -- derived-projection helpers -----------------------------------
    def allows(self, silo: str, session_id: str) -> bool:
        return not self.contains(silo, session_id)

    def filter_turns(self, turns: Iterable[object]) -> tuple[object, ...]:
        from .models import filter_session_turns

        return tuple(filter_session_turns(turns, self))  # type: ignore[arg-type]

    def filter_archive_records(
        self, records: Iterable[Mapping[str, object]]
    ) -> tuple[Mapping[str, object], ...]:
        """Filter archive-import records before projection/reimport."""

        result = []
        for record in records:
            silo = str(record.get("silo", ""))
            session_id = str(record.get("session_id", ""))
            if self.allows(silo, session_id):
                result.append(record)
        return tuple(result)


__all__ = [
    "ACKNOWLEDGED",
    "PENDING_PRODUCER",
    "TOMBSTONE_SCHEMA_VERSION",
    "UNSUPPORTED",
    "UNVERIFIED",
    "Tombstone",
    "TombstoneStore",
    "TombstoneView",
    "reason_fingerprint",
]