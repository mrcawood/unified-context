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
from .git import GitConnector, GitPinnedTree
from .markdown_kb import MarkdownKBConnector
from .registry import ConnectorRegistry, builtin_connector_registry, collect_source
from .workstream import WorkstreamConnector

__all__ = [
    "BuildPlan",
    "CollectRequest",
    "ConnectorBatch",
    "ConnectorRegistry",
    "GitConnector",
    "GitPinnedTree",
    "MarkdownKBConnector",
    "SourceCheckpoint",
    "WorkstreamConnector",
    "apply_collection_dedupe",
    "builtin_connector_registry",
    "collect_source",
    "network_guard",
    "plan_build",
    "publication_gate",
]
