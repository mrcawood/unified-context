"""Content-free session administration: delete, retention purge, re-export.

Every operation is tombstone-backed.  Reports contain only safe IDs, counts,
fingerprints, and statuses; session content is never emitted.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
from typing import Iterable, Mapping, Sequence
import uuid

from ..identity import MAX_SESSION_ID_CHARS, validate_native_id, validate_silo
from ..errors import CoreError
from .backup import (
    UNVERIFIED,
    BackupStore,
    erase_backup_sessions,
    resolve_backup_store,
)
from .models import filter_session_turns
from .reconciliation import TombstoneReconciler
from .snapshot import (
    LegacySnapshotCodec,
    SnapshotStore,
    preflight_snapshot,
    v1_filename,
    validate_snapshot,
    write_v2_snapshot,
)
from .tombstones import (
    ACKNOWLEDGED,
    PENDING_PRODUCER,
    Tombstone,
    TombstoneStore,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def _cache_watermark_stems(silo: str) -> tuple[str, ...]:
    """Return the only local-state filename stems owned by a silo."""

    return (f".cached_turns_{silo}", f".watermark_{silo}")


def _is_cache_watermark_name(name: str, silo: str) -> bool:
    """Match only cache/watermark files and their atomic-temp variants."""

    for stem in _cache_watermark_stems(silo):
        if name in {f"{stem}.json", f"{stem}.tmp", f"{stem}.json.tmp"}:
            return True
        if name.startswith(f"{stem}.json.tmp-"):
            return True
        if name.startswith(f"{stem}.tmp-"):
            return True
    return False


def _is_temp_variant(name: str, base_name: str) -> bool:
    """Return True for the atomic-temp names used around ``base_name``."""

    stem = Path(base_name).stem
    return (
        name in {f"{base_name}.tmp", f"{stem}.tmp"}
        or name.startswith(f"{base_name}.tmp-")
        or name.startswith(f"{stem}.tmp-")
    )


def _resolved(path: Path) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path.absolute()


def _purge_json_value(value: object, silo: str, session_id: str) -> tuple[object, int]:
    """Remove matching session records from known cache/watermark shapes."""

    if isinstance(value, dict):
        removed = 0
        result = {}
        for key, item in value.items():
            if key == session_id:
                removed += 1
                continue
            if key in {"silo", "session_id"} and item == session_id:
                removed += 1
                continue
            cleaned, count = _purge_json_value(item, silo, session_id)
            removed += count
            result[key] = cleaned
        return result, removed
    if isinstance(value, list):
        removed = 0
        result = []
        for item in value:
            if isinstance(item, dict):
                item_silo = item.get("silo")
                item_session = item.get("session_id")
                if item_session == session_id and (
                    item_silo is None or item_silo == silo
                ):
                    removed += 1
                    continue
            cleaned, count = _purge_json_value(item, silo, session_id)
            removed += count
            result.append(cleaned)
        return result, removed
    return value, 0


class SessionAdmin:
    """Coordinated tombstone-backed session deletion and migration."""

    def __init__(
        self,
        config: object,
        *,
        work_dir: str | Path | None = None,
        tombstones: TombstoneStore | None = None,
        backup_store: BackupStore | None = None,
        legacy_codec: LegacySnapshotCodec | None = None,
        leak_scanner: object = None,
        cache_dirs: Iterable[str | Path] = (),
    ) -> None:
        self.config = config
        self.sessions = getattr(config, "sessions", None)
        index_path = getattr(getattr(config, "index", None), "path", None)
        self.work_dir = Path(work_dir or (Path(index_path).parent if index_path else Path.cwd()))
        self.cache_dirs = tuple(Path(path) for path in cache_dirs)
        self.tombstones = tombstones or TombstoneStore(
            getattr(self.sessions, "tombstones_path", None)
        )
        self.backup_store = (
            backup_store
            if backup_store is not None
            else resolve_backup_store(
                getattr(self.sessions, "backup_adapter", None),
                getattr(self.sessions, "backup_adapter_options", None) or {},
            )
        )
        self.legacy_codec = legacy_codec
        self.leak_scanner = leak_scanner

    # -- configuration helpers ------------------------------------------
    def _authorized_pairs(self, silo: str | None = None) -> tuple[tuple[str, str], ...]:
        pairs = []
        for grant in getattr(self.sessions, "authorized_producers", ()) or ():
            pair = (str(grant.silo), str(grant.producer_id))
            if silo is None or pair[0] == silo:
                pairs.append(pair)
        return tuple(dict.fromkeys(pairs))

    def _legacy_pairs(self, silo: str | None = None) -> tuple[tuple[str, str], ...]:
        pairs = []
        for grant in getattr(self.sessions, "legacy_v1_producers", ()) or ():
            pair = (str(grant.silo), str(grant.producer_id))
            if silo is None or pair[0] == silo:
                pairs.append(pair)
        return tuple(dict.fromkeys(pairs))

    def _required_producers(self, silo: str) -> tuple[str, ...]:
        return tuple(
            sorted(
                {
                    producer
                    for (producer_silo, producer) in self._authorized_pairs(silo)
                }
            )
        )

    def _policy(self) -> object:
        from ..conformance.runner import load_profile

        scope = self.config.policy_scopes[self.config.default_policy_ref]
        if getattr(scope, "path", None) is not None:
            return load_profile(Path(scope.path)).policy
        return load_profile(
            str(getattr(scope, "builtin", None) or "generic-v1")
        ).policy

    def snapshot_store(
        self, silo: str, producer_id: str
    ) -> SnapshotStore | None:
        root = getattr(self.sessions, "snapshots_dir", None)
        if root is None:
            return None
        return SnapshotStore(
            root,
            silo=silo,
            producer_id=producer_id,
            authorized_producers=self._authorized_pairs(silo),
            legacy_v1_producers=self._legacy_pairs(silo),
            legacy_codec=self.legacy_codec,
            limits=getattr(self.config, "limits", None),
            denylist=self.tombstones.keys(),
            leak_scanner=self.leak_scanner,
        )

    # -- local cache/watermark purge -----------------------------------
    def _purge_local_state(
        self,
        silo: str,
        session_id: str,
        *,
        tombstones_path: str | Path | None = None,
    ) -> dict[str, object]:
        removed = 0
        files_touched = 0
        failures: list[str] = []
        candidates = []
        directories = [
            *(self.work_dir / name for name in ("cache", "caches", "watermarks")),
            *self.cache_dirs,
        ]
        snapshots_dir = getattr(self.sessions, "snapshots_dir", None)
        if snapshots_dir is not None:
            directories.append(Path(snapshots_dir))
        # The durable tombstone store is the reimport barrier and must never
        # be treated as cache/watermark state, even when it lives in
        # snapshots_dir (the Dell default).  Protect the configured path as
        # well as the store actually in use.
        protected_paths: set[Path] = set()
        for raw in (
            tombstones_path,
            getattr(self.sessions, "tombstones_path", None),
        ):
            if raw is None:
                continue
            path = Path(raw)
            protected_paths.add(path)
            protected_paths.add(_resolved(path))

        def is_protected(path: Path) -> bool:
            if path in protected_paths or _resolved(path) in protected_paths:
                return True
            for protected in protected_paths:
                if path.parent == protected.parent and _is_temp_variant(
                    path.name, protected.name
                ):
                    return True
            return False

        seen: set[Path] = set()
        for directory in directories:
            if not directory.is_dir() or directory.is_symlink():
                continue
            for path in sorted(directory.rglob("*")):
                if path in seen:
                    continue
                seen.add(path)
                if not path.is_file() or path.is_symlink():
                    continue
                if not _is_cache_watermark_name(path.name, silo):
                    continue
                if is_protected(path):
                    continue
                candidates.append(path)
        for path in candidates:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            cleaned, count = _purge_json_value(payload, silo, session_id)
            if not count:
                continue
            try:
                temporary = path.with_name(
                    f".{path.name}.tmp-{os.getpid()}-{os.urandom(3).hex()}"
                )
                temporary.write_text(
                    json.dumps(cleaned, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
                os.chmod(temporary, 0o600)
                os.replace(temporary, path)
                removed += count
                files_touched += 1
            except OSError:
                failures.append("CACHE_REWRITE_FAILED")
        return {
            "removed_records": removed,
            "files_rewritten": files_touched,
            "failures": failures,
        }

    # -- snapshots ------------------------------------------------------
    def _rewrite_snapshots(
        self, silo: str, session_id: str
    ) -> dict[str, object]:
        root = getattr(self.sessions, "snapshots_dir", None)
        if root is None:
            return {"status": "NOT_CONFIGURED", "rewritten": []}
        root = Path(root)
        rewritten = []
        failures: list[str] = []
        pairs = self._authorized_pairs(silo)
        if not pairs:
            pairs = ((silo, silo),)
        for pair_silo, producer in pairs:
            store = self.snapshot_store(pair_silo, producer)
            if store is None:
                continue
            # The pre-deletion snapshot necessarily contains the session
            # being removed, so validate the source without the new
            # tombstone and filter every tombstoned session from the
            # replacement instead.
            rewrite_store = SnapshotStore(
                store.root,
                silo=store.silo,
                producer_id=store.producer_id,
                authorized_producers=store.authorized_producers,
                legacy_v1_producers=store.legacy_v1_producers,
                legacy_codec=store.legacy_codec,
                limits=store.limits,
                denylist=(),
                leak_scanner=store.leak_scanner,
                policy_fingerprint=store.policy_fingerprint,
                parser_fingerprint=store.parser_fingerprint,
            )
            remove = set(self.tombstones.keys()) | {(silo, session_id)}
            for kind, path in (
                ("current", store.current_path),
                ("last_good", store.last_good_path),
            ):
                if not path.exists():
                    continue
                try:
                    result = (
                        rewrite_store.rewrite_current_without(remove)
                        if kind == "current"
                        else rewrite_store.rewrite_last_good_without(remove)
                    )
                    rewritten.append(
                        {
                            "kind": kind,
                            "silo": pair_silo,
                            "producer_id": producer,
                            "snapshot_id": result.header.snapshot_id,
                            "previous_snapshot_id": result.previous_snapshot_id,
                            "record_count": result.record_count,
                            "body_sha256": result.body_sha256,
                            "mode": preflight_snapshot(result.path).file_mode,
                        }
                    )
                except (OSError, ValueError) as exc:
                    failures.append(f"{kind}:{type(exc).__name__}")
        # Legacy v1 originals are never edited.  With an explicit adapter
        # codec, a filtered v2 replacement is written and the v1 bytes remain.
        for legacy_silo, producer in self._legacy_pairs(silo):
            for kind, path in (
                ("current", root / v1_filename(legacy_silo)),
                ("last_good", root / "last_good" / v1_filename(legacy_silo)),
            ):
                if not path.exists():
                    continue
                if self.legacy_codec is None:
                    failures.append(f"v1-{kind}:LEGACY_CODEC_UNAVAILABLE")
                    continue
                try:
                    validation = validate_snapshot(
                        path,
                        expected_silo=legacy_silo,
                        expected_producer_id=producer,
                        legacy_v1_producers=self._legacy_pairs(silo),
                        legacy_codec=self.legacy_codec,
                        denylist=(),
                        leak_scanner=self.leak_scanner,
                        limits=getattr(self.config, "limits", None),
                    )
                    if not validation.valid:
                        failures.append(f"v1-{kind}:{validation.reason}")
                        continue
                    kept = tuple(
                        turn
                        for turn in validation.turns
                        if (turn.silo, turn.session_id)
                        not in (set(self.tombstones.keys()) | {(silo, session_id)})
                    )
                    result = write_v2_snapshot(
                        kept,
                        path.parent,
                        silo=legacy_silo,
                        producer_id=producer,
                        previous_snapshot_id=None,
                        denylist=self.tombstones.keys(),
                        leak_scanner=self.leak_scanner,
                        limits=getattr(self.config, "limits", None),
                    )
                    rewritten.append(
                        {
                            "kind": f"v1-{kind}",
                            "silo": legacy_silo,
                            "producer_id": producer,
                            "snapshot_id": result.header.snapshot_id,
                            "previous_snapshot_id": None,
                            "record_count": result.record_count,
                            "body_sha256": result.body_sha256,
                            "original_v1_preserved": True,
                        }
                    )
                except (OSError, ValueError) as exc:
                    failures.append(f"v1-{kind}:{type(exc).__name__}")
        return {
            "status": "OK" if not failures else "DEGRADED",
            "rewritten": rewritten,
            "failures": failures,
        }

    # -- retained generations -----------------------------------------
    def _reconcile_generations(
        self, silo: str, session_id: str
    ) -> dict[str, object]:
        reconciler = TombstoneReconciler(
            self.config,
            self.tombstones,
            self.work_dir,
            policy=self._policy(),
        )
        generations = self.work_dir / "generations"
        retained = []
        failures: list[str] = []
        if not generations.is_dir():
            return {"status": "NOT_CONFIGURED", "retained": retained}
        for child in sorted(generations.iterdir()):
            if not child.is_dir() or child.is_symlink():
                continue
            target = child / "context_index.db"
            if not target.is_file():
                continue
            try:
                result = reconciler.reconcile_generation(
                    child.name, target=target
                )
            except (OSError, ValueError, CoreError) as exc:
                failures.append(f"{child.name}:{type(exc).__name__}")
                continue
            if result.status == "FILTERED_REPLACEMENT":
                retained.append(result.to_dict())
        return {
            "status": "OK" if not failures else "DEGRADED",
            "retained": retained,
            "failures": failures,
        }

    # -- public operations ---------------------------------------------
    def delete(
        self,
        silo: str,
        session_id: str,
        *,
        reason: str = "session-delete",
    ) -> dict[str, object]:
        validate_silo(silo, field_name="session.silo")
        validate_native_id(
            session_id,
            field_name="session.session_id",
            max_chars=MAX_SESSION_ID_CHARS,
        )
        required = self._required_producers(silo)
        tombstone = self.tombstones.add(
            silo,
            session_id,
            reason=reason,
            required_producers=required,
        )
        cache_report = self._purge_local_state(
            silo,
            session_id,
            tombstones_path=getattr(self.tombstones, "path", None),
        )
        snapshot_report = self._rewrite_snapshots(silo, session_id)
        generation_report = self._reconcile_generations(silo, session_id)
        backup_report = erase_backup_sessions(
            self.backup_store, ((silo, session_id),)
        )
        backup_failures: list[str] = []
        if backup_report.deletion.verified is not True:
            backup_failures.append(
                "backup:deletion:"
                f"{backup_report.deletion.status}:"
                f"{backup_report.deletion.detail or UNVERIFIED}"
            )
        if backup_report.verification.verified is not True:
            backup_failures.append(
                "backup:verification:"
                f"{backup_report.verification.status}:"
                f"{backup_report.verification.detail or UNVERIFIED}"
            )
        failures = [
            *cache_report.get("failures", []),
            *snapshot_report.get("failures", []),
            *generation_report.get("failures", []),
            *backup_failures,
        ]
        return {
            "operation": "delete",
            "silo": silo,
            "session_id": session_id,
            "tombstone": tombstone.to_dict(),
            "reimport_barrier": True,
            "active_index": {
                "status": "FILTERED_AT_READ",
                "read_query_filtered": True,
            },
            "cache_watermark": cache_report,
            "snapshots": snapshot_report,
            "retained_generations": generation_report,
            "producer": {
                "status": tombstone.producer_status,
                "required_producers": list(tombstone.required_producers),
                "acknowledged_producers": list(
                    tombstone.acknowledged_producers
                ),
                "pending": tombstone.pending_producer,
            },
            "backup": backup_report.to_dict(),
            "residual_external_copies": True,
            "failures": failures,
            "content_free": True,
        }

    def purge(self, *, retention_days: int) -> dict[str, object]:
        if (
            isinstance(retention_days, bool)
            or not isinstance(retention_days, int)
            or retention_days < 1
        ):
            raise ValueError("retention_days must be a positive integer")
        cutoff = _now() - timedelta(days=retention_days)
        candidates: dict[tuple[str, str], datetime] = {}
        root = getattr(self.sessions, "snapshots_dir", None)
        if root is not None:
            for silo, producer in self._authorized_pairs():
                store = self.snapshot_store(silo, producer)
                if store is None:
                    continue
                for path in (store.current_path, store.last_good_path):
                    if not path.exists():
                        continue
                    validation = validate_snapshot(
                        path,
                        expected_silo=silo,
                        expected_producer_id=producer,
                        authorized_producers=self._authorized_pairs(silo),
                        legacy_v1_producers=self._legacy_pairs(silo),
                        legacy_codec=self.legacy_codec,
                        denylist=self.tombstones.keys(),
                        leak_scanner=self.leak_scanner,
                        limits=getattr(self.config, "limits", None),
                    )
                    if not validation.valid:
                        continue
                    for turn in validation.turns:
                        key = (turn.silo, turn.session_id)
                        if self.tombstones.contains(*key):
                            continue
                        timestamp = _parse_time(turn.timestamp)
                        if timestamp is None:
                            continue
                        previous = candidates.get(key)
                        if previous is None or timestamp > previous:
                            candidates[key] = timestamp
        purged = []
        for (silo, session_id), last_seen in sorted(candidates.items()):
            if last_seen <= cutoff:
                result = self.delete(
                    silo,
                    session_id,
                    reason=f"retention-{retention_days}-days",
                )
                purged.append(
                    {
                        "silo": silo,
                        "session_id": session_id,
                        "last_seen": last_seen.isoformat(),
                        "tombstone": result["tombstone"]["reason_fingerprint"],
                    }
                )
        return {
            "operation": "purge",
            "retention_days": retention_days,
            "cutoff": cutoff.isoformat(),
            "purged": purged,
            "purged_count": len(purged),
            "content_free": True,
        }

    def re_export(
        self,
        silo: str,
        *,
        producer_id: str | None = None,
    ) -> dict[str, object]:
        """Explicitly migrate legacy v1 snapshots to new validated v2 files.

        The v1 original is never modified or removed.  A v2 replacement must
        pass the full validation gate before it is atomically installed.
        """

        validate_silo(silo, field_name="session.silo")
        root = getattr(self.sessions, "snapshots_dir", None)
        if root is None:
            return {
                "operation": "re-export",
                "silo": silo,
                "status": "NOT_CONFIGURED",
                "exports": [],
                "content_free": True,
            }
        root = Path(root)
        exports = []
        failures: list[str] = []
        pairs = self._legacy_pairs(silo)
        if producer_id is not None:
            pairs = tuple(
                (s, p) for (s, p) in pairs if p == producer_id
            )
        if not pairs:
            legacy_paths = [
                root / v1_filename(silo),
                root / "last_good" / v1_filename(silo),
            ]
            if any(path.exists() for path in legacy_paths):
                failures.append("v1:LEGACY_PRODUCER_NOT_MAPPED")
        for legacy_silo, legacy_producer in pairs:
            for kind, path in (
                ("current", root / v1_filename(legacy_silo)),
                ("last_good", root / "last_good" / v1_filename(legacy_silo)),
            ):
                if not path.exists():
                    continue
                original_hash = hashlib.sha256(path.read_bytes()).hexdigest()
                if self.legacy_codec is None:
                    failures.append(f"v1-{kind}:LEGACY_CODEC_UNAVAILABLE")
                    continue
                validation = validate_snapshot(
                    path,
                    expected_silo=legacy_silo,
                    expected_producer_id=legacy_producer,
                    legacy_v1_producers=self._legacy_pairs(silo),
                    legacy_codec=self.legacy_codec,
                    denylist=(),
                    leak_scanner=self.leak_scanner,
                    limits=getattr(self.config, "limits", None),
                )
                if not validation.valid:
                    failures.append(f"v1-{kind}:{validation.reason}")
                    continue
                kept = filter_session_turns(
                    validation.turns, self.tombstones
                )
                previous_v1_id = str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        f"unified-context:v1:{legacy_silo}:{original_hash}",
                    )
                )
                result = write_v2_snapshot(
                    kept,
                    path.parent,
                    silo=legacy_silo,
                    producer_id=legacy_producer,
                    previous_snapshot_id=previous_v1_id,
                    denylist=self.tombstones.keys(),
                    leak_scanner=self.leak_scanner,
                    limits=getattr(self.config, "limits", None),
                )
                after_hash = hashlib.sha256(path.read_bytes()).hexdigest()
                exports.append(
                    {
                        "kind": kind,
                        "silo": legacy_silo,
                        "producer_id": legacy_producer,
                        "original_v1_sha256": original_hash,
                        "original_v1_unchanged": original_hash == after_hash,
                        "snapshot_id": result.header.snapshot_id,
                        "previous_snapshot_id": result.previous_snapshot_id,
                        "record_count": result.record_count,
                        "body_sha256": result.body_sha256,
                        "file_mode": preflight_snapshot(result.path).file_mode,
                        "parent_mode": preflight_snapshot(
                            result.path
                        ).parent_mode,
                        "validated": True,
                    }
                )
        # Re-export of an existing v2 snapshot writes a new envelope with
        # previous_snapshot_id, never an in-place edit.
        for v2_silo, producer in self._authorized_pairs(silo):
            if producer_id is not None and producer != producer_id:
                continue
            store = self.snapshot_store(v2_silo, producer)
            if store is None:
                continue
            for kind, path in (
                ("current", store.current_path),
                ("last_good", store.last_good_path),
            ):
                if not path.exists():
                    continue
                validation = validate_snapshot(
                    path,
                    expected_silo=v2_silo,
                    expected_producer_id=producer,
                    authorized_producers=self._authorized_pairs(v2_silo),
                    denylist=(),
                    leak_scanner=self.leak_scanner,
                    limits=getattr(self.config, "limits", None),
                )
                if not validation.valid:
                    failures.append(f"v2-{kind}:{validation.reason}")
                    continue
                kept = filter_session_turns(
                    validation.turns, self.tombstones
                )
                result = write_v2_snapshot(
                    kept,
                    path.parent,
                    silo=v2_silo,
                    producer_id=producer,
                    previous_snapshot_id=(
                        validation.header.snapshot_id
                        if validation.header
                        else None
                    ),
                    denylist=self.tombstones.keys(),
                    leak_scanner=self.leak_scanner,
                    limits=getattr(self.config, "limits", None),
                )
                exports.append(
                    {
                        "kind": f"v2-{kind}",
                        "silo": v2_silo,
                        "producer_id": producer,
                        "previous_snapshot_id": result.previous_snapshot_id,
                        "snapshot_id": result.header.snapshot_id,
                        "record_count": result.record_count,
                        "body_sha256": result.body_sha256,
                        "validated": True,
                    }
                )
        return {
            "operation": "re-export",
            "silo": silo,
            "status": "OK" if not failures else "DEGRADED",
            "exports": exports,
            "failures": failures,
            "content_free": True,
        }

    def acknowledge_producer(
        self, silo: str, session_id: str, producer_id: str
    ) -> dict[str, object]:
        tombstone = self.tombstones.acknowledge(silo, session_id, producer_id)
        return {
            "silo": silo,
            "session_id": session_id,
            "producer_id": producer_id,
            "status": tombstone.producer_status,
            "acknowledged_producers": list(tombstone.acknowledged_producers),
            "required_producers": list(tombstone.required_producers),
            "content_free": True,
        }


__all__ = ["SessionAdmin"]