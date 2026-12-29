"""First-party Unified Context adapters (UC-R3).

The package exposes an explicit, closed registration list.  Importing it has
no side effects beyond defining the adapter classes and the reviewable
registration table; no module or entry-point auto-discovery occurs.
"""

from .contract import (
    ADAPTER_ID_PREFIX,
    ADAPTER_VERSION,
    FirstPartyAdapter,
    adapter_error,
    read_contained_bytes,
    safe_name,
    validate_adapter_descriptor,
)
from .bash_history import BashHistoryAdapter
from .codex import CodexRolloutAdapter
from .cursor import CursorTranscriptAdapter
from .hermes import HermesTranscriptAdapter
from .hx import HxTranscriptAdapter
from .kb import KnowledgeBaseReferenceAdapter
from .omp import OmpTranscriptAdapter
from .zsh_history import ZshHistoryAdapter
from .registry import (
    FIRST_PARTY_ADAPTERS,
    first_party_adapter_factories,
    first_party_connector_registry,
    register_first_party_adapters,
)

__all__ = [
    "ADAPTER_ID_PREFIX",
    "ADAPTER_VERSION",
    "FIRST_PARTY_ADAPTERS",
    "BashHistoryAdapter",
    "CodexRolloutAdapter",
    "CursorTranscriptAdapter",
    "FirstPartyAdapter",
    "HermesTranscriptAdapter",
    "HxTranscriptAdapter",
    "KnowledgeBaseReferenceAdapter",
    "OmpTranscriptAdapter",
    "ZshHistoryAdapter",
    "adapter_error",
    "first_party_adapter_factories",
    "first_party_connector_registry",
    "read_contained_bytes",
    "register_first_party_adapters",
    "safe_name",
    "validate_adapter_descriptor",
]
