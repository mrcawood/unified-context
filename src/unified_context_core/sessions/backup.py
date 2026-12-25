"""Managed backup erasure protocol.

No backup adapter is implied by core.  Without one, erasure is explicitly
``UNSUPPORTED/UNVERIFIED`` and is delegated to local acceptance; it is never
reported as successful deletion.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Protocol

PENDING_PRODUCER = "PENDING_PRODUCER"
ACKNOWLEDGED = "ACKNOWLEDGED"
UNSUPPORTED = "UNSUPPORTED"
UNVERIFIED = "UNVERIFIED"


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
            detail=UNVERIFIED,
        )

    def verify(self, sessions: Iterable[tuple[str, str]]) -> BackupStoreResult:
        return BackupStoreResult(
            store_id=self.store_id,
            status=UNVERIFIED,
            verified=False,
            residual_external_copies=True,
            detail=UNSUPPORTED,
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


__all__ = [
    "ACKNOWLEDGED",
    "PENDING_PRODUCER",
    "UNSUPPORTED",
    "UNVERIFIED",
    "BackupErasureReport",
    "BackupInventory",
    "BackupStore",
    "BackupStoreResult",
    "UnsupportedBackupStore",
    "erase_backup_sessions",
]