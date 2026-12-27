"""Core retrieval pipeline and in-memory candidate repository.

The in-memory repository implements the backend candidate contract: it returns
URIs and lexical features only.  Core scorers own lexical order and core RRF
owns fusion; this is the same path a production backend must feed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Mapping, Sequence

from ..errors import CoreError, ErrorCode
from ..identity import document_uri
from ..models import AuthorityAnnotation, Document, LimitsConfig
from ..policy.authority import (
    apply_authority_weight,
    ensure_finite_score,
)
from ..policy.base import PolicyPack, RankingPolicy
from .lexical import (
    LexicalCandidate,
    LexicalQuery,
    build_features,
    compute_corpus_statistics,
    phrase_offsets,
    scorer_for,
    tokenize_text,
)
from .query import ValidatedQuery, validate_query
from .rrf import RRFHit, dedupe_stable_uri, reciprocal_rank_fusion
from .temporal import apply_temporal_status, multiplier_for
from .vector import (
    EmbedderBinding,
    FakeQueryEmbedder,
    FakeVectorProvider,
    QueryEmbedder,
    VectorCandidateProvider,
    VectorLegUnavailable,
    VectorQuery,
    require_matching_binding,
    validate_vector_candidates,
    vector_uri_order,
)


class LexicalLegFailure(Exception):
    """Required lexical/storage failure; must fail the query."""


class StorageUnavailable(LexicalLegFailure):
    pass


@dataclass(frozen=True)
class SearchResult:
    uri: str
    document: Document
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

    @property
    def source(self) -> str:
        return self.document.source_kind

    def to_dict(self) -> dict[str, object]:
        return {
            "uri": self.uri,
            "source": self.source,
            "source_kind": self.document.source_kind,
            "source_instance": self.document.source_instance,
            "native_id": self.document.native_id,
            "title": self.document.title,
            "body": self.document.body,
            "display_path": self.document.display_path,
            "updated_at": self.document.updated_at,
            "observed_at": self.document.observed_at,
            "temporal": self.document.temporal,
            "status": self.document.status,
            "score": self.score,
            "rrf_score": self.rrf_score,
            "match_strength": self.match_strength,
            "matched_terms": self.matched_terms,
            "total_query_terms": self.total_query_terms,
            "match_ratio": self.match_ratio,
            "phrase_hit": self.phrase_hit,
            "pinned_tier1": self.pinned_tier1,
            "is_identifier_hit": self.is_identifier_hit,
            "tier": self.tier,
            "authority_tier": self.authority_tier,
            "authority_weight": self.authority_weight,
            "temporal_multiplier": self.temporal_multiplier,
            "status_multiplier": self.status_multiplier,
            "matched_identifier": self.matched_identifier,
        }


@dataclass(frozen=True)
class SearchResponse:
    results: tuple[SearchResult, ...]
    warnings: tuple[str, ...] = ()
    freshness_status: str = "CURRENT"
    required_legs: tuple[str, ...] = ("lexical",)
    optional_legs: tuple[str, ...] = ()
    lexical_order: tuple[str, ...] = ()
    phrase_order: tuple[str, ...] = ()
    exact_order: tuple[str, ...] = ()
    vector_order: tuple[str, ...] = ()
    rrf_order: tuple[str, ...] = ()
    degraded: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "results": [result.to_dict() for result in self.results],
            "warnings": list(self.warnings),
            "freshness": {
                "status": self.freshness_status,
                "warnings": list(self.warnings),
            },
            "retrieval_legs": {
                "required": list(self.required_legs),
                "optional": list(self.optional_legs),
            },
            "lexical_order": list(self.lexical_order),
            "phrase_order": list(self.phrase_order),
            "exact_order": list(self.exact_order),
            "vector_order": list(self.vector_order),
            "rrf_order": list(self.rrf_order),
            "degraded": self.degraded,
        }


class InMemoryRepository:
    """Candidate-only repository used by conformance and integration tests."""

    def __init__(
        self,
        documents: Sequence[Document],
        policy: PolicyPack,
        *,
        fail_lexical: bool = False,
    ) -> None:
        self.documents = tuple(documents)
        self.policy = policy
        self.fail_lexical = fail_lexical
        self._by_uri = {document.uri: document for document in self.documents}
        self._tokens: dict[str, tuple[str, ...]] = {}
        self._identifiers: dict[str, list[str]] = {}
        for document in self.documents:
            text = f"{document.title}\n{document.body}"
            tokenize = getattr(policy, "tokenize", None)
            tokens = tuple(tokenize(text)) if callable(tokenize) else tokenize_text(text)
            self._tokens[document.uri] = tokens
            values = [identifier.value for identifier in document.identifiers]
            values.extend(
                [
                    document.native_id,
                    *document.legacy_aliases,
                ]
            )
            for value in values:
                if not value:
                    continue
                self._identifiers.setdefault(value, []).append(document.uri)

    def get_document(self, uri: str) -> Document | None:
        return self._by_uri.get(uri)

    def identifier_search(self, value: str, limit: int) -> tuple[str, ...]:
        if self.fail_lexical:
            raise StorageUnavailable("IDENTIFIER_INDEX_UNAVAILABLE")
        return dedupe_stable_uri(self._identifiers.get(value, ()))[:limit]

    def _phrase_hits(self, phrase_terms: tuple[str, ...]) -> list[tuple[int, int, str]]:
        hits: list[tuple[int, int, int, str]] = []
        if not phrase_terms:
            return hits
        for index, document in enumerate(self.documents):
            tokens = self._tokens[document.uri]
            offsets = phrase_offsets(tokens, (_SinglePhrase(phrase_terms),))
            positions = offsets[0].offsets if offsets else ()
            if positions:
                hits.append((-len(positions), positions[0], index, document.uri))
        hits.sort(key=lambda item: (item[0], item[1], item[2]))
        return [(-neg_count, first, uri) for neg_count, first, _, uri in hits]

    def phrase_candidates(
        self, phrase_terms: tuple[str, ...], limit: int
    ) -> tuple[str, ...]:
        if self.fail_lexical:
            raise StorageUnavailable("PHRASE_INDEX_UNAVAILABLE")
        hits = self._phrase_hits(phrase_terms)
        return tuple(uri for _, _, uri in hits[:limit])

    def lexical_candidates(
        self, query: LexicalQuery, limit: int
    ) -> tuple[LexicalCandidate, ...]:
        if self.fail_lexical:
            raise StorageUnavailable("LEXICAL_INDEX_UNAVAILABLE")
        query_terms = set(query.term_values)
        if not query_terms:
            return ()
        all_tokens = [self._tokens[document.uri] for document in self.documents]
        stats = compute_corpus_statistics(all_tokens, tuple(sorted(query_terms)))
        candidates: list[LexicalCandidate] = []
        for document in self.documents:
            tokens = self._tokens[document.uri]
            if not query_terms.intersection(tokens):
                continue
            candidates.append(
                LexicalCandidate(
                    uri=document.uri,
                    features=build_features(tokens, query, stats),
                )
            )
            if len(candidates) >= limit:
                break
        return tuple(candidates)


class _SinglePhrase:
    """Minimal LexicalPhrase-compatible adapter for phrase_offsets."""

    def __init__(self, terms: tuple[str, ...]) -> None:
        self.terms = terms
        self.position = 0


@dataclass(frozen=True)
class RetrievalPipeline:
    policy: PolicyPack
    repository: InMemoryRepository
    limits: LimitsConfig = field(default_factory=LimitsConfig)
    embedder: QueryEmbedder | None = None
    vector_provider: VectorCandidateProvider | None = None
    actual_embedder_binding: EmbedderBinding | None = None
    optional_vector: bool = False
    degrade_on_binding_mismatch: bool = False
    authority_policy: object = None
    authority_enabled: bool = False

    def _exact_matches(
        self, validated: ValidatedQuery
    ) -> dict[str, str]:
        values: list[str] = []
        text = validated.text.strip()
        if text:
            values.append(text)
        for identifier in self.policy.extract_identifiers(validated.text):
            if identifier.value.lower() != text.lower():
                values.append(identifier.value)
        matches: dict[str, str] = {}
        for value in values:
            for uri in self.repository.identifier_search(value, validated.limit):
                matches.setdefault(uri, value)
        return matches

    def _exact_order(
        self, validated: ValidatedQuery
    ) -> tuple[str, ...]:
        return dedupe_stable_uri(tuple(self._exact_matches(validated)))

    def _phrase_order(self, validated: ValidatedQuery) -> tuple[str, ...]:
        ranking = self.policy.ranking()
        limit = validated.limit * ranking.phrase_candidate_multiplier
        found: list[str] = []
        for phrase in validated.lexical.phrases:
            found.extend(self.repository.phrase_candidates(phrase.terms, limit))
        return dedupe_stable_uri(found)

    def _title_order(
        self, hits: Sequence[RRFHit], terms: Sequence[str]
    ) -> tuple[str, ...]:
        """Return a stable title-match ranking for RRF fusion.

        Any title match is a useful signal, but the number of matching title
        terms is not: long titles would otherwise dominate short, precise
        ones.  Preserve the incoming fused order within the title-match set.
        """
        query_terms = set(terms)
        if not query_terms:
            return ()
        stopwords = set(getattr(self.policy, "stopwords", ()))
        tokenize = getattr(self.policy, "tokenize", None)
        ordered: list[str] = []
        for hit in hits:
            document = self.repository.get_document(hit.uri)
            if document is None:
                continue
            title_tokens = (
                tuple(tokenize(document.title))
                if callable(tokenize)
                else tokenize_text(document.title)
            )
            title_terms = {
                token.lower() for token in title_tokens
            } - stopwords
            if query_terms.intersection(title_terms):
                ordered.append(hit.uri)
        return tuple(ordered)

    def _vector_order(
        self, validated: ValidatedQuery
    ) -> tuple[tuple[str, ...], tuple[str, ...], bool]:
        if not self.optional_vector:
            return (), (), False
        if self.embedder is None or self.vector_provider is None:
            return (), ("VECTOR_UNAVAILABLE", "LEXICAL_ONLY"), True
        try:
            if self.actual_embedder_binding is None:
                if self.degrade_on_binding_mismatch:
                    return (), ("VECTOR_MODEL_MISMATCH", "LEXICAL_ONLY"), True
                raise CoreError(
                    ErrorCode.VECTOR_MODEL_MISMATCH,
                    "vector index has no embedder binding",
                    field_name="embedder_binding",
                    reason="VECTOR_MODEL_MISMATCH",
                )
            require_matching_binding(
                self.embedder.describe().binding(),
                self.actual_embedder_binding,
            )
            query = VectorQuery(
                text=validated.text,
                limit=validated.limit,
                policy_fingerprint=self.policy.describe().fingerprint,
            )
            embedding = self.embedder.embed_query(query)
            candidates = self.vector_provider.candidates(
                query, embedding, validated.limit
            )
            validated_candidates = validate_vector_candidates(
                candidates, limit=validated.limit
            )
            return vector_uri_order(validated_candidates), (), False
        except VectorLegUnavailable:
            return (), ("VECTOR_UNAVAILABLE", "LEXICAL_ONLY"), True
        except CoreError as exc:
            if exc.code == ErrorCode.VECTOR_MODEL_MISMATCH:
                if self.degrade_on_binding_mismatch:
                    return (), ("VECTOR_MODEL_MISMATCH", "LEXICAL_ONLY"), True
                raise
            raise

    def search(self, query: object, limit: object = 10) -> SearchResponse:
        validated = validate_query(query, limit, self.limits, self.policy)
        ranking = self.policy.ranking()

        # Required lexical/exact/phrase legs: failures propagate.
        exact_matches = self._exact_matches(validated)
        exact_order = dedupe_stable_uri(tuple(exact_matches))
        phrase_order = self._phrase_order(validated)
        lexical_limit = max(
            ranking.lexical_candidate_floor,
            validated.limit * ranking.lexical_candidate_multiplier,
        )
        candidates = self.repository.lexical_candidates(
            validated.lexical, lexical_limit
        )
        profile = self.policy.lexical_profile()
        scorer = scorer_for(profile.scorer_id)
        lexical_order = scorer.score(validated.lexical, candidates, profile)

        vector_order, vector_warnings, vector_degraded = self._vector_order(validated)
        lists: list[Sequence[str]] = [exact_order]
        if phrase_order:
            lists.append(phrase_order)
        lists.append(lexical_order)
        if vector_order:
            lists.append(vector_order)
        fused = reciprocal_rank_fusion(lists, k=ranking.rrf_k)
        pool_size = max(
            ranking.fused_pool_floor,
            validated.limit * ranking.fused_pool_multiplier,
        )
        pool = fused[:pool_size]

        exact_set = set(exact_order)
        phrase_set = set(phrase_order)
        terms = tuple(validated.lexical.term_values)
        terms_lower = tuple(term.lower() for term in terms)
        pool_uris = [hit.uri for hit in pool]
        documents_by_uri: dict[str, Document] = {}
        get_documents = getattr(self.repository, "get_documents", None)
        if callable(get_documents):
            for document in get_documents(pool_uris):
                documents_by_uri[document.uri] = document
        else:
            for uri in pool_uris:
                document = self.repository.get_document(uri)
                if document is not None:
                    documents_by_uri[uri] = document
        results: list[SearchResult] = []
        for hit in pool:
            document = documents_by_uri.get(hit.uri)
            if document is None:
                continue
            title_lower = document.title.lower()
            text_lower = f"{document.title} {document.body}".lower()
            matched = 0
            for term in terms_lower:
                if term in title_lower:
                    matched += 1
                    continue
                if term in text_lower and re.search(
                    r"\b" + re.escape(term) + r"\b", text_lower
                ):
                    matched += 1
            total_terms = len(terms_lower)
            ratio = (matched / total_terms) if total_terms else 1.0
            phrase_hit = hit.uri in phrase_set
            if ratio >= ranking.strong_ratio or (
                phrase_hit and ratio >= ranking.phrase_strong_ratio
            ):
                strength = "strong"
            elif ratio >= ranking.moderate_ratio:
                strength = "moderate"
            else:
                strength = "weak"
            score = hit.score * (ranking.overlap_base + ranking.overlap_factor * ratio)
            title_matches = sum(
                1 for term in terms_lower if term and term in title_lower
            )
            if title_matches >= 2:
                score += 0.0005 * title_matches
            elif title_matches == 1 and document.source_kind == "workstream":
                score += 0.001
            annotation = self._annotation_for(document)
            weight = (
                annotation.ranking_weight
                if annotation is not None and self.authority_enabled
                else 1.0
            )
            score = apply_authority_weight(
                score, annotation, enabled=self.authority_enabled
            )
            score = apply_temporal_status(
                score, document.temporal, document.status, ranking
            )
            score = ensure_finite_score(score)
            pinned = bool(
                ranking.active_workstream_pin
                and document.source_kind == "workstream"
                and document.status == "active"
                and hit.uri in exact_set
            )
            if pinned:
                score = ensure_finite_score(ranking.active_pin_score)
            is_identifier_hit = hit.uri in exact_set
            tier = 1 if is_identifier_hit or document.source_kind == "workstream" else 2
            temporal_mult = float(
                ranking.temporal_multipliers.get(document.temporal, 1.0)
            )
            status_mult = float(
                ranking.status_multipliers.get(document.status, 1.0)
            )
            results.append(
                SearchResult(
                    uri=hit.uri,
                    document=document,
                    score=score,
                    rrf_score=hit.score,
                    match_strength=strength,
                    matched_terms=matched,
                    total_query_terms=total_terms,
                    match_ratio=ratio,
                    phrase_hit=phrase_hit,
                    pinned_tier1=pinned,
                    is_identifier_hit=is_identifier_hit,
                    tier=tier,
                    authority_tier=(
                        annotation.authority_tier
                        if annotation is not None
                        else None
                    ),
                    authority_weight=weight,
                    temporal_multiplier=temporal_mult,
                    status_multiplier=status_mult,
                    matched_identifier=exact_matches.get(hit.uri),
                )
            )
        results.sort(key=lambda result: (1 if result.pinned_tier1 else 0, result.score), reverse=True)
        truncated = tuple(results[: validated.limit])
        warnings = tuple(vector_warnings)
        degraded = vector_degraded
        return SearchResponse(
            results=truncated,
            warnings=warnings,
            freshness_status="DEGRADED" if degraded else "CURRENT",
            required_legs=("lexical",),
            optional_legs=("vector",) if self.optional_vector else (),
            lexical_order=tuple(lexical_order),
            phrase_order=tuple(phrase_order),
            exact_order=tuple(exact_order),
            vector_order=tuple(vector_order),
            rrf_order=tuple(hit.uri for hit in fused),
            degraded=degraded,
        )

    def _annotation_for(self, document: Document) -> AuthorityAnnotation | None:
        if not self.authority_enabled:
            return document.authority
        if self.authority_policy is None:
            return document.authority
        annotate = getattr(self.authority_policy, "annotate", None)
        if not callable(annotate):
            return document.authority
        from ..policy.authority import AuthorityContext

        return annotate(
            document.to_dict(),
            AuthorityContext(
                silo=document.silo,
                source_instance=document.source_instance,
                source_kind=document.source_kind,
            ),
        )


__all__ = [
    "InMemoryRepository",
    "LexicalLegFailure",
    "RetrievalPipeline",
    "SearchResponse",
    "SearchResult",
    "StorageUnavailable",
]
