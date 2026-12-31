"""Per-source build planning for storage generations.

``BuildPlanner`` is the storage-facing wrapper around the
``plan_build`` transition.  It keeps the complete per-source mode map, the
combined ``PrunePlan``, and the exact restore-gate coverage requirement.  A
full snapshot is authoritative only for its own declared coverage; a delta
never infers absence.
"""

from __future__ import annotations

from dataclasses import replace
import hashlib
import json
from pathlib import Path
from typing import Mapping, Sequence

from .._version import (
    CORE_VERSION,
    IDENTITY_MAP_VERSION,
    MCP_CONTRACT_VERSION,
    STORAGE_SCHEMA_VERSION,
)
from ..connectors.base import (
    FULL_SNAPSHOT,
    BuildPlan,
    ConnectorBatch,
    fingerprint_json,
    plan_build,
)
from ..models import (
    Document,
    EmbedderBinding,
    IndexMetadata,
    PruneOutcome,
    PrunePlan,
    RetrievalLegState,
    Turn,
)

ACTIVE_INDEX_STORE = "context-index"


def _stable_fingerprint(documents: Sequence[Document]) -> str:
    return fingerprint_json(
        [
            {"uri": document.uri, "content_sha256": document.content_sha256}
            for document in sorted(documents, key=lambda item: item.uri)
        ]
    )


def _coverage_fingerprint(source_uris: Mapping[str, Sequence[str]]) -> str:
    return fingerprint_json(
        {
            source_id: sorted(uris)
            for source_id, uris in sorted(source_uris.items())
        }
    )


def _combined_fingerprint(
    content: str, coverage: str, source_modes: Mapping[str, str]
) -> str:
    return fingerprint_json(
        {
            "content": content,
            "coverage": coverage,
            "source_modes": dict(source_modes),
        }
    )


def required_coverage(
    silo: str,
    *,
    extra_store_ids: Sequence[str] = (),
    extra_realm_ids: Sequence[str] = (),
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Exact store/realm coverage for source-driven removal.

    The active index is always affected.  The configured silo is the realm;
    callers may add snapshot/backup stores without changing the deterministic
    base requirement.
    """

    stores = tuple(dict.fromkeys((ACTIVE_INDEX_STORE, *extra_store_ids)))
    realms = tuple(dict.fromkeys((silo, *extra_realm_ids)))
    return stores, realms


SESSION_SNAPSHOTS_STORE = "session-snapshots"
SESSION_LAST_GOOD_STORE = "session-last-good"
CACHE_STORE = "cache"
WATERMARK_STORE = "watermarks"
MANAGED_BACKUPS_STORE = "managed-backups"


def retained_generation_store(build_id: str) -> str:
    """Stable store ID for one retained generation."""

    return f"generation:{build_id}"


def operational_coverage(
    config: object,
    work_dir: str | Path,
    *,
    active_build_id: str | None = None,
    target_build_id: str | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Derive affected stores/realms from configuration and local state.

    Stable ID scheme (documented contract):
      * ``context-index`` — the active ``CONTEXT_DB`` target;
      * ``generation:<build_id>`` — each retained generation except the
        active and candidate generations;
      * ``session-snapshots`` / ``session-last-good`` — configured session
        snapshot and last-good stores;
      * ``cache`` / ``watermarks`` — local cache/watermark stores when present;
      * ``managed-backups`` — the configured managed backup adapter;
      * realms are the configured ``silo`` plus ``sessions.authorized_silos``.
    """

    silo = str(getattr(config, "silo", "legacy"))
    stores: list[str] = [ACTIVE_INDEX_STORE]
    realms: list[str] = [silo]
    sessions = getattr(config, "sessions", None)
    if sessions is not None:
        realms.extend(str(item) for item in getattr(sessions, "authorized_silos", ()))
        snapshots = getattr(sessions, "snapshots_dir", None)
        if snapshots is not None or bool(getattr(sessions, "enabled", False)):
            stores.extend((SESSION_SNAPSHOTS_STORE, SESSION_LAST_GOOD_STORE))
        if getattr(sessions, "backup_adapter", None) is not None:
            stores.append(MANAGED_BACKUPS_STORE)
    work = Path(work_dir)
    generations = work / "generations"
    if generations.is_dir():
        for child in sorted(generations.iterdir()):
            if not child.is_dir() or child.is_symlink():
                continue
            build_id = child.name
            if build_id in {active_build_id, target_build_id}:
                continue
            if (child / "context_index.db").is_file():
                stores.append(retained_generation_store(build_id))
    for name, store_id in (
        ("cache", CACHE_STORE),
        ("caches", CACHE_STORE),
        ("watermarks", WATERMARK_STORE),
        ("snapshots", SESSION_SNAPSHOTS_STORE),
        ("last-good", SESSION_LAST_GOOD_STORE),
        ("backups", MANAGED_BACKUPS_STORE),
    ):
        if (work / name).exists():
            stores.append(store_id)
    return required_coverage(
        silo,
        extra_store_ids=stores,
        extra_realm_ids=realms,
    )


def enrich_prune_plan(
    plan: PrunePlan,
    *,
    required_store_ids: Sequence[str],
    required_realm_ids: Sequence[str],
    first_prune_required: bool,
) -> PrunePlan:
    outcome = plan.outcome
    if (
        plan.absence_candidates or plan.explicit_deletions
    ) and outcome.status == "NOT_REQUESTED":
        outcome = PruneOutcome("NOT_REQUESTED", reason_codes=("DRY_RUN",))
    return replace(
        plan,
        required_store_ids=tuple(required_store_ids),
        required_realm_ids=tuple(required_realm_ids),
        first_prune_required=bool(first_prune_required),
        outcome=outcome,
    )


def _tombstoned_turns(
    turns: Sequence[object], tombstones: object
) -> tuple[object, ...]:
    if tombstones is None:
        return tuple(turns)
    contains = getattr(tombstones, "contains", None)
    keys = getattr(tombstones, "keys", None)
    keyset = set()
    if callable(keys):
        keyset = {tuple(value) for value in keys()}
    result = []
    for turn in turns:
        silo = getattr(turn, "silo")
        session_id = getattr(turn, "session_id")
        blocked = bool(contains(silo, session_id)) if callable(contains) else False
        if (silo, session_id) in keyset:
            blocked = True
        if not blocked:
            result.append(turn)
    return tuple(result)


class StorageBuildPlanner:
    """Concrete ``BuildPlanner`` used by the SQLite generation writer."""

    def __init__(
        self,
        *,
        silo: str,
        first_prune_required: bool = False,
        extra_store_ids: Sequence[str] = (),
        extra_realm_ids: Sequence[str] = (),
        work_dir: str | Path | None = None,
        index_path: str | Path | None = None,
        policy: object = None,
    ) -> None:
        self.silo = silo
        self.first_prune_required = first_prune_required
        self.extra_store_ids = tuple(extra_store_ids)
        self.extra_realm_ids = tuple(extra_realm_ids)
        self.work_dir = Path(work_dir) if work_dir is not None else None
        self.index_path = Path(index_path) if index_path is not None else None
        self.policy = policy

    def _documents_for_metadata(
        self, metadata: IndexMetadata
    ) -> Sequence[Document]:
        from .sqlite import DB_FILENAME, SQLiteIndexReader

        candidates: list[Path] = []
        if self.index_path is not None:
            candidates.append(self.index_path)
        if self.work_dir is not None:
            candidates.append(
                self.work_dir
                / "generations"
                / metadata.index_build_id
                / DB_FILENAME
            )
        candidates.append(
            Path.cwd() / "generations" / metadata.index_build_id / DB_FILENAME
        )
        candidates.append(Path.cwd() / DB_FILENAME)
        path = next(
            (
                candidate
                for candidate in candidates
                if candidate.is_file()
                or (candidate.is_dir() and (candidate / DB_FILENAME).is_file())
            ),
            None,
        )
        if path is None:
            raise TypeError(
                "StorageBuildPlanner.plan(IndexMetadata) requires "
                "work_dir or index_path"
            )
        if path.is_dir():
            path = path / DB_FILENAME
        reader = SQLiteIndexReader(path, policy=self.policy)
        try:
            stored = reader.metadata()
            if stored.index_build_id != metadata.index_build_id:
                raise ValueError("active IndexMetadata does not match generation")
            return reader.all_documents()
        finally:
            reader.close()

    def plan(
        self,
        active: Sequence[Document] | IndexMetadata | None,
        batches: tuple[ConnectorBatch, ...],
        tombstones: object = None,
        *,
        sources: Sequence[object] | None = None,
        configured_sources: Sequence[object] | None = None,
    ) -> BuildPlan:
        if active is None:
            active_documents: Sequence[Document] = ()
        elif isinstance(active, IndexMetadata):
            active_documents = self._documents_for_metadata(active)
        else:
            active_documents = active
        planned = plan_build(
            tuple(active_documents),
            tuple(batches),
            build_id="planned",
            sources=sources,
            configured_sources=configured_sources,
        )
        turns: list[object] = []
        session_states: list[object] = []
        session_conflicts: list[object] = []
        for batch in batches:
            for turn in batch.turns:
                turns.append(turn)
            session_states.extend(batch.session_states)
            session_conflicts.extend(batch.session_conflicts)
        turns_tuple = _tombstoned_turns(turns, tombstones)
        turn_screening: dict[str, object] = {}
        for batch in batches:
            settings = planned.source_screening.get(batch.state.source_instance)
            if settings is None:
                continue
            for turn in batch.turns:
                turn_screening[turn.uri] = settings
        if tombstones is None:
            states_tuple = tuple(session_states)
            conflicts_tuple = tuple(session_conflicts)
        else:
            from ..sessions.models import (
                filter_session_conflicts,
                filter_session_states,
            )

            states_tuple = filter_session_states(session_states, tombstones)
            conflicts_tuple = filter_session_conflicts(
                session_conflicts, tombstones
            )
        stores, realms = required_coverage(
            self.silo,
            extra_store_ids=self.extra_store_ids,
            extra_realm_ids=self.extra_realm_ids,
        )
        prune_plan = planned.prune_plan
        if prune_plan is None:  # pragma: no cover - plan_build always sets it
            raise ValueError("plan_build did not produce a PrunePlan")
        has_removals = bool(
            prune_plan.absence_candidates or prune_plan.explicit_deletions
        )
        enriched = enrich_prune_plan(
            prune_plan,
            required_store_ids=stores,
            required_realm_ids=realms,
            first_prune_required=bool(
                self.first_prune_required and has_removals
            ),
        )
        return replace(
            planned,
            turns=turns_tuple,
            session_states=states_tuple,
            session_conflicts=conflicts_tuple,
            prune_plan=enriched,
            turn_screening=turn_screening,
        )


def transition_plan(
    active_documents: Sequence[Document],
    target_documents: Sequence[Document],
    *,
    source_modes: Mapping[str, str],
    build_id: str,
    required_store_ids: Sequence[str] = (ACTIVE_INDEX_STORE,),
    required_realm_ids: Sequence[str] = (),
    first_prune_required: bool = False,
) -> PrunePlan:
    """Recompute the source-driven transition between two generations.

    Activation and rollback use this same evaluator.  For a target source in
    FULL_SNAPSHOT mode, active records missing from the target are absence
    candidates.  For DELTA, records missing from the target are treated as
    explicit removals and therefore still pass through the same gate; a delta
    can never silently drop records.
    """

    active_by_uri = {document.uri: document for document in active_documents}
    target_by_uri = {document.uri: document for document in target_documents}
    active_by_source: dict[str, set[str]] = {}
    target_by_source: dict[str, set[str]] = {}
    for document in active_documents:
        active_by_source.setdefault(document.source_instance, set()).add(document.uri)
    for document in target_documents:
        target_by_source.setdefault(document.source_instance, set()).add(document.uri)

    absence: set[str] = set()
    explicit: set[str] = set()
    carry_forward: set[str] = set()
    additions = 0
    updates = 0
    all_sources = sorted(set(active_by_source) | set(target_by_source))
    for source_id in all_sources:
        active_uris = active_by_source.get(source_id, set())
        target_uris = target_by_source.get(source_id, set())
        mode = source_modes.get(source_id, FULL_SNAPSHOT)
        missing = active_uris - target_uris
        if mode == FULL_SNAPSHOT:
            absence.update(missing)
        else:
            explicit.update(missing)
        for uri in active_uris & target_uris:
            if active_by_uri[uri].content_sha256 == target_by_uri[uri].content_sha256:
                carry_forward.add(uri)
            else:
                updates += 1
        additions += len(target_uris - active_uris)

    planned_documents = tuple(
        target_by_uri[uri]
        for uri in sorted(
            target_by_uri,
            key=lambda value: (target_by_uri[value].source_instance, value),
        )
    )
    content = _stable_fingerprint(planned_documents)
    coverage = _coverage_fingerprint(
        {
            source_id: sorted(target_by_source.get(source_id, set()))
            for source_id in sorted(source_modes)
        }
    )
    combined = _combined_fingerprint(content, coverage, source_modes)
    return PrunePlan(
        build_id=build_id,
        additions=additions,
        updates=updates,
        absence_candidates=len(absence),
        absence_candidate_uris=tuple(sorted(absence)),
        explicit_deletions=len(explicit),
        explicit_deletion_uris=tuple(sorted(explicit)),
        carry_forward=len(carry_forward),
        content_fingerprint=content,
        coverage_fingerprint=coverage,
        content_coverage_fingerprint=combined,
        required_store_ids=tuple(required_store_ids),
        required_realm_ids=tuple(required_realm_ids),
        first_prune_required=bool(
            first_prune_required and (absence or explicit)
        ),
        outcome=PruneOutcome("NOT_REQUESTED"),
    )


def metadata_for_plan(
    *,
    build_id: str,
    built_at: str,
    config: object,
    policy_fingerprint: str,
    plan: BuildPlan,
    documents: Sequence[Document],
    turns: Sequence[Turn],
    embedder_bindings: Sequence[EmbedderBinding] = (),
    reduction_policy_fingerprint: str | None = None,
) -> IndexMetadata:
    """Construct the complete metadata record for a planned generation."""

    config_payload = config.to_dict()  # type: ignore[attr-defined]
    if hasattr(config, "to_fingerprint_dict"):
        config_payload = config.to_fingerprint_dict()  # type: ignore[attr-defined]
    else:
        config_payload = {
            key: value for key, value in config_payload.items() if key != "telemetry"
        }
    config_fingerprint = hashlib.sha256(
        json.dumps(config_payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    default_ref = getattr(config, "default_policy_ref")
    policy_config = getattr(config, "policy_scopes")[default_ref]
    legs = policy_config.retrieval_legs
    configured = tuple(dict.fromkeys((*legs.required, *legs.optional)))
    prune_plan = plan.prune_plan
    if prune_plan is None:  # pragma: no cover - planner always supplies one
        raise ValueError("plan has no PrunePlan")
    requirements = dict(getattr(plan, "source_requirements", {}))
    for state in plan.source_states:
        requirements.setdefault(state.source_instance, True)
    return IndexMetadata(
        index_build_id=build_id,
        built_at=built_at,
        core_version=CORE_VERSION,
        contract_version=MCP_CONTRACT_VERSION,
        storage_schema_version = STORAGE_SCHEMA_VERSION,
        backend_id=str(getattr(config.index, "backend", "sqlite")),
        config_fingerprint=config_fingerprint,
        policy_fingerprint=policy_fingerprint,
        source_states=tuple(plan.source_states),
        document_count=len(documents),
        session_turn_count=len(turns),
        redaction_count=sum(document.redaction_count for document in documents),
        identity_map_version = IDENTITY_MAP_VERSION,
        retrieval_legs=RetrievalLegState(
            required=tuple(legs.required),
            optional=tuple(legs.optional),
            configured=configured,
        ),
        reduction_policy_fingerprint=reduction_policy_fingerprint,
        embedder_bindings=tuple(embedder_bindings),
        build_modes=dict(plan.source_modes),
        prune_plan=prune_plan,
        content_fingerprint=plan.content_fingerprint,
        coverage_fingerprint=plan.coverage_fingerprint,
        content_coverage_fingerprint=plan.content_coverage_fingerprint,
        publishable=bool(plan.publishable),
        degraded=bool(plan.degraded),
        warnings=tuple(plan.warnings),
        source_requirements=requirements,
        source_completeness={
            state.source_instance: state.completeness
            for state in plan.source_states
        },
    )


__all__ = [
    "ACTIVE_INDEX_STORE",
    "CACHE_STORE",
    "MANAGED_BACKUPS_STORE",
    "SESSION_LAST_GOOD_STORE",
    "SESSION_SNAPSHOTS_STORE",
    "WATERMARK_STORE",
    "StorageBuildPlanner",
    "enrich_prune_plan",
    "metadata_for_plan",
    "operational_coverage",
    "required_coverage",
    "retained_generation_store",
    "transition_plan",
]