"""Offline tests for the pgvector provider, vector contracts, and scorer."""

from __future__ import annotations

from dataclasses import replace

import pytest

from unified_context_core.errors import CoreError, ErrorCode
from unified_context_core.models import EmbedderBinding
from unified_context_core.retrieval.lexical import (
    PORTABLE_BM25,
    POSTGRES_BM25,
    LexicalCandidate,
    build_features,
    build_lexical_query,
    compute_corpus_statistics,
    scorer_for,
)
from unified_context_core.retrieval.pgvector import (
    PgVectorProvider,
    provider_fingerprint,
    validate_vector_index_contract,
    vector_distance_query,
)
from unified_context_core.retrieval.vector import (
    VectorProviderUnavailable,
    VectorQuery,
)
from unified_context_core.policy.generic import GenericPolicy


def _binding() -> EmbedderBinding:
    return EmbedderBinding(
        id="ollama",
        version="1.0.0",
        fingerprint="a" * 64,
        dimensions=4,
        normalization="l2",
    )


class _Client:
    def __init__(self, rows=None, error=None) -> None:
        self.rows = rows or []
        self.error = error
        self.calls: list[tuple[str, tuple]] = []

    def fetchall(self, sql: str, params=()):
        self.calls.append((sql, tuple(params)))
        if self.error is not None:
            raise self.error
        return self.rows


def test_pgvector_provider_returns_deduped_document_uris_and_sql() -> None:
    rows = [
        {"uri": "ucdoc:v1:silo-a:kb:kb-main:a", "distance": 0.1},
        {"uri": "ucdoc:v1:silo-a:kb:kb-main:a", "distance": 0.2},
        {"uri": "ucdoc:v1:silo-a:kb:kb-main:b", "distance": 0.4},
        {"uri": "not-a-document-uri", "distance": 0.0},
    ]
    client = _Client(rows)
    binding = _binding()
    provider = PgVectorProvider(
        client, generation_id="gen-1", binding=binding
    )
    descriptor = provider.describe()
    assert descriptor.id == "pgvector"
    assert descriptor.backend_id == "postgres"
    assert descriptor.metric == "cosine"
    assert len(descriptor.fingerprint) == 64
    query = VectorQuery(
        text="synthetic", limit=2, policy_fingerprint="0" * 64
    )
    candidates = provider.candidates(query, (1.0, 0.0, 0.0, 0.0), 2)
    assert tuple(c.uri for c in candidates) == (
        "ucdoc:v1:silo-a:kb:kb-main:a",
        "ucdoc:v1:silo-a:kb:kb-main:b",
    )
    assert candidates[0].score == pytest.approx(0.9)
    sql, params = client.calls[0]
    assert sql == vector_distance_query()
    assert "ORDER BY embedding <=> %s::vector" in sql
    assert "ts_rank" not in sql and "bm25" not in sql
    assert "WHERE generation_id = %s AND embedding IS NOT NULL" in sql
    assert params[1] == "gen-1"


def test_pgvector_provider_errors_are_typed_and_visible() -> None:
    binding = _binding()
    query = VectorQuery(
        text="synthetic", limit=2, policy_fingerprint="0" * 64
    )
    provider = PgVectorProvider(
        _Client(error=RuntimeError("boom")),
        generation_id="gen-1",
        binding=binding,
    )
    with pytest.raises(VectorProviderUnavailable):
        provider.candidates(query, (1.0, 0.0, 0.0, 0.0), 2)
    with pytest.raises(CoreError) as excinfo:
        provider.candidates(query, (1.0, 0.0), 2)
    assert excinfo.value.code == ErrorCode.VECTOR_MODEL_MISMATCH
    with pytest.raises(VectorProviderUnavailable):
        PgVectorProvider(
            None, generation_id="gen-1", binding=binding
        ).candidates(query, (1.0, 0.0, 0.0, 0.0), 2)
    with pytest.raises(ValueError):
        PgVectorProvider(_Client(), generation_id="bad id", binding=binding)
    with pytest.raises(ValueError):
        vector_distance_query(table="uc_other")
    with pytest.raises(ValueError):
        vector_distance_query(metric="l2")


def test_vector_contract_checks_all_five_fields() -> None:
    binding = _binding()
    assert validate_vector_index_contract((binding,), binding) == binding
    for field, value in (
        ("id", "other"),
        ("version", "9.9.9"),
        ("fingerprint", "b" * 64),
        ("dimensions", 8),
        ("normalization", "none"),
    ):
        changed = replace(binding, **{field: value})
        with pytest.raises(CoreError) as excinfo:
            validate_vector_index_contract((binding,), changed)
        assert excinfo.value.code == ErrorCode.VECTOR_MODEL_MISMATCH
    with pytest.raises(CoreError) as excinfo:
        validate_vector_index_contract((), binding)
    assert excinfo.value.code == ErrorCode.VECTOR_MODEL_MISMATCH
    fp = provider_fingerprint(
        table="uc_chunk", metric="cosine", binding_fingerprint=binding.fingerprint
    )
    assert fp == provider_fingerprint(
        table="uc_chunk", metric="cosine", binding_fingerprint=binding.fingerprint
    )
    assert fp != provider_fingerprint(
        table="uc_document", metric="cosine", binding_fingerprint=binding.fingerprint
    )


def test_postgres_bm25_scorer_matches_portable_formula() -> None:
    policy = GenericPolicy()
    query = build_lexical_query("synthetic retrieval", policy)
    portable = scorer_for(PORTABLE_BM25)
    postgres = scorer_for(POSTGRES_BM25)
    assert postgres.describe().id == POSTGRES_BM25
    assert postgres.describe().version == "1.0.0"
    assert postgres.describe().feature_schema_version == "1.0.0"
    assert postgres.score(query, (), policy.lexical_profile()) == ()
    assert portable.score(query, (), policy.lexical_profile()) == ()
    documents_tokens = (
        policy.tokenize("Synthetic Retrieval Guide synthetic retrieval retrieval"),
        policy.tokenize("Synthetic Workstream notes without second term"),
        policy.tokenize("Other unrelated text"),
    )
    statistics = compute_corpus_statistics(
        documents_tokens, tuple(sorted(set(query.term_values)))
    )
    candidates = tuple(
        LexicalCandidate(
            uri=f"ucdoc:v1:silo-a:kb:kb-main:doc-{index}",
            features=build_features(tokens, query, statistics),
        )
        for index, tokens in enumerate(documents_tokens)
    )
    portable_order = portable.score(query, candidates, policy.lexical_profile())
    postgres_order = postgres.score(query, candidates, policy.lexical_profile())
    assert postgres_order == portable_order
    assert postgres_order[0] == "ucdoc:v1:silo-a:kb:kb-main:doc-0"
    portable_scores = portable.score_diagnostics(
        query, candidates, policy.lexical_profile()
    )
    postgres_scores = postgres.score_diagnostics(
        query, candidates, policy.lexical_profile()
    )
    assert portable_scores == postgres_scores
    assert portable_scores["ucdoc:v1:silo-a:kb:kb-main:doc-0"] > 0
