"""Process-local, bounded in-memory retrieval caches.

Two caches are provided:

* :class:`QueryEmbeddingCache` keyed by embedder fingerprint plus exact query
  text, reusable across active index generations.
* :class:`CandidatePoolCache` keyed by the exact query text, requested limit,
  filters, active build id, policy fingerprint, and config fingerprint.  The
  key deliberately excludes presentation-only parameters such as verbosity so
  a verbosity escalation reuses the same retrieval pass.

Caches store no rendered dossiers, no full document bodies, no errors, and no
degraded/partial results.  They are bounded LRU maps with a short TTL and are
process-local only (never shared, persisted, or written to disk).
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import threading
import time
from typing import Callable, Mapping, Sequence

DEFAULT_QUERY_EMBEDDING_MAX_ENTRIES = 256
DEFAULT_QUERY_EMBEDDING_TTL_SECONDS = 300.0
DEFAULT_CANDIDATE_POOL_MAX_ENTRIES = 64
DEFAULT_CANDIDATE_POOL_TTL_SECONDS = 60.0
DEFAULT_SNIPPET_CHARS = 320


class _CacheMiss:
    pass


_MISS = _CacheMiss()


class TTLLRUCache:
    """Thread-safe bounded LRU cache with per-entry TTL.

    ``clock`` is injectable for deterministic tests.  ``evictions`` counts
    capacity evictions, TTL expirations, and explicit generation invalidation
    removals so callers can see all entry removals through one counter.
    """

    def __init__(
        self,
        *,
        max_entries: int,
        ttl_seconds: float,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if isinstance(max_entries, bool) or not isinstance(max_entries, int):
            raise ValueError("max_entries must be a positive integer")
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1")
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)):
            raise ValueError("ttl_seconds must be a positive number")
        ttl = float(ttl_seconds)
        if ttl <= 0.0 or ttl != ttl or ttl in (float("inf"), float("-inf")):
            raise ValueError("ttl_seconds must be positive and finite")
        self.max_entries = max_entries
        self.ttl_seconds = ttl
        self._clock = clock or time.monotonic
        self._lock = threading.RLock()
        self._data: OrderedDict[object, tuple[object, float]] = OrderedDict()
        self._hits = 0
        self._misses = 0
        self._evictions = 0
        self._expired = 0

    def _now(self) -> float:
        return float(self._clock())

    def _purge_expired(self, now: float) -> None:
        stale = [
            key
            for key, (_value, expires_at) in self._data.items()
            if now >= expires_at
        ]
        for key in stale:
            del self._data[key]
            self._evictions += 1
            self._expired += 1

    def get(self, key: object) -> object:
        now = self._now()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                self._misses += 1
                return _MISS
            value, expires_at = entry
            if now >= expires_at:
                del self._data[key]
                self._evictions += 1
                self._expired += 1
                self._misses += 1
                return _MISS
            self._data.move_to_end(key)
            self._hits += 1
            return value

    def put(self, key: object, value: object) -> None:
        now = self._now()
        expires_at = now + self.ttl_seconds
        with self._lock:
            self._purge_expired(now)
            if key in self._data:
                del self._data[key]
            self._data[key] = (value, expires_at)
            while len(self._data) > self.max_entries:
                self._data.popitem(last=False)
                self._evictions += 1

    def discard(self, key: object) -> bool:
        with self._lock:
            return self._data.pop(key, None) is not None

    def invalidate_where(self, predicate: Callable[[object], bool]) -> int:
        with self._lock:
            keys = [key for key in self._data if predicate(key)]
            for key in keys:
                del self._data[key]
                self._evictions += 1
            return len(keys)

    def clear(self, *, count_as_eviction: bool = False) -> int:
        with self._lock:
            removed = len(self._data)
            self._data.clear()
            if count_as_eviction:
                self._evictions += removed
            return removed

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)

    @property
    def hits(self) -> int:
        with self._lock:
            return self._hits

    @property
    def misses(self) -> int:
        with self._lock:
            return self._misses

    @property
    def evictions(self) -> int:
        with self._lock:
            return self._evictions

    def stats(self) -> dict[str, int | float]:
        with self._lock:
            return {
                "entries": len(self._data),
                "max_entries": self.max_entries,
                "ttl_seconds": self.ttl_seconds,
                "hits": self._hits,
                "misses": self._misses,
                "evictions": self._evictions,
                "expired": self._expired,
            }


class QueryEmbeddingCache:
    """Bounded cache of query embeddings keyed by fingerprint + exact text."""

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_QUERY_EMBEDDING_MAX_ENTRIES,
        ttl_seconds: float = DEFAULT_QUERY_EMBEDDING_TTL_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._cache = TTLLRUCache(
            max_entries=max_entries, ttl_seconds=ttl_seconds, clock=clock
        )

    def get(self, fingerprint: str, text: str) -> tuple[float, ...] | None:
        value = self._cache.get((str(fingerprint), str(text)))
        if value is _MISS:
            return None
        return tuple(value)  # type: ignore[arg-type]

    def put(self, fingerprint: str, text: str, vector: Sequence[float]) -> None:
        self._cache.put((str(fingerprint), str(text)), tuple(float(v) for v in vector))

    def discard(self, fingerprint: str, text: str) -> bool:
        return self._cache.discard((str(fingerprint), str(text)))

    def clear(self) -> None:
        self._cache.clear()

    @property
    def hits(self) -> int:
        return self._cache.hits

    @property
    def misses(self) -> int:
        return self._cache.misses

    @property
    def evictions(self) -> int:
        return self._cache.evictions

    def stats(self) -> dict[str, object]:
        result: dict[str, object] = {"name": "query_embedding"}
        result.update(self._cache.stats())
        return result


@dataclass(frozen=True)
class CandidatePoolEntry:
    """Compact candidate metadata plus a bounded snippet (never full body)."""

    uri: str
    title: str
    source_kind: str
    source_instance: str
    native_id: str
    display_path: str
    temporal: str
    status: str
    snippet: str
    score: float
    rrf_score: float
    match_strength: str
    matched_terms: int
    total_query_terms: int
    match_ratio: float
    phrase_hit: bool
    pinned_tier1: bool
    is_identifier_hit: bool
    tier: int
    authority_weight: float
    temporal_multiplier: float
    status_multiplier: float
    matched_identifier: str | None = None
    authority_tier: str | None = None


@dataclass(frozen=True)
class CandidatePool:
    """Compact candidate pool result for one retrieval pass."""

    entries: tuple[CandidatePoolEntry, ...]
    session_hits: tuple[dict[str, object], ...] = ()
    warnings: tuple[str, ...] = ()
    required_legs: tuple[str, ...] = ("lexical",)
    optional_legs: tuple[str, ...] = ()
    degraded: bool = False
    partial: bool = False

    @property
    def cacheable(self) -> bool:
        return not self.degraded and not self.partial and not self.warnings


def bounded_snippet(value: object, *, limit: int = DEFAULT_SNIPPET_CHARS) -> str:
    """Collapse whitespace and bound text to ``limit`` characters."""

    if limit <= 0 or not isinstance(value, str) or not value:
        return ""
    normalized = " ".join(value.split())
    if len(normalized) <= limit:
        return normalized
    if limit <= 3:
        return normalized[:limit]
    return normalized[: limit - 3].rstrip() + "..."


def _canonical_values(values: object) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, str) or not isinstance(values, (list, tuple, set, frozenset)):
        raise ValueError("key filter values must be a sequence")
    return tuple(sorted({str(value) for value in values}))


def _canonical_filters(filters: object) -> tuple[tuple[str, str], ...]:
    if filters is None:
        return ()
    if isinstance(filters, Mapping):
        items = list(filters.items())
    elif isinstance(filters, (list, tuple)):
        items = []
        for item in filters:
            if (
                not isinstance(item, (list, tuple))
                or len(item) != 2
            ):
                raise ValueError("filters must contain key/value pairs")
            items.append((item[0], item[1]))
    else:
        raise ValueError("filters must be a mapping or pair sequence")
    return tuple(sorted((str(key), str(value)) for key, value in items))


@dataclass(frozen=True)
class CandidatePoolKey:
    """Cache key for one candidate retrieval pass.

    ``verbosity`` is intentionally absent: presentation-only parameters must
    not fragment the retrieval cache.  ``scope`` models the authorization or
    client-scope boundary so entries cannot leak across scopes even if a cache
    instance is shared.
    """

    query: str
    limit: int
    source_kinds: tuple[str, ...] = ()
    session_silos: tuple[str, ...] = ()
    include_sessions: bool = True
    filters: tuple[tuple[str, str], ...] = ()
    build_id: str = ""
    policy_fingerprint: str = ""
    config_fingerprint: str = ""
    scope: str = ""


def build_candidate_pool_key(
    *,
    query: str,
    limit: int,
    source_kinds: object = (),
    session_silos: object = (),
    include_sessions: bool = True,
    filters: object = (),
    build_id: str,
    policy_fingerprint: str,
    config_fingerprint: str,
    scope: str = "",
    verbosity: object = None,
) -> CandidatePoolKey:
    """Build the canonical candidate-pool key.

    ``verbosity`` is accepted only to document and enforce exclusion: it is
    never part of the key, so presenting the same query at a higher verbosity
    reuses the cached retrieval pass.
    """

    if not isinstance(query, str):
        raise ValueError("candidate pool query must be a string")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("candidate pool limit must be a positive integer")
    if not isinstance(include_sessions, bool):
        raise ValueError("include_sessions must be boolean")
    del verbosity  # Presentation-only; deliberately excluded from the key.
    return CandidatePoolKey(
        query=query,
        limit=limit,
        source_kinds=_canonical_values(source_kinds),
        session_silos=_canonical_values(session_silos),
        include_sessions=include_sessions,
        filters=_canonical_filters(filters),
        build_id=str(build_id),
        policy_fingerprint=str(policy_fingerprint),
        config_fingerprint=str(config_fingerprint),
        scope=str(scope),
    )


def compact_candidate_pool(
    results: Sequence[object],
    session_hits: Sequence[Mapping[str, object]] = (),
    *,
    warnings: Sequence[str] = (),
    required_legs: Sequence[str] = ("lexical",),
    optional_legs: Sequence[str] = (),
    degraded: bool = False,
    partial: bool = False,
    snippet_chars: int = DEFAULT_SNIPPET_CHARS,
) -> CandidatePool:
    """Build a compact pool from ranked results without retaining bodies."""

    entries: list[CandidatePoolEntry] = []
    for result in results:
        document = getattr(result, "document")
        entries.append(
            CandidatePoolEntry(
                uri=str(getattr(result, "uri", document.uri)),
                title=str(document.title),
                source_kind=str(document.source_kind),
                source_instance=str(document.source_instance),
                native_id=str(document.native_id),
                display_path=str(document.display_path),
                temporal=str(document.temporal),
                status=str(document.status),
                snippet=bounded_snippet(
                    document.body, limit=max(1, int(snippet_chars))
                ),
                score=float(getattr(result, "score")),
                rrf_score=float(getattr(result, "rrf_score")),
                match_strength=str(getattr(result, "match_strength")),
                matched_terms=int(getattr(result, "matched_terms")),
                total_query_terms=int(getattr(result, "total_query_terms")),
                match_ratio=float(getattr(result, "match_ratio")),
                phrase_hit=bool(getattr(result, "phrase_hit")),
                pinned_tier1=bool(getattr(result, "pinned_tier1")),
                is_identifier_hit=bool(getattr(result, "is_identifier_hit")),
                tier=int(getattr(result, "tier")),
                authority_weight=float(getattr(result, "authority_weight")),
                temporal_multiplier=float(getattr(result, "temporal_multiplier")),
                status_multiplier=float(getattr(result, "status_multiplier")),
                matched_identifier=getattr(result, "matched_identifier", None),
                authority_tier=getattr(result, "authority_tier", None),
            )
        )
    return CandidatePool(
        entries=tuple(entries),
        session_hits=tuple(dict(item) for item in session_hits),
        warnings=tuple(str(item) for item in warnings),
        required_legs=tuple(str(item) for item in required_legs),
        optional_legs=tuple(str(item) for item in optional_legs),
        degraded=bool(degraded),
        partial=bool(partial),
    )


def hydrate_candidate_pool(
    pool: CandidatePool, reader: object
) -> tuple[object, list[dict[str, object]]] | None:
    """Rehydrate a cached pool into core results using current documents.

    Returns ``None`` when any cached URI can no longer be loaded from the
    reader (treated as a cache miss so partial results are never returned).
    Only the selected result documents are loaded; bodies were not cached.
    """

    if not pool.cacheable:
        return None
    from .pipeline import SearchResponse, SearchResult

    uris = [entry.uri for entry in pool.entries]
    documents_by_uri: dict[str, object] = {}
    if uris:
        get_documents = getattr(reader, "get_documents", None)
        if callable(get_documents):
            for document in get_documents(uris):
                documents_by_uri[str(getattr(document, "uri"))] = document
        else:
            get_document = getattr(reader, "get_document", None)
            if callable(get_document):
                for uri in uris:
                    document = get_document(uri)
                    if document is not None:
                        documents_by_uri[uri] = document
    if any(entry.uri not in documents_by_uri for entry in pool.entries):
        return None
    results: list[SearchResult] = []
    for entry in pool.entries:
        document = documents_by_uri[entry.uri]
        results.append(
            SearchResult(
                uri=entry.uri,
                document=document,  # type: ignore[arg-type]
                score=entry.score,
                rrf_score=entry.rrf_score,
                match_strength=entry.match_strength,
                matched_terms=entry.matched_terms,
                total_query_terms=entry.total_query_terms,
                match_ratio=entry.match_ratio,
                phrase_hit=entry.phrase_hit,
                pinned_tier1=entry.pinned_tier1,
                is_identifier_hit=entry.is_identifier_hit,
                tier=entry.tier,
                authority_weight=entry.authority_weight,
                temporal_multiplier=entry.temporal_multiplier,
                status_multiplier=entry.status_multiplier,
                matched_identifier=entry.matched_identifier,
                authority_tier=entry.authority_tier,
            )
        )
    response = SearchResponse(
        results=tuple(results),
        warnings=pool.warnings,
        freshness_status="CURRENT",
        required_legs=pool.required_legs,
        optional_legs=pool.optional_legs,
        degraded=False,
    )
    session_hits = [dict(item) for item in pool.session_hits]
    return response, session_hits


class CandidatePoolCache:
    """Generation-aware bounded LRU/TTL cache of compact candidate pools."""

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_CANDIDATE_POOL_MAX_ENTRIES,
        ttl_seconds: float = DEFAULT_CANDIDATE_POOL_TTL_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._cache = TTLLRUCache(
            max_entries=max_entries, ttl_seconds=ttl_seconds, clock=clock
        )
        self._lock = threading.RLock()
        self._generation: str | None = None

    def _sync_generation(self, build_id: str) -> None:
        if self._generation == build_id:
            return
        if self._generation is not None:
            self._cache.invalidate_where(
                lambda key: getattr(key, "build_id", None) != build_id
            )
        self._generation = build_id

    def get(self, key: CandidatePoolKey) -> CandidatePool | None:
        if not isinstance(key, CandidatePoolKey):
            raise TypeError("candidate pool key is invalid")
        with self._lock:
            self._sync_generation(key.build_id)
            value = self._cache.get(key)
        if value is _MISS:
            return None
        if not isinstance(value, CandidatePool):
            return None
        return value

    def put(self, key: CandidatePoolKey, pool: CandidatePool) -> bool:
        if not isinstance(key, CandidatePoolKey):
            raise TypeError("candidate pool key is invalid")
        if not isinstance(pool, CandidatePool) or not pool.cacheable:
            return False
        with self._lock:
            self._sync_generation(key.build_id)
            self._cache.put(key, pool)
        return True

    def discard(self, key: CandidatePoolKey) -> bool:
        return self._cache.discard(key)

    def invalidate_generation(self, build_id: str | None = None) -> int:
        with self._lock:
            if build_id is None:
                self._generation = None
                return self._cache.clear(count_as_eviction=True)
            self._generation = str(build_id)
            return self._cache.invalidate_where(
                lambda key: getattr(key, "build_id", None) != self._generation
            )

    def clear(self) -> None:
        with self._lock:
            self._generation = None
            self._cache.clear()

    def __len__(self) -> int:
        return len(self._cache)

    @property
    def hits(self) -> int:
        return self._cache.hits

    @property
    def misses(self) -> int:
        return self._cache.misses

    @property
    def evictions(self) -> int:
        return self._cache.evictions

    @property
    def generation(self) -> str | None:
        with self._lock:
            return self._generation

    def stats(self) -> dict[str, object]:
        result: dict[str, object] = {
            "name": "candidate_pool",
            "generation": self.generation,
        }
        result.update(self._cache.stats())
        return result


__all__ = [
    "CandidatePool",
    "CandidatePoolCache",
    "CandidatePoolEntry",
    "CandidatePoolKey",
    "DEFAULT_CANDIDATE_POOL_MAX_ENTRIES",
    "DEFAULT_CANDIDATE_POOL_TTL_SECONDS",
    "DEFAULT_QUERY_EMBEDDING_MAX_ENTRIES",
    "DEFAULT_QUERY_EMBEDDING_TTL_SECONDS",
    "DEFAULT_SNIPPET_CHARS",
    "QueryEmbeddingCache",
    "TTLLRUCache",
    "bounded_snippet",
    "build_candidate_pool_key",
    "compact_candidate_pool",
    "hydrate_candidate_pool",
]
