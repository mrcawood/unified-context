"""Optional vector candidate-provider and query-embedder SPI.

Both interfaces are optional and disabled by default.  Core RRF consumes only
the provider's ordered candidate list; raw scores are diagnostics.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
from typing import Mapping, Protocol, Sequence

from ..errors import CoreError, ErrorCode
from ..identity import DocumentURI, parse_uri
from ..models import EmbedderBinding


class VectorLegUnavailable(Exception):
    """Typed optional-vector failure eligible for visible degradation."""

    def __init__(self, reason: str = "VECTOR_UNAVAILABLE") -> None:
        super().__init__(reason)
        self.reason = reason


class EmbedderUnavailable(VectorLegUnavailable):
    pass


class VectorProviderUnavailable(VectorLegUnavailable):
    pass


@dataclass(frozen=True)
class EmbedderDescriptor:
    id: str
    version: str
    fingerprint: str
    dimensions: int
    normalization: str

    def __post_init__(self) -> None:
        # Reuse the contract validation on the binding.
        EmbedderBinding(
            id=self.id,
            version=self.version,
            fingerprint=self.fingerprint,
            dimensions=self.dimensions,
            normalization=self.normalization,
        )

    def binding(self) -> EmbedderBinding:
        return EmbedderBinding(
            id=self.id,
            version=self.version,
            fingerprint=self.fingerprint,
            dimensions=self.dimensions,
            normalization=self.normalization,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "version": self.version,
            "fingerprint": self.fingerprint,
            "dimensions": self.dimensions,
            "normalization": self.normalization,
        }


@dataclass(frozen=True)
class VectorProviderDescriptor:
    id: str
    version: str
    fingerprint: str
    backend_id: str
    metric: str

    def __post_init__(self) -> None:
        if len(self.fingerprint) != 64 or any(
            char not in "0123456789abcdef" for char in self.fingerprint
        ):
            raise ValueError("provider fingerprint must be 64 lowercase hex")

    def to_dict(self) -> dict[str, str]:
        return {
            "id": self.id,
            "version": self.version,
            "fingerprint": self.fingerprint,
            "backend_id": self.backend_id,
            "metric": self.metric,
        }


@dataclass(frozen=True)
class VectorQuery:
    text: str
    limit: int
    policy_fingerprint: str

    def __post_init__(self) -> None:
        if self.limit < 1:
            raise ValueError("vector query limit must be >= 1")
        if len(self.policy_fingerprint) != 64:
            raise ValueError("policy fingerprint must be 64 lowercase hex")


@dataclass(frozen=True)
class VectorCandidate:
    uri: str
    score: float | None = None

    def __post_init__(self) -> None:
        parsed = parse_uri(self.uri, field_name="vector_candidate.uri")
        if not isinstance(parsed, DocumentURI):
            raise ValueError("vector candidate URI must be a document URI")
        if self.score is not None:
            if isinstance(self.score, bool) or not isinstance(
                self.score, (int, float)
            ):
                raise ValueError("vector candidate score must be numeric")
            if not math.isfinite(float(self.score)):
                raise ValueError("vector candidate score must be finite")

    def to_dict(self) -> dict[str, object]:
        return {"uri": self.uri, "score": self.score}


class QueryEmbedder(Protocol):
    def describe(self) -> EmbedderDescriptor: ...

    def embed_query(self, query: VectorQuery) -> tuple[float, ...]: ...


class VectorCandidateProvider(Protocol):
    def describe(self) -> VectorProviderDescriptor: ...

    def candidates(
        self,
        query: VectorQuery,
        embedding: tuple[float, ...],
        limit: int,
    ) -> tuple[VectorCandidate, ...]: ...


def deterministic_embedding(
    text: str, dimensions: int, normalization: str
) -> tuple[float, ...]:
    values: list[float] = []
    counter = 0
    while len(values) < dimensions:
        digest = hashlib.sha256(
            f"{text}\x00{counter}".encode("utf-8")
        ).digest()
        for index in range(0, len(digest), 4):
            if len(values) >= dimensions:
                break
            integer = int.from_bytes(digest[index : index + 4], "big")
            values.append((integer / 0xFFFFFFFF) * 2.0 - 1.0)
        counter += 1
    if normalization == "l2":
        norm = math.sqrt(sum(value * value for value in values)) or 1.0
        values = [value / norm for value in values]
    return tuple(values)


@dataclass(frozen=True)
class FakeQueryEmbedder:
    binding: EmbedderBinding
    fail: bool = False

    def describe(self) -> EmbedderDescriptor:
        return EmbedderDescriptor(
            id=self.binding.id,
            version=self.binding.version,
            fingerprint=self.binding.fingerprint,
            dimensions=self.binding.dimensions,
            normalization=self.binding.normalization,
        )

    def embed_query(self, query: VectorQuery) -> tuple[float, ...]:
        if self.fail:
            raise EmbedderUnavailable("EMBEDDER_UNAVAILABLE")
        return deterministic_embedding(
            query.text, self.binding.dimensions, self.binding.normalization
        )

    def embed_texts(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        if self.fail:
            raise EmbedderUnavailable("EMBEDDER_UNAVAILABLE")
        return tuple(
            deterministic_embedding(
                text, self.binding.dimensions, self.binding.normalization
            )
            for text in texts
        )

    def embed_text(self, text: str) -> tuple[float, ...]:
        return self.embed_texts((text,))[0]


@dataclass(frozen=True)
class FakeVectorProvider:
    descriptor: VectorProviderDescriptor
    candidates_by_query: Mapping[str, tuple[VectorCandidate, ...]]
    fail: bool = False
    sort_by_score: bool = True

    def describe(self) -> VectorProviderDescriptor:
        return self.descriptor

    def candidates(
        self,
        query: VectorQuery,
        embedding: tuple[float, ...],
        limit: int,
    ) -> tuple[VectorCandidate, ...]:
        if self.fail:
            raise VectorProviderUnavailable("VECTOR_PROVIDER_UNAVAILABLE")
        configured = tuple(self.candidates_by_query.get(query.text, ()))
        if self.sort_by_score:
            if all(candidate.score is not None for candidate in configured):
                def sort_key(candidate: VectorCandidate) -> tuple[float, str]:
                    score = candidate.score
                    return (-float(score if score is not None else 0.0), candidate.uri)

                configured = tuple(sorted(configured, key=sort_key))
        return configured[:limit]


def validate_vector_candidates(
    candidates: tuple[VectorCandidate, ...] | list[VectorCandidate],
    *,
    limit: int,
) -> tuple[VectorCandidate, ...]:
    values = tuple(candidates)
    if len(values) > limit:
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "vector provider exceeded the requested limit",
            field_name="vector.candidates",
            reason="VECTOR_LIMIT_EXCEEDED",
        )
    seen: set[str] = set()
    for candidate in values:
        if candidate.uri in seen:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "vector provider returned a duplicate URI",
                field_name="vector.candidates",
                reason="VECTOR_DUPLICATE_URI",
            )
        seen.add(candidate.uri)
    return values


def binding_mismatch(
    expected: EmbedderBinding, actual: EmbedderBinding
) -> tuple[str, ...]:
    differences: list[str] = []
    for name in ("id", "version", "fingerprint", "dimensions", "normalization"):
        if getattr(expected, name) != getattr(actual, name):
            differences.append(name)
    return tuple(differences)


def require_matching_binding(
    expected: EmbedderBinding, actual: EmbedderBinding
) -> None:
    if binding_mismatch(expected, actual):
        raise CoreError(
            ErrorCode.VECTOR_MODEL_MISMATCH,
            "configured query embedder does not match the vector index binding",
            field_name="embedder_binding",
            reason="VECTOR_MODEL_MISMATCH",
        )


def vector_uri_order(
    candidates: tuple[VectorCandidate, ...] | list[VectorCandidate],
) -> tuple[str, ...]:
    """The only vector value RRF is allowed to see."""

    return tuple(candidate.uri for candidate in candidates)


@dataclass(frozen=True)
class VectorIndexMetadata:
    binding: EmbedderBinding

    def to_dict(self) -> dict[str, object]:
        return {"embedder_binding": self.binding.to_dict()}


__all__ = [
    "EmbedderDescriptor",
    "EmbedderUnavailable",
    "FakeQueryEmbedder",
    "FakeVectorProvider",
    "QueryEmbedder",
    "VectorCandidate",
    "VectorCandidateProvider",
    "VectorIndexMetadata",
    "VectorLegUnavailable",
    "VectorProviderDescriptor",
    "VectorProviderUnavailable",
    "VectorQuery",
    "binding_mismatch",
    "deterministic_embedding",
    "require_matching_binding",
    "validate_vector_candidates",
    "vector_uri_order",
]
