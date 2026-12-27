"""Integration tests for candidate pool caching through MCP search."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

from tests._helpers import build_index, config_for
from unified_context_core.api import ContextService
from unified_context_core.mcp import tools


def _service(profile, documents, work, *, build_id: str):
    index_path, _plan, metadata, reader, _receipt = build_index(
        profile, documents, work, build_id=build_id
    )
    core = ContextService(config_for(work))
    service = SimpleNamespace(
        core=core,
        policy=profile.policy,
        reader=lambda: reader,
    )
    return service, index_path, metadata, reader


def _count_search(service) -> list[int]:
    calls: list[int] = []
    original = service.core.search

    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    service.core.search = counted
    return calls


def test_candidate_pool_cache_reuses_retrieval_and_keys_filters(
    profile, documents, tmp_path
) -> None:
    service, _index, _metadata, _reader = _service(
        profile, documents, tmp_path / "one", build_id="build-1"
    )
    calls = _count_search(service)

    first = tools.context_search_v1(service, "retrieval", 5)
    second = tools.context_search_v1(service, "retrieval", 5)
    assert first["ok"] is True and first["data"]["hits"]
    assert second["ok"] is True
    assert second["data"]["hits"] == first["data"]["hits"]
    assert second["data"]["dossier"] == first["data"]["dossier"]
    assert len(calls) == 1
    stats = service.core.candidate_pool_cache.stats()
    assert stats["hits"] == 1
    assert stats["misses"] == 1
    assert stats["entries"] == 1
    assert stats["generation"] == "build-1"

    filtered = tools.context_search_v1(
        service, "retrieval", 5, source_kinds=["kb"]
    )
    assert filtered["ok"] is True, filtered
    assert len(calls) == 2
    filtered_again = tools.context_search_v1(
        service, "retrieval", 5, source_kinds=["kb"]
    )
    assert filtered_again["ok"] is True
    assert len(calls) == 2
    stats = service.core.candidate_pool_cache.stats()
    assert stats["entries"] == 2
    assert stats["hits"] == 2
    assert stats["misses"] == 2


def test_candidate_pool_cache_generation_refresh_invalidates(
    profile, documents, tmp_path
) -> None:
    service, _index, _metadata, reader_one = _service(
        profile, documents, tmp_path / "one", build_id="build-1"
    )
    _index_two, _plan_two, _metadata_two, reader_two, _receipt_two = build_index(
        profile, documents, tmp_path / "two", build_id="build-2"
    )
    current = [reader_one]
    service.reader = lambda: current[0]
    calls = _count_search(service)

    first = tools.context_search_v1(service, "retrieval", 5)
    assert first["ok"] is True
    assert len(calls) == 1
    assert service.core.candidate_pool_cache.stats()["generation"] == "build-1"

    current[0] = reader_two
    second = tools.context_search_v1(service, "retrieval", 5)
    assert second["ok"] is True
    assert len(calls) == 2
    stats = service.core.candidate_pool_cache.stats()
    assert stats["generation"] == "build-2"
    assert stats["entries"] == 1
    assert stats["evictions"] >= 1
    assert stats["hits"] == 0


def test_candidate_pool_cache_bypasses_degraded_results(
    profile, documents, tmp_path
) -> None:
    service, _index, _metadata, _reader = _service(
        profile, documents, tmp_path / "one", build_id="build-1"
    )
    calls = _count_search(service)
    original = service.core.search

    def degraded(*args, **kwargs):
        response = original(*args, **kwargs)
        return replace(
            response,
            degraded=True,
            freshness_status="DEGRADED",
            warnings=("VECTOR_UNAVAILABLE", "LEXICAL_ONLY"),
        )

    service.core.search = degraded
    first = tools.context_search_v1(service, "retrieval", 5)
    second = tools.context_search_v1(service, "retrieval", 5)
    assert first["ok"] is True and second["ok"] is True
    assert len(calls) == 2
    stats = service.core.candidate_pool_cache.stats()
    assert stats["entries"] == 0
    assert stats["hits"] == 0
    assert stats["misses"] == 2
