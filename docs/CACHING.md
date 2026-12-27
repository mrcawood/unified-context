# Retrieval caching (WP-2)

Retrieval uses process-local, bounded in-memory caches owned by each
`ContextService` instance. Nothing is persisted, shared between processes,
written to disk, or served from Redis. Rendered dossiers and full document
bodies are never cached.

## Query embedding cache

`QueryEmbeddingCache` is keyed by the embedder fingerprint (model, version,
dimensions, normalization, adapter) plus the exact query text. It is reusable
across active index generations because embeddings depend on the embedder, not
the index build. The cache is a thread-safe LRU map bounded by entries
(`DEFAULT_QUERY_EMBEDDING_MAX_ENTRIES = 256`) with a short TTL
(`DEFAULT_QUERY_EMBEDDING_TTL_SECONDS = 300`). Embedder failures are not cached:
an entry is written only after a successful embedding response.

`OllamaEmbedder.embed_query` checks the cache only when a cache instance is
supplied; `ContextService` supplies its cache for query embeddings. Ingestion
and batch `embed_texts` calls are not cached.

## Candidate pool cache

`CandidatePoolCache` is keyed by a `CandidatePoolKey`:

- exact validated query text;
- requested (validated) limit;
- source-kind filter (`source_kinds`);
- session silo filter (`session_silos`);
- `include_sessions`;
- canonical extra `filters`;
- active index build id;
- runtime policy fingerprint and runtime config fingerprint;
- authorization/client-scope boundary (`scope`, currently the configured
  silo).

Presentation-only parameters are deliberately excluded. In particular
`build_candidate_pool_key(..., verbosity=...)` accepts `verbosity` only to
discard it, so a later verbosity escalation reuses the same cached retrieval
pass. Cache lookup happens after input validation, session-silo authorization,
and client-scope tool filtering; keys include the filters and scope so entries
cannot leak between them.

A cached pool stores compact result metadata (URI, title, source, path,
temporal/status, ranking fields) and a bounded body snippet
(`DEFAULT_SNIPPET_CHARS = 320`), not full document bodies or rendered output.
Current full-document responses rehydrate the selected result documents from
the active reader on a cache hit; only URIs/scores/metadata/snippets are
retained in memory. Missing cached URIs invalidate the entry and force a fresh
retrieval pass.

The cache is thread-safe, bounded by entries
(`DEFAULT_CANDIDATE_POOL_MAX_ENTRIES = 64`), and uses a shorter TTL
(`DEFAULT_CANDIDATE_POOL_TTL_SECONDS = 60`). When the active build id changes,
entries for other generations are invalidated immediately; the TTL is a
backstop. Degraded, partial, warning-bearing, or errored passes are never
stored. In particular, vector-leg degradation to `LEXICAL_ONLY` bypasses the
candidate cache, as do session failures and non-`CURRENT` responses.

## Deferred

A recent-document cache keyed by active build id plus URI (bounded by bytes
and TTL) is deferred. Current search rehydrates selected documents from the
existing reader; adding a second body cache would duplicate the reader's own
generation caches without measured benefit.

## Metrics and limits

Each cache exposes content-free observable counters (`hits`, `misses`,
`evictions`, entries, max entries, TTL, generation):
`ContextService.retrieval_cache_stats()` returns both cache snapshots. The
existing content-free metrics surface supports optional
`uc_cache_hits_total`, `uc_cache_misses_total`, and
`uc_cache_evictions_total` families via `MetricsStore.record_cache` /
`record_metrics(cache=...)`. The long-lived MCP adapter does not currently
flush process-local cache deltas into the operator metrics state file, so
counters are observable in-process rather than yet scraped from the timer
exporter. No cache hits or entries are persisted.

## Integration note for WP-1

`build_candidate_pool_key` already ignores `verbosity`; when WP-1 adds a
presentation verbosity parameter to `_search_operation`, pass it through to
the key builder (or leave it out) without adding it to `CandidatePoolKey`.
WP-1 can also render from `CandidatePool.entries` snippets directly to avoid
rehydration for bounded-snippet presentation; the existing full response path
continues to hydrate documents from the active reader.
