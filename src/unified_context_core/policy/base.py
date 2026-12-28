"""Policy SPI and policy-defined value objects."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from types import MappingProxyType
from typing import Mapping, Protocol, runtime_checkable

from ..models import AuthorityAnnotation, Identifier, ReductionDecision
from ..screening import DEFAULT_SCREENING_PRESET

TEXT_SEARCH_CONFIG_RE = re.compile(
    r"^[a-z][a-z0-9_-]{0,62}(?:\.[a-z][a-z0-9_-]{0,62})?$"
)


def validate_text_search_config(value: object) -> str:
    """Validate one PostgreSQL text search configuration name.

    The same value is used to build the index tsvector and to derive the
    query tsquery.  Keeping the validator in the policy layer means a backend
    cannot silently pick a different configuration on either side.
    """

    if not isinstance(value, str) or not value:
        raise ValueError("text_search_config must be a non-empty string")
    if TEXT_SEARCH_CONFIG_RE.fullmatch(value) is None:
        raise ValueError(
            "text_search_config must be a lowercase text search config token"
        )
    return value


@dataclass(frozen=True)
class PolicyDescriptor:
    policy_id: str
    version: str
    schema_version: str
    fingerprint: str
    parser_version: str
    redactor_version: str
    denylist_fingerprint: str

    def to_dict(self) -> dict[str, str]:
        return {
            "policy_id": self.policy_id,
            "version": self.version,
            "schema_version": self.schema_version,
            "fingerprint": self.fingerprint,
            "parser_version": self.parser_version,
            "redactor_version": self.redactor_version,
            "denylist_fingerprint": self.denylist_fingerprint,
        }


@dataclass(frozen=True)
class LexicalProfile:
    tokenizer_id: str
    stopwords: tuple[str, ...]
    phrase_limit: int
    scorer_id: str
    scorer_version: str
    text_search_config: str = "english"

    def __post_init__(self) -> None:
        object.__setattr__(self, "stopwords", tuple(self.stopwords))
        if self.phrase_limit < 0:
            raise ValueError("phrase_limit must be >= 0")
        validate_text_search_config(self.text_search_config)

    def to_dict(self) -> dict[str, object]:
        return {
            "tokenizer_id": self.tokenizer_id,
            "stopwords": list(self.stopwords),
            "phrase_limit": self.phrase_limit,
            "scorer_id": self.scorer_id,
            "scorer_version": self.scorer_version,
            "text_search_config": self.text_search_config,
        }


@dataclass(frozen=True)
class RedactionContext:
    silo: str
    source_instance: str
    source_kind: str
    field_path: str = ""
    screening_preset: str = DEFAULT_SCREENING_PRESET
    permissive_acknowledged: bool = False


@dataclass(frozen=True)
class RedactionResult:
    record: Mapping[str, object]
    replacement_count: int
    applied_rule_ids: tuple[str, ...]
    safe: bool = True
    excluded: bool = False
    exclusion_reason: str | None = None
    excluded_rule_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "record", MappingProxyType(dict(self.record)))
        object.__setattr__(self, "applied_rule_ids", tuple(self.applied_rule_ids))
        object.__setattr__(self, "excluded_rule_ids", tuple(self.excluded_rule_ids))
        if self.excluded and self.safe:
            # An excluded result retains the restricted payload for audit and
            # exclusion diagnostics; it is never publishable as safe.
            object.__setattr__(self, "safe", False)


@dataclass(frozen=True)
class Violation:
    rule_id: str
    field_path: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {
            "rule_id": self.rule_id,
            "field_path": self.field_path,
            "message": self.message,
        }


@dataclass(frozen=True)
class RankingPolicy:
    rrf_k: int = 60
    phrase_candidate_multiplier: int = 2
    lexical_candidate_floor: int = 50
    lexical_candidate_multiplier: int = 3
    fused_pool_floor: int = 25
    fused_pool_multiplier: int = 2
    strong_ratio: float = 0.85
    phrase_strong_ratio: float = 0.60
    moderate_ratio: float = 0.50
    overlap_base: float = 1.0
    overlap_factor: float = 0.0
    active_pin_score: float = 999.0
    active_workstream_pin: bool = False
    temporal_multipliers: Mapping[str, float] = field(default_factory=dict)
    status_multipliers: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.rrf_k < 1:
            raise ValueError("rrf_k must be >= 1")
        for name in (
            "strong_ratio",
            "phrase_strong_ratio",
            "moderate_ratio",
            "overlap_base",
            "overlap_factor",
            "active_pin_score",
        ):
            value = float(getattr(self, name))
            if value != value or value in (float("inf"), float("-inf")):
                raise ValueError(f"{name} must be finite")
        object.__setattr__(
            self,
            "temporal_multipliers",
            MappingProxyType(dict(self.temporal_multipliers)),
        )
        object.__setattr__(
            self,
            "status_multipliers",
            MappingProxyType(dict(self.status_multipliers)),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "rrf_k": self.rrf_k,
            "phrase_candidate_multiplier": self.phrase_candidate_multiplier,
            "lexical_candidate_floor": self.lexical_candidate_floor,
            "lexical_candidate_multiplier": self.lexical_candidate_multiplier,
            "fused_pool_floor": self.fused_pool_floor,
            "fused_pool_multiplier": self.fused_pool_multiplier,
            "strong_ratio": self.strong_ratio,
            "phrase_strong_ratio": self.phrase_strong_ratio,
            "moderate_ratio": self.moderate_ratio,
            "overlap_base": self.overlap_base,
            "overlap_factor": self.overlap_factor,
            "active_pin_score": self.active_pin_score,
            "active_workstream_pin": self.active_workstream_pin,
            "temporal_multipliers": dict(self.temporal_multipliers),
            "status_multipliers": dict(self.status_multipliers),
        }


@dataclass(frozen=True)
class PresentationPolicy:
    dossier_max_tokens: int = 1400
    tier_token_budget: int = 1050
    session_token_budget: int = 350
    excerpt_chars: int = 280
    truncation_marker: str = "\n... [TRUNCATED_TO_TOKEN_BUDGET]"
    default_verbosity: int = 2
    strong_excerpt_chars: int = 400
    moderate_excerpt_chars: int = 200

    def __post_init__(self) -> None:
        for name in (
            "dossier_max_tokens",
            "tier_token_budget",
            "session_token_budget",
            "excerpt_chars",
            "strong_excerpt_chars",
            "moderate_excerpt_chars",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{name} must be an integer")
        if self.dossier_max_tokens < 1:
            raise ValueError("dossier_max_tokens must be >= 1")
        if self.excerpt_chars < 1:
            raise ValueError("excerpt_chars must be >= 1")
        if (
            isinstance(self.default_verbosity, bool)
            or not isinstance(self.default_verbosity, int)
            or not 0 <= self.default_verbosity <= 5
        ):
            raise ValueError("default_verbosity must be an integer between 0 and 5")
        if not 1 <= self.strong_excerpt_chars <= 400:
            raise ValueError("strong_excerpt_chars must be between 1 and 400")
        if not 1 <= self.moderate_excerpt_chars <= self.strong_excerpt_chars:
            raise ValueError(
                "moderate_excerpt_chars must be between 1 and strong_excerpt_chars"
            )

    def to_dict(self) -> dict[str, object]:
        return {
            "dossier_max_tokens": self.dossier_max_tokens,
            "tier_token_budget": self.tier_token_budget,
            "session_token_budget": self.session_token_budget,
            "excerpt_chars": self.excerpt_chars,
            "truncation_marker": self.truncation_marker,
            "default_verbosity": self.default_verbosity,
            "strong_excerpt_chars": self.strong_excerpt_chars,
            "moderate_excerpt_chars": self.moderate_excerpt_chars,
        }


class PolicyPack(Protocol):
    def describe(self) -> PolicyDescriptor: ...

    def lexical_profile(self) -> LexicalProfile: ...

    def query_terms(self, query: str) -> tuple[str, ...]: ...

    def query_phrases(self, query: str) -> tuple[str, ...]: ...

    def extract_identifiers(self, text: str) -> tuple[Identifier, ...]: ...

    def redact(
        self, record: Mapping[str, object], context: RedactionContext
    ) -> RedactionResult: ...

    def scan(
        self, record: Mapping[str, object], secrets: object
    ) -> tuple[Violation, ...]: ...

    def ranking(self) -> RankingPolicy: ...

    def presentation(self) -> PresentationPolicy: ...

    def session_visible(self, silo: str, session_id: str) -> bool: ...

    def collection_dedupe_keys(self, source_kind: str) -> tuple[str, ...]: ...

    def retrieval_dedupe_keys(self) -> tuple[str, ...]: ...


class SecretProvider(Protocol):
    def generation(self) -> str: ...

    def contains_known_secret(self, text: str) -> bool: ...


class ReductionPolicy(Protocol):
    def describe(self) -> PolicyDescriptor: ...

    def decide(
        self, record: Mapping[str, object], context: object
    ) -> ReductionDecision: ...


class AuthorityPolicy(Protocol):
    def describe(self) -> PolicyDescriptor: ...

    def annotate(
        self, record: Mapping[str, object], context: object
    ) -> AuthorityAnnotation: ...


__all__ = [
    "AuthorityAnnotation",
    "AuthorityPolicy",
    "LexicalProfile",
    "PolicyDescriptor",
    "PolicyPack",
    "PresentationPolicy",
    "RankingPolicy",
    "RedactionContext",
    "RedactionResult",
    "ReductionDecision",
    "ReductionPolicy",
    "SecretProvider",
    "TEXT_SEARCH_CONFIG_RE",
    "Violation",
    "validate_text_search_config",
]
