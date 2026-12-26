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
        pipeline = RetrievalPipeline(
            policy=policy,  # type: ignore[arg-type]
            repository=reader,  # type: ignore[arg-type]
            limits=self.config.limits,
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