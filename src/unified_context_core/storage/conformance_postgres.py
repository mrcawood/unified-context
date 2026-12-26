"""Postgres/pgvector backend conformance suite.

Runs the backend-neutral case IDs plus WP-B cases (schema migrations, single
``text_search_config`` equality, ``postgres-bm25-v1`` scorer, vector contract
and visible degradation, per-generation HNSW create/retire, schema-drift and
validate tamper checks).  With no live client supplied it runs against the
in-memory tagged-SQL test double and labels the report
``execution_mode=offline-in-memory-fake``.  That fake now models JSONB cast
enforcement/decoded rows, unique constraints, tsquery AND/fallback, cosine
vector ordering, DDL catalog retention, and validate counts/FKs, but this is
still behavioral-model conformance, not evidence of live PostgreSQL
correctness.  Live PostgreSQL validation remains gated by explicit DSN
configuration and is reported separately by integration tests.
"""

from __future__ import annotations

import copy
from dataclasses import replace
import hashlib
import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Mapping, Sequence

from .._version import CORE_VERSION
from ..chunking import chunk_document_uris
from ..connectors.base import (
    DELTA,
    FULL_SNAPSHOT,
    plan_build,
    publication_gate,
)
from ..conformance.fixtures.generator import write_synthetic_corpus
from ..conformance.runner import (
    FIXED_OBSERVED_AT,
    _binding,
    _fake_vector_stack,
    _make_batch,
    collect_profile_documents,
    load_profile,
)
from ..errors import AmbiguousAliasError, CoreError, ErrorCode
from ..models import (
    Completeness,
    CoreConfig,
    Document,
    IndexConfig,
    IndexMetadata,
    PolicyConfig,
    PruneOutcome,
    PrunePlan,
    ReductionDecision,
    SessionConflict,
    SessionSourceState,
    SourceConfig,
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
from ..retrieval.pgvector import (
    PgVectorProvider,
    validate_vector_index_contract,
    vector_distance_query,
)
from ..retrieval.pipeline import InMemoryRepository, RetrievalPipeline
from ..retrieval.rrf import rrf_scores
from ..retrieval.vector import (
    EmbedderUnavailable,
    VectorProviderUnavailable,
    VectorQuery,
    require_matching_binding,
    validate_vector_candidates,
    vector_uri_order,
)
from ..storage.build_planner import StorageBuildPlanner, metadata_for_plan
from ..storage.conformance import (
    _freshness_status,
    _receipt_payload,
    _turn,
    _write_receipt,
)
from ..storage.postgres import (
    POSTGRES_BACKEND_ID,
    PostgresBackend,
    PostgresIndexAdmin,
    PostgresIndexReader,
    generation_locator,
)
from ..storage.postgres_memory import MemoryPostgresClient
from ..storage.postgres_schema import (
    GENERATION_SCOPED_TABLES,
    POSTGRES_TABLES,
    POSTGRES_SCHEMA_VERSION,
    drop_hnsw_ddl,
    hnsw_index_name,
    legacy_migration_report,
    per_generation_hnsw_ddl,
    postgres_schema_ddl,
    require_supported_migration_source,
)
from ..storage.receipts import evaluate_prune_gate
from ..sessions.models import filter_session_conflicts

REFERENCE_SCORE_RTOL = 0.0
REFERENCE_SCORE_ATOL = 1e-12


def _pg_config(
    work: Path,
    *,
    silo: str = "silo-a",
    restore_receipts_dir: Path | None = None,
    embedding_dimensions: int = 8,
    schema: str = "public",
) -> CoreConfig:
    return CoreConfig(
        config_version="1.0.0",
        silo=silo,
        index=IndexConfig(
            path=work / "postgres-index.locator",
            backend="postgres",
            backend_options={
                "schema": schema,
                "embedding_dimensions": embedding_dimensions,
            },
        ),
        sources=(
            SourceConfig(id="kb-main", kind="kb", root=work / "kb"),
            SourceConfig(id="git-main", kind="git", root=work / "git"),
            SourceConfig(
                id="workstreams-main", kind="workstream", root=work / "workstreams"
            ),
        ),
        policy_scopes={"default": PolicyConfig(builtin="generic-v1")},
        default_policy_ref="default",
        restore_receipts_dir=restore_receipts_dir,
    )


def _reader_for(
    config: CoreConfig,
    policy: object,
    locator: str,
    client: MemoryPostgresClient,
) -> PostgresIndexReader:
    return PostgresIndexReader(
        locator, config=config, client=client, policy=policy
    )


def _build_generation(
    *,
    profile: object,
    work: Path,
    documents: Sequence[Document],
    batches: Sequence[object],
    build_id: str,
    client: MemoryPostgresClient,
    config: CoreConfig | None = None,
    active: Sequence[Document] = (),
    turns: Sequence[Turn] = (),
    session_states: Sequence[SessionSourceState] = (),
    session_conflicts: Sequence[SessionConflict] = (),
    chunks: Sequence[object] | None = None,
    embedder: object | None = None,
    embedder_bindings: Sequence[object] = (),
):
    planner = StorageBuildPlanner(silo="silo-a")
    plan = planner.plan(active, tuple(batches))
    plan = replace(
        plan,
        turns=tuple(turns),
        session_states=tuple(session_states),
        session_conflicts=tuple(session_conflicts),
    )
    config = config if config is not None else _pg_config(work)
    metadata = metadata_for_plan(
        build_id=build_id,
        built_at=FIXED_OBSERVED_AT,
        config=config,
        policy_fingerprint=profile.policy.describe().fingerprint,
        plan=plan,
        documents=plan.documents,
        turns=plan.turns,
        embedder_bindings=tuple(embedder_bindings),
    )
    destination = work / "generations" / build_id
    backend = PostgresBackend(
        config=config,
        policy=profile.policy,
        work_dir=work,
        client=client,
        embedder=embedder,
    )
    if chunks is None:
        receipt = backend.writer.build(
            plan, plan.documents, plan.turns, metadata, destination
        )
    else:
        receipt = backend.writer.build(
            plan, plan.documents, plan.turns, metadata, destination, chunks=chunks
        )
    reader = _reader_for(config, profile.policy, receipt.index_path, client)
    return receipt.index_path, plan, reader.metadata(), receipt, reader


def _replace_batch_docs(batches, docs_by_source):
    return tuple(
        replace(batch, documents=tuple(docs_by_source.get(batch.state.source_instance, ())))
        for batch in batches
    )


class _FakeVectorClient:
    def __init__(self, rows: list[Mapping[str, object]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    def fetchall(self, sql: str, params: Sequence[object] = ()):
        self.calls.append((sql, tuple(params)))
        return self.rows


def run_postgres_suite(
    profile_name: str = "generic-v1",
    *,
    fixtures: str | Path | None = None,
    client: MemoryPostgresClient | None = None,
) -> dict[str, object]:
    profile = load_profile(profile_name)
    client = client or MemoryPostgresClient()
    backend_id = "postgres"
    execution_mode = "offline-in-memory-fake"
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

    import tempfile

    with tempfile.TemporaryDirectory(prefix="uc-pg-conformance-") as temporary:
        root = Path(temporary)
        corpus = root / "corpus"
        if fixtures is None:
            write_synthetic_corpus(corpus)
        else:
            corpus = Path(fixtures)
        documents, batches = collect_profile_documents(profile, corpus)
        documents = tuple(
            sorted(documents, key=lambda item: (item.source_instance, item.uri))
        )
        work = root / "work"
        work.mkdir(mode=0o700)
        main_dir = work / "main"
        main_dir.mkdir(mode=0o700)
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
        config = _pg_config(main_dir)
        index_path, plan, metadata, receipt, reader = _build_generation(
            profile=profile,
            work=main_dir,
            documents=documents,
            batches=build_batches,
            build_id="backend-main",
            client=client,
            config=config,
        )

        def normalized_records() -> Mapping[str, object]:
            assert reader.document_count() == len(documents)
            for document in documents:
                stored = reader.get_document_by_uri(document.uri)
                assert stored is not None
                assert stored.to_dict() == document.to_dict()
            assert metadata.storage_schema_version == POSTGRES_SCHEMA_VERSION
            assert receipt.index_path.startswith("postgres:generation/")
            return {
                "document_count": len(documents),
                "schema_version": metadata.storage_schema_version,
                "backend_id": metadata.backend_id,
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
            checked = 0
            for text in ("synthetic retrieval", "portable lexical contract phrase"):
                query = build_lexical_query(text, profile.policy)
                backend_candidates = reader.lexical_candidates(query, 50)
                memory_candidates = memory.lexical_candidates(query, 50)
                assert tuple(c.uri for c in backend_candidates) == tuple(
                    c.uri for c in memory_candidates
                )
                tokens_by_uri = {
                    document.uri: tuple(
                        profile.policy.tokenize(f"{document.title}\n{document.body}")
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
                    assert stats.document_count == int(reference_stats["document_count"])
                    assert stats.average_document_length == float(
                        reference_stats["average_document_length"]
                    )
                    assert {
                        item.term: item.frequency for item in stats.document_frequency
                    } == reference_stats["document_frequency"]
                    assert {
                        item.term: item.frequency for item in stats.collection_frequency
                    } == reference_stats["collection_frequency"]
                    checked += 1
            return {"candidates_checked": checked}

        def _reference_statistics(tokenized_documents, query_terms):
            document_count = len(tokenized_documents)
            lengths = [len(tokens) for tokens in tokenized_documents]
            average = sum(lengths) / document_count if document_count else 0.0
            unique_terms = sorted(set(query_terms))
            df = {term: 0 for term in unique_terms}
            cf = {term: 0 for term in unique_terms}
            for tokens in tokenized_documents:
                counts: dict[str, int] = {}
                for token in tokens:
                    counts[token] = counts.get(token, 0) + 1
                for term in unique_terms:
                    if counts.get(term, 0):
                        df[term] += 1
                        cf[term] += counts[term]
            return {
                "document_count": document_count,
                "average_document_length": average,
                "document_frequency": df,
                "collection_frequency": cf,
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
                total += len(chunks)
            assert stored_metadata.chunk_count == total
            all_chunks = reader.all_chunks()
            assert len(all_chunks) == total
            chunk_ids = [chunk.chunk_id for chunk in all_chunks]
            assert len(chunk_ids) == len(set(chunk_ids))
            for chunk in all_chunks:
                assert chunk.content_sha256 == hashlib.sha256(
                    chunk.text.encode()
                ).hexdigest()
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
                "all_chunks_count": len(all_chunks),
                "chunker_version": stored_metadata.chunker_version,
                "tokenizer_id": stored_metadata.tokenizer_id,
            }

        def lexical_scorers() -> Mapping[str, object]:
            memory = InMemoryRepository(documents, profile.policy)
            for scorer_id in (PORTABLE_BM25, SQLITE_BM25, POSTGRES_BM25):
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
            return {"scorers": [PORTABLE_BM25, SQLITE_BM25, POSTGRES_BM25]}

        def text_search_config_equality() -> Mapping[str, object]:
            lexical_profile = profile.policy.lexical_profile()
            index_config = lexical_index_config(lexical_profile)
            assert index_config["text_search_config"] == "english"
            assert metadata.policy_fingerprint == profile.policy.describe().fingerprint
            probes = [
                " ".join(profile.policy.tokenize(documents[0].title)[:3])
                or "synthetic",
                "portable lexical contract",
            ]
            for text in probes:
                query = build_lexical_query(text, profile.policy)
                query_config = lexical_query_config(query)
                assert query_config == index_config["text_search_config"]
                assert query.text_search_config == lexical_profile.text_search_config
                candidates = reader.lexical_candidates(query, 50)
                assert candidates
                assert reader.last_index_config["text_search_config"] == query_config
                assert reader.last_query_config == query_config
                assert query.profile_fingerprint == profile_fingerprint(lexical_profile)
            mismatched = replace(
                build_lexical_query("synthetic", profile.policy),
                text_search_config="simple",
            )
            try:
                reader.lexical_candidates(mismatched, 5)
            except CoreError as exc:
                assert exc.reason == "TEXT_SEARCH_CONFIG_MISMATCH"
            else:
                raise AssertionError("query/index config mismatch was accepted")
            ddl = "\n".join(
                postgres_schema_ddl(
                    text_search_config=index_config["text_search_config"],
                    embedding_dimensions=8,
                )
            )
            assert ddl.count("tsv tsvector GENERATED ALWAYS AS") == 3
            assert "to_tsvector('english'::regconfig" in ddl
            assert "uc_document_tsv_gin" in ddl and "USING gin (tsv)" in ddl
            return {
                "text_search_config": index_config["text_search_config"],
                "index_equals_query": True,
                "mismatch_rejected": True,
                "single_tsvector_per_table": True,
            }

        def lexical_scorer_postgres_bm25() -> Mapping[str, object]:
            memory = InMemoryRepository(documents, profile.policy)
            scorer = scorer_for(POSTGRES_BM25)
            descriptor = scorer.describe()
            assert descriptor.id == POSTGRES_BM25
            checked = 0
            for text in ("synthetic retrieval", "portable lexical contract phrase"):
                query = build_lexical_query(text, profile.policy)
                backend_candidates = reader.lexical_candidates(query, 50)
                memory_candidates = memory.lexical_candidates(query, 50)
                assert scorer.score(
                    query, backend_candidates, profile.policy.lexical_profile()
                ) == scorer.score(
                    query, memory_candidates, profile.policy.lexical_profile()
                )
                checked += 1
            return {
                "scorer": descriptor.id,
                "version": descriptor.version,
                "queries_checked": checked,
            }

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
            return {"source_states": len(metadata.source_states)}

        def freshness_unknown() -> Mapping[str, object]:
            status = _freshness_status(metadata, FIXED_OBSERVED_AT)
            assert status == "UNKNOWN"
            return {"status": status}

        def full_delta_builds() -> Mapping[str, object]:
            kb_docs = [d for d in documents if d.source_kind == "kb"]
            git_docs = [d for d in documents if d.source_kind == "git"]
            active = (kb_docs[0], kb_docs[1], git_docs[0])
            new_doc = replace(
                kb_docs[1],
                native_id="delta-new",
                uri=kb_docs[1].uri.rsplit(":", 1)[0] + ":delta-new",
                content_sha256="f" * 64,
            )
            kb_batch = _make_batch("kb-main", FULL_SNAPSHOT, (kb_docs[1], new_doc))
            git_batch = _make_batch(
                "git-main", DELTA, (), explicit_deletions=(git_docs[0].uri,)
            )
            transition = plan_build(active, (kb_batch, git_batch), build_id="full-delta")
            assert transition.absence_candidate_uris == (kb_docs[0].uri,)
            assert transition.explicit_deletion_uris == (git_docs[0].uri,)
            return {
                "absence_candidates": transition.absence_candidates,
                "explicit_deletions": transition.explicit_deletions,
                "carry_forward": transition.carry_forward,
            }

        def per_source_build_modes() -> Mapping[str, object]:
            kb_docs = [d for d in documents if d.source_kind == "kb"]
            git_docs = [d for d in documents if d.source_kind == "git"]
            active = (kb_docs[0], git_docs[0])
            kb_batch = _make_batch("kb-main", FULL_SNAPSHOT, (kb_docs[1],))
            git_batch = _make_batch("git-main", DELTA, ())
            mixed = plan_build(active, (kb_batch, git_batch), build_id="mixed")
            assert dict(mixed.source_modes) == {
                "git-main": DELTA,
                "kb-main": FULL_SNAPSHOT,
            }
            assert mixed.absence_candidate_uris == (kb_docs[0].uri,)
            return {"source_modes": dict(mixed.source_modes)}

        def mixed_mode_manifest() -> Mapping[str, object]:
            kb_docs = [d for d in documents if d.source_kind == "kb"]
            git_docs = [d for d in documents if d.source_kind == "git"]
            active = (kb_docs[0], git_docs[0])
            kb_batch = _make_batch("kb-main", FULL_SNAPSHOT, (kb_docs[1],))
            git_batch = _make_batch("git-main", DELTA, ())
            mixed_dir = work / "mixed"
            mixed_dir.mkdir(mode=0o700)
            mixed_locator, mixed_plan, mixed_metadata, mixed_receipt, mixed_reader = (
                _build_generation(
                    profile=profile,
                    work=mixed_dir,
                    documents=documents,
                    batches=(kb_batch, git_batch),
                    build_id="mixed-manifest",
                    active=active,
                    client=client,
                )
            )
            manifest_path = Path(mixed_receipt.manifest_path)
            manifest = json.loads(manifest_path.read_text())
            assert manifest["build_modes"] == dict(mixed_plan.source_modes)
            assert dict(mixed_metadata.build_modes) == dict(mixed_plan.source_modes)
            assert set(manifest["build_modes"].values()) == {FULL_SNAPSHOT, DELTA}
            return {"build_modes": manifest["build_modes"]}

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
                replace(base_plan, outcome=PruneOutcome("BLOCKED_INCOMPLETE_SCAN")),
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
                    plan=base_plan, expires_at="2025-01-01T00:00:00+00:00"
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
                receipts, _receipt_payload(plan=base_plan, realm="silo-b")
            )
            statuses["wrong_realm_receipt"] = evaluate_prune_gate(
                base_plan,
                receipt_path=wrong,
                restore_receipts_dir=receipts,
                authorize_first_prune=True,
                now=now,
            ).status
            valid = _write_receipt(receipts, _receipt_payload(plan=base_plan))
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
                "first_prune_unauthorized": "BLOCKED_FIRST_PRUNE_UNAUTHORIZED",
                "complete_fresh_authorized": "READY",
            }
            return statuses

        def vector_order_binding() -> Mapping[str, object]:
            docs = list(documents[:3])
            embedder, provider_a, binding = _fake_vector_stack(docs, score_scale=1.0)
            _, provider_b, _ = _fake_vector_stack(docs, score_scale=9.0)
            query = VectorQuery(
                text="synthetic vector query", limit=3, policy_fingerprint="0" * 64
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
            try:
                require_matching_binding(
                    _binding("model-a", dimensions=8),
                    _binding("model-b", dimensions=8),
                )
            except CoreError as exc:
                assert exc.code == ErrorCode.VECTOR_MODEL_MISMATCH
            else:
                raise AssertionError("embedder mismatch was accepted")
            return {
                "list_position_only": True,
                "binding": "VECTOR_MODEL_MISMATCH",
                "provider_order_preserved": True,
            }

        def vector_contract_degradation() -> Mapping[str, object]:
            docs = list(documents[:3])
            embedder, provider, binding = _fake_vector_stack(docs, score_scale=1.0)
            assert validate_vector_index_contract((binding,), embedder.describe()) == binding
            mismatches: list[str] = []
            for field in ("id", "version", "fingerprint", "dimensions", "normalization"):
                if field == "dimensions":
                    changed = replace(binding, dimensions=binding.dimensions + 1)
                elif field == "fingerprint":
                    changed = replace(binding, fingerprint="1" * 64)
                else:
                    changed = replace(binding, **{field: f"x-{field}"})
                try:
                    validate_vector_index_contract((binding,), changed)
                except CoreError as exc:
                    assert exc.code == ErrorCode.VECTOR_MODEL_MISMATCH
                    mismatches.append(field)
                else:
                    raise AssertionError(f"{field} mismatch was accepted")
            assert mismatches == [
                "id",
                "version",
                "fingerprint",
                "dimensions",
                "normalization",
            ]
            try:
                validate_vector_index_contract((), embedder.describe())
            except CoreError as exc:
                assert exc.code == ErrorCode.VECTOR_MODEL_MISMATCH
            else:
                raise AssertionError("missing binding accepted")
            baseline = RetrievalPipeline(
                policy=profile.policy, repository=reader
            ).search("synthetic retrieval", 5)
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
                assert tuple(r.uri for r in response.results) == tuple(
                    r.uri for r in baseline.results
                )
            # PgVectorProvider ANN SQL contract and failure typing.
            fake_client = _FakeVectorClient(
                [
                    {"uri": docs[0].uri, "distance": 0.1},
                    {"uri": docs[0].uri, "distance": 0.2},
                    {"uri": docs[1].uri, "distance": 0.3},
                ]
            )
            pg_provider = PgVectorProvider(
                fake_client, generation_id="backend-main", binding=binding
            )
            descriptor = pg_provider.describe()
            assert descriptor.id == "pgvector"
            assert descriptor.backend_id == "postgres"
            assert descriptor.metric == "cosine"
            query = VectorQuery(
                text="vector probe", limit=2, policy_fingerprint="0" * 64
            )
            embedding = embedder.embed_query(query)
            candidates = pg_provider.candidates(query, embedding, 2)
            assert tuple(c.uri for c in candidates) == (
                docs[0].uri,
                docs[1].uri,
            )
            sql = fake_client.calls[-1][0]
            assert "ORDER BY embedding <=> %s::vector" in sql
            assert "ts_rank" not in sql and "bm25" not in sql
            assert sql == vector_distance_query()
            try:
                pg_provider.candidates(query, embedding[:-1], 2)
            except CoreError as exc:
                assert exc.code == ErrorCode.VECTOR_MODEL_MISMATCH
            else:
                raise AssertionError("wrong vector dimensions accepted")
            try:
                PgVectorProvider(
                    None, generation_id="backend-main", binding=binding
                ).candidates(query, embedding, 2)
            except VectorProviderUnavailable:
                pass
            else:
                raise AssertionError("unavailable provider did not degrade")
            return {
                "binding_fields_checked": mismatches,
                "lexical_only_warnings": ["VECTOR_UNAVAILABLE", "LEXICAL_ONLY"],
                "pgvector_descriptor": descriptor.to_dict(),
                "provider_sql_rank_free": True,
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
            locator, _, _, _, session_reader = _build_generation(
                profile=profile,
                work=session_dir,
                documents=documents,
                batches=build_batches,
                build_id="session-conflict",
                client=client,
                turns=(first, second),
                session_states=states,
                session_conflicts=(conflict,),
            )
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
                d for d in documents if d.source_instance == "kb-main"
            )
            other_kb = next(
                d
                for d in documents
                if d.source_instance == "kb-main" and d.uri != target_kb.uri
            )
            target = replace(target_kb, reduction=decision)
            source_docs = [target, other_kb]
            batch = _make_batch("kb-main", FULL_SNAPSHOT, tuple(source_docs))
            reduction_dir = work / "reduction"
            reduction_dir.mkdir(mode=0o700)
            locator, _, reduction_metadata, _, reduction_reader = _build_generation(
                profile=profile,
                work=reduction_dir,
                documents=source_docs,
                batches=(batch,),
                build_id="reduction",
                client=client,
            )
            assert reduction_reader.get_document_by_uri(target.uri) is None
            assert reduction_reader.document_count() == 1
            assert reduction_metadata.document_count == 1
            return {"excluded": 1, "indexed": 1}

        def security() -> Mapping[str, object]:
            generation = copy.deepcopy(client.generations["backend-main"])
            before_statements = len(client.statements)
            assert reader.metadata()
            assert reader.identifier_search("'; DROP TABLE uc_document; --", 5) == ()
            assert reader.get_document_by_alias("x' OR '1'='1") is None
            reader.lexical_candidates(
                build_lexical_query("synthetic", profile.policy), 5
            )
            reader.session_conflicts()
            after = client.generations["backend-main"]
            assert generation == copy.deepcopy(after)
            assert reader.document_count() == len(documents)
            recent = client.statements[before_statements:]
            alias_calls = [
                params for tag, params in recent if tag == "select_alias_uris"
            ]
            assert alias_calls and "x' OR '1'='1" in alias_calls[-1]
            return {"read_only_no_mutation": True, "parameterized": True}

        def failure_injection() -> Mapping[str, object]:
            incomplete = _make_batch("kb-main", FULL_SNAPSHOT, (), complete=False)
            publishable, warnings = publication_gate((incomplete,))
            assert not publishable
            assert warnings == ("REQUIRED_SOURCE_INCOMPLETE",)
            corrupt_dir = work / "corrupt"
            corrupt_dir.mkdir(mode=0o700)
            corrupt_client = MemoryPostgresClient()
            corrupt_locator, _, _, _, _ = _build_generation(
                profile=profile,
                work=corrupt_dir,
                documents=documents,
                batches=build_batches,
                build_id="corrupt-gen",
                client=corrupt_client,
            )
            corrupt_client.generations["corrupt-gen"]["schema_version"] = "2.0.0"
            admin = PostgresIndexAdmin(
                policy=profile.policy,
                config=_pg_config(corrupt_dir),
                client=corrupt_client,
            )
            report = admin.validate(corrupt_locator)
            assert not report.valid
            corrupt_reader = PostgresIndexReader(
                corrupt_locator,
                config=_pg_config(corrupt_dir),
                client=corrupt_client,
                policy=profile.policy,
            )
            try:
                corrupt_reader.metadata()
            except CoreError as exc:
                assert exc.code == ErrorCode.INDEX_SCHEMA_UNSUPPORTED
            else:
                raise AssertionError("legacy schema was read")
            missing_reader = PostgresIndexReader(
                generation_locator("does-not-exist"),
                config=_pg_config(work),
                client=client,
                policy=profile.policy,
            )
            try:
                missing_reader.metadata()
            except CoreError as exc:
                assert exc.code == ErrorCode.INDEX_UNAVAILABLE
            else:
                raise AssertionError("missing generation did not fail")
            return {
                "required_incomplete_aborts": True,
                "corrupt_schema_rejected": True,
                "backend_outage": True,
            }

        def activation_rollback() -> Mapping[str, object]:
            activation_root = work / "activation"
            activation_root.mkdir(mode=0o700)
            receipts_dir = activation_root / "receipts"
            activation_config = _pg_config(
                activation_root, restore_receipts_dir=receipts_dir
            )
            activation_client = MemoryPostgresClient()
            active_docs = tuple(documents)
            first_locator, _, _, _, _ = _build_generation(
                profile=profile,
                work=activation_root,
                documents=active_docs,
                batches=build_batches,
                build_id="generation-a",
                client=activation_client,
                config=activation_config,
            )
            updated = replace(
                documents[0],
                body=documents[0].body + "\nupdated",
                content_sha256=hashlib.sha256(
                    (documents[0].body + "\nupdated").encode()
                ).hexdigest(),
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
            second_locator, _, _, _, _ = _build_generation(
                profile=profile,
                work=activation_root,
                documents=updated_docs,
                batches=second_batches,
                build_id="generation-b",
                active=active_docs,
                client=activation_client,
                config=activation_config,
            )
            backend = PostgresBackend(
                config=activation_config,
                policy=profile.policy,
                work_dir=activation_root,
                client=activation_client,
            )
            activation = backend.activation
            first = activation.activate("generation-a")
            assert first.status == "ACTIVATED"
            assert activation_client.activation["active_build_id"] == "generation-a"
            active_reader = PostgresIndexReader(
                None,
                config=activation_config,
                client=activation_client,
                policy=profile.policy,
            )
            assert active_reader.get_document_by_uri(documents[0].uri)
            second = activation.activate("generation-b")
            assert second.status == "ACTIVATED"
            assert activation_client.activation["active_build_id"] == "generation-b"
            rolled = activation.rollback("generation-a")
            assert rolled.status == "ROLLED_BACK"
            assert activation_client.activation["active_build_id"] == "generation-a"
            assert activation_client.activation["previous_build_id"] == "generation-b"
            before = copy.deepcopy(activation_client.activation)
            try:
                activation.activate("bad")
            except CoreError:
                pass
            else:
                raise AssertionError("invalid generation activated")
            assert activation_client.activation == before
            # Prune gate on a transition containing deletions.
            kb_docs = [d for d in documents if d.source_kind == "kb"]
            prune_batch = _make_batch("kb-main", FULL_SNAPSHOT, (kb_docs[0],))
            prune_locator, _, prune_metadata, _, _ = _build_generation(
                profile=profile,
                work=activation_root,
                documents=documents,
                batches=(prune_batch,),
                build_id="generation-prune",
                active=active_docs,
                client=activation_client,
                config=activation_config,
            )
            try:
                activation.activate("generation-prune")
            except CoreError as exc:
                assert exc.code == ErrorCode.PRUNE_BLOCKED
                assert exc.reason == "BLOCKED_NO_RESTORE_RECEIPT"
            else:
                raise AssertionError("prune without receipt succeeded")
            receipt_plan = replace(prune_metadata.prune_plan, build_id="generation-prune")
            receipt_path = _write_receipt(
                receipts_dir,
                _receipt_payload(
                    plan=receipt_plan,
                    realm="silo-a",
                    store="context-index",
                    expires_at="2030-01-01T00:00:00+00:00",
                ),
            )
            pruned = activation.activate(
                "generation-prune",
                restore_receipt=receipt_path,
                authorize_first_prune=True,
            )
            assert pruned.status == "PRUNED"
            assert activation_client.activation["active_build_id"] == "generation-prune"
            return {
                "pointer_flip": True,
                "activation": first.status,
                "rollback": rolled.status,
                "failed_validation_pointer_unchanged": True,
                "prune_gate_blocked_without_receipt": True,
                "prune_with_receipt": pruned.status,
            }

        def postgres_schema_contract() -> Mapping[str, object]:
            ddl = postgres_schema_ddl(
                text_search_config="english", embedding_dimensions=1024
            )
            joined = "\n".join(ddl)
            for table in POSTGRES_TABLES:
                assert f"uc_{table.removeprefix('uc_')}" in joined
                assert table in joined
            for table in GENERATION_SCOPED_TABLES:
                marker = f"CREATE TABLE IF NOT EXISTS public.{table} ("
                start = joined.index(marker)
                end = joined.index("\n)", start)
                body = joined[start:end]
                first_column = body.splitlines()[1].strip()
                assert first_column.startswith("generation_id TEXT NOT NULL"), table
                assert "PRIMARY KEY (generation_id" in body, table
            assert "PRIMARY KEY (generation_id, uri)" in joined
            assert "db_sha256 TEXT NOT NULL" in joined
            assert "uc_document_alias_lookup ON public.uc_document_alias (generation_id, alias)" in joined
            assert "uc_document_uri_trgm" in joined
            assert "gin_trgm_ops" in joined
            assert "uc_document_native_id_trgm" in joined
            assert "uc_document_display_path_trgm" in joined
            assert "uc_document_source_tier_btree" in joined
            assert "(generation_id, source_kind, authority_tier)" in joined
            assert "CREATE INDEX IF NOT EXISTS uc_document_tsv_gin" in joined
            assert "USING gin (tsv)" in joined
            assert "uc_activation" in joined and "PRIMARY KEY CHECK (id = 1)" in joined
            assert POSTGRES_SCHEMA_VERSION == "3.1.0"
            assert "tsvector" in joined
            assert joined.count("tsv tsvector GENERATED ALWAYS AS") == 3
            assert "ts_rank" not in joined
            return {
                "tables": len(POSTGRES_TABLES),
                "generation_scoped_tables": len(GENERATION_SCOPED_TABLES),
                "schema_version": POSTGRES_SCHEMA_VERSION,
                "single_tsvector": True,
                "trigram_indexes": 4,
                "btree": "(generation_id, source_kind, authority_tier)",
            }

        def postgres_hnsw_index() -> Mapping[str, object]:
            hnsw_dir = work / "hnsw"
            hnsw_dir.mkdir(mode=0o700)
            hnsw_client = MemoryPostgresClient()
            embedder, _, binding = _fake_vector_stack(
                list(documents[:3]), score_scale=1.0
            )
            locator, _, hnsw_metadata, hnsw_receipt, hnsw_reader = _build_generation(
                profile=profile,
                work=hnsw_dir,
                documents=documents,
                batches=build_batches,
                build_id="hnsw-gen",
                client=hnsw_client,
                embedder=embedder,
                embedder_bindings=(binding,),
            )
            generation = hnsw_client.generations["hnsw-gen"]
            expected_name = hnsw_index_name("hnsw-gen")
            assert generation["hnsw_index_name"] == expected_name
            assert expected_name in generation["hnsw_indexes"]
            hnsw_statements = [
                sql for sql in hnsw_client.raw_statements if "USING hnsw" in sql
            ]
            assert hnsw_statements
            assert "USING hnsw (embedding vector_cosine_ops)" in hnsw_statements[0]
            assert "WHERE generation_id = 'hnsw-gen'" in hnsw_statements[0]
            assert "m = 16" in hnsw_statements[0] and "ef_construction = 64" in hnsw_statements[0]
            assert hnsw_metadata.embedder_bindings == (binding,)
            assert hnsw_reader.require_embedder_contract(embedder.describe()) == binding
            wrong_binding = replace(binding, fingerprint="1" * 64)
            try:
                hnsw_reader.require_embedder_contract(wrong_binding)
            except CoreError as exc:
                assert exc.code == ErrorCode.VECTOR_MODEL_MISMATCH
            else:
                raise AssertionError("vector binding mismatch accepted")
            assert all(
                chunk["embedding"] is not None for chunk in generation["chunks"]
            )
            # A generation built without embeddings does not get an index.
            plain_locator, _, _, _, _ = _build_generation(
                profile=profile,
                work=hnsw_dir / "plain",
                documents=documents,
                batches=build_batches,
                build_id="plain-gen",
                client=hnsw_client,
            )
            plain_generation = hnsw_client.generations["plain-gen"]
            assert plain_generation["hnsw_index_name"] is None
            assert plain_generation["hnsw_indexes"] == []
            assert hnsw_index_name("hnsw-gen") != hnsw_index_name("plain-gen")
            assert "WHERE generation_id = 'hnsw-gen'" in per_generation_hnsw_ddl(
                "hnsw-gen"
            )
            assert "DROP INDEX IF EXISTS public." + expected_name in drop_hnsw_ddl(
                "hnsw-gen"
            )
            return {
                "hnsw_index": expected_name,
                "vector_cosine_ops": True,
                "partial_per_generation": True,
                "indexes_dropped_on_retire_ddl": True,
            }

        def postgres_legacy_migration_rejected() -> Mapping[str, object]:
            rejected: list[str] = []
            for version in ("1.0.0", "1.2.3", "2.0.0", "2.9.9"):
                try:
                    require_supported_migration_source(version)
                except CoreError as exc:
                    assert exc.code == ErrorCode.INDEX_SCHEMA_UNSUPPORTED
                    assert exc.reason == "LEGACY_MIGRATION_UNSUPPORTED"
                    rejected.append(version)
                else:
                    raise AssertionError(f"legacy schema {version} accepted")
            assert require_supported_migration_source("3.1.0") == "3.1.0"
            report = legacy_migration_report("1.2.3")
            assert report["status"] == "REJECTED"
            assert report["reason"] == "LEGACY_MIGRATION_UNSUPPORTED"
            legacy_client = MemoryPostgresClient()
            legacy_dir = work / "legacy"
            legacy_dir.mkdir(mode=0o700)
            locator, _, _, _, _ = _build_generation(
                profile=profile,
                work=legacy_dir,
                documents=documents,
                batches=build_batches,
                build_id="legacy-source",
                client=legacy_client,
            )
            legacy_client.generations["legacy-source"]["schema_version"] = "2.0.0"
            admin = PostgresIndexAdmin(
                policy=profile.policy,
                config=_pg_config(legacy_dir),
                client=legacy_client,
            )
            try:
                admin.migrate_side_by_side(locator, legacy_dir / "destination")
            except CoreError as exc:
                assert exc.code == ErrorCode.INDEX_SCHEMA_UNSUPPORTED
                assert exc.reason == "LEGACY_MIGRATION_UNSUPPORTED"
            else:
                raise AssertionError("legacy generation migration accepted")
            try:
                admin.migrate_side_by_side("2.0.0", legacy_dir / "destination")
            except CoreError as exc:
                assert exc.code == ErrorCode.INDEX_SCHEMA_UNSUPPORTED
                assert exc.reason == "LEGACY_MIGRATION_UNSUPPORTED"
            else:
                raise AssertionError("legacy version string accepted")
            return {
                "rejected_versions": rejected,
                "supported_schema": POSTGRES_SCHEMA_VERSION,
                "legacy_locator_rejected": True,
            }

        def postgres_fake_realism() -> Mapping[str, object]:
            generation = client.generations["backend-main"]
            assert isinstance(generation["documents"][0]["identifiers"], list)
            assert isinstance(generation["documents"][0]["metadata"], dict)
            assert isinstance(
                generation["documents"][0]["term_frequencies"], dict
            )
            tsv_rows = client.fetchall(
                "/* uc:lexical_tsv_candidates */ SELECT generation_id, uri, seq, "
                "title, body, token_count, term_frequencies FROM public.uc_document "
                "WHERE generation_id = %s AND tsv @@ plainto_tsquery(%s::regconfig, %s) "
                "ORDER BY seq LIMIT %s",
                ("backend-main", "english", "synthetic retrieval", 50),
            )
            fallback_rows = client.fetchall(
                "/* uc:lexical_fallback_candidates */ SELECT generation_id, uri, "
                "seq, title, body, token_count, term_frequencies FROM public.uc_document "
                "WHERE generation_id = %s AND term_frequencies ?| %s ORDER BY seq LIMIT %s",
                ("backend-main", ["retrieval", "synthetic"], 50),
            )
            tsv_uris = {row["uri"] for row in tsv_rows}
            fallback_uris = {row["uri"] for row in fallback_rows}
            assert tsv_uris and tsv_uris < fallback_uris
            for row in tsv_rows:
                text = f"{row['title']} {row['body']}".lower()
                assert "synthetic" in text and "retrieval" in text
            existing_alias = generation["aliases"][0]
            try:
                client.execute(
                    "/* uc:insert_alias */ INSERT INTO public.uc_document_alias("
                    "generation_id, alias, doc_uri, alias_kind, seq) "
                    "VALUES (%s,%s,%s,%s,%s)",
                    (
                        existing_alias["generation_id"],
                        existing_alias["alias"],
                        existing_alias["doc_uri"],
                        existing_alias["alias_kind"],
                        1,
                    ),
                )
            except CoreError as exc:
                assert exc.reason == "UNIQUE_VIOLATION"
            else:
                raise AssertionError("duplicate alias constraint was not enforced")
            try:
                client.execute(
                    "/* uc:insert_document */ INSERT INTO public.uc_document(x) VALUES (%s)",
                    (),
                )
            except RuntimeError as exc:
                assert "missing jsonb cast" in str(exc)
            else:
                raise AssertionError("missing jsonb cast was not detected")
            embedder, _, binding = _fake_vector_stack(
                list(documents[:3]), score_scale=1.0
            )
            realism_dir = work / "realism"
            realism_dir.mkdir(mode=0o700)
            locator, _, _, _, _ = _build_generation(
                profile=profile,
                work=realism_dir,
                documents=documents,
                batches=build_batches,
                build_id="realism-vector",
                client=client,
                embedder=embedder,
                embedder_bindings=(binding,),
            )
            stored_embedding = client.generations["realism-vector"]["chunks"][0][
                "embedding"
            ]
            assert isinstance(stored_embedding, str)
            vector_rows = client.fetchall(
                "/* uc:vector_candidates */ SELECT document_uri AS uri, "
                "embedding <=> %s::vector AS distance FROM public.uc_chunk "
                "WHERE generation_id = %s AND embedding IS NOT NULL "
                "ORDER BY embedding <=> %s::vector LIMIT %s",
                (stored_embedding, "realism-vector", stored_embedding, 5),
            )
            assert vector_rows
            assert abs(float(vector_rows[0]["distance"])) < 1e-9
            return {
                "jsonb_decoded": True,
                "tsv_and_matches": len(tsv_rows),
                "fallback_or_matches": len(fallback_rows),
                "unique_constraint": True,
                "jsonb_cast_check": True,
                "vector_distance_ordered": True,
            }

        def postgres_validate_integrity() -> Mapping[str, object]:
            validate_dir = work / "validate"
            validate_dir.mkdir(mode=0o700)
            validate_client = MemoryPostgresClient()
            locator, _, _, _, _ = _build_generation(
                profile=profile,
                work=validate_dir,
                documents=documents,
                batches=build_batches,
                build_id="validate-gen",
                client=validate_client,
                turns=(_turn("silo-a", "validate-session", 0, "validate turn"),),
            )
            validate_config = _pg_config(validate_dir)
            admin = PostgresIndexAdmin(
                policy=profile.policy,
                config=validate_config,
                client=validate_client,
            )
            baseline = admin.validate(locator)
            assert baseline.valid, baseline.errors
            assert baseline.foreign_key_check == "PASS"
            assert baseline.fts_document_count == baseline.document_count
            assert baseline.session_fts_count == baseline.session_turn_count
            assert baseline.db_sha256
            assert baseline.db_sha256 == baseline.manifest_db_sha256
            for check in (
                "read_query",
                "document_fts_count",
                "chunk_fts_count",
                "session_fts_count",
                "foreign_key_check",
                "metadata_valid",
                "manifest_hash",
                "db_hash_matches",
                "content_hashes_present",
                "chunk_content_hashes_valid",
            ):
                assert baseline.checks[check], check
            snapshot = copy.deepcopy(validate_client.generations["validate-gen"])

            def _restore() -> None:
                validate_client.generations["validate-gen"] = copy.deepcopy(snapshot)

            _restore()
            validate_client.generations["validate-gen"]["chunks"][0]["text"] += (
                " tampered"
            )
            chunk_report = admin.validate(locator)
            assert not chunk_report.valid
            assert "CONTENT_HASH_INVALID" in chunk_report.errors
            assert "DB_HASH_MISMATCH" in chunk_report.errors

            _restore()
            validate_client.generations["validate-gen"]["documents"][0][
                "content_sha256"
            ] = "f" * 64
            doc_report = admin.validate(locator)
            assert not doc_report.valid
            assert "CONTENT_FINGERPRINT_MISMATCH" in doc_report.errors
            assert "DB_HASH_MISMATCH" in doc_report.errors

            _restore()
            validate_client.generations["validate-gen"]["aliases"].append(
                {
                    "generation_id": "validate-gen",
                    "alias": "dangling-alias",
                    "doc_uri": "ucdoc:v1:silo-a:kb:kb-main:missing",
                    "alias_kind": "legacy_alias",
                    "seq": 1,
                }
            )
            fk_report = admin.validate(locator)
            assert not fk_report.valid
            assert fk_report.foreign_key_check == "FAIL"
            assert "FOREIGN_KEY_CHECK_FAILED" in fk_report.errors

            _restore()
            validate_client.generations["validate-gen"]["source_states"].append(
                {
                    "generation_id": "missing-generation",
                    "source_instance": "orphan-source",
                    "state_json": {},
                }
            )
            orphan_report = admin.validate(locator)
            assert not orphan_report.valid
            assert orphan_report.foreign_key_check == "FAIL"
            assert "FOREIGN_KEY_CHECK_FAILED" in orphan_report.errors

            _restore()
            orphan_turn = copy.deepcopy(
                validate_client.generations["validate-gen"]["turns"][0]
            )
            orphan_turn["session_id"] = "missing-session"
            orphan_turn["session_uri"] = "ucsession:v1:silo-a:missing-session"
            orphan_turn["uri"] = "ucturn:v1:silo-a:missing-session:1"
            orphan_turn["turn_index"] = 1
            validate_client.generations["validate-gen"]["turns"].append(
                orphan_turn
            )
            dangling_turn_report = admin.validate(locator)
            assert not dangling_turn_report.valid
            assert dangling_turn_report.foreign_key_check == "FAIL"
            assert "FOREIGN_KEY_CHECK_FAILED" in dangling_turn_report.errors

            _restore()
            validate_client.generations["validate-gen"]["tombstones"].append(
                {
                    "generation_id": "missing-generation",
                    "silo": "silo-a",
                    "session_id": "ghost-session",
                    "recorded_at": "2026-01-01T00:00:00+00:00",
                }
            )
            orphan_tombstone_report = admin.validate(locator)
            assert not orphan_tombstone_report.valid
            assert orphan_tombstone_report.foreign_key_check == "FAIL"
            assert "FOREIGN_KEY_CHECK_FAILED" in orphan_tombstone_report.errors

            _restore()
            validate_client.generations["validate-gen"]["sessions"].append(
                {
                    "generation_id": "missing-generation",
                    "silo": "silo-a",
                    "session_id": "ghost-session",
                }
            )
            orphan_session_report = admin.validate(locator)
            assert not orphan_session_report.valid
            assert orphan_session_report.foreign_key_check == "FAIL"
            assert "FOREIGN_KEY_CHECK_FAILED" in orphan_session_report.errors

            _restore()
            validate_client.generations["validate-gen"]["documents"][0][
                "tsv"
            ] = None
            fts_report = admin.validate(locator)
            assert not fts_report.valid
            assert "FTS_COUNT_MISMATCH" in fts_report.errors

            _restore()
            validate_client.tables.discard("uc_chunk")
            missing_report = admin.validate(locator)
            assert not missing_report.valid
            assert "TABLES_MISSING" in missing_report.errors
            validate_client.tables.add("uc_chunk")

            _restore()
            validate_client.generations["validate-gen"]["metadata_json"] = {
                "bad": "shape"
            }
            metadata_report = admin.validate(locator)
            assert not metadata_report.valid
            assert "INDEX_METADATA_INVALID" in metadata_report.errors
            _restore()

            manifest_path = (
                validate_dir / "generations" / "validate-gen" / "build-manifest.json"
            )
            manifest_original = manifest_path.read_text()
            manifest_payload = json.loads(manifest_original)
            manifest_payload["db_sha256"] = "0" * 64
            manifest_path.write_text(json.dumps(manifest_payload, sort_keys=True))
            manifest_report = admin.validate(locator)
            assert not manifest_report.valid
            assert "MANIFEST_HASH_MISMATCH" in manifest_report.errors
            manifest_path.unlink()
            missing_manifest = admin.validate(locator)
            assert not missing_manifest.valid
            assert "MANIFEST_MISSING" in missing_manifest.errors
            manifest_path.write_text(manifest_original)
            assert admin.validate(locator).valid
            return {
                "baseline_valid": True,
                "tamper_cases": [
                    "chunk_text",
                    "document_hash",
                    "dangling_alias",
                    "dangling_turn",
                    "orphan_generation_row",
                    "orphan_tombstone_row",
                    "orphan_session_row",
                    "fts_tsv_missing",
                    "missing_table",
                    "metadata_invalid",
                    "manifest_hash",
                    "manifest_missing",
                ],
            }

        def postgres_schema_drift_rejected() -> Mapping[str, object]:
            drift_dir = work / "drift"
            drift_dir.mkdir(mode=0o700)
            drift_client = MemoryPostgresClient()
            _build_generation(
                profile=profile,
                work=drift_dir,
                documents=documents,
                batches=build_batches,
                build_id="drift-base",
                client=drift_client,
            )
            simple_profile = SimpleNamespace(
                policy=replace(profile.policy, text_search_config="simple")
            )
            try:
                _build_generation(
                    profile=simple_profile,
                    work=drift_dir,
                    documents=documents,
                    batches=build_batches,
                    build_id="drift-simple",
                    client=drift_client,
                )
            except CoreError as exc:
                assert exc.code == ErrorCode.INDEX_SCHEMA_UNSUPPORTED
                assert exc.reason == "POSTGRES_SCHEMA_CONFIG_MISMATCH"
            else:
                raise AssertionError("text_search_config drift was accepted")
            try:
                _build_generation(
                    profile=profile,
                    work=drift_dir,
                    documents=documents,
                    batches=build_batches,
                    build_id="drift-dims",
                    client=drift_client,
                    config=_pg_config(drift_dir, embedding_dimensions=4),
                )
            except CoreError as exc:
                assert exc.code == ErrorCode.INDEX_SCHEMA_UNSUPPORTED
                assert exc.reason == "EMBEDDING_DIMENSIONS_MISMATCH"
            else:
                raise AssertionError("embedding dimension drift was accepted")
            drift_client.schema_migrations[POSTGRES_SCHEMA_VERSION][
                "checksum"
            ] = "0" * 64
            try:
                _build_generation(
                    profile=profile,
                    work=drift_dir,
                    documents=documents,
                    batches=build_batches,
                    build_id="drift-checksum",
                    client=drift_client,
                )
            except CoreError as exc:
                assert exc.code == ErrorCode.INDEX_SCHEMA_UNSUPPORTED
                assert exc.reason == "POSTGRES_SCHEMA_CONFIG_MISMATCH"
            else:
                raise AssertionError("schema migration checksum drift was accepted")
            return {
                "text_search_config_drift": "POSTGRES_SCHEMA_CONFIG_MISMATCH",
                "embedding_dimensions_drift": "EMBEDDING_DIMENSIONS_MISMATCH",
                "checksum_drift": "POSTGRES_SCHEMA_CONFIG_MISMATCH",
            }

        def postgres_non_public_schema_rejected() -> Mapping[str, object]:
            nonpublic_dir = work / "nonpublic"
            nonpublic_dir.mkdir(mode=0o700)
            config = _pg_config(nonpublic_dir, schema="unified_context")
            try:
                PostgresBackend(config=config)
            except CoreError as exc:
                assert exc.reason == "POSTGRES_SCHEMA_UNSUPPORTED"
            else:
                raise AssertionError("non-public schema backend was accepted")
            try:
                vector_distance_query(schema="unified_context")
            except ValueError:
                pass
            else:
                raise AssertionError("non-public schema vector SQL was accepted")
            return {"non_public_schema": "POSTGRES_SCHEMA_UNSUPPORTED"}

        def postgres_hnsw_retire() -> Mapping[str, object]:
            retire_dir = work / "retire"
            retire_dir.mkdir(mode=0o700)
            retire_config = _pg_config(
                retire_dir, restore_receipts_dir=retire_dir / "receipts"
            )
            retire_client = MemoryPostgresClient()
            embedder, _, binding = _fake_vector_stack(
                list(documents[:3]), score_scale=1.0
            )
            first_locator, _, _, _, _ = _build_generation(
                profile=profile,
                work=retire_dir,
                documents=documents,
                batches=build_batches,
                build_id="hnsw-retire-a",
                client=retire_client,
                config=retire_config,
                embedder=embedder,
                embedder_bindings=(binding,),
            )
            kb_docs = [d for d in documents if d.source_kind == "kb"]
            prune_batch = _make_batch("kb-main", FULL_SNAPSHOT, (kb_docs[0],))
            second_locator, _, prune_metadata, _, _ = _build_generation(
                profile=profile,
                work=retire_dir,
                documents=documents,
                batches=(prune_batch,),
                build_id="hnsw-retire-b",
                active=tuple(documents),
                client=retire_client,
                config=retire_config,
                embedder=embedder,
                embedder_bindings=(binding,),
            )
            first_name = hnsw_index_name("hnsw-retire-a")
            second_name = hnsw_index_name("hnsw-retire-b")
            assert first_name in retire_client.indexes
            assert second_name in retire_client.indexes
            backend = PostgresBackend(
                config=retire_config,
                policy=profile.policy,
                work_dir=retire_dir,
                client=retire_client,
            )
            activated = backend.activation.activate("hnsw-retire-a")
            assert activated.status == "ACTIVATED"
            receipt_plan = replace(
                prune_metadata.prune_plan, build_id="hnsw-retire-b"
            )
            receipt_path = _write_receipt(
                retire_dir / "receipts",
                _receipt_payload(
                    plan=receipt_plan,
                    realm="silo-a",
                    store="context-index",
                    expires_at="2030-01-01T00:00:00+00:00",
                ),
            )
            pruned = backend.activation.activate(
                "hnsw-retire-b",
                restore_receipt=receipt_path,
                authorize_first_prune=True,
            )
            assert pruned.status == "PRUNED"
            assert pruned.previous_build_id == "hnsw-retire-a"
            assert first_name in retire_client.dropped_hnsw
            assert first_name not in retire_client.indexes
            assert any(
                f"DROP INDEX IF EXISTS public.{first_name}" in sql
                for sql in retire_client.drop_attempts
            )
            first_generation = retire_client.generations["hnsw-retire-a"]
            assert first_generation["state"] == "RETIRED"
            assert first_generation["hnsw_index_name"] is None
            assert (
                retire_client.generations["hnsw-retire-b"]["hnsw_index_name"]
                == second_name
            )
            return {
                "retired_generation": "hnsw-retire-a",
                "dropped_index": first_name,
                "drop_executed": True,
                "retained_generation": "hnsw-retire-b",
            }

        def postgres_migration_current_unsupported() -> Mapping[str, object]:
            migration_dir = work / "migration"
            migration_dir.mkdir(mode=0o700)
            migration_client = MemoryPostgresClient()
            locator, _, _, _, _ = _build_generation(
                profile=profile,
                work=migration_dir,
                documents=documents,
                batches=build_batches,
                build_id="migration-current",
                client=migration_client,
            )
            admin = PostgresIndexAdmin(
                policy=profile.policy,
                config=_pg_config(migration_dir),
                client=migration_client,
            )
            destination = migration_dir / "destination"
            try:
                admin.migrate_side_by_side(locator, destination)
            except CoreError as exc:
                assert exc.code == ErrorCode.INDEX_SCHEMA_UNSUPPORTED
                assert exc.reason == "SIDE_BY_SIDE_MIGRATION_UNSUPPORTED"
            else:
                raise AssertionError("current-schema migration fabricated success")
            assert not destination.exists()
            try:
                admin.migrate_side_by_side(POSTGRES_SCHEMA_VERSION, destination)
            except CoreError as exc:
                assert exc.reason in {
                    "SIDE_BY_SIDE_MIGRATION_UNSUPPORTED",
                    "MIGRATION_SOURCE_UNSUPPORTED",
                }
            else:
                raise AssertionError("version-only migration fabricated success")
            return {
                "current_schema_migration": "SIDE_BY_SIDE_MIGRATION_UNSUPPORTED",
                "destination_not_created": True,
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
        run_case("postgres_schema_contract", postgres_schema_contract)
        run_case("postgres_hnsw_index", postgres_hnsw_index)
        run_case("postgres_legacy_migration_rejected", postgres_legacy_migration_rejected)
        run_case("postgres_fake_realism", postgres_fake_realism)
        run_case("postgres_validate_integrity", postgres_validate_integrity)
        run_case("postgres_schema_drift_rejected", postgres_schema_drift_rejected)
        run_case(
            "postgres_non_public_schema_rejected",
            postgres_non_public_schema_rejected,
        )
        run_case("postgres_hnsw_retire", postgres_hnsw_retire)
        run_case(
            "postgres_migration_current_unsupported",
            postgres_migration_current_unsupported,
        )
        reader.close()

    failures = [case for case in cases if case["status"] != "PASS"]
    return {
        "suite": "backend",
        "contract": "storage-retrieval-v1",
        "backend": backend_id,
        "ranking_owner": "core",
        "profile": profile.profile_id,
        "core_version": CORE_VERSION,
        "schema_version": POSTGRES_SCHEMA_VERSION,
        "execution_mode": execution_mode,
        "evidence_scope": (
            "behavioral-model conformance over the tagged-SQL fake with "
            "JSONB/constraint/tsquery/vector/validate realism; not a live "
            "PostgreSQL correctness claim"
        ),
        "status": "PASS" if not failures else "FAIL",
        "cases": cases,
        "failures": [case["id"] for case in failures],
    }


__all__ = ["run_postgres_suite"]
