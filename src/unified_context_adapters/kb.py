"""Knowledge base reference adapter (``firstparty.kb``).

This adapter is the reference implementation of the first-party adapter
contract.  It delegates all Markdown KB reading, frontmatter parsing,
screening, provenance, and source-state behavior to the existing builtin
``MarkdownKBConnector`` and only changes the registered connector identity.
"""

from __future__ import annotations

from unified_context_core.connectors.base import CollectRequest, ConnectorBatch
from unified_context_core.connectors.markdown_kb import (
    CONNECTOR_VERSION,
    MarkdownKBConnector,
)
from unified_context_core.models import ConnectorDescriptor

from .contract import FirstPartyAdapter, validate_adapter_descriptor

CONNECTOR_ID = "firstparty.kb"


class KnowledgeBaseReferenceAdapter(FirstPartyAdapter):
    """``kind: kb`` first-party adapter with builtin-equivalent behavior."""

    connector_id = CONNECTOR_ID
    version = CONNECTOR_VERSION
    source_kinds = ("kb",)
    document_schema_versions = ("1.0.0",)
    turn_schema_versions = ()
    capabilities = frozenset(
        {
            "full_snapshot",
            "delta",
            "revision_pin",
            "frontmatter",
            "per_field_redaction",
        }
    )

    def __init__(self, connector_id: str = CONNECTOR_ID) -> None:
        super().__init__(connector_id)
        self._delegate = MarkdownKBConnector(self.connector_id)

    def describe(self) -> ConnectorDescriptor:
        return validate_adapter_descriptor(self._delegate.describe())

    def _collect(self, request: CollectRequest, *, guard: object) -> ConnectorBatch:
        # The delegate owns its own network guard and reports network_attempts
        # in the batch stats; the outer guard is defense in depth.
        return self._delegate.collect(request)


__all__ = ["CONNECTOR_ID", "CONNECTOR_VERSION", "KnowledgeBaseReferenceAdapter"]
