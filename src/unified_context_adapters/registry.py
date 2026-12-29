"""Explicit first-party adapter registration (no entry-point discovery).

Registration is a closed, reviewed list in this module.  Adding an adapter
means adding its class and a single registration entry here; arbitrary
modules, environment variables, and Python entry points are never inspected.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Mapping

from unified_context_core.connectors.registry import (
    ConnectorFactory,
    ConnectorRegistry,
    builtin_connector_registry,
)

from .bash_history import CONNECTOR_ID as BASH_HISTORY_CONNECTOR_ID
from .bash_history import BashHistoryAdapter
from .codex import CONNECTOR_ID as CODEX_CONNECTOR_ID
from .codex import CodexRolloutAdapter
from .cursor import CONNECTOR_ID as CURSOR_CONNECTOR_ID
from .cursor import CursorTranscriptAdapter
from .hermes import CONNECTOR_ID as HERMES_CONNECTOR_ID
from .hermes import HermesTranscriptAdapter
from .hx import CONNECTOR_ID as HX_CONNECTOR_ID
from .hx import HxTranscriptAdapter
from .kb import CONNECTOR_ID as KB_CONNECTOR_ID
from .kb import KnowledgeBaseReferenceAdapter
from .omp import CONNECTOR_ID as OMP_CONNECTOR_ID
from .omp import OmpTranscriptAdapter
from .zsh_history import CONNECTOR_ID as ZSH_HISTORY_CONNECTOR_ID
from .zsh_history import ZshHistoryAdapter

#: Ordered explicit first-party adapter registrations.
FIRST_PARTY_ADAPTERS: tuple[tuple[str, ConnectorFactory], ...] = (
    (KB_CONNECTOR_ID, KnowledgeBaseReferenceAdapter),
    (CURSOR_CONNECTOR_ID, CursorTranscriptAdapter),
    (HERMES_CONNECTOR_ID, HermesTranscriptAdapter),
    (CODEX_CONNECTOR_ID, CodexRolloutAdapter),
    (OMP_CONNECTOR_ID, OmpTranscriptAdapter),
    (HX_CONNECTOR_ID, HxTranscriptAdapter),
    (BASH_HISTORY_CONNECTOR_ID, BashHistoryAdapter),
    (ZSH_HISTORY_CONNECTOR_ID, ZshHistoryAdapter),
)


def first_party_adapter_factories() -> Mapping[str, ConnectorFactory]:
    """Return a read-only view of explicitly registered adapter factories."""

    return MappingProxyType(dict(FIRST_PARTY_ADAPTERS))


def register_first_party_adapters(registry: ConnectorRegistry) -> ConnectorRegistry:
    """Register every first-party adapter on an existing registry.

    Duplicate IDs raise ``ValueError`` through ``ConnectorRegistry.register``;
    nothing is silently overwritten.
    """

    for connector_id, factory in FIRST_PARTY_ADAPTERS:
        registry.register(connector_id, factory)
    return registry


def first_party_connector_registry() -> ConnectorRegistry:
    """Return builtin connectors plus explicit first-party adapters."""

    return register_first_party_adapters(builtin_connector_registry())


__all__ = [
    "FIRST_PARTY_ADAPTERS",
    "BashHistoryAdapter",
    "CodexRolloutAdapter",
    "CursorTranscriptAdapter",
    "HermesTranscriptAdapter",
    "HxTranscriptAdapter",
    "KnowledgeBaseReferenceAdapter",
    "OmpTranscriptAdapter",
    "ZshHistoryAdapter",
    "first_party_adapter_factories",
    "first_party_connector_registry",
    "register_first_party_adapters",
]
