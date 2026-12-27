"""Core retrieval: query AST, lexical scorers, RRF, vector SPI, pipeline."""

from .cache import (
    CandidatePool,
    CandidatePoolCache,
    CandidatePoolEntry,
    CandidatePoolKey,
    QueryEmbeddingCache,
    build_candidate_pool_key,
    compact_candidate_pool,
    hydrate_candidate_pool,
)
from .lexical import (
    LexicalCandidate,
    LexicalFeatures,
    LexicalQuery,
    LexicalScorer,
    PortableBM25Scorer,
    PostgresBM25Scorer,
    PostgresLexicalFeatureBuilder,
    SQLiteBM25Scorer,
    build_lexical_query,
    scorer_for,
)
from .ollama import OllamaEmbedder, embedder_fingerprint
from .pgvector import (
    PgVectorProvider,
    provider_fingerprint,
    validate_vector_index_contract,
    vector_distance_query,
)
from .compat import (
    CompatibilityProjection,
    CompatibilityRetriever,
    CompatibilitySearchResponse,
)
from .pipeline import InMemoryRepository, RetrievalPipeline, SearchResponse, SearchResult
from .query import validate_query
from .rrf import reciprocal_rank_fusion, rrf_scores
from .vector import (
    EmbedderBinding,
    EmbedderDescriptor,
    FakeQueryEmbedder,
    FakeVectorProvider,
    VectorCandidate,
    VectorQuery,
    require_matching_binding,
)

__all__ = [
    "CandidatePool",
    "CandidatePoolCache",
    "CandidatePoolEntry",
    "CandidatePoolKey",
    "EmbedderBinding",
    "EmbedderDescriptor",
    "FakeQueryEmbedder",
    "FakeVectorProvider",
    "QueryEmbeddingCache",
    "build_candidate_pool_key",
    "compact_candidate_pool",
    "hydrate_candidate_pool",
    "InMemoryRepository",
    "CompatibilityProjection",
    "CompatibilityRetriever",
    "CompatibilitySearchResponse",
    "LexicalCandidate",
    "LexicalFeatures",
    "LexicalQuery",
    "LexicalScorer",
    "OllamaEmbedder",
    "PgVectorProvider",
    "PortableBM25Scorer",
    "PostgresBM25Scorer",
    "PostgresLexicalFeatureBuilder",
    "RetrievalPipeline",
    "SQLiteBM25Scorer",
    "SearchResponse",
    "SearchResult",
    "VectorCandidate",
    "VectorQuery",
    "build_lexical_query",
    "embedder_fingerprint",
    "provider_fingerprint",
    "reciprocal_rank_fusion",
    "require_matching_binding",
    "rrf_scores",
    "scorer_for",
    "validate_query",
    "validate_vector_index_contract",
    "vector_distance_query",
]
