"""Offline tests for process-local retrieval caches (WP-2)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import json
from types import SimpleNamespace

import pytest

from unified_context_core.retrieval.cache import (
    CandidatePool,
    CandidatePoolCache,
    CandidatePoolEntry,
    QueryEmbeddingCache,
    bounded_snippet,
    build_candidate_pool_key,
    compact_candidate_pool,
)
from unified_context_core.retrieval.ollama import OllamaEmbedder
from unified_context_core.retrieval.vector import (
    EmbedderUnavailable,
    VectorQuery,
)


def _query(text: str = "synthetic query") -> VectorQuery:
    return VectorQuery(text=text, limit=3, policy_fingerprint="0" * 64)


def _embedding_transport(calls: list, *, fail_first: int = 0):
    failures = {"remaining": fail_first}

    def call(url: str, body: bytes, timeout: float) -> bytes:
        payload = json.loads(body.decode())
        calls.append((url, payload, timeout))
        if failures["remaining"] > 0:
            failures["remaining"] -= 1
            raise TimeoutError("synthetic timeout")
        vectors = [
            [float(index + 1), 1.0]
            for index, _text in enumerate(payload["input"])
        ]
        return json.dumps({"embeddings": vectors}).encode()

    return call


def _embedder(calls: list, cache: QueryEmbeddingCache, **overrides):
    options = {
        "endpoint": "http://example.invalid:11434",
        "model": "bge-m3",
        "dimensions": 2,
        "normalization": "none",
        "transport": _embedding_transport(calls),
        "cache": cache,
    }
    options.update(overrides)
    return OllamaEmbedder(**options)


def test_query_embedding_cache_reuses_exact_query_and_separates_fingerprints() -> None:
    calls: list = []
    cache = QueryEmbeddingCache(max_entries=8, ttl_seconds=60.0)
    embedder = _embedder(calls, cache)

    first = embedder.embed_query(_query("exact query"))
    second = embedder.embed_query(_query("exact query"))
    assert first == second
    assert len(calls) == 1
    assert cache.hits == 1
    assert cache.misses == 1

    embedder.embed_query(_query("other query"))
    assert len(calls) == 2
    assert cache.misses == 2

    other_model = _embedder(calls, cache, model="nomic-embed-text")
    assert other_model.fingerprint != embedder.fingerprint
    other_model.embed_query(_query("exact query"))
    assert len(calls) == 3
    other_model.embed_query(_query("exact query"))
    assert len(calls) == 3


def test_query_embedding_cache_lru_eviction_and_ttl() -> None:
    now = [100.0]
    cache = QueryEmbeddingCache(
        max_entries=2, ttl_seconds=10.0, clock=lambda: now[0]
    )
    cache.put("f", "a", [1.0, 2.0])
    cache.put("f", "b", [3.0, 4.0])
    assert cache.get("f", "a") == (1.0, 2.0)
    cache.put("f", "c", [5.0, 6.0])
    assert cache.get("f", "b") is None
    assert cache.get("f", "a") == (1.0, 2.0)
    assert cache.evictions >= 1

    now[0] += 11.0
    assert cache.get("f", "a") is None
    assert cache.evictions >= 2


def test_query_embedding_cache_does_not_cache_failures() -> None:
    calls: list = []
    cache = QueryEmbeddingCache(max_entries=8, ttl_seconds=60.0)
    embedder = _embedder(
        calls,
        cache,
        transport=_embedding_transport(calls, fail_first=1),
    )
    with pytest.raises(EmbedderUnavailable):
        embedder.embed_query(_query("failure query"))
    stats = cache.stats()
    assert stats["entries"] == 0
    assert stats["hits"] == 0
    assert stats["misses"] == 1

    vector = embedder.embed_query(_query("failure query"))
    assert vector
    assert len(calls) == 2
    assert embedder.embed_query(_query("failure query")) == vector
    assert len(calls) == 2
    assert cache.hits == 1


def test_query_embedding_cache_is_thread_safe() -> None:
    cache = QueryEmbeddingCache(max_entries=8, ttl_seconds=60.0)

    def worker(index: int) -> None:
        for item in range(40):
            text = f"query-{index % 3}-{item % 5}"
            cache.put("f", text, [1.0, float(item)])
            cache.get("f", text)

    with ThreadPoolExecutor(max_workers=4) as executor:
        for future in [executor.submit(worker, index) for index in range(4)]:
            future.result()
    stats = cache.stats()
    assert stats["entries"] <= 8
    assert stats["hits"] + stats["misses"] == 160


def _key(**overrides):
    base = {
        "query": "retrieval",
        "limit": 5,
        "source_kinds": ("kb",),
        "session_silos": ("silo-a",),
        "include_sessions": True,
        "filters": {"source_instance": "kb-main"},
        "build_id": "build-1",
        "policy_fingerprint": "p" * 64,
        "config_fingerprint": "c" * 64,
        "scope": "silo-a",
    }
    base.update(overrides)
    return build_candidate_pool_key(**base)


def test_candidate_pool_key_excludes_verbosity_and_changes_on_inputs() -> None:
    base = _key()
    assert base == _key(verbosity=1)
    assert base == _key(verbosity=5)
    assert base == _key(verbosity="high")
    assert base == _key(source_kinds=["kb"])
    assert base == _key(session_silos=["silo-a"])
    assert base == _key(filters={"source_instance": "kb-main"})

    for changed in (
        _key(query="different"),
        _key(limit=6),
        _key(source_kinds=("git",)),
        _key(session_silos=("silo-b",)),
        _key(include_sessions=False),
        _key(filters={"source_instance": "git-main"}),
        _key(build_id="build-2"),
        _key(policy_fingerprint="q" * 64),
        _key(config_fingerprint="d" * 64),
        _key(scope="silo-b"),
    ):
        assert changed != base


def _pool(marker: str = "a", **kwargs) -> CandidatePool:
    entry = CandidatePoolEntry(
        uri=f"ucdoc:v1:silo-a:kb:kb-main:{marker}",
        title="Synthetic",
        source_kind="kb",
        source_instance="kb-main",
        native_id=marker,
        display_path=f"{marker}.md",
        temporal="current",
        status="active",
        snippet="bounded snippet",
        score=1.0,
        rrf_score=0.5,
        match_strength="strong",
        matched_terms=1,
        total_query_terms=1,
        match_ratio=1.0,
        phrase_hit=False,
        pinned_tier1=False,
        is_identifier_hit=False,
        tier=2,
        authority_weight=1.0,
        temporal_multiplier=1.0,
        status_multiplier=1.0,
    )
    return CandidatePool(entries=(entry,), **kwargs)


def test_candidate_pool_cache_refuses_degraded_and_partial_pools() -> None:
    cache = CandidatePoolCache(max_entries=4, ttl_seconds=10.0)
    key = _key()
    assert cache.put(key, _pool("a", degraded=True)) is False
    assert cache.put(key, _pool("a", partial=True)) is False
    assert cache.put(key, _pool("a", warnings=("VECTOR_UNAVAILABLE",))) is False
    assert cache.get(key) is None
    assert cache.stats()["entries"] == 0


def test_candidate_pool_cache_lru_ttl_and_generation_invalidation() -> None:
    now = [0.0]
    cache = CandidatePoolCache(
        max_entries=2, ttl_seconds=10.0, clock=lambda: now[0]
    )
    key_a = _key(query="a")
    key_b = _key(query="b")
    key_c = _key(query="c")
    assert cache.put(key_a, _pool("a"))
    assert cache.put(key_b, _pool("b"))
    assert cache.get(key_a) == _pool("a")
    assert cache.put(key_c, _pool("c"))
    assert cache.get(key_b) is None
    assert cache.get(key_a) == _pool("a")
    assert cache.evictions >= 1

    now[0] += 11.0
    assert cache.get(key_a) is None
    assert cache.evictions >= 2

    fresh = CandidatePoolCache(max_entries=4, ttl_seconds=60.0)
    key_build_1 = _key(query="q", build_id="build-1")
    key_build_2 = _key(query="q", build_id="build-2")
    assert fresh.put(key_build_1, _pool("a"))
    assert fresh.get(key_build_1) == _pool("a")
    assert fresh.get(key_build_2) is None
    assert fresh.stats()["entries"] == 0
    assert fresh.evictions >= 1
    assert fresh.put(key_build_2, _pool("b"))
    assert fresh.get(key_build_2) == _pool("b")
    assert fresh.generation == "build-2"
    assert fresh.invalidate_generation("build-3") == 1
    assert fresh.stats()["entries"] == 0


def test_candidate_pool_cache_does_not_leak_across_scopes() -> None:
    cache = CandidatePoolCache(max_entries=4, ttl_seconds=60.0)
    client_a = _key(scope="client-a")
    client_b = _key(scope="client-b")
    assert cache.put(client_a, _pool("a"))
    assert cache.get(client_b) is None
    assert cache.get(client_a) == _pool("a")


def test_compact_candidate_pool_drops_full_body_and_bounds_snippet() -> None:
    body = "START_MARKER " + ("x" * 2000) + " SECRET_TAIL_MARKER"
    document = SimpleNamespace(
        uri="ucdoc:v1:silo-a:kb:kb-main:a",
        title="Synthetic",
        source_kind="kb",
        source_instance="kb-main",
        native_id="a",
        display_path="a.md",
        temporal="current",
        status="active",
        body=body,
    )
    result = SimpleNamespace(
        uri=document.uri,
        document=document,
        score=1.0,
        rrf_score=0.5,
        match_strength="strong",
        matched_terms=1,
        total_query_terms=1,
        match_ratio=1.0,
        phrase_hit=False,
        pinned_tier1=False,
        is_identifier_hit=False,
        tier=2,
        authority_weight=1.0,
        temporal_multiplier=1.0,
        status_multiplier=1.0,
        matched_identifier=None,
        authority_tier=None,
    )
    pool = compact_candidate_pool([result], snippet_chars=320)
    assert len(pool.entries) == 1
    entry = pool.entries[0]
    assert "START_MARKER" in entry.snippet
    assert "SECRET_TAIL_MARKER" not in entry.snippet
    assert len(entry.snippet) <= 320
    serialized = json.dumps(asdict(pool), default=str)
    assert "SECRET_TAIL_MARKER" not in serialized
    assert "body" not in asdict(entry)
    assert bounded_snippet("  a   b  ", limit=20) == "a b"
    assert len(bounded_snippet("x" * 100, limit=10)) <= 10


def test_cache_metrics_surface_round_trip_and_prometheus(tmp_path) -> None:
    from unified_context_core.ops.metrics import (
        CACHE_METRICS,
        MetricsStore,
        render_prometheus,
    )

    store = MetricsStore(silo="silo-a")
    store.record_cache("candidate_pool", hits=3, misses=2, evictions=1)
    store.record_cache("query_embedding", hits=1, misses=4, evictions=0)
    assert store.to_dict()["cache"]["candidate_pool"] == {
        "hits": 3,
        "misses": 2,
        "evictions": 1,
    }
    text = render_prometheus(store)
    for name in CACHE_METRICS:
        assert f"# TYPE {name} counter" in text
    assert 'uc_cache_hits_total{cache="candidate_pool",silo="silo-a"} 3' in text
    assert 'uc_cache_misses_total{cache="candidate_pool",silo="silo-a"} 2' in text
    assert (
        'uc_cache_evictions_total{cache="candidate_pool",silo="silo-a"} 1'
        in text
    )
    path = tmp_path / "metrics" / "state.json"
    store.save(path)
    loaded = MetricsStore.load(path)
    assert loaded.to_dict() == store.to_dict()
