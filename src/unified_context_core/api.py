"""Public core API for the WP-01 contract vertical slice.

Later work packages add retrieval, storage, and transport methods to
``ContextService``.  WP-01 exposes the side-effect-free config/identity
vertical slice only.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sqlite3
from typing import Any, Mapping

from .config import ConfigLoadResult, load_config
from .identity import IdentityMap
from .retrieval.cache import CandidatePoolCache, QueryEmbeddingCache
from .retrieval.compat import (
    CompatibilityProjection,
    CompatibilityRetriever,
    CompatibilitySearchResponse,
)
from .retrieval.pipeline import RetrievalPipeline, SearchResponse
from .storage.registry import BackendRegistry, load_backend_registry

@dataclass(frozen=True)
class ValidateConfigRequest:
    config_path: Path
    backend_registry: str = "builtin:sqlite"


@dataclass(frozen=True)
class ValidateConfigResponse:
    """Result of the WP-01 ``validate-config`` operation."""

    effective: Mapping[str, Any]
    backend_id: str
    registry_spec: str

    def to_dict(self) -> dict[str, Any]:
        return dict(self.effective)


def _vector_leg_configured(scope: object) -> bool:
    legs = getattr(scope, "retrieval_legs", None)
    if legs is None:
        return False
    configured = tuple(getattr(legs, "required", ())) + tuple(
        getattr(legs, "optional", ())
    )
    return "vector" in configured


def _embedding_dimensions(config: object) -> int:
    options = getattr(getattr(config, "index", None), "backend_options", {})
    value = options.get("embedding_dimensions") if isinstance(options, Mapping) else None
    try:
        dimensions = int(value) if value is not None else 1024
    except (TypeError, ValueError):
        return 1024
    return dimensions if dimensions >= 1 else 1024


class ContextService:
    """Transport-independent core entry point.

    Construction is side-effect free and does not open an index, call a
    backend factory, or import an adapter.
    """

    def __init__(
        self,
        config: ConfigLoadResult | Any,
        *,
        backend_registry: BackendRegistry | None = None,
        identity_map: IdentityMap | None = None,
        query_embedding_cache: QueryEmbeddingCache | None = None,
        candidate_pool_cache: CandidatePoolCache | None = None,
    ) -> None:
        if isinstance(config, ConfigLoadResult):
            self._loaded = config
            self.config = config.config
        else:
            self._loaded = None
            self.config = config
        self.backend_registry = backend_registry or load_backend_registry(
            "builtin:sqlite"
        )
        # Resolve only: a config-time check must not open a backend.
        self.backend_registry.resolve(self.config.index.backend)
        self.identity_map = identity_map or IdentityMap()
        # Process-local, bounded retrieval caches owned by the service so they
        # persist across tool calls and active generations but never leave the
        # process or get shared across services.
        self.query_embedding_cache = (
            query_embedding_cache or QueryEmbeddingCache()
        )
        self.candidate_pool_cache = candidate_pool_cache or CandidatePoolCache()

    @classmethod
    def from_config(
        cls,
        path: str | Path,
        *,
        backend_registry: BackendRegistry | None = None,
        registry_spec: str = "builtin:sqlite",
    ) -> "ContextService":
        registry = backend_registry or load_backend_registry(registry_spec)
        loaded = load_config(
            path,
            backend_registry=registry,
            registry_spec=registry_spec,
        )
        return cls(loaded, backend_registry=registry)

    def validate_config(self) -> ValidateConfigResponse:
        if self._loaded is not None:
            return ValidateConfigResponse(
                effective=self._loaded.effective,
                backend_id=self._loaded.backend_id,
                registry_spec=self._loaded.registry_spec,
            )
        from .config import _effective_report

        effective = _effective_report(
            self.config,
            backend_id=self.config.index.backend,
            registry_spec="builtin:sqlite",
        )
        return ValidateConfigResponse(
            effective=effective,
            backend_id=self.config.index.backend,
            registry_spec="builtin:sqlite",
        )

    def effective_config(self) -> Mapping[str, Any]:
        return self.validate_config().effective

    def retrieval_cache_stats(self) -> dict[str, object]:
        """Content-free observable counters for process-local retrieval caches."""

        return {
            "query_embedding": self.query_embedding_cache.stats(),
            "candidate_pool": self.candidate_pool_cache.stats(),
        }

    def search(
        self,
        query: object,
        limit: object = 10,
        *,
        reader: object,
        policy: object,
    ) -> SearchResponse:
        """Run the core retrieval pipeline over a core index reader.

        Construction remains side-effect free; the caller supplies the
        read-only storage reader and policy pack.
        """

        authority_policy = None
        authority_enabled = False
        scope = self.config.policy_scopes.get(self.config.default_policy_ref)
        if getattr(scope, "authority_enabled", False):
            factory = getattr(policy, "authority_policy", None)
            if callable(factory):
                authority_policy = factory()
                authority_enabled = True
        embedder = None
        vector_provider = None
        actual_embedder_binding = None
        optional_vector = False
        if scope is not None and _vector_leg_configured(scope):
            optional_vector = True
            try:
                from .retrieval.ollama import OllamaEmbedder

                embedder = OllamaEmbedder(
                    dimensions=_embedding_dimensions(self.config),
                    cache=self.query_embedding_cache,
                )
            except Exception:
                embedder = None
            provider_factory = getattr(reader, "vector_provider", None)
            if callable(provider_factory):
                try:
                    vector_provider = provider_factory()
                except Exception:
                    vector_provider = None
            try:
                metadata = reader.metadata()
                bindings = tuple(getattr(metadata, "embedder_bindings", ()))
                if bindings:
                    actual_embedder_binding = bindings[0]
            except Exception:
                actual_embedder_binding = None
        pipeline = RetrievalPipeline(
            policy=policy,  # type: ignore[arg-type]
            repository=reader,  # type: ignore[arg-type]
            limits=self.config.limits,
            embedder=embedder,
            vector_provider=vector_provider,
            actual_embedder_binding=actual_embedder_binding,
            optional_vector=optional_vector,
            degrade_on_binding_mismatch=optional_vector,
            authority_policy=authority_policy,
            authority_enabled=authority_enabled,
        )
        return pipeline.search(query, limit)

    def search_compat(
        self,
        query: object,
        limit: object = 10,
        *,
        projection: CompatibilityProjection | sqlite3.Connection,
        policy: object,
    ) -> CompatibilitySearchResponse:
        """Run the frozen compatibility retrieval profile in core.

        This is the production path for adapters whose external contract is
        the legacy dossier/search surface.  The adapter supplies policy and a
        core-built projection; ranking/fusion logic stays in core.
        """

        retriever = CompatibilityRetriever(
            projection, policy  # type: ignore[arg-type]
        )
        return retriever.search(query, limit)

    def search_with_meta(
        self,
        query: object,
        limit: object = 10,
        *,
        projection: CompatibilityProjection | sqlite3.Connection,
        policy: object,
    ) -> tuple[list[dict[str, object]], dict[str, object]]:
        response = self.search_compat(
            query, limit, projection=projection, policy=policy
        )
        return list(response.results), dict(response.meta)


__all__ = [
    "ContextService",
    "ValidateConfigRequest",
    "ValidateConfigResponse",
]