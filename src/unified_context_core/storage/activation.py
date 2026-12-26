"""SQLite generation activation, rollback, and crash recovery.

Activation is explicit and atomic: integrity/security validation and the
shared prune gate run *before* a same-filesystem temporary symlink is renamed
over ``CONTEXT_DB``.  ``current.json`` is metadata only; SQLite clients open
the symlink target directly.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from typing import Iterator, Mapping
from urllib.parse import quote

from ..errors import CoreError, ErrorCode
from ..models import PruneOutcome, PrunePlan
from .base import ActivationResult
from .build_planner import (
    operational_coverage,
    required_coverage,
    transition_plan,
)
from .receipts import evaluate_prune_gate, prune_blocked_error
from .sqlite import (
    DB_FILENAME,
    MANIFEST_FILENAME,
    SQLiteIndexAdmin,
    SQLiteIndexReader,
    _ensure_private_dir,
    _fsync_directory,
    _json,
    _secure_file,
    file_sha256,
)

_BUILD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
PRUNE_HISTORY_SCHEMA_VERSION = "1.0.0"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_json(path: Path, payload: object, *, mode: int = 0o600) -> None:
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}-{os.urandom(4).hex()}")
    temporary.write_text(
        json.dumps(payload, sort_keys=True, indent=2, allow_nan=False) + "\n"
    )
    _secure_file(temporary)
    os.replace(temporary, path)
    _fsync_directory(path.parent)


def _read_json(path: Path) -> dict[str, object] | None:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def load_prune_history(path: str | Path) -> dict[str, object] | None:
    """Parse a durable first-prune record; invalid history fails closed."""

    target = Path(path)
    try:
        text = target.read_text()
    except (OSError, UnicodeDecodeError):
        return None
    if not text.strip():
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("schema_version") != PRUNE_HISTORY_SCHEMA_VERSION:
        return None
    if payload.get("first_prune_authorized") is not True:
        return None
    authorized_at = payload.get("authorized_at")
    if not isinstance(authorized_at, str) or not authorized_at.strip():
        return None
    try:
        parsed = datetime.fromisoformat(authorized_at)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return payload


def first_prune_required(path: str | Path) -> bool:
    return load_prune_history(path) is None


def write_prune_history(path: str | Path, payload: Mapping[str, object]) -> None:
    """Atomically persist first-prune history (temp + fsync + rename)."""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    record = {
        "schema_version": PRUNE_HISTORY_SCHEMA_VERSION,
        **dict(payload),
    }
    temporary = target.with_name(
        f".{target.name}.tmp-{os.getpid()}-{os.urandom(4).hex()}"
    )
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            handle.write(
                json.dumps(record, sort_keys=True, indent=2, allow_nan=False) + "\n"
            )
            handle.flush()
            os.fsync(handle.fileno())
        _secure_file(temporary)
        os.replace(temporary, target)
        _fsync_directory(target.parent)
    finally:
        if temporary.exists():
            temporary.unlink()


def _legacy_documents(path: Path, silo: str) -> tuple[object, ...]:
    """Enumerate a legacy v1/v2 DB read-only using the migration mapping."""

    from .migrations import _read_legacy

    label = "legacy-v1"
    connection = sqlite3.connect(
        f"file:{quote(path.resolve().as_posix(), safe='/')}?mode=ro", uri=True
    )
    try:
        try:
            row = connection.execute(
                "SELECT value FROM index_meta WHERE key='schema_version'"
            ).fetchone()
        except sqlite3.DatabaseError:
            row = None
        if row is not None and str(row[0]).startswith("2"):
            label = "legacy-v2"
    finally:
        connection.close()
    documents, _turns, _states, _conflicts, _report = _read_legacy(
        path,
        label=label,
        silo=silo,
        observed_at=_now(),
        alias_map=None,
    )
    return tuple(documents)


def _copy_file(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    shutil.copyfile(source, destination)
    _secure_file(destination)
    _fsync_directory(destination.parent)


class SQLiteActivation:
    """SQLite-specific generation activation and rollback."""

    def __init__(
        self,
        config: object,
        work_dir: str | Path,
        *,
        policy: object = None,
        clock: object = None,
    ) -> None:
        self.config = config
        self.work_dir = Path(work_dir)
        self.policy = policy
        self.clock = clock
        self.generations_dir = self.work_dir / "generations"
        self.legacy_dir = self.work_dir / "legacy"
        self.lock_path = self.work_dir / ".activate.lock"
        self.journal_path = self.work_dir / ".activation-recovery.json"
        self.state_path = self.work_dir / "activation-state.json"
        self.prune_history_path = self.work_dir / "prune-history.json"
        index_path = getattr(getattr(config, "index", None), "path", None)
        self.context_db = Path(index_path) if index_path is not None else (
            self.work_dir / DB_FILENAME
        )

    # -- public API ------------------------------------------------------
    def activate(
        self,
        build_id: str,
        *,
        restore_receipt: str | Path | None = None,
        authorize_first_prune: bool = False,
    ) -> ActivationResult:
        with self._locked():
            self.recover()
            self._validate_context_location()
            target = self._target_generation(build_id)
            validation = self._admin().validate(target)
            if not validation.valid:
                raise CoreError(
                    ErrorCode.INDEX_CORRUPT,
                    "target generation failed validation",
                    field_name="build_id",
                    reason="TARGET_VALIDATION_FAILED",
                )
            target_metadata = self._metadata(target)
            target_documents = self._documents(target)
            active = self._active_state()
            if active is not None and active.get("kind") == "unknown-symlink":
                raise CoreError(
                    ErrorCode.INDEX_CORRUPT,
                    "active generation metadata is unreadable",
                    field_name="build_id",
                    reason="ACTIVE_INDEX_UNREADABLE",
                )
            if active is not None and active.get("build_id") == build_id:
                raise CoreError(
                    ErrorCode.INVALID_ARGUMENT,
                    "build is already active",
                    field_name="build_id",
                    reason="BUILD_ALREADY_ACTIVE",
                )
            self._require_publishable(target_metadata)
            transition, already_pruned = self._transition(
                active, target_metadata, target_documents
            )
            outcome = target_metadata.prune_plan.outcome
            if already_pruned:
                outcome = target_metadata.prune_plan.outcome
            elif transition is not None:
                source_complete = self._source_complete(target_metadata)
                outcome = evaluate_prune_gate(
                    transition,
                    receipt_path=restore_receipt,
                    restore_receipts_dir=getattr(
                        self.config, "restore_receipts_dir", None
                    ),
                    restore_receipt_key_file=getattr(
                        self.config, "restore_receipt_key_file", None
                    ),
                    authorize_first_prune=authorize_first_prune,
                    now=self._now(),
                    source_complete=source_complete,
                )
                if outcome.status not in {"READY", "NOT_REQUESTED"}:
                    raise prune_blocked_error(outcome)
            else:
                outcome = PruneOutcome("NOT_REQUESTED")
            previous_build_id, previous_target = self._install(
                target, target_metadata, build_id, active
            )
            status = (
                "PRUNED"
                if target_metadata.prune_plan.outcome.status == "PRUNED"
                else "ACTIVATED"
            )
            self._write_current(
                build_id=build_id,
                target=target,
                previous_build_id=previous_build_id,
                previous_target=previous_target,
                prune_outcome=outcome,
            )
            self._write_activation_manifest(
                build_id=build_id,
                target=target,
                previous_build_id=previous_build_id,
                metadata=target_metadata,
                outcome=outcome,
                status=status,
            )
            if (
                transition is not None
                and not already_pruned
                and outcome.status == "READY"
                and (transition.absence_candidates or transition.explicit_deletions)
            ):
                self._record_prune_history(build_id, outcome, transition)
            return ActivationResult(
                status=status,
                build_id=build_id,
                previous_build_id=previous_build_id,
                context_db=str(self.context_db),
                target=str(target),
                current_json=str(self.context_db.parent / "current.json"),
                prune_outcome=outcome,
                db_sha256=file_sha256(target),
                warnings=tuple(getattr(target_metadata, "warnings", ())),
            )

    def rollback(
        self,
        build_id: str,
        *,
        restore_receipt: str | Path | None = None,
        authorize_first_prune: bool = False,
    ) -> ActivationResult:
        with self._locked():
            self.recover()
            self._validate_context_location()
            active = self._active_state()
            if build_id.startswith("legacy-") and (
                self.legacy_dir / build_id / "legacy.json"
            ).is_file():
                if active is None or active.get("kind") != "v3":
                    raise CoreError(
                        ErrorCode.INDEX_UNAVAILABLE,
                        "rollback requires an active v3 generation",
                        field_name="build_id",
                        reason="ACTIVE_INDEX_UNAVAILABLE",
                    )
                return self._rollback_legacy(
                    build_id,
                    active=active,
                    restore_receipt=restore_receipt,
                    authorize_first_prune=authorize_first_prune,
                )
            target = self._target_generation(build_id)
            validation = self._admin().validate(target)
            if not validation.valid:
                raise CoreError(
                    ErrorCode.INDEX_CORRUPT,
                    "rollback target failed validation",
                    field_name="build_id",
                    reason="TARGET_VALIDATION_FAILED",
                )
            target_metadata = self._metadata(target)
            target_documents = self._documents(target)
            if active is None or active.get("kind") != "v3":
                raise CoreError(
                    ErrorCode.INDEX_UNAVAILABLE,
                    "rollback requires an active v3 generation",
                    field_name="build_id",
                    reason="ACTIVE_INDEX_UNAVAILABLE",
                )
            if active.get("build_id") == build_id:
                raise CoreError(
                    ErrorCode.INVALID_ARGUMENT,
                    "build is already active",
                    field_name="build_id",
                    reason="BUILD_ALREADY_ACTIVE",
                )
            self._require_publishable(target_metadata)
            transition, already_pruned = self._transition(
                active, target_metadata, target_documents
            )
            outcome = target_metadata.prune_plan.outcome
            if already_pruned:
                outcome = target_metadata.prune_plan.outcome
            elif transition is not None:
                outcome = evaluate_prune_gate(
                    transition,
                    receipt_path=restore_receipt,
                    restore_receipts_dir=getattr(
                        self.config, "restore_receipts_dir", None
                    ),
                    restore_receipt_key_file=getattr(
                        self.config, "restore_receipt_key_file", None
                    ),
                    authorize_first_prune=authorize_first_prune,
                    now=self._now(),
                    source_complete=self._source_complete(target_metadata),
                )
                if outcome.status not in {"READY", "NOT_REQUESTED"}:
                    raise prune_blocked_error(outcome)
            previous_build_id, previous_target = self._install(
                target, target_metadata, build_id, active
            )
            self._write_current(
                build_id=build_id,
                target=target,
                previous_build_id=previous_build_id,
                previous_target=previous_target,
                prune_outcome=outcome,
            )
            self._write_activation_manifest(
                build_id=build_id,
                target=target,
                previous_build_id=previous_build_id,
                metadata=target_metadata,
                outcome=outcome,
                status="ROLLED_BACK",
            )
            if (
                transition is not None
                and outcome.status == "READY"
                and (transition.absence_candidates or transition.explicit_deletions)
            ):
                self._record_prune_history(build_id, outcome, transition)
            return ActivationResult(
                status="ROLLED_BACK",
                build_id=build_id,
                previous_build_id=previous_build_id,
                context_db=str(self.context_db),
                target=str(target),
                current_json=str(self.context_db.parent / "current.json"),
                prune_outcome=outcome,
                db_sha256=file_sha256(target),
                warnings=tuple(getattr(target_metadata, "warnings", ())),
            )

    def recover(self) -> bool:
        """Restore a consistent pointer after an interrupted transition."""

        journal = _read_json(self.journal_path)
        if journal is None:
            return False
        original = Path(str(journal.get("original_context", self.context_db)))
        legacy_path_value = journal.get("legacy_path")
        legacy_path = Path(str(legacy_path_value)) if legacy_path_value else None
        previous_target = journal.get("previous_target")
        phase = str(journal.get("phase", "prepared"))
        try:
            if (
                phase == "prepared"
                and original.exists()
                and not original.is_symlink()
            ):
                return True
            if original.is_symlink() or not original.exists():
                if legacy_path is not None and legacy_path.is_file():
                    if original.is_symlink() or original.exists():
                        original.unlink()
                    _copy_file(legacy_path, original)
                elif isinstance(previous_target, str) and previous_target:
                    self._install_symlink(Path(previous_target), original)
                else:
                    if original.is_symlink():
                        original.unlink()
            # A regular original already in place means the move never
            # happened or was already restored; leave those bytes untouched.
            _fsync_directory(original.parent)
        finally:
            try:
                self.journal_path.unlink()
            except FileNotFoundError:
                pass
            _fsync_directory(self.work_dir)
        return True

    # -- internals -------------------------------------------------------
    def _now(self) -> str:
        return self.clock.now().isoformat() if self.clock is not None else _now()

    def _admin(self) -> SQLiteIndexAdmin:
        return SQLiteIndexAdmin(policy=self.policy)

    def _metadata(self, target: Path):
        reader = SQLiteIndexReader(target, policy=self.policy)
        try:
            return reader.metadata()
        finally:
            reader.close()

    def _documents(self, target: Path):
        reader = SQLiteIndexReader(target, policy=self.policy)
        try:
            return reader.all_documents()
        finally:
            reader.close()

    def _source_complete(self, metadata: object) -> bool:
        states = getattr(metadata, "source_states", ())
        for state in states:
            if getattr(state, "status", "") == "DISABLED":
                continue
            completeness = getattr(state, "completeness", None)
            if completeness is None:
                return False
            if not completeness.complete or completeness.coverage != "full":
                return False
            if getattr(state, "status", "") == "FAILED":
                return False
        return True

    def _require_publishable(self, metadata: object) -> None:
        if not bool(getattr(metadata, "publishable", False)):
            raise CoreError(
                ErrorCode.SOURCE_UNAVAILABLE,
                "a required source is incomplete; publication is blocked",
                field_name="sources",
                reason="REQUIRED_SOURCE_INCOMPLETE",
            )
        requirements = dict(getattr(metadata, "source_requirements", {}))
        completeness_by_source = dict(
            getattr(metadata, "source_completeness", {})
        )
        warnings = tuple(getattr(metadata, "warnings", ()))
        degraded = bool(getattr(metadata, "degraded", False))
        for state in getattr(metadata, "source_states", ()):
            source_id = getattr(state, "source_instance", "")
            if getattr(state, "status", "") == "DISABLED":
                continue
            required = bool(requirements.get(source_id, True))
            completeness = completeness_by_source.get(source_id)
            if completeness is None:
                completeness = getattr(state, "completeness", None)
            complete = bool(
                completeness is not None
                and completeness.complete
                and completeness.coverage == "full"
            )
            if required and not complete:
                raise CoreError(
                    ErrorCode.SOURCE_UNAVAILABLE,
                    "a required source is incomplete; publication is blocked",
                    field_name="sources",
                    reason="REQUIRED_SOURCE_INCOMPLETE",
                )
            if not required and not complete:
                if not degraded or "OPTIONAL_SOURCE_INCOMPLETE" not in warnings:
                    raise CoreError(
                        ErrorCode.SOURCE_UNAVAILABLE,
                        "an optional source is incomplete without DEGRADED warnings",
                        field_name="sources",
                        reason="OPTIONAL_SOURCE_INCOMPLETE",
                    )
            if required and getattr(state, "status", "") == "FAILED":
                raise CoreError(
                    ErrorCode.SOURCE_UNAVAILABLE,
                    "a required source is incomplete; publication is blocked",
                    field_name="sources",
                    reason="REQUIRED_SOURCE_INCOMPLETE",
                )
        outcome = getattr(metadata, "prune_plan", None)
        outcome = getattr(outcome, "outcome", None)
        if isinstance(outcome, PruneOutcome) and outcome.status.startswith("BLOCKED_"):
            raise prune_blocked_error(outcome)

    def _first_prune_required(self) -> bool:
        return first_prune_required(self.prune_history_path)

    def _transition(
        self,
        active: Mapping[str, object] | None,
        target_metadata: object,
        target_documents: tuple[object, ...],
    ) -> tuple[PrunePlan | None, bool]:
        if active is None:
            return None, False
        kind = active.get("kind")
        if kind not in {"v3", "legacy"}:
            return None, False
        target_plan = getattr(target_metadata, "prune_plan")
        target_build_id = str(getattr(target_metadata, "index_build_id"))
        active_documents = active["documents"]
        active_build_id = (
            str(active.get("build_id")) if active.get("build_id") else None
        )
        source_modes = dict(getattr(target_metadata, "build_modes", {}))
        stores, realms = operational_coverage(
            self.config,
            self.work_dir,
            active_build_id=active_build_id,
            target_build_id=target_build_id,
        )
        stores = tuple(
            dict.fromkeys(
                (*stores, *tuple(getattr(target_plan, "required_store_ids", ())))
            )
        )
        realms = tuple(
            dict.fromkeys(
                (*realms, *tuple(getattr(target_plan, "required_realm_ids", ())))
            )
        )
        if kind == "v3" and target_plan.outcome.status == "PRUNED":
            expected = set(target_plan.absence_candidate_uris) | set(
                target_plan.explicit_deletion_uris
            )
            actual = {
                document.uri for document in active_documents  # type: ignore[union-attr]
            } - {document.uri for document in target_documents}  # type: ignore[union-attr]
            if actual == expected:
                return None, True
            # A pruned generation that drops anything beyond its recorded
            # applied set is not trusted; re-gate the extra removals.
        plan = transition_plan(
            active_documents,  # type: ignore[arg-type]
            target_documents,  # type: ignore[arg-type]
            source_modes=source_modes,
            build_id=target_build_id,
            required_store_ids=stores,
            required_realm_ids=realms,
            first_prune_required=self._first_prune_required(),
        )
        return plan, False

    def _transition_to_legacy(
        self,
        active: Mapping[str, object],
        target_documents: tuple[object, ...],
        legacy_id: str,
    ) -> PrunePlan:
        metadata = active.get("metadata")
        source_modes = (
            dict(getattr(metadata, "build_modes", {}))
            if metadata is not None
            else {}
        )
        active_build_id = (
            str(active.get("build_id")) if active.get("build_id") else None
        )
        stores, realms = operational_coverage(
            self.config,
            self.work_dir,
            active_build_id=active_build_id,
        )
        return transition_plan(
            active["documents"],  # type: ignore[arg-type]
            target_documents,
            source_modes=source_modes,
            build_id=legacy_id,
            required_store_ids=stores,
            required_realm_ids=realms,
            first_prune_required=self._first_prune_required(),
        )

    def _validate_context_location(self) -> None:
        base = self.work_dir.resolve()
        parent = self.context_db.parent
        if parent.is_symlink():
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "CONTEXT_DB parent must not be a symlink",
                field_name="index.path",
                reason="CONTEXT_DB_UNSAFE",
            )
        try:
            parent.resolve().relative_to(base)
        except ValueError:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "CONTEXT_DB must be beneath the configured work directory",
                field_name="index.path",
                reason="CONTEXT_DB_OUTSIDE_WORK_DIR",
            ) from None
        if self.context_db.is_symlink():
            target = self.context_db.resolve()
            try:
                target.relative_to(self.generations_dir.resolve())
            except ValueError:
                raise CoreError(
                    ErrorCode.POLICY_VIOLATION,
                    "CONTEXT_DB symlink target is outside the generation area",
                    field_name="index.path",
                    reason="CONTEXT_DB_UNSAFE",
                ) from None
        elif self.context_db.exists() and not self.context_db.is_file():
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "CONTEXT_DB must be a regular file or generation symlink",
                field_name="index.path",
                reason="CONTEXT_DB_UNSAFE",
            )

    @contextmanager
    def _locked(self) -> Iterator[None]:
        _ensure_private_dir(self.work_dir)
        _ensure_private_dir(self.generations_dir)
        _ensure_private_dir(self.legacy_dir)
        descriptor = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)

    def _target_generation(self, build_id: str) -> Path:
        if not _BUILD_ID_RE.fullmatch(build_id):
            raise CoreError(
                ErrorCode.INVALID_ARGUMENT,
                "build ID is invalid",
                field_name="build_id",
                reason="BUILD_ID_INVALID",
            )
        target = (self.generations_dir / build_id / DB_FILENAME).resolve()
        try:
            target.relative_to(self.generations_dir.resolve())
        except ValueError:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "generation target escapes the generation area",
                field_name="build_id",
                reason="GENERATION_PATH_UNSAFE",
            ) from None
        if not target.is_file():
            raise CoreError(
                ErrorCode.NOT_FOUND,
                "requested generation does not exist",
                field_name="build_id",
                reason="GENERATION_NOT_FOUND",
            )
        return target

    def _active_state(self) -> dict[str, object] | None:
        if not self.context_db.is_symlink():
            if self.context_db.is_file():
                digest = file_sha256(self.context_db)
                documents = _legacy_documents(
                    self.context_db,
                    str(getattr(self.config, "silo", "legacy")),
                )
                return {
                    "kind": "legacy",
                    "build_id": f"legacy-{digest}",
                    "sha256": digest,
                    "path": self.context_db,
                    "documents": documents,
                }
            return None
        target = self.context_db.resolve()
        try:
            reader = SQLiteIndexReader(target, policy=self.policy)
            try:
                metadata = reader.metadata()
                documents = reader.all_documents()
            finally:
                reader.close()
        except (CoreError, ValueError, TypeError, KeyError, sqlite3.DatabaseError):
            return {
                "kind": "unknown-symlink",
                "build_id": None,
                "target": target,
            }
        return {
            "kind": "v3",
            "build_id": metadata.index_build_id,
            "metadata": metadata,
            "documents": documents,
            "target": target,
        }

    def _install(
        self,
        target: Path,
        metadata: object,
        build_id: str,
        active: Mapping[str, object] | None,
    ) -> tuple[str | None, str | None]:
        previous_build_id: str | None = None
        previous_target: str | None = None
        if active is not None:
            previous_build_id = (
                str(active.get("build_id")) if active.get("build_id") else None
            )
            if active.get("kind") == "v3":
                previous_target = str(active.get("target"))
        if self.context_db.is_symlink() or self.context_db.exists():
            if self.context_db.is_symlink():
                current_target = self.context_db.resolve()
                try:
                    current_target.relative_to(self.generations_dir.resolve())
                except ValueError:
                    raise CoreError(
                        ErrorCode.POLICY_VIOLATION,
                        "CONTEXT_DB symlink target is not a generation",
                        field_name="index.path",
                        reason="CONTEXT_DB_UNSAFE",
                    ) from None
            else:
                prospective_legacy_id = f"legacy-{file_sha256(self.context_db)}"
                prospective_legacy_path = (
                    self.legacy_dir / prospective_legacy_id / DB_FILENAME
                )
                # Journal before the move: an interrupted regular-file
                # migration must be recoverable even if the process dies
                # between the rename and the post-move journal update.
                self._write_journal(
                    phase="prepared",
                    build_id=build_id,
                    previous_build_id=prospective_legacy_id,
                    previous_target=None,
                    legacy_path=str(prospective_legacy_path),
                )
                legacy_id = self._move_legacy_aside()
                previous_build_id = legacy_id
        self._write_journal(
            phase="legacy-moved",
            build_id=build_id,
            previous_build_id=previous_build_id,
            previous_target=previous_target,
            legacy_path=(
                str(self.legacy_dir / previous_build_id / DB_FILENAME)
                if previous_build_id and previous_build_id.startswith("legacy-")
                else None
            ),
        )
        self._install_symlink(target, self.context_db)
        self._write_journal(
            phase="symlink-installed",
            build_id=build_id,
            previous_build_id=previous_build_id,
            previous_target=previous_target,
            legacy_path=(
                str(self.legacy_dir / previous_build_id / DB_FILENAME)
                if previous_build_id and previous_build_id.startswith("legacy-")
                else None
            ),
        )
        try:
            self.journal_path.unlink()
        except FileNotFoundError:
            pass
        _fsync_directory(self.work_dir)
        state = {
            "active_build_id": build_id,
            "previous_build_id": previous_build_id,
            "previous_target": previous_target,
            "updated_at": self._now(),
        }
        _atomic_write_json(self.state_path, state)
        return previous_build_id, previous_target

    def _move_legacy_aside(self) -> str:
        digest = file_sha256(self.context_db)
        legacy_id = f"legacy-{digest}"
        destination_dir = self.legacy_dir / legacy_id
        _ensure_private_dir(destination_dir)
        destination = destination_dir / DB_FILENAME
        if not destination.exists():
            try:
                os.replace(self.context_db, destination)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                _copy_file(self.context_db, destination)
                self.context_db.unlink()
        else:
            self.context_db.unlink()
        _fsync_directory(destination_dir)
        config_payload = {}
        to_dict = getattr(self.config, "to_dict", None)
        if callable(to_dict):
            config_payload = to_dict()
        legacy_info = {
            "legacy_build_id": legacy_id,
            "sha256": digest,
            "database": DB_FILENAME,
            "original_path": str(self.context_db),
            "preserved_at": self._now(),
            "config": config_payload,
        }
        _atomic_write_json(destination_dir / "legacy.json", legacy_info)
        current = self.context_db.parent / "current.json"
        if current.is_file():
            _copy_file(current, destination_dir / "current.json")
        return legacy_id

    def _write_journal(
        self,
        *,
        phase: str,
        build_id: str,
        previous_build_id: str | None,
        previous_target: str | None,
        legacy_path: str | None = None,
    ) -> None:
        _atomic_write_json(
            self.journal_path,
            {
                "phase": phase,
                "build_id": build_id,
                "original_context": str(self.context_db),
                "previous_build_id": previous_build_id,
                "previous_target": previous_target,
                "legacy_path": legacy_path,
                "updated_at": self._now(),
            },
        )

    def _install_symlink(self, target: Path, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name == "posix":
            info = destination.parent.stat()
            if info.st_mode & 0o022:
                raise CoreError(
                    ErrorCode.POLICY_VIOLATION,
                    "CONTEXT_DB parent must not be group/world writable",
                    field_name="index.path",
                    reason="CONTEXT_DB_UNSAFE",
                )
        relative = os.path.relpath(target, destination.parent)
        temporary = destination.with_name(
            f".{destination.name}.tmp-{os.getpid()}-{os.urandom(6).hex()}"
        )
        try:
            os.symlink(relative, temporary)
            os.replace(temporary, destination)
        finally:
            if temporary.is_symlink():
                temporary.unlink()
        _fsync_directory(destination.parent)

    def _record_prune_history(
        self,
        build_id: str,
        outcome: PruneOutcome,
        plan: PrunePlan,
    ) -> None:
        if load_prune_history(self.prune_history_path) is not None:
            return
        write_prune_history(
            self.prune_history_path,
            {
                "first_prune_authorized": True,
                "authorized_at": self._now(),
                "build_id": build_id,
                "restore_receipt_id": outcome.restore_receipt_id,
                "restore_receipt_expires_at": outcome.restore_receipt_expires_at,
                "absence_candidates": plan.absence_candidates,
                "explicit_deletions": plan.explicit_deletions,
            },
        )

    def _write_current(
        self,
        *,
        build_id: str,
        target: Path,
        previous_build_id: str | None,
        previous_target: str | None,
        prune_outcome: PruneOutcome,
    ) -> None:
        payload = {
            "metadata_only": True,
            "build_id": build_id,
            "target": str(target),
            "previous_build_id": previous_build_id,
            "previous_target": previous_target,
            "activated_at": self._now(),
            "db_sha256": file_sha256(target),
            "prune_outcome": prune_outcome.to_dict(),
        }
        _atomic_write_json(self.context_db.parent / "current.json", payload)

    def _write_activation_manifest(
        self,
        *,
        build_id: str,
        target: Path,
        previous_build_id: str | None,
        metadata: object,
        outcome: PruneOutcome,
        status: str,
    ) -> None:
        payload = {
            "status": status,
            "build_id": build_id,
            "previous_build_id": previous_build_id,
            "context_db": str(self.context_db),
            "target": str(target),
            "build_modes": dict(getattr(metadata, "build_modes", {})),
            "source_modes": dict(getattr(metadata, "build_modes", {})),
            "publishable": bool(getattr(metadata, "publishable", True)),
            "degraded": bool(getattr(metadata, "degraded", False)),
            "warnings": list(getattr(metadata, "warnings", ())),
            "content_fingerprint": getattr(metadata, "content_fingerprint", ""),
            "coverage_fingerprint": getattr(metadata, "coverage_fingerprint", ""),
            "content_coverage_fingerprint": getattr(
                metadata, "content_coverage_fingerprint", ""
            ),
            "prune_plan": getattr(metadata, "prune_plan").to_dict(),
            "prune_outcome": outcome.to_dict(),
            "activated_at": self._now(),
        }
        _atomic_write_json(self.work_dir / "activation-manifest.json", payload)

    def _rollback_legacy(
        self,
        legacy_id: str,
        *,
        active: Mapping[str, object],
        restore_receipt: str | Path | None = None,
        authorize_first_prune: bool = False,
    ) -> ActivationResult:
        legacy_dir = self.legacy_dir / legacy_id
        info = _read_json(legacy_dir / "legacy.json")
        if info is None:
            raise CoreError(
                ErrorCode.NOT_FOUND,
                "legacy release bundle is missing",
                field_name="build_id",
                reason="LEGACY_BUNDLE_NOT_FOUND",
            )
        legacy_db = legacy_dir / str(info.get("database", DB_FILENAME))
        if not legacy_db.is_file():
            raise CoreError(
                ErrorCode.NOT_FOUND,
                "legacy database is missing",
                field_name="build_id",
                reason="LEGACY_BUNDLE_NOT_FOUND",
            )
        expected_hash = str(info.get("sha256", ""))
        actual_hash = file_sha256(legacy_db)
        if expected_hash and actual_hash != expected_hash:
            raise CoreError(
                ErrorCode.INDEX_CORRUPT,
                "legacy database hash changed",
                field_name="build_id",
                reason="LEGACY_HASH_MISMATCH",
            )
        # Read-only health check before the pointer change.
        connection = sqlite3.connect(
            f"file:{quote(legacy_db.resolve().as_posix(), safe='/')}?mode=ro",
            uri=True,
        )
        try:
            quick = connection.execute("PRAGMA quick_check").fetchone()
            if quick is None or str(quick[0]).lower() != "ok":
                raise CoreError(
                    ErrorCode.INDEX_CORRUPT,
                    "legacy database failed its health check",
                    field_name="build_id",
                    reason="LEGACY_HEALTH_CHECK_FAILED",
                )
        finally:
            connection.close()
        target_documents = _legacy_documents(
            legacy_db, str(getattr(self.config, "silo", "legacy"))
        )
        transition = self._transition_to_legacy(
            active, target_documents, legacy_id
        )
        outcome = evaluate_prune_gate(
            transition,
            receipt_path=restore_receipt,
            restore_receipts_dir=getattr(
                self.config, "restore_receipts_dir", None
            ),
            restore_receipt_key_file=getattr(
                self.config, "restore_receipt_key_file", None
            ),
            authorize_first_prune=authorize_first_prune,
            now=self._now(),
            source_complete=self._source_complete(active.get("metadata")),
        )
        if outcome.status not in {"READY", "NOT_REQUESTED"}:
            raise prune_blocked_error(outcome)
        temporary = self.context_db.with_name(
            f".{self.context_db.name}.rollback-{os.getpid()}-{os.urandom(4).hex()}"
        )
        _copy_file(legacy_db, temporary)
        os.replace(temporary, self.context_db)
        _fsync_directory(self.context_db.parent)
        metadata = active.get("metadata")
        self._write_current(
            build_id=legacy_id,
            target=self.context_db,
            previous_build_id=None,
            previous_target=None,
            prune_outcome=outcome,
        )
        _atomic_write_json(
            self.work_dir / "activation-manifest.json",
            {
                "status": "ROLLED_BACK",
                "build_id": legacy_id,
                "context_db": str(self.context_db),
                "target": str(self.context_db),
                "legacy_sha256": actual_hash,
                "build_modes": dict(getattr(metadata, "build_modes", {})),
                "source_modes": dict(getattr(metadata, "build_modes", {})),
                "prune_plan": transition.to_dict(),
                "prune_outcome": outcome.to_dict(),
                "activated_at": self._now(),
            },
        )
        if (
            outcome.status == "READY"
            and (transition.absence_candidates or transition.explicit_deletions)
        ):
            self._record_prune_history(legacy_id, outcome, transition)
        return ActivationResult(
            status="ROLLED_BACK",
            build_id=legacy_id,
            previous_build_id=None,
            context_db=str(self.context_db),
            target=str(self.context_db),
            current_json=str(self.context_db.parent / "current.json"),
            prune_outcome=outcome,
            db_sha256=actual_hash,
        )


__all__ = [
    "PRUNE_HISTORY_SCHEMA_VERSION",
    "SQLiteActivation",
    "first_prune_required",
    "load_prune_history",
    "write_prune_history",
]