"""Core-owned lexical AST, features, and versioned scorers.

Backends return candidate URIs/features only.  The core scorer produces the
lexical order consumed by RRF; no backend-native rank enters the pipeline.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import re
from typing import Protocol, Sequence

from ..policy.base import LexicalProfile, validate_text_search_config

LEXICAL_QUERY_SCHEMA_VERSION = "1.0.0"
LEXICAL_FEATURE_SCHEMA_VERSION = "1.0.0"
SCORER_VERSION = "1.0.0"
PORTABLE_BM25 = "portable-bm25-v1"
SQLITE_BM25 = "sqlite-bm25-v1"
POSTGRES_BM25 = "postgres-bm25-v1"

_TOKEN_RE = re.compile(r"[A-Za-z0-9_./:-]+", re.UNICODE)
_STRIP = ":;,.!?()[]{}"


def tokenize_text(text: str) -> tuple[str, ...]:
    return tuple(
        token.strip(_STRIP).lower()
        for token in _TOKEN_RE.findall(text)
        if token.strip(_STRIP)
    )


@dataclass(frozen=True)
class LexicalTerm:
    value: str
    position: int

    def __post_init__(self) -> None:
        if not self.value:
            raise ValueError("lexical term must not be empty")
        if self.position < 0:
            raise ValueError("lexical term position must be >= 0")

    def to_dict(self) -> dict[str, object]:
        return {"value": self.value, "position": self.position}


@dataclass(frozen=True)
class LexicalPhrase:
    terms: tuple[str, ...]
    position: int

    def __post_init__(self) -> None:
        if not self.terms:
            raise ValueError("lexical phrase must contain terms")
        object.__setattr__(self, "terms", tuple(self.terms))

    def to_dict(self) -> dict[str, object]:
        return {"terms": list(self.terms), "position": self.position}


@dataclass(frozen=True)
class LexicalQuery:
    schema_version: str
    normalized_text: str
    terms: tuple[LexicalTerm, ...]
    phrases: tuple[LexicalPhrase, ...]
    profile_fingerprint: str
    text_search_config: str = "english"

    def __post_init__(self) -> None:
        if self.schema_version != LEXICAL_QUERY_SCHEMA_VERSION:
            raise ValueError("unsupported lexical query schema version")
        object.__setattr__(self, "terms", tuple(self.terms))
        object.__setattr__(self, "phrases", tuple(self.phrases))
        validate_text_search_config(self.text_search_config)

    @property
    def term_values(self) -> tuple[str, ...]:
        return tuple(term.value for term in self.terms)

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "normalized_text": self.normalized_text,
            "terms": [term.to_dict() for term in self.terms],
            "phrases": [phrase.to_dict() for phrase in self.phrases],
            "profile_fingerprint": self.profile_fingerprint,
            "text_search_config": self.text_search_config,
        }


@dataclass(frozen=True)
class TermFrequency:
    term: str
    frequency: int

    def __post_init__(self) -> None:
        if self.frequency < 0:
            raise ValueError("term frequency must be >= 0")

    def to_dict(self) -> dict[str, object]:
        return {"term": self.term, "frequency": self.frequency}


@dataclass(frozen=True)
class PhraseOffset:
    phrase_index: int
    offsets: tuple[int, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "offsets", tuple(self.offsets))

    def to_dict(self) -> dict[str, object]:
        return {"phrase_index": self.phrase_index, "offsets": list(self.offsets)}


@dataclass(frozen=True)
class CorpusStatistics:
    document_count: int
    average_document_length: float
    document_frequency: tuple[TermFrequency, ...]
    collection_frequency: tuple[TermFrequency, ...] = ()

    def __post_init__(self) -> None:
        if self.document_count < 0:
            raise ValueError("document_count must be >= 0")
        if not math.isfinite(self.average_document_length):
            raise ValueError("average_document_length must be finite")
        object.__setattr__(
            self, "document_frequency", tuple(self.document_frequency)
        )
        object.__setattr__(
            self, "collection_frequency", tuple(self.collection_frequency)
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "document_count": self.document_count,
            "average_document_length": self.average_document_length,
            "document_frequency": [item.to_dict() for item in self.document_frequency],
            "collection_frequency": [
                item.to_dict() for item in self.collection_frequency
            ],
        }


@dataclass(frozen=True)
class LexicalFeatures:
    term_frequencies: tuple[TermFrequency, ...]
    document_length: int
    phrase_offsets: tuple[PhraseOffset, ...]
    corpus_statistics: CorpusStatistics

    def __post_init__(self) -> None:
        if self.document_length < 0:
            raise ValueError("document_length must be >= 0")
        object.__setattr__(
            self, "term_frequencies", tuple(self.term_frequencies)
        )
        object.__setattr__(self, "phrase_offsets", tuple(self.phrase_offsets))

    def frequency_map(self) -> dict[str, int]:
        return {item.term: item.frequency for item in self.term_frequencies}

    def to_dict(self) -> dict[str, object]:
        return {
            "term_frequencies": [
                item.to_dict() for item in self.term_frequencies
            ],
            "document_length": self.document_length,
            "phrase_offsets": [item.to_dict() for item in self.phrase_offsets],
            "corpus_statistics": self.corpus_statistics.to_dict(),
        }


@dataclass(frozen=True)
class LexicalCandidate:
    uri: str
    features: LexicalFeatures

    def to_dict(self) -> dict[str, object]:
        return {"uri": self.uri, "features": self.features.to_dict()}


@dataclass(frozen=True)
class ScorerDescriptor:
    id: str
    version: str
    feature_schema_version: str

    def to_dict(self) -> dict[str, str]:
        return {
            "id": self.id,
            "version": self.version,
            "feature_schema_version": self.feature_schema_version,
        }


class LexicalScorer(Protocol):
    def describe(self) -> ScorerDescriptor: ...

    def score(
        self,
        query: LexicalQuery,
        candidates: tuple[LexicalCandidate, ...],
        profile: LexicalProfile,
    ) -> tuple[str, ...]: ...


def profile_fingerprint(profile: LexicalProfile) -> str:
    return hashlib.sha256(
        json.dumps(profile.to_dict(), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def lexical_index_config(profile: LexicalProfile) -> dict[str, str]:
    """Return the lexical configuration a backend must use at index time.

    The backend and the query builder both derive ``text_search_config`` from
    the same ``LexicalProfile`` value.  Keeping this projection in core makes
    index/query config equality a testable property instead of a convention
    duplicated per backend.
    """

    return {
        "text_search_config": validate_text_search_config(
            profile.text_search_config
        ),
        "tokenizer_id": profile.tokenizer_id,
    }


def lexical_query_config(query: LexicalQuery) -> str:
    """Return the text search configuration a backend must use at query time."""

    return validate_text_search_config(query.text_search_config)


def build_lexical_query(text: str, policy: object) -> LexicalQuery:
    profile = policy.lexical_profile()  # type: ignore[attr-defined]
    terms = tuple(
        LexicalTerm(value=value, position=position)
        for position, value in enumerate(policy.query_terms(text))  # type: ignore[attr-defined]
    )
    phrases = tuple(
        LexicalPhrase(terms=tuple(value.split()), position=position)
        for position, value in enumerate(policy.query_phrases(text))  # type: ignore[attr-defined]
        if value.split()
    )
    normalized = " ".join(text.split())
    return LexicalQuery(
        schema_version = LEXICAL_QUERY_SCHEMA_VERSION,
        normalized_text=normalized,
        terms=terms,
        phrases=phrases,
        profile_fingerprint=profile_fingerprint(profile),
        text_search_config=profile.text_search_config,
    )


def phrase_offsets(
    tokens: Sequence[str], phrases: Sequence[LexicalPhrase]
) -> tuple[PhraseOffset, ...]:
    results: list[PhraseOffset] = []
    for index, phrase in enumerate(phrases):
        needle = list(phrase.terms)
        offsets: list[int] = []
        if needle and len(needle) <= len(tokens):
            for start in range(0, len(tokens) - len(needle) + 1):
                if list(tokens[start : start + len(needle)]) == needle:
                    offsets.append(start)
        results.append(PhraseOffset(phrase_index=index, offsets=tuple(offsets)))
    return tuple(results)


def build_features(
    tokens: Sequence[str],
    query: LexicalQuery,
    corpus_statistics: CorpusStatistics,
) -> LexicalFeatures:
    counts: dict[str, int] = {}
    for token in tokens:
        counts[token] = counts.get(token, 0) + 1
    term_frequencies = tuple(
        TermFrequency(term=term, frequency=counts[term])
        for term in sorted(counts)
    )
    return LexicalFeatures(
        term_frequencies=term_frequencies,
        document_length=len(tokens),
        phrase_offsets=phrase_offsets(tokens, query.phrases),
        corpus_statistics=corpus_statistics,
    )


def compute_corpus_statistics(
    tokenized_documents: Sequence[Sequence[str]],
    query_terms: Sequence[str],
) -> CorpusStatistics:
    document_count = len(tokenized_documents)
    lengths = [len(tokens) for tokens in tokenized_documents]
    average = (sum(lengths) / document_count) if document_count else 0.0
    unique_terms = sorted(set(query_terms))
    df: dict[str, int] = {term: 0 for term in unique_terms}
    cf: dict[str, int] = {term: 0 for term in unique_terms}
    for tokens in tokenized_documents:
        counts: dict[str, int] = {}
        for token in tokens:
            counts[token] = counts.get(token, 0) + 1
        for term in unique_terms:
            if counts.get(term, 0):
                df[term] += 1
                cf[term] += counts[term]
    return CorpusStatistics(
        document_count=document_count,
        average_document_length=average,
        document_frequency=tuple(
            TermFrequency(term=term, frequency=df[term]) for term in unique_terms
        ),
        collection_frequency=tuple(
            TermFrequency(term=term, frequency=cf[term]) for term in unique_terms
        ),
    )


def _score_terms(
    query: LexicalQuery,
    candidate: LexicalCandidate,
    *,
    sqlite_compat: bool,
) -> float:
    stats = candidate.features.corpus_statistics
    n_docs = max(stats.document_count, 1)
    avgdl = stats.average_document_length or 1.0
    if avgdl <= 0:
        avgdl = 1.0
    dl = candidate.features.document_length
    tf_map = candidate.features.frequency_map()
    df_map = {item.term: item.frequency for item in stats.document_frequency}
    k1 = 1.2
    b = 0.75
    score = 0.0
    for term in sorted(set(query.term_values)):
        tf = float(tf_map.get(term, 0))
        if tf <= 0:
            continue
        df = float(df_map.get(term, 0))
        if sqlite_compat:
            # SQLite FTS5 bm25-style inverse document frequency, including
            # its positive clamp.  FTS5 returns the negative of this sum;
            # descending relevance order is the compatibility surface.
            idf = math.log((n_docs - df + 0.5) / (df + 0.5))
            if idf <= 0.0:
                idf = 1e-6
            tf_part = tf / (k1 * (1.0 - b + b * dl / avgdl) + tf)
        else:
            idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
            tf_part = tf * (k1 + 1.0) / (
                tf + k1 * (1.0 - b + b * dl / avgdl)
            )
        score += idf * tf_part
    return score


class PortableBM25Scorer:
    def describe(self) -> ScorerDescriptor:
        return ScorerDescriptor(
            id=PORTABLE_BM25,
            version=SCORER_VERSION,
            feature_schema_version = LEXICAL_FEATURE_SCHEMA_VERSION,
        )

    def score(
        self,
        query: LexicalQuery,
        candidates: tuple[LexicalCandidate, ...],
        profile: LexicalProfile,
    ) -> tuple[str, ...]:
        scored = [
            (_score_terms(query, candidate, sqlite_compat=False), candidate.uri)
            for candidate in candidates
        ]
        # Stable sort preserves backend/insertion order for equal scores.
        scored.sort(key=lambda item: item[0], reverse=True)
        return tuple(uri for _, uri in scored)

    def score_diagnostics(
        self,
        query: LexicalQuery,
        candidates: tuple[LexicalCandidate, ...],
        profile: LexicalProfile,
    ) -> dict[str, float]:
        return {
            candidate.uri: _score_terms(query, candidate, sqlite_compat=False)
            for candidate in candidates
        }


class SQLiteBM25Scorer:
    """Named core scorer; never calls SQLite ``bm25()``."""

    def describe(self) -> ScorerDescriptor:
        return ScorerDescriptor(
            id=SQLITE_BM25,
            version=SCORER_VERSION,
            feature_schema_version = LEXICAL_FEATURE_SCHEMA_VERSION,
        )

    def score(
        self,
        query: LexicalQuery,
        candidates: tuple[LexicalCandidate, ...],
        profile: LexicalProfile,
    ) -> tuple[str, ...]:
        scored = [
            (_score_terms(query, candidate, sqlite_compat=True), candidate.uri)
            for candidate in candidates
        ]
        scored.sort(key=lambda item: item[0], reverse=True)
        return tuple(uri for _, uri in scored)

    def score_diagnostics(
        self,
        query: LexicalQuery,
        candidates: tuple[LexicalCandidate, ...],
        profile: LexicalProfile,
    ) -> dict[str, float]:
        return {
            candidate.uri: _score_terms(query, candidate, sqlite_compat=True)
            for candidate in candidates
        }


class PostgresBM25Scorer:
    """Named Postgres scorer over core ``LexicalFeatures``.

    The backend never supplies a database-side rank; it returns candidate
    rows with features and this scorer owns order.  The formula is the
    canonical BM25 variant (the same positive IDF form as
    ``portable-bm25-v1``) under an explicit id so index metadata pins which
    scorer produced an order without relying on SQLite compatibility quirks.
    """

    def describe(self) -> ScorerDescriptor:
        return ScorerDescriptor(
            id=POSTGRES_BM25,
            version=SCORER_VERSION,
            feature_schema_version = LEXICAL_FEATURE_SCHEMA_VERSION,
        )

    def score(
        self,
        query: LexicalQuery,
        candidates: tuple[LexicalCandidate, ...],
        profile: LexicalProfile,
    ) -> tuple[str, ...]:
        scored = [
            (_score_terms(query, candidate, sqlite_compat=False), candidate.uri)
            for candidate in candidates
        ]
        scored.sort(key=lambda item: item[0], reverse=True)
        return tuple(uri for _, uri in scored)

    def score_diagnostics(
        self,
        query: LexicalQuery,
        candidates: tuple[LexicalCandidate, ...],
        profile: LexicalProfile,
    ) -> dict[str, float]:
        return {
            candidate.uri: _score_terms(query, candidate, sqlite_compat=False)
            for candidate in candidates
        }


@dataclass(frozen=True)
class PostgresLexicalFeatureBuilder:
    """Build portable ``LexicalFeatures`` from stored candidate text.

    Postgres stores candidate text/token summaries but returns no native
    rank.  This builder reconstructs feature objects with the core tokenizer
    so the core scorer produces order identically to the SQLite backend.
    """

    tokenize: object = tokenize_text

    def tokens(self, text: str) -> tuple[str, ...]:
        return tuple(self.tokenize(text))  # type: ignore[operator]

    def features(
        self,
        tokens: Sequence[str],
        query: LexicalQuery,
        corpus_statistics: CorpusStatistics,
    ) -> LexicalFeatures:
        return build_features(tokens, query, corpus_statistics)


def scorer_for(scorer_id: str) -> LexicalScorer:
    if scorer_id == PORTABLE_BM25:
        return PortableBM25Scorer()
    if scorer_id == SQLITE_BM25:
        return SQLiteBM25Scorer()
    if scorer_id == POSTGRES_BM25:
        return PostgresBM25Scorer()
    raise ValueError(f"unsupported lexical scorer: {scorer_id}")


__all__ = [
    "LEXICAL_FEATURE_SCHEMA_VERSION",
    "LEXICAL_QUERY_SCHEMA_VERSION",
    "PORTABLE_BM25",
    "POSTGRES_BM25",
    "SQLITE_BM25",
    "CorpusStatistics",
    "LexicalCandidate",
    "LexicalFeatures",
    "LexicalPhrase",
    "LexicalProfile",
    "LexicalQuery",
    "LexicalScorer",
    "LexicalTerm",
    "PhraseOffset",
    "PortableBM25Scorer",
    "PostgresBM25Scorer",
    "PostgresLexicalFeatureBuilder",
    "SQLiteBM25Scorer",
    "ScorerDescriptor",
    "TermFrequency",
    "build_features",
    "build_lexical_query",
    "compute_corpus_statistics",
    "phrase_offsets",
    "profile_fingerprint",
    "scorer_for",
    "tokenize_text",
]
