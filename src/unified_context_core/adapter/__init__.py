"""Upstream MCP adapter for unified-context-core (WP-E).

The adapter wraps the nine core MCP tools plus disposition-controlled
compatibility aliases. It enforces loopback bearer verification, injects a
backend-resolved reader, bounds request latency/errors, and writes a
content-free structured audit.
"""

from .asgi import BearerAuthMiddleware
from .audit import StructuredAuditLog
from .auth import AuthDecision, FileTokenAuthenticator
from .config import (
    AdapterConfig,
    AdapterTransport,
    load_adapter_config,
    validate_loopback_transport,
)
from .disposition import (
    CORE_TOOL_NAMES,
    INCUMBENT_TOOL_NAMES,
    adapter_surface,
    alias_map,
    served_tool_names,
)
from .service import AdapterService, create_adapter_service

__all__ = [
    "AdapterConfig",
    "AdapterService",
    "AdapterTransport",
    "AuthDecision",
    "BearerAuthMiddleware",
    "CORE_TOOL_NAMES",
    "FileTokenAuthenticator",
    "INCUMBENT_TOOL_NAMES",
    "StructuredAuditLog",
    "adapter_surface",
    "alias_map",
    "create_adapter_service",
    "load_adapter_config",
    "served_tool_names",
    "validate_loopback_transport",
]
