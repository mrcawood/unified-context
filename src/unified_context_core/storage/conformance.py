"""SQLite reference backend conformance suite.

The suite exercises the backend-neutral storage/retrieval contract from
``02-spec.md`` §13.1 against a backend.  A backend that cannot prove a case
fails; the case IDs are stable across backends.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import tempfile
from typing import Mapping, Sequence

from .._version import CORE_VERSION
from ..connectors.base import (
    DELTA,
    FULL_SNAPSHOT,
    BuildPlan,
    ConnectorBatch,
    fingerprint_json,
    plan_build,
    publication_gate,
)
from ..errors import AmbiguousAliasError, CoreError, ErrorCode
from ..identity import turn_uri
from ..models import (
    Completeness,
    Document,
    EmbedderBinding,
    IndexMetadata,
    PruneOutcome,
    PrunePlan,
    ReductionDecision,
    SessionConflict,
    SessionSourceState,
    SourceState,
    Turn,
)
from ..retrieval.lexical import (
    PORTABLE_BM25,
    POSTGRES_BM25,
    SQLITE_BM25,
    build_lexical_query,
    lexical_index_config,
    lexical_query_config,
    profile_fingerprint,
    scorer_for,
)
from ..retrieval.pgvector import validate_vector_index_contract
from ..retrieval.pipeline import InMemoryRepository, RetrievalPipeline
from ..chunking import chunk_document_uris
from ..retrieval.rrf import rrf_scores
from ..retrieval.vector import (
    VectorQuery,
    require_matching_binding,
    validate_vector_candidates,
    vector_uri_order,
)
from .build_planner import StorageBuildPlanner, metadata_for_plan
from .receipts import compute_receipt_signature, evaluate_prune_gate
from .sqlite import (
    DB_FILENAME,
    MANIFEST_FILENAME,
    file_sha256,
)
from ..conformance.runner import (
    FIXED_OBSERVED_AT,
    _binding,
    _fake_vector_stack,
    _legacy_adapter_contextdb,
    _make_batch,
    _reference_rank,
    _reference_statistics,
    _reference_tokens,
    collect_profile_documents,
    load_profile,
)
from ..conformance.fixtures.generator import write_synthetic_corpus

REFERENCE_SCORE_RTOL = 0.0
REFERENCE_SCORE_ATOL = 1e-12


def _config(work: Path, *, silo: str = "silo-a") -> object:
    from ..models import CoreConfig, IndexConfig, PolicyConfig, SourceConfig

    return CoreConfig(
        config_version="1.0.0",
        silo=silo,
        index=IndexConfig(path=work / DB_FILENAME),
        sources=(
            SourceConfig(id="kb-main", kind="kb", root=work / "kb"),
            SourceConfig(id="git-main", kind="git", root=work / "git"),
            SourceConfig(
                id="workstreams-main", kind="workstream", root=work / "workstreams"
            ),
        ),
        policy_scopes={"default": PolicyConfig(builtin="generic-v1")},
        default_policy_ref="default",
    )


def _backend_tuple(
    factory: object,
    config: object,
    policy: object,
    work_dir: Path,
) -> tuple[object, ...]:
    produced = factory(config=config, policy=policy, work_dir=work_dir)  # type: ignore[operator]
    if hasattr(produced, "as_tuple"):
        produced = produced.as_tuple()  # type: ignore[union-attr]
    parts = tuple(produced)
    if len(parts) != 4:
        raise ValueError("backend factory must return reader/writer/admin/activation")
    return parts


def _reader_for(
    factory: object,
    config: object,
    policy: object,
    index_path: str | Path,
) -> object:
    path = Path(index_path)
    scoped = replace(
        config,
        index=replace(config.index, path=path),  # type: ignore[attr-defined]
    )
    return _backend_tuple(factory, scoped, policy, path.parent)[0]


def _replace_batch_docs(
    batches: Sequence[ConnectorBatch], docs_by_source: Mapping[str, Sequence[Document]]
) -> tuple[ConnectorBatch, ...]:
    return tuple(
        replace(batch, documents=tuple(docs_by_source.get(batch.state.source_instance, ())))
        for batch in batches
    )


def _build_generation(
    *,
    profile: object,
    work: Path,
    documents: Sequence[Document],
    batches: Sequence[ConnectorBatch],
    build_id: str,
    backend_factory: object,
    config: object | None = None,
    active: Sequence[Document] = (),
    turns: Sequence[Turn] = (),
    session_states: Sequence[SessionSourceState] = (),
    session_conflicts: Sequence[SessionConflict] = (),
    chunks: Sequence[object] | None = None,
) -> tuple[Path, BuildPlan, IndexMetadata, object]:
    planner = StorageBuildPlanner(silo="silo-a")
    plan = planner.plan(active, tuple(batches))
    plan = replace(
        plan,
        turns=tuple(turns),
        session_states=tuple(session_states),
        session_conflicts=tuple(session_conflicts),
    )
    config = config if config is not None else _config(work)
    metadata = metadata_for_plan(
        build_id=build_id,
        built_at=FIXED_OBSERVED_AT,
        config=config,
        policy_fingerprint=profile.policy.describe().fingerprint,
        plan=plan,
        documents=plan.documents,
        turns=plan.turns,
    )
    generation = work / "generations" / build_id
    writer = _backend_tuple(
        backend_factory, config, profile.policy, work
    )[1]
    if chunks is None:
        receipt = writer.build(  # type: ignore[attr-defined]
            plan, plan.documents, plan.turns, metadata, generation
        )
    else:
        receipt = writer.build(  # type: ignore[attr-defined]
            plan, plan.documents, plan.turns, metadata, generation, chunks=chunks
        )
    stored_reader = _reader_for(
        backend_factory, config, profile.policy, receipt.index_path
    )
    try:
        stored_metadata = stored_reader.metadata()  # type: ignore[attr-defined]
    finally:
        stored_reader.close()  # type: ignore[attr-defined]
    return Path(receipt.index_path), plan, stored_metadata, receipt


def _freshness_status(metadata: IndexMetadata, now: str) -> str:
    states = metadata.source_states
    if not states:
        return "UNKNOWN"
    known = False
    for state in states:
        if state.status == "FAILED":
            return "UNAVAILABLE"
        if state.freshness_deadline is not None:
            known = True
            try:
                if datetime.fromisoformat(now) > datetime.fromisoformat(
                    state.freshness_deadline
                ):
                    return "STALE"
            except ValueError:
                return "UNKNOWN"
        elif state.refresh_owner is not None:
            known = True
        elif state.expected_refresh_seconds is not None:
            known = True
    return "CURRENT" if known else "UNKNOWN"


def _receipt_payload(
    *,
    plan: PrunePlan,
    realm: str = "silo-a",
    store: str = "context-index",
    expires_at: str = "2026-02-01T00:00:00+00:00",
    integrity: str = "PASS",
    read_query: str = "PASS",
    source_build_id: str | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "receipt_id": "receipt-synthetic",
        "covered_store_ids": [store],
        "covered_realm_ids": [realm],
        "dump_artifact_sha256": "0" * 64,
        "source_build_id": source_build_id or plan.build_id,
        "restore_target": "synthetic-restore-target",
        "verified_at": "2026-01-01T00:00:00+00:00",
        "expires_at": expires_at,
        "document_count": 1,
        "chunk_count": 1,
        "integrity_check_result": integrity,
        "read_query_check_result": read_query,
        "owner": "synthetic-owner",
        "signature_ref": None,
        "store_checks": [
            {
                "store_id": store,
                "realm_id": realm,
                "document_count": 1,
                "chunk_count": 1,
                "integrity_check": integrity,
                "read_query_check": read_query,
                "verified_at": "2026-01-01T00:00:00+00:00",
            }
        ],
    }
    payload["signature_ref"] = compute_receipt_signature(payload)
    return payload


def _write_receipt(directory: Path, payload: Mapping[str, object]) -> Path:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(directory, 0o700)
    base_id = str(payload.get("receipt_id") or "receipt-synthetic")
    existing = {path.stem for path in directory.glob("*.json")}
    receipt_id = base_id
    counter = 2
    while receipt_id in existing:
        receipt_id = f"{base_id}-{counter}"
        counter += 1
    data = dict(payload)
    data["receipt_id"] = receipt_id
    data["signature_ref"] = compute_receipt_signature(data)
    path = directory / f"{receipt_id}.json"
    path.write_text(json.dumps(data, sort_keys=True) + "\n")
    os.chmod(path, 0o600)
    return path


def _turn(silo: str, session_id: str, index: int, marker: str) -> Turn:
    uri = turn_uri(silo, session_id, index)
    payload = {
        "uri": uri,
        "session_uri": f"ucsession:v1:{silo}:{session_id}",
        "silo": silo,
        "session_id": session_id,
        "turn_index": index,
        "timestamp": None,
        "title": marker,
        "prompt": marker,
        "summary": marker,
        "files": [],
        "artifacts": [],
        "low_value": False,
        "interrupted": False,
        "identifiers": [],
        "legacy_aliases": [],
    }
    return Turn(
        schema_version="1.0.0",
        uri=uri,
        session_uri=f"ucsession:v1:{silo}:{session_id}",
        silo=silo,
        session_id=session_id,
        turn_index=index,
        timestamp=None,
        title=marker,
        prompt=marker,
        summary=marker,
        content_sha256=fingerprint_json(payload),
    )


def run_backend_suite(
    profile_name: str = "generic-v1",
    *,
    backend_id: str = "sqlite",
    fixtures: str | Path | None = None,
    registry: object = None,
    backend_factory: object = None,
    capabilities: Sequence[str] | None = None,
) -> dict[str, object]:
    profile = load_profile(profile_name)
    if backend_id == "postgres":
        from .conformance_postgres import run_postgres_suite

        return run_postgres_suite(profile_name, fixtures=fixtures)
    if backend_factory is None:
        if registry is None:
            from .registry import builtin_registry

            registry = builtin_registry()
        backend_factory = registry.resolve(backend_id)  # type: ignore[attr-defined]
    capability_set = frozenset(
        capabilities
        if capabilities is not None
        else getattr(backend_factory, "capabilities", ())
    )
    sqlite_specific = "sqlite" in capability_set
    cases: list[dict[str, object]] = []

    def run_case(case_id: str, function) -> None:
        try:
            detail = function()
            if detail is False:
                raise AssertionError("case returned false")
            payload = detail if isinstance(detail, Mapping) else {}
            cases.append({"id": case_id, "status": "PASS", "details": payload})
        except Exception as exc:  # noqa: BLE001 - conformance records failures
            cases.append(
                {
                    "id": case_id,
                    "status": "FAIL",
                    "error": f"{type(exc).__name__}: {exc}"[:500],
                }
            )

    with tempfile.TemporaryDirectory(prefix="uc-backend-") as temporary:
        root = Path(temporary)
        corpus = root / "corpus"
        if fixtures is None:
            write_synthetic_corpus(corpus)
        else:
            corpus = Path(fixtures)
        documents, batches = collect_profile_documents(profile, corpus)
        # Canonical backend/insertion order: BuildPlan orders by
        # (source_instance, URI), so the reference repository uses the same
        # order and tie behavior as the SQLite generation.
        documents = tuple(
            sorted(documents, key=lambda item: (item.source_instance, item.uri))
        )
        work = root / "work"
        work.mkdir(mode=0o700)
        # Add deterministic aliases to the first three documents so identity
        # ambiguity is part of the backend contract, not a separate fixture.
        aliased: list[Document] = []
        for index, document in enumerate(documents):
            if index == 0:
                document = replace(
                    document, legacy_aliases=("legacy/unique/path.md",)
                )
            elif index in {1, 2}:
                document = replace(
                    document, legacy_aliases=("legacy/ambiguous/path.md",)
                )
            aliased.append(document)
        documents = tuple(aliased)
        docs_by_source: dict[str, list[Document]] = {}
        for document in documents:
            docs_by_source.setdefault(document.source_instance, []).append(document)
        build_batches = _replace_batch_docs(batches, docs_by_source)
        main_dir = work / "main"
        main_dir.mkdir(mode=0o700)
        index_path, plan, metadata, receipt = _build_generation(
            profile=profile,
            work=main_dir,
            documents=documents,
            batches=build_batches,
            build_id="backend-main",
            backend_factory=backend_factory,
        )
        reader = _reader_for(
            backend_factory, _config(main_dir), profile.policy, index_path
        )

        def normalized_records() -> Mapping[str, object]:
            assert reader.document_count() == len(documents)
            for document in documents:
                stored = reader.get_document_by_uri(document.uri)
                assert stored is not None
                assert stored.to_dict() == document.to_dict()
            return {
                "document_count": len(documents),
                "schema_version": metadata.storage_schema_version,
            }

        def identity_aliases() -> Mapping[str, object]:
            unique = reader.get_document_by_alias("legacy/unique/path.md")
            assert unique is not None and unique.uri == documents[0].uri
            try:
                reader.get_document_by_alias("legacy/ambiguous/path.md")
            except AmbiguousAliasError as exc:
                assert len(exc.matches) == 2
            else:
                raise AssertionError("ambiguous alias was silently resolved")
            native = documents[0].native_id
            assert documents[0].uri in reader.identifier_search(native, 10)
            return {"unique_alias": True, "ambiguous_alias": "AMBIGUOUS_DOCUMENT"}

        def lexical_ast() -> Mapping[str, object]:
            from ..conformance.runner import _check_lexical_ast

            assert _check_lexical_ast(profile.policy)
            query = build_lexical_query(
                "portable lexical contract phrase", profile.policy
            )
            assert query.term_values
            assert query.profile_fingerprint
            return {
                "terms": list(query.term_values),
                "phrases": [list(phrase.terms) for phrase in query.phrases],
            }

        def lexical_features() -> Mapping[str, object]:
            memory = InMemoryRepository(documents, profile.policy)
            queries = ["synthetic retrieval", "portable lexical contract phrase"]
            checked = 0
            for text in queries:
                query = build_lexical_query(text, profile.policy)
                backend_candidates = reader.lexical_candidates(query, 50)
                memory_candidates = memory.lexical_candidates(query, 50)
                assert tuple(c.uri for c in backend_candidates) == tuple(
                    c.uri for c in memory_candidates
                )
                tokens_by_uri = {
                    document.uri: _reference_tokens(
                        f"{document.title}\n{document.body}"
                    )
                    for document in documents
                }
                reference_stats = _reference_statistics(
                    tuple(tokens_by_uri.values()), tuple(sorted(set(query.term_values)))
                )
                for candidate in backend_candidates:
                    tokens = tokens_by_uri[candidate.uri]
                    assert candidate.features.document_length == len(tokens)
                    counts: dict[str, int] = {}
                    for token in tokens:
                        counts[token] = counts.get(token, 0) + 1
                    assert candidate.features.frequency_map() == counts
                    stats = candidate.features.corpus_statistics
                    assert stats.document_count == int(
                        reference_stats["document_count"]
                    )
                    assert stats.average_document_length == float(
                        reference_stats["average_document_length"]
                    )
                    assert {
                        item.term: item.frequency
                        for item in stats.document_frequency
                    } == reference_stats["document_frequency"]
                    assert {
                        item.term: item.frequency
                        for item in stats.collection_frequency
                    } == reference_stats["collection_frequency"]
                    checked += 1
            return {"candidates_checked": checked}

        def lexical_scorers() -> Mapping[str, object]:
            memory = InMemoryRepository(documents, profile.policy)
            for scorer_id in (PORTABLE_BM25, SQLITE_BM25):
                for text in ("synthetic retrieval", "portable lexical contract"):
                    query = build_lexical_query(text, profile.policy)
                    backend_candidates = reader.lexical_candidates(query, 50)
                    memory_candidates = memory.lexical_candidates(query, 50)
                    scorer = scorer_for(scorer_id)
                    backend_order = scorer.score(
                        query, backend_candidates, profile.policy.lexical_profile()
                    )
                    memory_order = scorer.score(
                        query, memory_candidates, profile.policy.lexical_profile()
                    )
                    assert backend_order == memory_order
                    diagnostics = getattr(scorer, "score_diagnostics", None)
                    if callable(diagnostics):
                        backend_scores = diagnostics(
                            query,
                            backend_candidates,
                            profile.policy.lexical_profile(),
                        )
                        memory_scores = diagnostics(
                            query,
                            memory_candidates,
                            profile.policy.lexical_profile(),
                        )
                        assert set(backend_scores) == set(memory_scores)
                        for uri, value in backend_scores.items():
                            assert math.isclose(
                                float(value),
                                float(memory_scores[uri]),
                                rel_tol=REFERENCE_SCORE_RTOL,
                                abs_tol=REFERENCE_SCORE_ATOL,
                            )
            return {"scorers": [PORTABLE_BM25, SQLITE_BM25]}

        def rrf_ranking() -> Mapping[str, object]:
            memory = InMemoryRepository(documents, profile.policy)
            for text in ("synthetic retrieval", "SYN-001", "phrase matching"):
                backend_response = RetrievalPipeline(
                    policy=profile.policy, repository=reader
                ).search(text, 10)
                memory_response = RetrievalPipeline(
                    policy=profile.policy, repository=memory
                ).search(text, 10)
                assert backend_response.lexical_order == memory_response.lexical_order
                assert backend_response.phrase_order == memory_response.phrase_order
                assert backend_response.exact_order == memory_response.exact_order
                assert backend_response.rrf_order == memory_response.rrf_order
                assert tuple(r.uri for r in backend_response.results) == tuple(
                    r.uri for r in memory_response.results
                )
                for backend_result, memory_result in zip(
                    backend_response.results, memory_response.results
                ):
                    assert math.isclose(
                        backend_result.score,
                        memory_result.score,
                        rel_tol=0.0,
                        abs_tol=1e-12,
                    )
            return {"ranking_owner": "core"}

        def freshness_completeness() -> Mapping[str, object]:
            assert metadata.source_states
            for state in metadata.source_states:
                batch = next(
                    item
                    for item in build_batches
                    if item.state.source_instance == state.source_instance
                )
                assert state.completeness == batch.completeness
                assert state.counters == batch.counters
                assert state.record_count == len(batch.documents)
            assert metadata.document_count == len(documents)
            return {
                "source_states": len(metadata.source_states),
                "coverage": {
                    state.source_instance: state.completeness.coverage
                    for state in metadata.source_states
                },
            }

        def freshness_unknown() -> Mapping[str, object]:
            status = _freshness_status(metadata, FIXED_OBSERVED_AT)
            assert status == "UNKNOWN"
            assert status != "CURRENT"
            return {"status": status}

        def full_delta_builds() -> Mapping[str, object]:
            kb_docs = [
                document for document in documents if document.source_kind == "kb"
            ]
            git_docs = [
                document for document in documents if document.source_kind == "git"
            ]
            assert len(kb_docs) >= 2 and len(git_docs) >= 1
            active = (kb_docs[0], kb_docs[1], git_docs[0])
            new_doc = replace(
                kb_docs[1],
                native_id="delta-new",
                uri=kb_docs[1].uri.rsplit(":", 1)[0] + ":delta-new",
                content_sha256=fingerprint_json({"delta": "new"}),
            )
            kb_batch = _make_batch(
                "kb-main", FULL_SNAPSHOT, (kb_docs[1], new_doc)
            )
            git_batch = _make_batch(
                "git-main",
                DELTA,
                (),
                explicit_deletions=(git_docs[0].uri,),
            )
            transition = plan_build(
                active, (kb_batch, git_batch), build_id="full-delta"
            )
            assert transition.absence_candidate_uris == (kb_docs[0].uri,)
            assert transition.explicit_deletion_uris == (git_docs[0].uri,)
            assert git_docs[0].uri not in {
                document.uri for document in transition.documents
            }
            assert kb_docs[0].uri not in {
                document.uri for document in transition.documents
            }
            assert kb_docs[1].uri in {
                document.uri for document in transition.documents
            }
            return {
                "absence_candidates": transition.absence_candidates,
                "explicit_deletions": transition.explicit_deletions,
                "carry_forward": transition.carry_forward,
            }

        def per_source_build_modes() -> Mapping[str, object]:
            kb_docs = [
                document for document in documents if document.source_kind == "kb"
            ]
            git_docs = [
                document for document in documents if document.source_kind == "git"
            ]
            active = (kb_docs[0], git_docs[0])
            kb_batch = _make_batch("kb-main", FULL_SNAPSHOT, (kb_docs[1],))
            git_batch = _make_batch("git-main", DELTA, ())
            mixed = plan_build(active, (kb_batch, git_batch), build_id="mixed")
            assert dict(mixed.source_modes) == {
                "git-main": DELTA,
                "kb-main": FULL_SNAPSHOT,
            }
            assert mixed.absence_candidate_uris == (kb_docs[0].uri,)
            assert git_docs[0].uri in mixed.carry_forward_uris
            assert kb_docs[0].uri not in {
                document.uri for document in mixed.documents
            }
            assert git_docs[0].uri in {
                document.uri for document in mixed.documents
            }
            return {"source_modes": dict(mixed.source_modes)}

        def mixed_mode_manifest() -> Mapping[str, object]:
            kb_docs = [
                document for document in documents if document.source_kind == "kb"
            ]
            git_docs = [
                document for document in documents if document.source_kind == "git"
            ]
            active = (kb_docs[0], git_docs[0])
            kb_batch = _make_batch("kb-main", FULL_SNAPSHOT, (kb_docs[1],))
            git_batch = _make_batch("git-main", DELTA, ())
            mixed_dir = work / "mixed"
            mixed_dir.mkdir(mode=0o700)
            mixed_index, mixed_plan, mixed_metadata, _ = _build_generation(
                profile=profile,
                work=mixed_dir,
                documents=documents,
                batches=(kb_batch, git_batch),
                build_id="mixed-manifest",
                active=active,
                backend_factory=backend_factory,
            )
            if sqlite_specific:
                manifest = json.loads(
                    (mixed_index.parent / MANIFEST_FILENAME).read_text()
                )
                manifest_modes = manifest["build_modes"]
            else:
                manifest_modes = dict(mixed_metadata.build_modes)
            assert manifest_modes == dict(mixed_plan.source_modes)
            assert dict(mixed_metadata.build_modes) == dict(mixed_plan.source_modes)
            assert set(manifest_modes.values()) == {
                FULL_SNAPSHOT,
                DELTA,
            }
            return {"build_modes": manifest_modes}
        def prune_gate() -> Mapping[str, object]:
            base_plan = PrunePlan(
                build_id="gate-build",
                additions=0,
                updates=0,
                absence_candidates=1,
                absence_candidate_uris=("ucdoc:v1:silo-a:kb:kb-main:a",),
                explicit_deletions=0,
                explicit_deletion_uris=(),
                carry_forward=0,
                content_fingerprint="0" * 64,
                coverage_fingerprint="0" * 64,
                content_coverage_fingerprint="0" * 64,
                required_store_ids=("context-index",),
                required_realm_ids=("silo-a",),
                first_prune_required=True,
            )
            receipts = work / "receipts"
            now = "2026-01-02T00:00:00+00:00"
            statuses: dict[str, str] = {}
            statuses["partial_scan"] = evaluate_prune_gate(
                replace(
                    base_plan,
                    outcome=PruneOutcome("BLOCKED_INCOMPLETE_SCAN"),
                ),
                receipt_path=None,
                restore_receipts_dir=receipts,
                authorize_first_prune=True,
                now=now,
                source_complete=False,
            ).status
            statuses["missing_receipt"] = evaluate_prune_gate(
                base_plan,
                receipt_path=None,
                restore_receipts_dir=receipts,
                authorize_first_prune=True,
                now=now,
            ).status
            stale = _write_receipt(
                receipts,
                _receipt_payload(
                    plan=base_plan,
                    expires_at="2025-01-01T00:00:00+00:00",
                ),
            )
            statuses["stale_receipt"] = evaluate_prune_gate(
                base_plan,
                receipt_path=stale,
                restore_receipts_dir=receipts,
                authorize_first_prune=True,
                now=now,
            ).status
            wrong = _write_receipt(
                receipts,
                _receipt_payload(plan=base_plan, realm="silo-b"),
            )
            statuses["wrong_realm_receipt"] = evaluate_prune_gate(
                base_plan,
                receipt_path=wrong,
                restore_receipts_dir=receipts,
                authorize_first_prune=True,
                now=now,
            ).status
            failure = _write_receipt(
                receipts,
                _receipt_payload(plan=base_plan, integrity="FAIL"),
            )
            statuses["restore_failure"] = evaluate_prune_gate(
                base_plan,
                receipt_path=failure,
                restore_receipts_dir=receipts,
                authorize_first_prune=True,
                now=now,
            ).status
            valid = _write_receipt(
                receipts, _receipt_payload(plan=base_plan)
            )
            statuses["first_prune_unauthorized"] = evaluate_prune_gate(
                base_plan,
                receipt_path=valid,
                restore_receipts_dir=receipts,
                authorize_first_prune=False,
                now=now,
            ).status
            statuses["complete_fresh_authorized"] = evaluate_prune_gate(
                base_plan,
                receipt_path=valid,
                restore_receipts_dir=receipts,
                authorize_first_prune=True,
                now=now,
            ).status
            assert statuses == {
                "partial_scan": "BLOCKED_INCOMPLETE_SCAN",
                "missing_receipt": "BLOCKED_NO_RESTORE_RECEIPT",
                "stale_receipt": "BLOCKED_STALE_RECEIPT",
                "wrong_realm_receipt": "BLOCKED_COVERAGE",
                "restore_failure": "BLOCKED_RESTORE_FAILURE",
                "first_prune_unauthorized": "BLOCKED_FIRST_PRUNE_UNAUTHORIZED",
                "complete_fresh_authorized": "READY",
            }
            return statuses

        def vector_order_binding() -> Mapping[str, object]:
            docs = list(documents[:3])
            assert len(docs) == 3
            embedder, provider_a, binding = _fake_vector_stack(
                docs, score_scale=1.0
            )
            _, provider_b, _ = _fake_vector_stack(docs, score_scale=9.0)
            query = VectorQuery(
                text="synthetic vector query",
                limit=3,
                policy_fingerprint="0" * 64,
            )
            embedding = embedder.embed_query(query)
            order_a = vector_uri_order(
                validate_vector_candidates(
                    provider_a.candidates(query, embedding, 3), limit=3
                )
            )
            order_b = vector_uri_order(
                validate_vector_candidates(
                    provider_b.candidates(query, embedding, 3), limit=3
                )
            )
            assert order_a == order_b
            assert rrf_scores([order_a]) == rrf_scores([order_b])
            reversed_order = tuple(reversed(order_a))
            assert rrf_scores([order_a]) != rrf_scores([reversed_order])
            expected = _binding("model-a", dimensions=8)
            actual = _binding("model-b", dimensions=8)
            try:
                require_matching_binding(expected, actual)
            except CoreError as exc:
                assert exc.code == ErrorCode.VECTOR_MODEL_MISMATCH
            else:
                raise AssertionError("embedder mismatch was accepted")
            return {"list_position_only": True, "binding": "VECTOR_MODEL_MISMATCH"}

        def text_search_config_equality() -> Mapping[str, object]:
            lexical_profile = profile.policy.lexical_profile()
            index_config = lexical_index_config(lexical_profile)
            assert index_config["text_search_config"] == (
                lexical_profile.text_search_config
            )
            assert metadata.policy_fingerprint == (
                profile.policy.describe().fingerprint
            )
            probes = [
                " ".join(profile.policy.tokenize(documents[0].title)[:3])
                or "synthetic",
                "portable lexical contract",
            ]
            seen_configs: list[str] = []
            for text in probes:
                query = build_lexical_query(text, profile.policy)
                query_config = lexical_query_config(query)
                assert query_config == index_config["text_search_config"]
                assert query.text_search_config == (
                    lexical_profile.text_search_config
                )
                candidates = reader.lexical_candidates(query, 50)
                if candidates:
                    seen_configs.append(query_config)
                last_index = getattr(reader, "last_index_config", None)
                last_query = getattr(reader, "last_query_config", None)
                if isinstance(last_index, Mapping):
                    assert last_index["text_search_config"] == query_config
                if last_query is not None:
                    assert last_query == query_config
                if sqlite_specific:
                    # SQLite has no tsvector config, but the core projection
                    # and policy fingerprint must still pin one config value.
                    assert query.profile_fingerprint == profile_fingerprint(
                        lexical_profile
                    )
            assert seen_configs, "no lexical candidates for config probe"
            return {
                "text_search_config": index_config["text_search_config"],
                "index_equals_query": True,
                "policy_pinned": True,
            }

        def lexical_scorer_postgres_bm25() -> Mapping[str, object]:
            memory = InMemoryRepository(documents, profile.policy)
            scorer = scorer_for(POSTGRES_BM25)
            descriptor = scorer.describe()
            assert descriptor.id == POSTGRES_BM25
            assert descriptor.version == "1.0.0"
            assert descriptor.feature_schema_version == "1.0.0"
            checked = 0
            for text in ("synthetic retrieval", "portable lexical contract phrase"):
                query = build_lexical_query(text, profile.policy)
                backend_candidates = reader.lexical_candidates(query, 50)
                memory_candidates = memory.lexical_candidates(query, 50)
                backend_order = scorer.score(
                    query, backend_candidates, profile.policy.lexical_profile()
                )
                memory_order = scorer.score(
                    query, memory_candidates, profile.policy.lexical_profile()
                )
                assert backend_order == memory_order
                diagnostics = getattr(scorer, "score_diagnostics", None)
                if callable(diagnostics):
                    backend_scores = diagnostics(
                        query,
                        backend_candidates,
                        profile.policy.lexical_profile(),
                    )
                    memory_scores = diagnostics(
                        query,
                        memory_candidates,
                        profile.policy.lexical_profile(),
                    )
                    assert set(backend_scores) == set(memory_scores)
                    for uri, value in backend_scores.items():
                        assert math.isclose(
                            float(value),
                            float(memory_scores[uri]),
                            rel_tol=REFERENCE_SCORE_RTOL,
                            abs_tol=REFERENCE_SCORE_ATOL,
                        )
                checked += 1
            return {
                "scorer": descriptor.id,
                "feature_schema_version": descriptor.feature_schema_version,
                "queries_checked": checked,
            }

        def vector_contract_degradation() -> Mapping[str, object]:
            docs = list(documents[:3])
            assert len(docs) == 3
            embedder, provider, binding = _fake_vector_stack(
                docs, score_scale=1.0
            )
            require_matching_binding(embedder.describe().binding(), binding)
            assert validate_vector_index_contract((binding,), embedder.describe()) == binding
            mismatch_fields = (
                "id",
                "version",
                "fingerprint",
                "dimensions",
                "normalization",
            )
            mismatches: list[str] = []
            for field in mismatch_fields:
                if field == "dimensions":
                    changed = replace(binding, dimensions=binding.dimensions + 1)
                elif field == "fingerprint":
                    changed = replace(binding, fingerprint="1" * 64)
                else:
                    changed = replace(binding, **{field: f"x-{field}"})
                try:
                    require_matching_binding(changed, binding)
                    validate_vector_index_contract((binding,), changed)
                except CoreError as exc:
                    assert exc.code == ErrorCode.VECTOR_MODEL_MISMATCH
                    mismatches.append(field)
                else:
                    raise AssertionError(f"{field} mismatch was accepted")
            assert mismatches == list(mismatch_fields)
            try:
                validate_vector_index_contract((), embedder.describe())
            except CoreError as exc:
                assert exc.code == ErrorCode.VECTOR_MODEL_MISMATCH
            else:
                raise AssertionError("missing vector binding was accepted")
            baseline = RetrievalPipeline(
                policy=profile.policy, repository=reader
            ).search("synthetic retrieval", 5)
            degraded_responses = []
            for failing_embedder, failing_provider in (
                (replace(embedder, fail=True), provider),
                (embedder, replace(provider, fail=True)),
            ):
                response = RetrievalPipeline(
                    policy=profile.policy,
                    repository=reader,
                    embedder=failing_embedder,
                    vector_provider=failing_provider,
                    actual_embedder_binding=binding,
                    optional_vector=True,
                ).search("synthetic retrieval", 5)
                assert response.degraded is True
                assert response.warnings == ("VECTOR_UNAVAILABLE", "LEXICAL_ONLY")
                assert response.freshness_status == "DEGRADED"
                assert response.optional_legs == ("vector",)
                assert tuple(r.uri for r in response.results) == tuple(
                    r.uri for r in baseline.results
                )
                degraded_responses.append(response.warnings)
            return {
                "binding_fields_checked": list(mismatch_fields),
                "lexical_only_warnings": list(degraded_responses[0]),
                "lexical_results_preserved": True,
            }

        def session_conflicts() -> Mapping[str, object]:
            first = _turn("silo-a", "session-x", 0, "collector-a")
            second = _turn("silo-a", "session-x", 0, "collector-b")
            conflict = SessionConflict(
                silo="silo-a",
                session_id="session-x",
                source_instances=("source-a", "source-b"),
                producer_ids=("producer-a", "producer-b"),
                content_sha256_values=(first.content_sha256, second.content_sha256),
                reason="AMBIGUOUS_SESSION_SOURCE",
                detected_at=FIXED_OBSERVED_AT,
            )
            states = (
                SessionSourceState(
                    silo="silo-a",
                    session_id="session-x",
                    source_instance="source-a",
                    producer_id="producer-a",
                    complete=True,
                    turn_count=1,
                    content_sha256=first.content_sha256,
                    source_revision=None,
                    observed_at=FIXED_OBSERVED_AT,
                ),
                SessionSourceState(
                    silo="silo-a",
                    session_id="session-x",
                    source_instance="source-b",
                    producer_id="producer-b",
                    complete=True,
                    turn_count=1,
                    content_sha256=second.content_sha256,
                    source_revision=None,
                    observed_at=FIXED_OBSERVED_AT,
                ),
            )
            session_dir = work / "sessions"
            session_dir.mkdir(mode=0o700)
            session_index, _, _, _ = _build_generation(
                profile=profile,
                work=session_dir,
                documents=documents,
                batches=build_batches,
                build_id="session-conflict",
                turns=(first, second),
                session_states=states,
                session_conflicts=(conflict,),
                backend_factory=backend_factory,
            )
            session_reader = _reader_for(
                backend_factory, _config(session_dir), profile.policy, session_index
            )
            try:
                conflicts = session_reader.session_conflicts()
                assert len(conflicts) == 1
                assert conflicts[0].reason == "AMBIGUOUS_SESSION_SOURCE"
                assert session_reader.get_session("silo-a", "session-x") == ()
                stored_states = session_reader.session_source_states()
                assert len(stored_states) == 2
                assert {state.producer_id for state in stored_states} == {
                    "producer-a",
                    "producer-b",
                }
            finally:
                session_reader.close()
            return {"conflicts": 1, "winning_turns": 0}

        def reduction() -> Mapping[str, object]:
            decision = ReductionDecision(
                index_eligible=False,
                artifact_class="artifact.synthetic",
                content_class="content.synthetic",
                risk_class="risk.low",
                reasons=("reason.synthetic",),
                policy_id="reduction-synthetic",
                policy_version="1.0.0",
                policy_fingerprint="0" * 64,
            )
            target_kb = next(
                document
                for document in documents
                if document.source_instance == "kb-main"
            )
            other_kb = next(
                document
                for document in documents
                if document.source_instance == "kb-main"
                and document.uri != target_kb.uri
            )
            target = replace(target_kb, reduction=decision)
            source_docs = [target, other_kb]
            batch = _make_batch(
                "kb-main", FULL_SNAPSHOT, tuple(source_docs)
            )
            reduction_dir = work / "reduction"
            reduction_dir.mkdir(mode=0o700)
            reduction_index, _, reduction_metadata, _ = _build_generation(
                profile=profile,
                work=reduction_dir,
                documents=source_docs,
                batches=(batch,),
                build_id="reduction",
                backend_factory=backend_factory,
            )
            reduction_reader = _reader_for(
                backend_factory,
                _config(reduction_dir),
                profile.policy,
                reduction_index,
            )
            try:
                assert reduction_reader.get_document_by_uri(target.uri) is None
                assert reduction_reader.document_count() == 1
                assert reduction_metadata.document_count == 1
            finally:
                reduction_reader.close()
            return {"excluded": 1, "indexed": 1}

        def security() -> Mapping[str, object]:
            generation_dir = index_path.parent

            def snapshot() -> dict[str, tuple[int, int]]:
                result: dict[str, tuple[int, int]] = {}
                for item in generation_dir.rglob("*"):
                    info = item.lstat()
                    result[str(item.relative_to(generation_dir))] = (
                        info.st_size,
                        info.st_mtime_ns,
                    )
                return result

            before = snapshot()
            security_reader = _reader_for(
                backend_factory, _config(main_dir), profile.policy, index_path
            )
            try:
                security_reader.metadata()
                security_reader.identifier_search("'; DROP TABLE kb_docs; --", 5)
                assert (
                    security_reader.get_document_by_alias("x' OR '1'='1") is None
                )
                security_reader.lexical_candidates(
                    build_lexical_query("synthetic", profile.policy), 5
                )
                security_reader.session_conflicts()
            finally:
                security_reader.close()
            after = snapshot()
            assert before == after
            assert security_reader.document_count() == len(documents)
            if os.name == "posix" and sqlite_specific:
                assert (index_path.stat().st_mode & 0o777) == 0o400
                assert (generation_dir.stat().st_mode & 0o777) == 0o700
            return {"read_only_no_create": True, "parameterized": True}

        def failure_injection() -> Mapping[str, object]:
            incomplete = _make_batch(
                "kb-main", FULL_SNAPSHOT, (), complete=False
            )
            publishable, warnings = publication_gate((incomplete,))
            assert not publishable
            assert warnings == ("REQUIRED_SOURCE_INCOMPLETE",)
            corrupt_rejected = False
            if sqlite_specific:
                corrupt_dir = work / "corrupt" / "generations" / "corrupt"
                corrupt_dir.mkdir(parents=True)
                shutil.copyfile(index_path, corrupt_dir / DB_FILENAME)
                import sqlite3

                connection = sqlite3.connect(corrupt_dir / DB_FILENAME)
                try:
                    connection.execute("DROP TABLE kb_docs")
                    connection.commit()
                finally:
                    connection.close()
                admin = _backend_tuple(
                    backend_factory, _config(work), profile.policy, work
                )[2]
                report = admin.validate(corrupt_dir / DB_FILENAME)  # type: ignore[attr-defined]
                assert not report.valid
                corrupt_rejected = True
            missing_reader = _reader_for(
                backend_factory,
                _config(work),
                profile.policy,
                work / "does-not-exist.db",
            )
            try:
                missing_reader.metadata()  # type: ignore[attr-defined]
            except CoreError as exc:
                assert exc.code == ErrorCode.INDEX_UNAVAILABLE
            else:
                raise AssertionError("missing backend did not fail")
            return {
                "required_incomplete_aborts": True,
                "corrupt_schema_rejected": corrupt_rejected,
                "backend_outage": True,
            }

        def activation_rollback() -> Mapping[str, object]:
            activation_root = work / "activation"
            activation_root.mkdir(mode=0o700)
            config = _config(activation_root)
            active_docs = tuple(documents)
            first_index, first_plan, _, _ = _build_generation(
                profile=profile,
                work=activation_root,
                documents=active_docs,
                batches=build_batches,
                build_id="generation-a",
                backend_factory=backend_factory,
            )
            updated = replace(
                documents[0],
                body=documents[0].body + "\nupdated",
                content_sha256=fingerprint_json(
                    {"uri": documents[0].uri, "revision": "updated"}
                ),
            )
            updated_docs = tuple(
                updated if document.uri == updated.uri else document
                for document in active_docs
            )
            second_batches = _replace_batch_docs(
                build_batches,
                {
                    source: [updated if doc.uri == updated.uri else doc for doc in docs]
                    for source, docs in docs_by_source.items()
                },
            )
            second_index, _, _, _ = _build_generation(
                profile=profile,
                work=activation_root,
                documents=updated_docs,
                batches=second_batches,
                build_id="generation-b",
                active=active_docs,
                backend_factory=backend_factory,
            )
            activation = _backend_tuple(
                backend_factory, config, profile.policy, activation_root
            )[3]
            first = activation.activate("generation-a")  # type: ignore[attr-defined]
            context = Path(config.index.path)
            assert context.is_symlink()
            assert context.resolve() == first_index.resolve()
            context_reader = _reader_for(
                backend_factory, config, profile.policy, context
            )
            try:
                assert context_reader.get_document_by_uri(documents[0].uri)  # type: ignore[attr-defined]
            finally:
                context_reader.close()  # type: ignore[attr-defined]
            second = activation.activate("generation-b")
            assert context.resolve() == second_index.resolve()
            rolled = activation.rollback("generation-a")  # type: ignore[attr-defined]
            assert context.resolve() == first_index.resolve()
            assert rolled.status == "ROLLED_BACK"
            if sqlite_specific:
                bad_dir = activation_root / "generations" / "bad"
                bad_dir.mkdir(parents=True)
                shutil.copyfile(first_index, bad_dir / DB_FILENAME)
                import sqlite3

                connection = sqlite3.connect(bad_dir / DB_FILENAME)
                try:
                    connection.execute("DROP TABLE kb_docs")
                    connection.commit()
                finally:
                    connection.close()
            before = context.resolve()
            try:
                activation.activate("bad")  # type: ignore[attr-defined]
            except CoreError:
                pass
            else:
                raise AssertionError("invalid generation activated")
            assert context.resolve() == before
            current = json.loads(
                (activation_root / "current.json").read_text()
            )
            assert current["metadata_only"] is True
            old_binary_write_rejected = False
            old_binary_hash_unchanged = False
            legacy_adapter_binary_check = "NOT_RUN"
            adapter_status = "NOT_INSTALLED"
            if sqlite_specific:
                ContextDB = _legacy_adapter_contextdb()
                if ContextDB is not None:
                    adapter_status = "INSTALLED"
                    legacy_adapter_binary_check = "PASS"
                    v3_hash = file_sha256(first_index)
                    try:
                        ContextDB(first_index, readonly=False)
                    except Exception:
                        old_binary_write_rejected = True
                    else:
                        raise AssertionError("old binary opened v3 for writing")
                    old_binary_hash_unchanged = file_sha256(first_index) == v3_hash
                    assert old_binary_hash_unchanged
            return {
                "symlink": True,
                "activation": first.status,
                "rollback": rolled.status,
                "failed_validation_pointer_unchanged": True,
                "legacy_adapter_binary_check": legacy_adapter_binary_check,
                "adapter_status": adapter_status,
                "old_binary_write_rejected": old_binary_write_rejected,
                "old_binary_hash_unchanged": old_binary_hash_unchanged,
            }

        def chunk_layer() -> Mapping[str, object]:
            stored_metadata = reader.metadata()
            assert stored_metadata.chunk_count > 0
            assert stored_metadata.chunker_version == profile.policy.chunker_version
            assert stored_metadata.tokenizer_id == profile.policy.tokenizer_id
            total = 0
            for document in documents:
                chunks = reader.chunks_for_document(document.uri)
                assert chunks
                for index, chunk in enumerate(chunks):
                    assert chunk.document_uri == document.uri
                    assert chunk.ordinal == index
                    assert chunk.chunk_id == f"{document.uri}#chunk-{index}"
                    assert 0 < chunk.token_count <= 400
                    assert chunk.content_sha256 == hashlib.sha256(
                        chunk.text.encode()
                    ).hexdigest()
                    assert chunk.text.count("```") % 2 == 0
                total += len(chunks)
            assert stored_metadata.chunk_count == total
            title_terms = profile.policy.tokenize(documents[0].title)[:3]
            query_text = " ".join(title_terms) or "synthetic"
            query = build_lexical_query(query_text, profile.policy)
            candidates = reader.chunk_candidates(query, 5)
            assert candidates
            valid_uris = {document.uri for document in documents}
            assert all(candidate.document_uri in valid_uris for candidate in candidates)
            ranked_document_uris = chunk_document_uris(candidates)
            assert len(ranked_document_uris) == len(
                {candidate.document_uri for candidate in candidates}
            )
            response = RetrievalPipeline(
                policy=profile.policy, repository=reader
            ).search(query_text, 10)
            result_uris = [result.uri for result in response.results]
            assert len(result_uris) == len(set(result_uris))
            return {
                "chunk_count": total,
                "chunker_version": stored_metadata.chunker_version,
                "tokenizer_id": stored_metadata.tokenizer_id,
                "chunk_candidates": len(candidates),
                "chunk_document_uris": len(ranked_document_uris),
            }

        run_case("normalized_records", normalized_records)
        run_case("identity_aliases", identity_aliases)
        run_case("lexical_ast", lexical_ast)
        run_case("lexical_features", lexical_features)
        run_case("chunk_layer", chunk_layer)
        run_case("lexical_scorers", lexical_scorers)
        run_case("text_search_config_equality", text_search_config_equality)
        run_case("lexical_scorer_postgres_bm25", lexical_scorer_postgres_bm25)
        run_case("rrf_ranking", rrf_ranking)
        run_case("freshness_completeness", freshness_completeness)
        run_case("freshness_unknown", freshness_unknown)
        run_case("full_delta_builds", full_delta_builds)
        run_case("per_source_build_modes", per_source_build_modes)
        run_case("mixed_mode_manifest", mixed_mode_manifest)
        run_case("prune_gate", prune_gate)
        run_case("vector_order_binding", vector_order_binding)
        run_case("vector_contract_degradation", vector_contract_degradation)
        run_case("session_conflicts", session_conflicts)
        run_case("reduction", reduction)
        run_case("security", security)
        run_case("failure_injection", failure_injection)
        run_case("activation_rollback", activation_rollback)
        reader.close()

    failures = [case for case in cases if case["status"] != "PASS"]
    activation_case = next(
        (case for case in cases if case.get("id") == "activation_rollback"),
        {},
    )
    activation_details = activation_case.get("details", {})
    adapter_status = (
        activation_details.get("adapter_status")
        if isinstance(activation_details, Mapping)
        else None
    )
    report = {
        "suite": "backend",
        "contract": "storage-retrieval-v1",
        "backend": backend_id,
        "ranking_owner": "core",
        "profile": profile.profile_id,
        "core_version": CORE_VERSION,
        "status": "PASS" if not failures else "FAIL",
        "cases": cases,
        "failures": [case["id"] for case in failures],
    }
    if adapter_status == "NOT_INSTALLED":
        report["adapter_optional_checks"] = {
            "activation_rollback": "NOT_INSTALLED",
        }
    return report


__all__ = ["run_backend_suite"]