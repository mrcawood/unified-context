"""pgvector ANN candidate provider and vector-contract checks.

The provider returns ordered document URIs plus an optional diagnostic score;
core RRF consumes only the ordered URI list.  ANN ordering is the vector
leg's candidate order; it is never treated as a cross-leg score and never
max-fused with lexical scores.

Vector contract checks compare the configured embedder binding
(``id, version, fingerprint, dimensions, normalization``) against the index
metadata binding and raise a typed ``VECTOR_MODEL_MISMATCH`` on any
difference.  An unavailable provider raises a typed
:class:`VectorProviderUnavailable` so the pipeline degrades visibly to
``LEXICAL_ONLY``.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any, Mapping, Protocol, Sequence

from ..errors import CoreError, ErrorCode
from ..identity import DocumentURI, parse_uri
from ..models import EmbedderBinding
from .vector import (
    EmbedderDescriptor,
    VectorCandidate,
    VectorProviderDescriptor,
    VectorProviderUnavailable,
    VectorQuery,
    require_matching_binding,
)

PGVECTOR_PROVIDER_VERSION = "1.0.0"
PGVECTOR_PROVIDER_ID = "pgvector"
PGVECTOR_METRIC = "cosine"
_GENERATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class VectorQueryClient(Protocol):
    def fetchall(
        self, sql: str, params: Sequence[Any] = ()
    ) -> list[Mapping[str, Any]]: ...


def provider_fingerprint(
    *,
    table: str,
    metric: str,
    binding_fingerprint: str,
    version: str = PGVECTOR_PROVIDER_VERSION,
) -> str:
    payload = json.dumps(
        {
            "provider": PGVECTOR_PROVIDER_ID,
            "version": version,
            "table": table,
            "metric": metric,
            "binding_fingerprint": binding_fingerprint,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def validate_vector_index_contract(
    index_bindings: Sequence[EmbedderBinding],
    actual: EmbedderBinding | EmbedderDescriptor,
) -> EmbedderBinding:
    """Require one index binding that exactly matches the query embedder.

    Checks the five contract fields (id, version, fingerprint, dimensions,
    normalization).  Missing or mismatched bindings fail closed with
    ``VECTOR_MODEL_MISMATCH``; no partial vector answer is produced.
    """

    bindings = tuple(index_bindings)
    candidate = actual.binding() if isinstance(actual, EmbedderDescriptor) else actual
    if not bindings:
        raise CoreError(
            ErrorCode.VECTOR_MODEL_MISMATCH,
            "vector index has no embedder binding",
            field_name="embedder_binding",
            reason="VECTOR_MODEL_MISMATCH",
        )
    for binding in bindings:
        if binding == candidate:
            require_matching_binding(candidate, binding)
            return binding
    # Reuse the canonical mismatch error after a diagnostic field check.
    require_matching_binding(candidate, bindings[0])
    raise CoreError(
        ErrorCode.VECTOR_MODEL_MISMATCH,
        "configured query embedder does not match the vector index binding",
        field_name="embedder_binding",
        reason="VECTOR_MODEL_MISMATCH",
    )


def vector_distance_query(
    *,
    table: str = "uc_chunk",
    metric: str = PGVECTOR_METRIC,
    schema: str = "public",
) -> str:
    """Return the ANN candidate SQL; never selects a database-side rank."""

    if table not in {"uc_chunk"}:
        raise ValueError("unsupported pgvector table")
    if metric != PGVECTOR_METRIC:
        raise ValueError("unsupported pgvector metric")
    if not isinstance(schema, str) or not re.fullmatch(
        r"[a-z_][a-z0-9_]{0,62}", schema
    ):
        raise ValueError("unsupported pgvector schema")
    if schema != "public":
        raise ValueError("pgvector provider supports only the public schema")
    if table == "uc_chunk":
        uri_expr = "document_uri"
    else:
        uri_expr = "uri"
    return (
        "/* uc:vector_candidates */ "
        f"SELECT {uri_expr} AS uri, "
        "embedding <=> %s::vector AS distance "
        f"FROM {schema}.{table} "
        "WHERE generation_id = %s AND embedding IS NOT NULL "
        "ORDER BY embedding <=> %s::vector "
        "LIMIT %s"
    )


class PgVectorProvider:
    """Vector candidate provider backed by a per-generation HNSW index."""

    def __init__(
        self,
        client: VectorQueryClient | None,
        *,
        generation_id: str,
        binding: EmbedderBinding,
        table: str = "uc_chunk",
        metric: str = PGVECTOR_METRIC,
        version: str = PGVECTOR_PROVIDER_VERSION,
        schema: str = "public",
    ) -> None:
        if not isinstance(generation_id, str) or not _GENERATION_ID_RE.fullmatch(
            generation_id
        ):
            raise ValueError("generation_id is invalid")
        if not isinstance(binding, EmbedderBinding):
            raise ValueError("binding must be an EmbedderBinding")
        if table not in {"uc_chunk"}:
            raise ValueError("unsupported pgvector table")
        if metric != PGVECTOR_METRIC:
            raise ValueError("unsupported pgvector metric")
        if schema != "public":
            raise ValueError("pgvector provider supports only the public schema")
        self.client = client
        self.generation_id = generation_id
        self.binding = binding
        self.table = table
        self.metric = metric
        self.version = version
        self.schema = schema
        self.fingerprint = provider_fingerprint(
            table=table,
            metric=metric,
            binding_fingerprint=binding.fingerprint,
            version=version,
        )

    def describe(self) -> VectorProviderDescriptor:
        return VectorProviderDescriptor(
            id=PGVECTOR_PROVIDER_ID,
            version=self.version,
            fingerprint=self.fingerprint,
            backend_id="postgres",
            metric=self.metric,
        )

    def candidates(
        self,
        query: VectorQuery,
        embedding: tuple[float, ...],
        limit: int,
    ) -> tuple[VectorCandidate, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("vector limit must be a positive integer")
        if len(embedding) != self.binding.dimensions:
            raise CoreError(
                ErrorCode.VECTOR_MODEL_MISMATCH,
                "query embedding does not match the vector index dimensions",
                field_name="embedding",
                reason="VECTOR_MODEL_MISMATCH",
            )
        if not all(
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and value == value
            for value in embedding
        ):
            raise VectorProviderUnavailable("VECTOR_EMBEDDING_INVALID")
        if self.client is None:
            raise VectorProviderUnavailable("VECTOR_PROVIDER_UNAVAILABLE")
        vector_literal = "[" + ",".join(
            format(float(value), ".9g") for value in embedding
        ) + "]"
        fetch_limit = max(limit, min(limit * 8, 512))
        try:
            rows = self.client.fetchall(
                vector_distance_query(
                    table=self.table, metric=self.metric, schema=self.schema
                ),
                (
                    vector_literal,
                    self.generation_id,
                    vector_literal,
                    fetch_limit,
                ),
            )
        except CoreError as exc:
            if exc.code == ErrorCode.VECTOR_MODEL_MISMATCH:
                raise
            raise VectorProviderUnavailable("VECTOR_PROVIDER_UNAVAILABLE") from exc
        except Exception as exc:  # noqa: BLE001 - visible typed degradation
            raise VectorProviderUnavailable("VECTOR_PROVIDER_UNAVAILABLE") from exc
        ordered: list[VectorCandidate] = []
        seen: set[str] = set()
        for row in rows:
            uri = str(row.get("uri", ""))
            if not uri or uri in seen:
                continue
            try:
                parsed = parse_uri(uri, field_name="vector_candidate.uri")
            except Exception:  # noqa: BLE001 - defensive boundary
                continue
            if not isinstance(parsed, DocumentURI):
                continue
            distance = row.get("distance")
            score: float | None = None
            if isinstance(distance, (int, float)) and not isinstance(distance, bool):
                score = float(1.0 - float(distance))
            ordered.append(VectorCandidate(uri=uri, score=score))
            seen.add(uri)
            if len(ordered) >= limit:
                break
        return tuple(ordered)


__all__ = [
    "PGVECTOR_METRIC",
    "PGVECTOR_PROVIDER_ID",
    "PGVECTOR_PROVIDER_VERSION",
    "PgVectorProvider",
    "VectorQueryClient",
    "provider_fingerprint",
    "validate_vector_index_contract",
    "vector_distance_query",
]
