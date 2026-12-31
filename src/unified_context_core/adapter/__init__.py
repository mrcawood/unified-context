"""Loopback MCP adapter for unified-context-core.

The adapter wraps the nine core MCP tools. It enforces loopback bearer
verification, injects a backend-resolved reader, bounds request
latency/errors, and writes a content-free structured audit.
"""

from ..mcp.schemas import LEGACY_TOOL_NAMES, STRUCTURED_TOOL_NAMES
from .asgi import BearerAuthMiddleware
from .audit import StructuredAuditLog
from .auth import AuthDecision, FileTokenAuthenticator
from .config import (
    AdapterConfig,
    AdapterTransport,
    load_adapter_config,
    validate_loopback_transport,
)
from .service import AdapterService, create_adapter_service

CORE_TOOL_NAMES = tuple(LEGACY_TOOL_NAMES) + tuple(STRUCTURED_TOOL_NAMES)

__all__ = [
    "AdapterConfig",
    "AdapterService",
    "AdapterTransport",
    "AuthDecision",
    "BearerAuthMiddleware",
    "CORE_TOOL_NAMES",
    "FileTokenAuthenticator",
    "StructuredAuditLog",
    "create_adapter_service",
    "load_adapter_config",
    "validate_loopback_transport",
]
