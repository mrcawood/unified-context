"""Portable unified-context core.

Importing this package is side-effect free: it reads no environment variables,
creates no files or directories, imports no silo adapter, and performs no
network access.
"""

from ._version import (
    BACKEND_CONTRACT_VERSION,
    CONFIG_SCHEMA_VERSION,
    CORE_VERSION,
    DOCUMENT_SCHEMA_VERSION,
    IDENTITY_MAP_VERSION,
    MCP_CONTRACT_VERSION,
    POLICY_SCHEMA_VERSION,
    SNAPSHOT_SCHEMA_VERSION,
    STORAGE_SCHEMA_VERSION,
    TURN_SCHEMA_VERSION,
    __version__,
)

__all__ = [
    "__version__",
    "CORE_VERSION",
    "MCP_CONTRACT_VERSION",
    "CONFIG_SCHEMA_VERSION",
    "POLICY_SCHEMA_VERSION",
    "DOCUMENT_SCHEMA_VERSION",
    "TURN_SCHEMA_VERSION",
    "SNAPSHOT_SCHEMA_VERSION",
    "STORAGE_SCHEMA_VERSION",
    "IDENTITY_MAP_VERSION",
    "BACKEND_CONTRACT_VERSION",
]
