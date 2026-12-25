"""Core retrieval: query AST, lexical scorers, RRF, vector SPI, pipeline."""

from .lexical import (
    LexicalCandidate,
    LexicalFeatures,
    LexicalQuery,
    LexicalScorer,
    PortableBM25Scorer,
    SQLiteBM25Scorer,
    build_lexical_query,
    scorer_for,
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
    "EmbedderBinding",
    "EmbedderDescriptor",
    "FakeQueryEmbedder",
    "FakeVectorProvider",
    "InMemoryRepository",
    "CompatibilityProjection",
    "CompatibilityRetriever",
    "CompatibilitySearchResponse",
    "LexicalCandidate",
    "LexicalFeatures",
    "LexicalQuery",
    "LexicalScorer",
    "PortableBM25Scorer",
    "RetrievalPipeline",
    "SQLiteBM25Scorer",
    "SearchResponse",
    "SearchResult",
    "VectorCandidate",
    "VectorQuery",
    "build_lexical_query",
    "reciprocal_rank_fusion",
    "require_matching_binding",
    "rrf_scores",
    "scorer_for",
    "validate_query",
]
