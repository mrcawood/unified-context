"""Connector SPI, build-mode DTOs, and publication-bound helpers.

Connectors return normalized records and source state only.  They cannot
publish an index, open a database, or call MCP.  The DTOs here mirror
``02-spec.md`` §7.1 and are intentionally stdlib-only.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import hashlib
import json
import socket
import subprocess
from types import MappingProxyType
from typing import Mapping, Protocol, Sequence, runtime_checkable

from ..errors import CoreError, ErrorCode
from ..identity import validate_source_id
from ..screening import (
    DEFAULT_SCREENING_PRESET,
    ScreeningSettings,
    call_policy_scan,
    screening_settings_by_source,
    validate_screening_selection,
)
from ..models import (
    Completeness,
    ConnectorDescriptor,
    Document,
    PruneOutcome,
    PrunePlan,
    ResolvedRevision,
    RunCounters,
    SessionConflict,
    SessionSourceState,
    SourceState,
    Turn,
)

FULL_SNAPSHOT = "FULL_SNAPSHOT"
DELTA = "DELTA"
BUILD_MODES = frozenset({FULL_SNAPSHOT, DELTA})


@runtime_checkable
class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)


@runtime_checkable
class CancellationToken(Protocol):
    def check(self) -> None: ...


class NeverCancelled:
    def check(self) -> None:
        return None


@runtime_checkable
class SecretProvider(Protocol):
    def generation(self) -> str: ...

    def contains_known_secret(self, text: str) -> bool: ...


class EmptySecretProvider:
    def generation(self) -> str:
        return "empty"

    def contains_known_secret(self, text: str) -> bool:
        return False


@runtime_checkable
class PolicyPack(Protocol):
    def describe(self): ...

    def lexical_profile(self): ...

    def query_terms(self, query: str) -> tuple[str, ...]: ...

    def query_phrases(self, query: str) -> tuple[str, ...]: ...

    def extract_identifiers(self, text: str) -> tuple[tuple[str, str], ...]: ...

    def redact(self, record: Mapping[str, object], context: object):
        ...

    def scan(self, record: Mapping[str, object], secrets: SecretProvider):
        ...

    def ranking(self):
        ...

    def presentation(self):
        ...

    def session_visible(self, silo: str, session_id: str) -> bool: ...

    def collection_dedupe_keys(self, source_kind: str) -> tuple[str, ...]: ...

    def retrieval_dedupe_keys(self) -> tuple[str, ...]: ...


@dataclass(frozen=True)
class CollectRequest:
    silo: str
    source: object
    policy: PolicyPack
    secrets: SecretProvider = field(default_factory=EmptySecretProvider)
    limits: object = None
    clock: Clock = field(default_factory=SystemClock)
    cancellation: CancellationToken = field(default_factory=NeverCancelled)
    resume_from: "SourceCheckpoint | None" = None
    tombstones: object = None


@dataclass(frozen=True)
class SourceCheckpoint:
    value: str
    fingerprint: str

    def __post_init__(self) -> None:
        if not isinstance(self.value, str) or not self.value:
            raise ValueError("checkpoint value must be a non-empty string")
        if len(self.fingerprint) != 64 or any(
            c not in "0123456789abcdef" for c in self.fingerprint
        ):
            raise ValueError("checkpoint fingerprint must be 64 lowercase hex")


@dataclass(frozen=True)
class ConnectorBatch:
    documents: tuple[Document, ...]
    turns: tuple[Turn, ...]
    state: SourceState
    mode: str
    warnings: tuple[str, ...] = ()
    stats: Mapping[str, int] = field(default_factory=dict)
    completeness: Completeness = field(
        default_factory=lambda: Completeness(complete=True, coverage="full")
    )
    counters: RunCounters = field(default_factory=RunCounters)
    prune: PruneOutcome = field(default_factory=lambda: PruneOutcome("NOT_REQUESTED"))
    explicit_deletions: tuple[str, ...] = ()
    session_states: tuple[SessionSourceState, ...] = ()
    session_conflicts: tuple[SessionConflict, ...] = ()
    resolved_revision: ResolvedRevision | None = None

    def __post_init__(self) -> None:
        if self.mode not in BUILD_MODES:
            raise ValueError("connector batch mode must be FULL_SNAPSHOT or DELTA")
        if self.mode == FULL_SNAPSHOT and self.explicit_deletions:
            raise ValueError("FULL_SNAPSHOT cannot carry explicit deletions")
        object.__setattr__(self, "documents", tuple(self.documents))
        object.__setattr__(self, "turns", tuple(self.turns))
        object.__setattr__(self, "warnings", tuple(self.warnings))
        object.__setattr__(self, "explicit_deletions", tuple(self.explicit_deletions))
        object.__setattr__(self, "session_states", tuple(self.session_states))
        object.__setattr__(
            self, "session_conflicts", tuple(self.session_conflicts)
        )
        object.__setattr__(self, "stats", MappingProxyType(dict(self.stats)))

    def to_dict(self) -> dict[str, object]:
        return {
            "source_instance": self.state.source_instance,
            "mode": self.mode,
            "documents": [doc.to_dict() for doc in self.documents],
            "turns": [turn.to_dict() for turn in self.turns],
            "warnings": list(self.warnings),
            "stats": dict(self.stats),
            "completeness": self.completeness.to_dict(),
            "counters": self.counters.to_dict(),
            "prune": self.prune.to_dict(),
            "explicit_deletions": list(self.explicit_deletions),
            "session_states": [state.to_dict() for state in self.session_states],
            "session_conflicts": [
                conflict.to_dict() for conflict in self.session_conflicts
            ],
            "resolved_revision": self.resolved_revision.to_dict()
            if self.resolved_revision is not None
            else None,
            "state": self.state.to_dict(),
        }


@dataclass(frozen=True)
class BuildPlan:
    """Complete per-source build-mode map and transition counts.

    WP-03 turns this into a storage generation.  WP-02 uses it to prove
    independent FULL_SNAPSHOT/DELTA semantics without a database.
    """

    source_modes: Mapping[str, str]
    source_requirements: Mapping[str, bool] = field(default_factory=dict)
    documents: tuple[Document, ...] = ()
    turns: tuple[Turn, ...] = ()
    source_states: tuple[SourceState, ...] = ()
    session_states: tuple[SessionSourceState, ...] = ()
    session_conflicts: tuple[SessionConflict, ...] = ()
    additions: int = 0
    updates: int = 0
    absence_candidate_uris: tuple[str, ...] = ()
    explicit_deletion_uris: tuple[str, ...] = ()
    carry_forward_uris: tuple[str, ...] = ()
    content_fingerprint: str = ""
    coverage_fingerprint: str = ""
    content_coverage_fingerprint: str = ""
    prune_plan: PrunePlan | None = None
    publishable: bool = True
    degraded: bool = False
    warnings: tuple[str, ...] = ()
    source_screening: Mapping[str, ScreeningSettings] = field(default_factory=dict)
    turn_screening: Mapping[str, ScreeningSettings] = field(default_factory=dict)

    def __post_init__(self) -> None:
        modes: dict[str, str] = {}
        for source_id, mode in dict(self.source_modes).items():
            validate_source_id(source_id, field_name="build_plan.source_modes")
            if mode not in BUILD_MODES:
                raise ValueError("build_plan.source_modes contains an invalid mode")
            modes[source_id] = mode
        object.__setattr__(self, "source_modes", MappingProxyType(modes))
        requirements: dict[str, bool] = {}
        for source_id, required in dict(self.source_requirements).items():
            validate_source_id(source_id, field_name="build_plan.source_requirements")
            if not isinstance(required, bool):
                raise ValueError("build_plan.source_requirements must be boolean")
            requirements[source_id] = required
        object.__setattr__(
            self, "source_requirements", MappingProxyType(requirements)
        )
        object.__setattr__(self, "documents", tuple(self.documents))
        object.__setattr__(self, "turns", tuple(self.turns))
        object.__setattr__(self, "source_states", tuple(self.source_states))
        object.__setattr__(self, "session_states", tuple(self.session_states))
        object.__setattr__(
            self, "session_conflicts", tuple(self.session_conflicts)
        )
        object.__setattr__(
            self, "absence_candidate_uris", tuple(self.absence_candidate_uris)
        )
        object.__setattr__(
            self,
            "explicit_deletion_uris",
            tuple(self.explicit_deletion_uris),
        )
        object.__setattr__(
            self, "carry_forward_uris", tuple(self.carry_forward_uris)
        )
        object.__setattr__(self, "warnings", tuple(self.warnings))
        screening_by_source: dict[str, ScreeningSettings] = {}
        for source_id, settings in dict(self.source_screening).items():
            validate_source_id(source_id, field_name="build_plan.source_screening")
            if not isinstance(settings, ScreeningSettings):
                raise ValueError(
                    "build_plan.source_screening values must be ScreeningSettings"
                )
            screening_by_source[source_id] = settings
        object.__setattr__(
            self, "source_screening", MappingProxyType(screening_by_source)
        )
        turn_by_uri: dict[str, ScreeningSettings] = {}
        for uri, settings in dict(self.turn_screening).items():
            if not isinstance(uri, str) or not uri:
                raise ValueError("build_plan.turn_screening keys must be turn URIs")
            if not isinstance(settings, ScreeningSettings):
                raise ValueError(
                    "build_plan.turn_screening values must be ScreeningSettings"
                )
            turn_by_uri[uri] = settings
        object.__setattr__(self, "turn_screening", MappingProxyType(turn_by_uri))

    @property
    def absence_candidates(self) -> int:
        return len(self.absence_candidate_uris)

    @property
    def explicit_deletions(self) -> int:
        return len(self.explicit_deletion_uris)

    @property
    def carry_forward(self) -> int:
        return len(self.carry_forward_uris)

    def to_dict(self) -> dict[str, object]:
        return {
            "source_modes": dict(self.source_modes),
            "source_requirements": dict(self.source_requirements),
            "additions": self.additions,
            "updates": self.updates,
            "absence_candidates": self.absence_candidates,
            "absence_candidate_uris": list(self.absence_candidate_uris),
            "explicit_deletions": self.explicit_deletions,
            "explicit_deletion_uris": list(self.explicit_deletion_uris),
            "carry_forward": self.carry_forward,
            "carry_forward_uris": list(self.carry_forward_uris),
            "content_fingerprint": self.content_fingerprint,
            "coverage_fingerprint": self.coverage_fingerprint,
            "content_coverage_fingerprint": self.content_coverage_fingerprint,
            "prune_plan": self.prune_plan.to_dict() if self.prune_plan else None,
            "publishable": self.publishable,
            "degraded": self.degraded,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class SourceCoverage:
    """Declared URI coverage for one source instance."""

    source_instance: str
    uris: frozenset[str] = frozenset()
    complete: bool = True


def _stable_document_fingerprint(document: Document) -> dict[str, str]:
    """Stable document identity used by build fingerprints.

    ``observed_at`` and other collection-time state are deliberately absent.
    Connectors supply ``content_sha256`` over normalized content; the fallback
    keeps hand-built test documents deterministic as well.
    """

    digest = document.content_sha256
    if not digest:
        digest = fingerprint_json(
            {
                "uri": document.uri,
                "silo": document.silo,
                "source_kind": document.source_kind,
                "source_instance": document.source_instance,
                "native_id": document.native_id,
                "title": document.title,
                "body": document.body,
                "temporal": document.temporal,
                "status": document.status,
                "updated_at": document.updated_at,
                "identifiers": [
                    identifier.to_dict() for identifier in document.identifiers
                ],
                "display_path": document.display_path,
                "legacy_aliases": list(document.legacy_aliases),
                "metadata": dict(document.metadata),
            }
        )
    return {"uri": document.uri, "content_sha256": digest}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _source_spec(value: object) -> dict[str, object]:
    """Normalize a configured source into the planning contract."""

    if isinstance(value, str):
        return {"id": value, "required": True, "enabled": True, "mode": FULL_SNAPSHOT}
    if isinstance(value, Mapping):
        source_id = value.get("id", value.get("source_instance"))
        options = value.get("options")
        mode = value.get("mode")
        if mode is None and isinstance(options, Mapping):
            mode = options.get("mode")
        return {
            "id": source_id,
            "required": bool(value.get("required", True)),
            "enabled": bool(value.get("enabled", True)),
            "mode": str(mode or FULL_SNAPSHOT),
            "connector": str(value.get("connector", "builtin")),
        }
    source_id = getattr(value, "id", None) or getattr(
        value, "source_instance", None
    )
    options = getattr(value, "options", None)
    mode = options.get("mode") if isinstance(options, Mapping) else None
    return {
        "id": source_id,
        "required": bool(getattr(value, "required", True)),
        "enabled": bool(getattr(value, "enabled", True)),
        "mode": str(mode or FULL_SNAPSHOT),
        "connector": str(getattr(value, "connector", "builtin")),
    }


def _merged_source_state(
    source_id: str,
    source_batches: Sequence[ConnectorBatch],
    *,
    document_count: int,
    required: bool,
    enabled: bool,
) -> SourceState:
    """Combine all batches for one source into one durable SourceState."""

    states = [batch.state for batch in source_batches]
    base = states[0]
    complete = all(batch_is_complete(batch) for batch in source_batches)
    coverages = {batch.completeness.coverage for batch in source_batches}
    if complete and coverages == {"full"}:
        coverage = "full"
    elif "unknown" in coverages:
        coverage = "unknown"
    else:
        coverage = "partial"
    missing_scopes = tuple(
        dict.fromkeys(
            scope
            for batch in source_batches
            for scope in batch.completeness.missing_scopes
        )
    )
    reason_codes = tuple(
        dict.fromkeys(
            reason
            for batch in source_batches
            for reason in batch.completeness.reason_codes
        )
    )
    if not enabled:
        status = "DISABLED"
    elif any(state.status == "FAILED" for state in states):
        status = "FAILED" if required else "DEGRADED"
    elif any(state.status == "DEGRADED" for state in states) or not complete:
        status = "DEGRADED" if not required else base.status
    else:
        status = base.status
    completed = [state.completed_at for state in states if state.completed_at]
    counters = RunCounters(
        scanned=sum(batch.counters.scanned for batch in source_batches),
        indexed=sum(batch.counters.indexed for batch in source_batches),
        skipped=sum(batch.counters.skipped for batch in source_batches),
        removed=sum(batch.counters.removed for batch in source_batches),
        embed_errors=sum(batch.counters.embed_errors for batch in source_batches),
        pruned=sum(batch.counters.pruned for batch in source_batches),
    )
    return replace(
        base,
        status=status,
        started_at=min(state.started_at for state in states),
        completed_at=max(completed) if completed else None,
        record_count=document_count,
        error_codes=tuple(
            dict.fromkeys(
                code for state in states for code in state.error_codes
            )
        ),
        completeness=Completeness(
            complete=complete,
            coverage=coverage,
            missing_scopes=missing_scopes,
            reason_codes=reason_codes,
        ),
        counters=counters,
        prune_outcome=(
            PruneOutcome("BLOCKED_INCOMPLETE_SCAN")
            if not complete and required and enabled
            else base.prune_outcome
        ),
    )


def plan_build(
    active_documents: Sequence[Document],
    batches: Sequence[ConnectorBatch],
    *,
    coverage_by_source: Mapping[str, SourceCoverage] | None = None,
    build_id: str = "planned",
    sources: Sequence[object] | None = None,
    configured_sources: Sequence[object] | None = None,
) -> BuildPlan:
    """Plan per-source FULL_SNAPSHOT/DELTA transitions independently.

    ``sources`` (or its alias ``configured_sources``) is the complete
    configured source set.  Every enabled source without a batch carries its
    prior records forward and is explicitly FAILED/UNAVAILABLE (required) or
    DEGRADED (optional); a disabled source is carried forward as DISABLED.
    No configured source can silently disappear from the plan.
    """

    from ..models import PrunePlan

    if sources is not None and configured_sources is not None:
        raise ValueError("pass only one of sources/configured_sources")
    source_specs: dict[str, dict[str, object]] = {}
    configured_source_list = sources if sources is not None else (configured_sources or ())
    for raw in configured_source_list:
        spec = _source_spec(raw)
        source_id = spec.get("id")
        if not isinstance(source_id, str) or not source_id:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "configured source is missing a valid id",
                field_name="sources",
                reason="SOURCE_ID_INVALID",
            )
        validate_source_id(source_id, field_name="sources")
        if spec["mode"] not in BUILD_MODES:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "configured source mode is invalid",
                field_name="source.options.mode",
                reason="SOURCE_MODE_INVALID",
            )
        source_specs[source_id] = spec

    active_by_uri = {document.uri: document for document in active_documents}
    active_by_source: dict[str, set[str]] = {}
    for document in active_documents:
        active_by_source.setdefault(document.source_instance, set()).add(document.uri)

    batches_by_source: dict[str, list[ConnectorBatch]] = {}
    for batch in batches:
        source_id = batch.state.source_instance
        if any(
            document.source_instance != source_id for document in batch.documents
        ):
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "batch documents do not match their source instance",
                field_name="source_modes",
                reason="SOURCE_MODE_MISMATCH",
            )
        batches_by_source.setdefault(source_id, []).append(batch)

    for source_id, source_batches in batches_by_source.items():
        if source_id not in source_specs:
            required = any(
                bool(batch.stats.get("required", 1)) for batch in source_batches
            )
            source_specs[source_id] = {
                "id": source_id,
                "required": required,
                "enabled": True,
                "mode": source_batches[0].mode,
                "connector": source_batches[0].state.connector,
            }

    source_modes: dict[str, str] = {}
    source_requirements: dict[str, bool] = {}
    for source_id in sorted(source_specs):
        spec = source_specs[source_id]
        source_batches = batches_by_source.get(source_id, [])
        modes = {batch.mode for batch in source_batches}
        if len(modes) > 1:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "a source instance has conflicting modes in one build",
                source_instance=source_id,
                field_name="source_modes",
                reason="SOURCE_MODE_CONFLICT",
            )
        source_modes[source_id] = (
            next(iter(modes)) if modes else str(spec["mode"])
        )
        source_requirements[source_id] = bool(spec["required"])

    planned: dict[str, Document] = {}
    absence: set[str] = set()
    explicit: set[str] = set()
    carry_forward: set[str] = set()
    additions = 0
    updates = 0
    incomplete_removal = False
    required_failure = False
    optional_degraded = False
    publication_warnings: list[str] = []

    resolved_coverage: dict[str, SourceCoverage] = {}
    merged_states: dict[str, SourceState] = {}
    for source_id in sorted(source_specs):
        spec = source_specs[source_id]
        required = bool(spec["required"])
        enabled = bool(spec["enabled"])
        source_batches = batches_by_source.get(source_id, [])
        mode = source_modes[source_id]
        source_active = active_by_source.get(source_id, set())
        if not source_batches:
            # A configured source with no batch is never silently dropped.
            for uri in source_active:
                carry_forward.add(uri)
                planned[uri] = active_by_uri[uri]
            if enabled:
                status = "FAILED" if required else "DEGRADED"
                completeness = Completeness(
                    complete=False,
                    coverage="unknown",
                    reason_codes=(
                        "SOURCE_UNAVAILABLE" if required else "SOURCE_DEGRADED",
                    ),
                )
                merged_states[source_id] = SourceState(
                    source_instance=source_id,
                    connector=str(spec.get("connector", "builtin")),
                    connector_version="1.0.0",
                    status=status,
                    started_at=_now_iso(),
                    completed_at=_now_iso(),
                    watermark=None,
                    checkpoint_fingerprint=None,
                    record_count=len(source_active),
                    error_codes=(
                        "SOURCE_UNAVAILABLE" if required else "SOURCE_DEGRADED",
                    ),
                    refresh_owner=None,
                    expected_refresh_seconds=None,
                    freshness_deadline=None,
                    policy_fingerprint="0" * 64,
                    resolved_revision=None,
                    dirty=None,
                    completeness=completeness,
                    counters=RunCounters(),
                    prune_outcome=PruneOutcome(
                        "BLOCKED_INCOMPLETE_SCAN" if required else "NOT_REQUESTED"
                    ),
                )
                if required:
                    required_failure = True
                    warning = "REQUIRED_SOURCE_INCOMPLETE"
                else:
                    optional_degraded = True
                    warning = "OPTIONAL_SOURCE_INCOMPLETE"
                if warning not in publication_warnings:
                    publication_warnings.append(warning)
            else:
                merged_states[source_id] = SourceState(
                    source_instance=source_id,
                    connector=str(spec.get("connector", "builtin")),
                    connector_version="1.0.0",
                    status="DISABLED",
                    started_at=_now_iso(),
                    completed_at=_now_iso(),
                    watermark=None,
                    checkpoint_fingerprint=None,
                    record_count=len(source_active),
                    error_codes=("SOURCE_DISABLED",),
                    refresh_owner=None,
                    expected_refresh_seconds=None,
                    freshness_deadline=None,
                    policy_fingerprint="0" * 64,
                    resolved_revision=None,
                    dirty=None,
                    completeness=Completeness(
                        complete=False,
                        coverage="unknown",
                        reason_codes=("SOURCE_DISABLED",),
                    ),
                    counters=RunCounters(),
                    prune_outcome=PruneOutcome("NOT_REQUESTED"),
                )
            resolved_coverage[source_id] = SourceCoverage(
                source_instance=source_id,
                uris=frozenset(source_active),
                complete=not enabled,
            )
            continue

        batch_docs: dict[str, Document] = {}
        for batch in source_batches:
            for document in batch.documents:
                batch_docs[document.uri] = document
        coverage = (coverage_by_source or {}).get(source_id)
        if coverage is None:
            coverage = SourceCoverage(
                source_instance=source_id,
                uris=frozenset(source_active),
                complete=all(
                    batch_is_complete(batch) for batch in source_batches
                ),
            )
        resolved_coverage[source_id] = coverage
        merged_states[source_id] = _merged_source_state(
            source_id,
            source_batches,
            document_count=len(batch_docs),
            required=required,
            enabled=enabled,
        )
        batches_complete = all(
            batch_is_complete(batch) for batch in source_batches
        )
        source_failed = any(
            batch.state.status == "FAILED" for batch in source_batches
        )
        snapshot_complete = bool(
            coverage.complete and batches_complete and not source_failed
        )
        if not snapshot_complete:
            if required:
                required_failure = True
                warning = "REQUIRED_SOURCE_INCOMPLETE"
            else:
                optional_degraded = True
                warning = "OPTIONAL_SOURCE_INCOMPLETE"
            if warning not in publication_warnings:
                publication_warnings.append(warning)
            if required:
                incomplete_removal = True
        if not enabled:
            for uri in source_active:
                if uri not in batch_docs:
                    carry_forward.add(uri)
                    planned[uri] = active_by_uri[uri]
        elif mode == FULL_SNAPSHOT:
            if snapshot_complete:
                for uri in source_active:
                    if uri in coverage.uris and uri not in batch_docs:
                        absence.add(uri)
                    elif uri not in batch_docs:
                        carry_forward.add(uri)
                        planned[uri] = active_by_uri[uri]
            else:
                # Partial observation is never authoritative absence.  Keep
                # every prior document that the batch did not observe.
                for uri in source_active:
                    if uri not in batch_docs:
                        carry_forward.add(uri)
                        planned[uri] = active_by_uri[uri]
        else:
            for uri in source_active:
                if uri not in batch_docs:
                    carry_forward.add(uri)
                    planned[uri] = active_by_uri[uri]
        for uri, document in batch_docs.items():
            if uri in active_by_uri:
                updates += 1
            else:
                additions += 1
            planned[uri] = document
        # Explicit deletions are always honored, including when another
        # source (or this source's observation) is incomplete.
        for batch in source_batches:
            for uri in batch.explicit_deletions:
                if uri in source_active:
                    explicit.add(uri)
                    planned.pop(uri, None)
                else:
                    explicit.add(uri)
                if not batch_is_complete(batch):
                    incomplete_removal = True

    carry_forward.difference_update(absence)
    carry_forward.difference_update(explicit)
    ordered_documents = tuple(
        planned[uri]
        for uri in sorted(
            planned, key=lambda value: (planned[value].source_instance, value)
        )
    )
    content_fingerprint = fingerprint_json(
        [
            _stable_document_fingerprint(document)
            for document in ordered_documents
        ]
    )
    coverage_fingerprint = fingerprint_json(
        {
            source_id: sorted(resolved_coverage[source_id].uris)
            for source_id in sorted(source_modes)
        }
    )
    combined_fingerprint = fingerprint_json(
        {
            "content": content_fingerprint,
            "coverage": coverage_fingerprint,
            "source_modes": source_modes,
        }
    )
    outcome = "BLOCKED_INCOMPLETE_SCAN" if incomplete_removal else "NOT_REQUESTED"
    prune_plan = PrunePlan(
        build_id=build_id,
        additions=additions,
        updates=updates,
        absence_candidates=len(absence),
        absence_candidate_uris=tuple(sorted(absence)),
        explicit_deletions=len(explicit),
        explicit_deletion_uris=tuple(sorted(explicit)),
        carry_forward=len(carry_forward),
        content_fingerprint=content_fingerprint,
        coverage_fingerprint=coverage_fingerprint,
        content_coverage_fingerprint=combined_fingerprint,
        outcome=PruneOutcome(outcome),
    )
    return BuildPlan(
        source_modes=source_modes,
        source_requirements=source_requirements,
        documents=ordered_documents,
        source_states=tuple(
            merged_states[source_id] for source_id in sorted(merged_states)
        ),
        additions=additions,
        updates=updates,
        absence_candidate_uris=tuple(sorted(absence)),
        explicit_deletion_uris=tuple(sorted(explicit)),
        carry_forward_uris=tuple(sorted(carry_forward)),
        content_fingerprint=content_fingerprint,
        coverage_fingerprint=coverage_fingerprint,
        content_coverage_fingerprint=combined_fingerprint,
        prune_plan=prune_plan,
        publishable=not required_failure,
        degraded=optional_degraded,
        warnings=tuple(publication_warnings),
        source_screening=screening_settings_by_source(configured_source_list),
    )


class NetworkAccessViolation(CoreError):
    def __init__(self, operation: str = "network") -> None:
        super().__init__(
            ErrorCode.POLICY_VIOLATION,
            "connector attempted network access without a declaration",
            field_name="network_access",
            reason="NETWORK_ACCESS_UNDECLARED",
        )
        self.operation = operation


class _NetworkGuard:
    """Fail-closed socket/subprocess guard used by connector conformance."""

    _NETWORK_BINARIES = frozenset(
        {
            "ssh",
            "scp",
            "sftp",
            "ftp",
            "curl",
            "wget",
            "nc",
            "ncat",
            "telnet",
        }
    )
    _SHELL_WRAPPERS = frozenset(
        {
            "sh",
            "bash",
            "dash",
            "zsh",
            "ksh",
            "fish",
            "csh",
            "tcsh",
            "env",
            "xargs",
            "nice",
            "nohup",
            "sudo",
            "doas",
            "timeout",
        }
    )
    _GIT_NETWORK_SUBCOMMANDS = frozenset(
        {
            "archive",
            "clone",
            "fetch",
            "ls-remote",
            "pull",
            "push",
            "submodule",
        }
    )

    def __init__(self) -> None:
        self.attempts = 0
        self._originals: dict[str, object] = {}

    @staticmethod
    def _network_operation(command: object) -> str | None:
        import os as _os
        import shlex

        if isinstance(command, str):
            try:
                tokens = shlex.split(command)
            except ValueError:
                return "shell-command"
        elif isinstance(command, (list, tuple)):
            tokens = [str(item) for item in command]
        else:
            return None
        if not tokens:
            return None
        base = _os.path.basename(tokens[0]).lower()
        if base in _NetworkGuard._NETWORK_BINARIES:
            return base
        if base in _NetworkGuard._SHELL_WRAPPERS:
            return f"wrapper-{base}"
        if base in {
            "python",
            "python3",
            "pypy",
            "pypy3",
            "perl",
            "ruby",
            "node",
            "php",
        } and any(
            token in {"-c", "-e", "-r", "--eval"} for token in tokens[1:]
        ):
            return f"wrapper-{base}"
        if base in {"find", "parallel"} and (
            base == "parallel"
            or any(
                token in {"-exec", "-execdir", "-ok", "-okdir"}
                for token in tokens[1:]
            )
        ):
            return f"wrapper-{base}"
        if base == "git":
            index = 1
            while index < len(tokens):
                token = tokens[index]
                if token in {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}:
                    index += 2
                    continue
                if token.startswith("-"):
                    index += 1
                    continue
                if token in _NetworkGuard._GIT_NETWORK_SUBCOMMANDS:
                    return f"git-{token}"
                if token == "remote" and any(
                    item in {"update", "prune"} for item in tokens[index + 1 :]
                ):
                    return "git-remote"
                break
        return None

    def __enter__(self) -> "_NetworkGuard":
        guard = self

        def blocked(operation: str):
            def raise_blocked(*args: object, **kwargs: object) -> None:
                guard.attempts += 1
                raise NetworkAccessViolation(operation)

            return raise_blocked

        def guarded_subprocess(operation: str, original: object):
            def invoke(*args: object, **kwargs: object) -> object:
                command = args[0] if args else kwargs.get("args")
                network_operation = (
                    "shell-command"
                    if kwargs.get("shell")
                    else guard._network_operation(command)
                )
                if network_operation is None and kwargs.get("executable"):
                    network_operation = guard._network_operation(
                        str(kwargs["executable"])
                    )
                if network_operation is not None:
                    guard.attempts += 1
                    raise NetworkAccessViolation(network_operation)
                return original(*args, **kwargs)  # type: ignore[operator]

            return invoke

        os_module = __import__("os")
        self._originals = {
            "create_connection": socket.create_connection,
            "getaddrinfo": socket.getaddrinfo,
            "connect": socket.socket.connect,
            "connect_ex": socket.socket.connect_ex,
            "sendto": socket.socket.sendto,
            "sendmsg": socket.socket.sendmsg,
            "run": subprocess.run,
            "Popen": subprocess.Popen,
            "check_output": subprocess.check_output,
            "check_call": subprocess.check_call,
            "system": os_module.system,
            "popen": os_module.popen,
        }
        for name in (
            "spawnl",
            "spawnle",
            "spawnlp",
            "spawnlpe",
            "spawnv",
            "spawnve",
            "spawnvp",
            "spawnvpe",
            "posix_spawn",
            "posix_spawnp",
        ):
            if hasattr(os_module, name):
                self._originals[f"os.{name}"] = getattr(os_module, name)
        socket.create_connection = blocked("create_connection")  # type: ignore[assignment]
        socket.getaddrinfo = blocked("getaddrinfo")  # type: ignore[assignment]
        socket.socket.connect = blocked("connect")  # type: ignore[method-assign]
        socket.socket.connect_ex = blocked("connect_ex")  # type: ignore[method-assign]
        socket.socket.sendto = blocked("sendto")  # type: ignore[method-assign]
        socket.socket.sendmsg = blocked("sendmsg")  # type: ignore[method-assign]
        subprocess.run = guarded_subprocess("subprocess.run", self._originals["run"])  # type: ignore[assignment]
        subprocess.Popen = guarded_subprocess("subprocess.Popen", self._originals["Popen"])  # type: ignore[assignment]
        subprocess.check_output = guarded_subprocess(  # type: ignore[assignment]
            "subprocess.check_output", self._originals["check_output"]
        )
        subprocess.check_call = guarded_subprocess(  # type: ignore[assignment]
            "subprocess.check_call", self._originals["check_call"]
        )
        os_module.system = blocked("os.system")  # type: ignore[assignment]
        os_module.popen = blocked("os.popen")  # type: ignore[assignment]
        for name in (
            "spawnl",
            "spawnle",
            "spawnlp",
            "spawnlpe",
            "spawnv",
            "spawnve",
            "spawnvp",
            "spawnvpe",
            "posix_spawn",
            "posix_spawnp",
        ):
            if f"os.{name}" in self._originals:
                setattr(os_module, name, blocked(f"os.{name}"))
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        os_module = __import__("os")
        socket.create_connection = self._originals["create_connection"]  # type: ignore[assignment]
        socket.getaddrinfo = self._originals["getaddrinfo"]  # type: ignore[assignment]
        socket.socket.connect = self._originals["connect"]  # type: ignore[method-assign]
        socket.socket.connect_ex = self._originals["connect_ex"]  # type: ignore[method-assign]
        socket.socket.sendto = self._originals["sendto"]  # type: ignore[method-assign]
        socket.socket.sendmsg = self._originals["sendmsg"]  # type: ignore[method-assign]
        subprocess.run = self._originals["run"]  # type: ignore[assignment]
        subprocess.Popen = self._originals["Popen"]  # type: ignore[assignment]
        subprocess.check_output = self._originals["check_output"]  # type: ignore[assignment]
        subprocess.check_call = self._originals["check_call"]  # type: ignore[assignment]
        os_module.system = self._originals["system"]  # type: ignore[assignment]
        os_module.popen = self._originals["popen"]  # type: ignore[assignment]
        for name in (
            "spawnl",
            "spawnle",
            "spawnlp",
            "spawnlpe",
            "spawnv",
            "spawnve",
            "spawnvp",
            "spawnvpe",
            "posix_spawn",
            "posix_spawnp",
        ):
            key = f"os.{name}"
            if key in self._originals:
                setattr(os_module, name, self._originals[key])


def network_guard(declared: bool) -> _NetworkGuard:
    """Guard network access for a connector declaring ``network_access``.

    A false declaration is rejected even when the connector would catch the
    resulting exception.  Generic/handover conformance never enables a
    network-using connector.
    """

    if declared:
        raise NetworkAccessViolation("declared-network-not-permitted")
    return _NetworkGuard()


def fingerprint_json(value: object) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def option_tuple(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (list, tuple)):
        return tuple(str(item) for item in value)
    return (str(value),)


def _key_value(document: Document, key: str) -> str:
    if key == "uri":
        return document.uri
    if key == "native_id":
        return document.native_id
    if key == "content_sha256":
        return document.content_sha256
    if key == "source_instance":
        return document.source_instance
    if key == "source_kind":
        return document.source_kind
    if key.startswith("metadata."):
        value = document.metadata.get(key.split(".", 1)[1])
        return "" if value is None else str(value)
    if key in document.metadata:
        value = document.metadata[key]
        return "" if value is None else str(value)
    raise ValueError(f"unsupported collection dedupe key: {key}")


def collection_dedupe_key(document: Document, keys: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(_key_value(document, key) for key in keys)


def apply_collection_dedupe(
    documents: tuple[Document, ...] | list[Document],
    policy: PolicyPack,
) -> tuple[tuple[Document, ...], dict[str, object]]:
    """Apply collection dedupe over the ordered discovery set.

    The first record survives; later source locations are recorded as aliases
    on that survivor.  This is deliberately separate from retrieval dedupe.
    """

    survivors: list[Document] = []
    seen: dict[tuple[str, ...], int] = {}
    groups: list[dict[str, object]] = []
    aliases: dict[str, list[str]] = {}
    for document in documents:
        keys = tuple(policy.collection_dedupe_keys(document.source_kind))
        if not keys:
            keys = ("uri",)
        key = collection_dedupe_key(document, keys)
        if key not in seen:
            seen[key] = len(survivors)
            survivors.append(document)
            continue
        index = seen[key]
        survivor = survivors[index]
        duplicate_locations = [document.uri]
        if document.display_path:
            duplicate_locations.append(document.display_path)
        merged_aliases = tuple(survivor.legacy_aliases) + tuple(
            location
            for location in duplicate_locations
            if location not in survivor.legacy_aliases
        )
        metadata = dict(survivor.metadata)
        prior = list(metadata.get("collection_aliases", []))  # type: ignore[arg-type]
        for location in duplicate_locations:
            if location not in prior:
                prior.append(location)
        metadata["collection_aliases"] = prior
        survivors[index] = _replace_document(
            survivor, legacy_aliases=merged_aliases, metadata=metadata
        )
        groups.append(
            {
                "key": list(key),
                "survivor_uri": survivor.uri,
                "duplicate_uri": document.uri,
                "alias_locations": duplicate_locations,
            }
        )
        aliases.setdefault(survivor.uri, []).extend(duplicate_locations)
    report = {
        "input_count": len(documents),
        "survivor_count": len(survivors),
        "duplicate_count": len(documents) - len(survivors),
        "groups": groups,
        "aliases": aliases,
        "policy": "collection",
        "retrieval_dedupe": list(policy.retrieval_dedupe_keys()),
    }
    return tuple(survivors), report


def _replace_document(document: Document, **changes: object) -> Document:
    from dataclasses import replace

    return replace(document, **changes)


@dataclass
class CheckpointLedger:
    """Opaque checkpoints advance only on successful publication."""

    committed: dict[str, SourceCheckpoint] = field(default_factory=dict)
    staged: dict[str, SourceCheckpoint] = field(default_factory=dict)

    def stage(self, source_instance: str, checkpoint: SourceCheckpoint) -> None:
        self.staged[source_instance] = checkpoint

    def commit(self, publication_succeeded: bool) -> bool:
        if not publication_succeeded:
            self.staged.clear()
            return False
        self.committed.update(self.staged)
        self.staged.clear()
        return True

    def advance_only_on_success(
        self,
        source_instance: str,
        checkpoint: SourceCheckpoint,
        *,
        publication_succeeded: bool,
    ) -> SourceCheckpoint | None:
        if publication_succeeded:
            self.committed[source_instance] = checkpoint
        return self.committed.get(source_instance)


def publication_gate(batches: tuple[ConnectorBatch, ...]) -> tuple[bool, tuple[str, ...]]:
    """Required incomplete sources abort; optional incomplete sources degrade."""

    warnings: list[str] = []
    for batch in batches:
        failed = batch.state.status == "FAILED"
        if batch_is_complete(batch) and not failed:
            continue
        # ``required`` is carried in stats by built-in connectors; default True.
        required = bool(batch.stats.get("required", 1))
        if required:
            return False, ("REQUIRED_SOURCE_INCOMPLETE",)
        if "OPTIONAL_SOURCE_INCOMPLETE" not in warnings:
            warnings.append("OPTIONAL_SOURCE_INCOMPLETE")
    return True, tuple(warnings)


def batch_is_complete(batch: ConnectorBatch) -> bool:
    """A batch is complete only when both declarations agree."""

    return bool(
        batch.completeness.complete
        and batch.state.completeness.complete
        and batch.stats.get("complete", 1)
    )


def tombstone_keys(tombstones: object) -> frozenset[tuple[str, str]]:
    if tombstones is None:
        return frozenset()
    keys = getattr(tombstones, "keys", None)
    if callable(keys):
        return frozenset(tuple(key) for key in keys())
    return frozenset(tuple(key) for key in tombstones)  # type: ignore[arg-type]


def is_tombstoned(tombstones: object, silo: str, session_id: str) -> bool:
    if tombstones is None:
        return False
    contains = getattr(tombstones, "contains", None)
    if callable(contains):
        return bool(contains(silo, session_id))
    return (silo, session_id) in tombstone_keys(tombstones)


def normalize_document(
    policy: object,
    secrets: object,
    *,
    silo: str,
    source_kind: str,
    source_instance: str,
    native_id: str,
    title: str,
    body: str,
    temporal: str,
    status: str,
    updated_at: str | None,
    observed_at: str,
    identifiers: tuple[object, ...] | list[object] = (),
    display_path: str = "",
    legacy_aliases: tuple[str, ...] | list[str] = (),
    metadata: Mapping[str, object] | None = None,
    screening_preset: str = DEFAULT_SCREENING_PRESET,
    screening_permissive_acknowledged: bool = False,
) -> Document | None:
    """Screen, redact, scan, then build a normalized Document.

    Under ``strict`` screening a record matching a restricted sensitivity rule
    is cleanly excluded by returning ``None`` instead of failing the build.
    """

    from ..identity import TOKEN_RE, document_uri
    from ..models import Document as _Document
    from ..models import Identifier

    settings = validate_screening_selection(
        screening_preset,
        screening_permissive_acknowledged,
        field_name="source.options",
    )
    raw: dict[str, object] = {
        "native_id": native_id,
        "title": title,
        "body": body,
        "temporal": temporal,
        "status": status,
        "updated_at": updated_at,
        "observed_at": observed_at,
        "identifiers": [dict(value) if isinstance(value, Mapping) else
                        {"value": getattr(value, "value"), "kind": getattr(value, "kind")}
                        for value in identifiers],
        "display_path": display_path,
        "legacy_aliases": list(legacy_aliases),
        "metadata": dict(metadata or {}),
    }
    context = None
    redact = getattr(policy, "redact")
    try:
        from ..policy.base import RedactionContext

        context = RedactionContext(
            silo=silo,
            source_instance=source_instance,
            source_kind=source_kind,
            field_path="record",
            screening_preset=settings.preset,
            permissive_acknowledged=settings.permissive_acknowledged,
        )
    except Exception:
        context = None
    result = redact(raw, context)
    if bool(getattr(result, "excluded", False)):
        return None
    record = dict(result.record)
    scan = getattr(policy, "scan", None)
    if callable(scan):
        violations = call_policy_scan(scan, record, secrets, settings)
        if violations:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "normalized record failed the independent policy scan",
                source_instance=source_instance,
                silo=silo,
                field_name="record",
                reason="POLICY_LEAK_DETECTED",
            )
    if not result.safe:
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "policy marked the normalized record unsafe",
            source_instance=source_instance,
            silo=silo,
            field_name="record",
            reason="POLICY_UNSAFE_RECORD",
        )
    temporal_value = str(record["temporal"])
    status_value = str(record["status"])
    for name, value in (("temporal", temporal_value), ("status", status_value)):
        if TOKEN_RE.fullmatch(value) is None:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "normalized record has an invalid token field",
                source_instance=source_instance,
                silo=silo,
                field_name=name,
                reason="POLICY_FIELD_INVALID",
            )
    redacted_native_id = str(record["native_id"])
    uri = document_uri(
        silo,
        source_kind,
        source_instance,
        redacted_native_id,
        field_name="document.uri",
    )
    identifier_values: list[Identifier] = []
    for item in record.get("identifiers", []) or []:
        if isinstance(item, Mapping):
            identifier_values.append(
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
    aliases = tuple(str(value) for value in record.get("legacy_aliases", []) or [])
    metadata_value = record.get("metadata", {})
    if not isinstance(metadata_value, Mapping):
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "normalized metadata is not an object",
            field_name="metadata",
            reason="POLICY_FIELD_INVALID",
        )
    updated = record.get("updated_at")
    observed = str(record["observed_at"])
    content_payload = {
        "uri": uri,
        "silo": silo,
        "source_kind": source_kind,
        "source_instance": source_instance,
        "native_id": redacted_native_id,
        "title": str(record["title"]),
        "body": str(record["body"]),
        "temporal": temporal_value,
        "status": status_value,
        "updated_at": updated,
        "identifiers": [value.to_dict() for value in identifier_values],
        "display_path": str(record.get("display_path", "")),
        "legacy_aliases": list(aliases),
        "metadata": dict(metadata_value),
    }
    digest = hashlib.sha256(
        json.dumps(
            content_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    ).hexdigest()
    document = _Document(
        schema_version="1.0.0",
        uri=uri,
        silo=silo,
        source_kind=source_kind,
        source_instance=source_instance,
        native_id=redacted_native_id,
        title=str(record["title"]),
        body=str(record["body"]),
        temporal=temporal_value,
        status=status_value,
        updated_at=updated,  # type: ignore[arg-type]
        observed_at=observed,
        identifiers=tuple(identifier_values),
        display_path=str(record.get("display_path", "")),
        legacy_aliases=aliases,
        metadata=metadata_value,
        content_sha256=digest,
        redaction_count=int(result.replacement_count),
    )
    if callable(scan):
        # Independent scan over the complete normalized serialized record,
        # including the derived URI, before any publication path.
        violations = call_policy_scan(scan, document.to_dict(), secrets, settings)
        if violations:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "normalized document failed the independent policy scan",
                source_instance=source_instance,
                silo=silo,
                field_name="document",
                reason="POLICY_LEAK_DETECTED",
            )
    return document


__all__ = [
    "BUILD_MODES",
    "BuildPlan",
    "CheckpointLedger",
    "Clock",
    "CollectRequest",
    "ConnectorBatch",
    "DELTA",
    "FULL_SNAPSHOT",
    "NeverCancelled",
    "NetworkAccessViolation",
    "PolicyPack",
    "SecretProvider",
    "SourceCheckpoint",
    "SystemClock",
    "apply_collection_dedupe",
    "batch_is_complete",
    "collection_dedupe_key",
    "fingerprint_json",
    "is_tombstoned",
    "network_guard",
    "normalize_document",
    "option_tuple",
    "plan_build",
    "publication_gate",
    "tombstone_keys",
]