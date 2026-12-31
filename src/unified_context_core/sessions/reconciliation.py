"""Tombstone-filtered generation replacement for activation and rollback.

A retained generation that contains a tombstoned session is never activated
directly.  The reconciler builds a new validated generation with the
tombstoned turns removed, then asks the normal activation path to install
that replacement.  The original target is retained unchanged for audit.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
import os
from pathlib import Path
from typing import Iterable

from ..connectors.base import BuildPlan, SystemClock
from ..errors import CoreError, ErrorCode
from ..models import PruneOutcome
from ..screening import screening_settings_by_source
from ..storage.build_planner import metadata_for_plan
from ..storage.sqlite import (
    DB_FILENAME,
    SQLiteIndexAdmin,
    SQLiteIndexReader,
    SQLiteIndexWriter,
    file_sha256,
)
from .models import (
    filter_session_conflicts,
    filter_session_states,
    filter_session_turns,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class ReconciliationResult:
    status: str
    source_build_id: str
    replacement_build_id: str | None = None
    replacement_path: str | None = None
    tombstoned_sessions: tuple[tuple[str, str], ...] = ()
    direct_activation_refused: bool = False
    refusal_code: str | None = None
    replacement_validated: bool = False
    original_unchanged: bool = True
    original_sha256: str | None = None
    activation_status: str | None = None
    read_query_filtered: bool = True
    activation_result: object | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "source_build_id": self.source_build_id,
            "replacement_build_id": self.replacement_build_id,
            "replacement_path": self.replacement_path,
            "tombstoned_sessions": [
                {"silo": silo, "session_id": session_id}
                for silo, session_id in self.tombstoned_sessions
            ],
            "direct_activation_refused": self.direct_activation_refused,
            "refusal_code": self.refusal_code,
            "replacement_validated": self.replacement_validated,
            "original_unchanged": self.original_unchanged,
            "original_sha256": self.original_sha256,
            "activation_status": self.activation_status,
            "read_query_filtered": self.read_query_filtered,
        }


class TombstoneReconciler:
    """Build and activate tombstone-filtered replacement generations."""

    def __init__(
        self,
        config: object,
        tombstones: object,
        work_dir: str | Path,
        *,
        policy: object = None,
        clock: object = None,
    ) -> None:
        self.config = config
        self.tombstones = tombstones
        self.work_dir = Path(work_dir)
        self.policy = policy
        self.clock = clock or SystemClock()

    def _now(self) -> str:
        return self.clock.now().isoformat()

    def _new_build_id(self) -> str:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        return f"reconciled-{stamp}-{os.urandom(4).hex()}"

    def generation_path(self, build_id: str) -> Path:
        if not build_id or any(
            char not in "abcdefghijklmnop"
    "qrstuvwxyzABCDEF"
    "GHIJKLMNOPQRSTUV"
    "WXYZ0123456789._"
    "-"
            for char in build_id
        ):
            raise ValueError("build ID is invalid")
        return self.work_dir / "generations" / build_id / DB_FILENAME

    def inspect_generation(
        self, target: str | Path
    ) -> tuple[tuple[str, str], ...]:
        path = Path(target)
        reader = SQLiteIndexReader(path, policy=self.policy, tombstones=None)
        try:
            turns = reader.all_turns()
            states = reader.session_source_states()
            conflicts = reader.session_conflicts()
        finally:
            reader.close()
        keys = {
            (turn.silo, turn.session_id)
            for turn in turns
            if self.tombstones.contains(turn.silo, turn.session_id)
        }
        keys.update(
            (state.silo, state.session_id)
            for state in states
            if self.tombstones.contains(state.silo, state.session_id)
        )
        keys.update(
            (conflict.silo, conflict.session_id)
            for conflict in conflicts
            if self.tombstones.contains(conflict.silo, conflict.session_id)
        )
        return tuple(sorted(keys))

    def assert_direct_activation_allowed(self, build_id: str) -> None:
        """Refuse direct activation of a tombstoned target with PRUNE_BLOCKED."""

        found = self.inspect_generation(self.generation_path(build_id))
        if found:
            raise CoreError(
                ErrorCode.PRUNE_BLOCKED,
                "target generation contains a tombstoned session",
                field_name="build_id",
                reason="TOMBSTONED_SESSION",
            )

    def reconcile_generation(
        self,
        build_id: str,
        *,
        target: str | Path | None = None,
    ) -> ReconciliationResult:
        source = Path(target) if target is not None else self.generation_path(build_id)
        original_hash = file_sha256(source)
        found = self.inspect_generation(source)
        if not found:
            return ReconciliationResult(
                status="UNCHANGED",
                source_build_id=build_id,
                original_sha256=original_hash,
            )
        reader = SQLiteIndexReader(source, policy=self.policy)
        try:
            metadata = reader.metadata()
            documents = reader.all_documents()
            turns = reader.all_turns()
            states = reader.session_source_states()
            conflicts = reader.session_conflicts()
        finally:
            reader.close()
        filtered_turns = filter_session_turns(turns, self.tombstones)
        filtered_states = filter_session_states(states, self.tombstones)
        filtered_conflicts = filter_session_conflicts(conflicts, self.tombstones)
        replacement_id = self._new_build_id()
        replacement_dir = self.work_dir / "generations" / replacement_id
        prune_plan = replace(
            metadata.prune_plan,
            build_id=replacement_id,
            outcome=PruneOutcome("NOT_REQUESTED"),
        )
        plan = BuildPlan(
            source_modes=dict(metadata.build_modes),
            source_requirements=dict(metadata.source_requirements),
            documents=tuple(documents),
            turns=tuple(filtered_turns),
            source_states=tuple(metadata.source_states),
            session_states=tuple(filtered_states),
            session_conflicts=tuple(filtered_conflicts),
            additions=0,
            updates=0,
            carry_forward_uris=tuple(document.uri for document in documents),
            content_fingerprint=metadata.content_fingerprint,
            coverage_fingerprint=metadata.coverage_fingerprint,
            content_coverage_fingerprint=metadata.content_coverage_fingerprint,
            prune_plan=prune_plan,
            publishable=bool(metadata.publishable),
            degraded=bool(metadata.degraded),
            warnings=tuple(metadata.warnings),
            source_screening=screening_settings_by_source(
                getattr(self.config, "sources", ())
            ),
        )
        new_metadata = metadata_for_plan(
            build_id=replacement_id,
            built_at=self._now(),
            config=self.config,
            policy_fingerprint=metadata.policy_fingerprint,
            plan=plan,
            documents=documents,
            turns=filtered_turns,
        )
        writer = SQLiteIndexWriter(policy=self.policy)
        receipt = writer.build(
            plan,
            documents,
            filtered_turns,
            new_metadata,
            replacement_dir,
        )
        validation = SQLiteIndexAdmin(policy=self.policy).validate(
            receipt.index_path
        )
        if not validation.valid:
            raise CoreError(
                ErrorCode.PRUNE_BLOCKED,
                "filtered replacement generation failed validation",
                field_name="build_id",
                reason="REPLACEMENT_VALIDATION_FAILED",
            )
        unchanged = file_sha256(source) == original_hash
        return ReconciliationResult(
            status="FILTERED_REPLACEMENT",
            source_build_id=build_id,
            replacement_build_id=replacement_id,
            replacement_path=str(receipt.index_path),
            tombstoned_sessions=found,
            direct_activation_refused=True,
            refusal_code="PRUNE_BLOCKED",
            replacement_validated=True,
            original_unchanged=unchanged,
            original_sha256=original_hash,
        )

    def activate(
        self,
        build_id: str,
        activation: object,
        *,
        rollback: bool = False,
        restore_receipt: str | Path | None = None,
        authorize_first_prune: bool = False,
    ) -> ReconciliationResult:
        """Run reconciliation before the activation/rollback pointer change."""

        target = self.generation_path(build_id)
        if not target.is_file():
            # Let the normal activation path produce its canonical missing or
            # invalid target error; there is nothing to reconcile.
            result = ReconciliationResult(
                status="UNCHANGED",
                source_build_id=build_id,
            )
        else:
            try:
                result = self.reconcile_generation(build_id, target=target)
            except CoreError as exc:
                if exc.code == ErrorCode.PRUNE_BLOCKED:
                    raise
                raise CoreError(
                    ErrorCode.PRUNE_BLOCKED,
                    "tombstone reconciliation failed",
                    field_name="build_id",
                    reason="TOMBSTONE_RECONCILIATION_FAILED",
                ) from exc
            except (OSError, ValueError) as exc:
                raise CoreError(
                    ErrorCode.PRUNE_BLOCKED,
                    "tombstone reconciliation failed",
                    field_name="build_id",
                    reason="TOMBSTONE_RECONCILIATION_FAILED",
                ) from exc
        selected_build = result.replacement_build_id or build_id
        if rollback:
            activation_result = activation.rollback(
                selected_build,
                restore_receipt=restore_receipt,
                authorize_first_prune=authorize_first_prune,
            )
        else:
            activation_result = activation.activate(
                selected_build,
                restore_receipt=restore_receipt,
                authorize_first_prune=authorize_first_prune,
            )
        return replace(
            result,
            activation_status=str(getattr(activation_result, "status", "ACTIVATED")),
            activation_result=activation_result,
        )

    def filter_read_turns(self, turns: Iterable[object]) -> tuple[object, ...]:
        return tuple(filter_session_turns(turns, self.tombstones))


__all__ = ["ReconciliationResult", "TombstoneReconciler"]