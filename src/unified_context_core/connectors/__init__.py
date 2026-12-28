"""Built-in connectors."""

from .base import (
    BuildPlan,
    CollectRequest,
    ConnectorBatch,
    SourceCheckpoint,
    apply_collection_dedupe,
    network_guard,
    plan_build,
    publication_gate,
)
from .conversation_archive import (
    ArchiveCitation,
    ConversationArchiveConnector,
)
from .git import GitConnector, GitPinnedTree
from .markdown_kb import MarkdownKBConnector
from .registry import (
    ConnectorRegistry,
    builtin_connector_registry,
    collect_source,
    default_connector_registry,
)
from .workstream import WorkstreamConnector

__all__ = [
    "ArchiveCitation",
    "BuildPlan",
    "CollectRequest",
    "ConnectorBatch",
    "ConnectorRegistry",
    "ConversationArchiveConnector",
    "GitConnector",
    "GitPinnedTree",
    "MarkdownKBConnector",
    "SourceCheckpoint",
    "WorkstreamConnector",
    "apply_collection_dedupe",
    "builtin_connector_registry",
    "collect_source",
    "default_connector_registry",
    "network_guard",
    "plan_build",
    "publication_gate",
]
