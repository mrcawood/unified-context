"""Storage backend contracts and result records.

The protocols mirror ``02-spec.md`` §13.1.  A backend is a realization of the
storage/retrieval SPI; ranking and fusion stay in core.  SQLite-specific
activation is deliberately a separate protocol because a generation symlink
is not a universal database concept.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

from ..models import (
    Completeness,
    Document,
    IndexMetadata,
    PruneOutcome,
    PrunePlan,
    SessionConflict,
    SessionSourceState,
    Turn,
)


@dataclass(frozen=True)
class BuildReceipt:
    """Content-safe result of building a private generation."""

    build_id: str
    generation_dir: str
    index_path: str
    source_modes: Mapping[str, str]
    additions: int
    updates: int
    absence_candidates: int
    explicit_deletions: int
    carry_forward: int
    content_fingerprint: str
    coverage_fingerprint: str
    content_coverage_fingerprint: str
    prune_plan: PrunePlan
    document_count: int = 0
    session_turn_count: int = 0
    redaction_count: int = 0
    db_sha256: str = ""
    manifest_path: str = ""
    activated: bool = False
    publishable: bool = True
    degraded: bool = False
    warnings: tuple[str, ...] = ()
    source_requirements: Mapping[str, bool] = field(default_factory=dict)
    source_completeness: Mapping[str, Completeness] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "build_id": self.build_id,
            "generation_dir": self.generation_dir,
            "index_path": self.index_path,
            "source_modes": dict(self.source_modes),
            "build_modes": dict(self.source_modes),
            "additions": self.additions,
            "updates": self.updates,
            "absence_candidates": self.absence_candidates,
            "explicit_deletions": self.explicit_deletions,
            "carry_forward": self.carry_forward,
            "content_fingerprint": self.content_fingerprint,
            "coverage_fingerprint": self.coverage_fingerprint,
            "content_coverage_fingerprint": self.content_coverage_fingerprint,
            "prune_plan": self.prune_plan.to_dict(),
            "document_count": self.document_count,
            "session_turn_count": self.session_turn_count,
            "redaction_count": self.redaction_count,
            "db_sha256": self.db_sha256,
            "manifest_path": self.manifest_path,
            "activated": self.activated,
            "publishable": self.publishable,
            "degraded": self.degraded,
            "warnings": list(self.warnings),
            "source_requirements": dict(self.source_requirements),
            "source_completeness": {
                source_id: completeness.to_dict()
                for source_id, completeness in self.source_completeness.items()
            },
        }


@dataclass(frozen=True)
class ValidationReport:
    """Result of read-only generation validation."""

    valid: bool
    build_id: str | None
    index_path: str
    schema_version: str | None
    integrity_check: str
    foreign_key_check: str
    document_count: int
    fts_document_count: int
    session_turn_count: int
    session_fts_count: int
    alias_count: int
    source_modes: Mapping[str, str]
    build_modes: Mapping[str, str]
    db_sha256: str | None = None
    manifest_db_sha256: str | None = None
    checks: Mapping[str, bool] = field(default_factory=dict)
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "status": "PASS" if self.valid else "FAIL",
            "build_id": self.build_id,
            "index_path": self.index_path,
            "schema_version": self.schema_version,
            "integrity_check": self.integrity_check,
            "foreign_key_check": self.foreign_key_check,
            "document_count": self.document_count,
            "fts_document_count": self.fts_document_count,
            "session_turn_count": self.session_turn_count,
            "session_fts_count": self.session_fts_count,
            "alias_count": self.alias_count,
            "source_modes": dict(self.source_modes),
            "build_modes": dict(self.build_modes),
            "db_sha256": self.db_sha256,
            "manifest_db_sha256": self.manifest_db_sha256,
            "checks": dict(self.checks),
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class LegacyInventory:
    """Read-only inventory of one legacy database."""

    label: str
    path: str
    sha256: str
    schema_version: str
    document_count: int
    identifier_count: int
    session_turn_count: int
    session_identifier_count: int
    integrity_check: str
    tables: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "path": self.path,
            "sha256": self.sha256,
            "schema_version": self.schema_version,
            "document_count": self.document_count,
            "identifier_count": self.identifier_count,
            "session_turn_count": self.session_turn_count,
            "session_identifier_count": self.session_identifier_count,
            "integrity_check": self.integrity_check,
            "tables": list(self.tables),
        }


@dataclass(frozen=True)
class MigrationReport:
    """Side-by-side migration result plus preservation evidence."""

    build_id: str
    generation_dir: str
    index_path: str
    source_modes: Mapping[str, str]
    additions: int
    updates: int
    absence_candidates: int
    explicit_deletions: int
    carry_forward: int
    content_fingerprint: str
    coverage_fingerprint: str
    content_coverage_fingerprint: str
    prune_plan: PrunePlan
    legacy_sources: tuple[LegacyInventory, ...]
    preserved: Mapping[str, Any]
    aliases: Mapping[str, Any]
    collisions: tuple[Mapping[str, Any], ...]
    db_sha256: str = ""
    manifest_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "build_id": self.build_id,
            "generation_dir": self.generation_dir,
            "index_path": self.index_path,
            "source_modes": dict(self.source_modes),
            "build_modes": dict(self.source_modes),
            "additions": self.additions,
            "updates": self.updates,
            "absence_candidates": self.absence_candidates,
            "explicit_deletions": self.explicit_deletions,
            "carry_forward": self.carry_forward,
            "content_fingerprint": self.content_fingerprint,
            "coverage_fingerprint": self.coverage_fingerprint,
            "content_coverage_fingerprint": self.content_coverage_fingerprint,
            "prune_plan": self.prune_plan.to_dict(),
            "legacy_sources": [source.to_dict() for source in self.legacy_sources],
            "preserved": dict(self.preserved),
            "aliases": dict(self.aliases),
            "collisions": [dict(item) for item in self.collisions],
            "db_sha256": self.db_sha256,
            "manifest_path": self.manifest_path,
            "activated": False,
        }


@dataclass(frozen=True)
class ActivationResult:
    """Result of an explicit activation or rollback pointer transition."""

    status: str
    build_id: str
    previous_build_id: str | None
    context_db: str
    target: str
    current_json: str
    prune_outcome: PruneOutcome
    db_sha256: str | None = None
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "build_id": self.build_id,
            "previous_build_id": self.previous_build_id,
            "context_db": self.context_db,
            "target": self.target,
            "current_json": self.current_json,
            "prune_outcome": self.prune_outcome.to_dict(),
            "db_sha256": self.db_sha256,
            "warnings": list(self.warnings),
            "activated": self.status in {"ACTIVATED", "PRUNED"},
        }


@runtime_checkable
class IndexReader(Protocol):
    def get_document_by_uri(self, uri: str) -> Document | None: ...

    def get_document_by_alias(self, alias: str) -> Document | None: ...

    def identifier_search(self, value: str, limit: int) -> tuple[str, ...]: ...

    def lexical_candidates(self, query: object, limit: int) -> tuple[object, ...]: ...

    def chunks_for_document(self, document_uri: str) -> tuple[object, ...]: ...

    def chunk_candidates(self, query: object, limit: int) -> tuple[object, ...]: ...

    def get_session(
        self, silo: str, session_id: str, turn_index: int | None = None
    ) -> tuple[Turn, ...]: ...

    def session_conflicts(self) -> tuple[SessionConflict, ...]: ...

    def metadata(self) -> IndexMetadata: ...


@runtime_checkable
class IndexWriter(Protocol):
    def build(
        self,
        plan: object,
        documents: Sequence[Document],
        turns: Sequence[Turn],
        metadata: IndexMetadata,
        destination: str | Path,
        *,
        chunks: Sequence[object] | None = None,
    ) -> BuildReceipt: ...


@runtime_checkable
class IndexAdmin(Protocol):
    def validate(self, path: str | Path) -> ValidationReport: ...

    def migrate_side_by_side(
        self,
        source: str | Path,
        destination: str | Path,
        alias_map: Mapping[str, str] | None = None,
    ) -> MigrationReport: ...


@runtime_checkable
class BackendActivation(Protocol):
    def activate(
        self,
        build_id: str,
        *,
        restore_receipt: str | Path | None = None,
        authorize_first_prune: bool = False,
    ) -> ActivationResult: ...

    def rollback(
        self,
        build_id: str,
        *,
        restore_receipt: str | Path | None = None,
        authorize_first_prune: bool = False,
    ) -> ActivationResult: ...


@runtime_checkable
class BuildPlanner(Protocol):
    def plan(
        self,
        active: Sequence[Document] | IndexMetadata | None,
        batches: tuple[object, ...],
        tombstones: object = None,
    ) -> object: ...


@runtime_checkable
class RestoreReceiptValidator(Protocol):
    def validate(
        self,
        receipt: object,
        required_store_ids: tuple[str, ...],
        required_realm_ids: tuple[str, ...],
        source_build_id: str,
        now: str,
    ) -> PruneOutcome: ...


@runtime_checkable
class Backend(Protocol):
    """The four-part tuple returned by a backend factory."""

    def __iter__(self) -> object: ...


__all__ = [
    "ActivationResult",
    "Backend",
    "BackendActivation",
    "BuildPlanner",
    "BuildReceipt",
    "IndexAdmin",
    "IndexReader",
    "IndexWriter",
    "LegacyInventory",
    "MigrationReport",
    "RestoreReceiptValidator",
    "ValidationReport",
]