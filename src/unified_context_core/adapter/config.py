"""Adapter configuration loading and loopback-only validation.

The adapter config is portable and secret-free: it points at a core config, a
runtime token file, an optional audit log, and loopback transport settings.
No token value, homelab path, or endpoint is embedded in core code.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import ipaddress
import json
import os
from pathlib import Path
import stat
from typing import Any, Mapping

from ..config import _secure_regular_file
from ..errors import ConfigError, ErrorCode

ADAPTER_CONFIG_SCHEMA_VERSION = "1.0.0"
ADAPTER_CONFIG_MAX_BYTES = 256 * 1024
ALLOWED_LOOPBACK_ADDRESSES = frozenset({"127.0.0.1", "::1"})

_TOP_LEVEL_FIELDS = frozenset(
    {
        "schema_version",
        "core_config",
        "backend_registry",
        "transport",
        "auth",
        "limits",
        "audit",
        "tools",
    }
)
_TRANSPORT_FIELDS = frozenset({"mode", "bind_address", "port"})
_AUTH_FIELDS = frozenset({"token_file", "realm"})
_LIMITS_FIELDS = frozenset({"request_timeout_ms", "max_request_bytes"})
_AUDIT_FIELDS = frozenset({"path", "content"})
_TOOLS_FIELDS = frozenset(
    {"aliases", "enable_session_inventory_alias"}
)


def _fail(
    message: str,
    *,
    field_name: str | None = None,
    reason: str = "ADAPTER_CONFIG_INVALID",
) -> None:
    raise ConfigError(
        message,
        field_name=field_name,
        reason=reason,
        code=ErrorCode.POLICY_VIOLATION,
    )


def _require(condition: bool, message: str, **kwargs: Any) -> None:
    if not condition:
        _fail(message, **kwargs)


def _mapping(value: object, field_name: str) -> Mapping[str, Any]:
    _require(
        isinstance(value, Mapping),
        f"{field_name} must be an object",
        field_name=field_name,
        reason="ADAPTER_CONFIG_TYPE",
    )
    return value  # type: ignore[return-value]


def _reject_unknown(
    value: Mapping[str, Any], allowed: frozenset[str], field_name: str
) -> None:
    if set(value) - allowed:
        _fail(
            f"{field_name} contains an unknown field",
            field_name=field_name,
            reason="ADAPTER_CONFIG_UNKNOWN_FIELD",
        )


def _string(value: object, field_name: str) -> str:
    _require(
        isinstance(value, str) and bool(value.strip()),
        f"{field_name} must be a non-empty string",
        field_name=field_name,
        reason="ADAPTER_CONFIG_TYPE",
    )
    return value


def _boolean(value: object, field_name: str) -> bool:
    _require(
        isinstance(value, bool),
        f"{field_name} must be a boolean",
        field_name=field_name,
        reason="ADAPTER_CONFIG_TYPE",
    )
    return value


def _integer(
    value: object, field_name: str, *, minimum: int, maximum: int
) -> int:
    _require(
        isinstance(value, int) and not isinstance(value, bool),
        f"{field_name} must be an integer",
        field_name=field_name,
        reason="ADAPTER_CONFIG_TYPE",
    )
    if value < minimum or value > maximum:
        _fail(
            f"{field_name} is outside its bounds",
            field_name=field_name,
            reason="ADAPTER_CONFIG_VALUE",
        )
    return value


def _duplicate_key_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            _fail(
                "JSON object contains a duplicate key",
                field_name=key,
                reason="ADAPTER_CONFIG_DUPLICATE_KEY",
            )
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    _fail(
        "JSON contains a non-finite number",
        field_name=value,
        reason="ADAPTER_CONFIG_NON_FINITE",
    )


@dataclass(frozen=True)
class AdapterTransport:
    mode: str = "loopback"
    bind_address: str = "127.0.0.1"
    port: int = 8787

    def public_dict(self) -> dict[str, object]:
        return {
            "mode": self.mode,
            "bind_address": self.bind_address,
            "port": self.port,
            "loopback_only": True,
        }


@dataclass(frozen=True)
class AdapterAuth:
    token_file: Path
    realm: str = "unified-context"


@dataclass(frozen=True)
class AdapterLimits:
    request_timeout_ms: int = 10_000
    max_request_bytes: int = 1_048_576


@dataclass(frozen=True)
class AdapterAudit:
    path: Path | None = None
    content: bool = False


@dataclass(frozen=True)
class AdapterTools:
    aliases: bool = True
    enable_session_inventory_alias: bool = False


@dataclass(frozen=True)
class AdapterConfig:
    core_config: Path
    token_file: Path
    backend_registry: str = "builtin:sqlite"
    transport: AdapterTransport = field(default_factory=AdapterTransport)
    auth: AdapterAuth | None = None
    limits: AdapterLimits = field(default_factory=AdapterLimits)
    audit: AdapterAudit = field(default_factory=AdapterAudit)
    tools: AdapterTools = field(default_factory=AdapterTools)
    config_path: Path | None = None

    def public_dict(self) -> dict[str, object]:
        return {
            "schema_version": ADAPTER_CONFIG_SCHEMA_VERSION,
            "backend_registry": self.backend_registry,
            "transport": self.transport.public_dict(),
            "auth": {
                "token_file_configured": self.token_file.is_file(),
                "realm": self.auth.realm if self.auth is not None else None,
            },
            "limits": {
                "request_timeout_ms": self.limits.request_timeout_ms,
                "max_request_bytes": self.limits.max_request_bytes,
            },
            "audit": {
                "enabled": self.audit.path is not None,
                "content": self.audit.content,
            },
            "tools": {
                "aliases": self.tools.aliases,
                "enable_session_inventory_alias": (
                    self.tools.enable_session_inventory_alias
                ),
            },
        }


def validate_loopback_transport(
    mode: str, bind_address: str, port: int
) -> AdapterTransport:
    """Fail closed unless the listener is loopback-only.

    ``0.0.0.0``, ``::``, LAN addresses, hostnames, and non-loopback modes are
    rejected before any socket or FastMCP app is constructed.
    """

    if mode != "loopback":
        _fail(
            "adapter transport must be loopback",
            field_name="transport.mode",
            reason="LOOPBACK_REQUIRED",
        )
    _require(
        isinstance(bind_address, str) and bind_address in ALLOWED_LOOPBACK_ADDRESSES,
        "adapter bind address must be 127.0.0.1 or ::1",
        field_name="transport.bind_address",
        reason="LOOPBACK_ONLY",
    )
    try:
        address = ipaddress.ip_address(bind_address)
    except ValueError:
        _fail(
            "adapter bind address must be a loopback IP address",
            field_name="transport.bind_address",
            reason="LOOPBACK_ONLY",
        )
    if not address.is_loopback or address.is_unspecified:
        _fail(
            "adapter bind address must be a loopback IP address",
            field_name="transport.bind_address",
            reason="LOOPBACK_ONLY",
        )
    port_value = _integer(
        port, "transport.port", minimum=1, maximum=65535
    )
    return AdapterTransport(
        mode="loopback", bind_address=bind_address, port=port_value
    )


def _parse_transport(raw: object) -> AdapterTransport:
    if raw is None:
        raw = {}
    data = _mapping(raw, "transport")
    _reject_unknown(data, _TRANSPORT_FIELDS, "transport")
    return validate_loopback_transport(
        data.get("mode", "loopback"),
        data.get("bind_address", "127.0.0.1"),
        data.get("port", 8787),
    )


def _parse_auth(raw: object, *, base: Path) -> AdapterAuth:
    data = _mapping(raw, "auth")
    _reject_unknown(data, _AUTH_FIELDS, "auth")
    token_file = _string(data.get("token_file"), "auth.token_file")
    path = Path(token_file).expanduser()
    if not path.is_absolute():
        path = base / path
    realm = _string(data.get("realm", "unified-context"), "auth.realm")
    if any(ord(char) < 32 or ord(char) == 127 for char in realm):
        _fail(
            "auth.realm contains a control character",
            field_name="auth.realm",
            reason="ADAPTER_CONFIG_VALUE",
        )
    return AdapterAuth(token_file=path, realm=realm)


def _parse_limits(raw: object) -> AdapterLimits:
    if raw is None:
        raw = {}
    data = _mapping(raw, "limits")
    _reject_unknown(data, _LIMITS_FIELDS, "limits")
    return AdapterLimits(
        request_timeout_ms=_integer(
            data.get("request_timeout_ms", 10_000),
            "limits.request_timeout_ms",
            minimum=1,
            maximum=60_000,
        ),
        max_request_bytes=_integer(
            data.get("max_request_bytes", 1_048_576),
            "limits.max_request_bytes",
            minimum=1,
            maximum=16 * 1024 * 1024,
        ),
    )


def _parse_audit(raw: object, *, base: Path) -> AdapterAudit:
    if raw is None:
        raw = {}
    data = _mapping(raw, "audit")
    _reject_unknown(data, _AUDIT_FIELDS, "audit")
    content = _boolean(data.get("content", False), "audit.content")
    if content:
        _fail(
            "raw-content audit is not supported by the adapter",
            field_name="audit.content",
            reason="AUDIT_CONTENT_FORBIDDEN",
        )
    raw_path = data.get("path")
    if raw_path is None:
        return AdapterAudit(path=None, content=False)
    path_text = _string(raw_path, "audit.path")
    path = Path(path_text).expanduser()
    if not path.is_absolute():
        path = base / path
    return AdapterAudit(path=path, content=False)


def _parse_tools(raw: object) -> AdapterTools:
    if raw is None:
        raw = {}
    data = _mapping(raw, "tools")
    _reject_unknown(data, _TOOLS_FIELDS, "tools")
    return AdapterTools(
        aliases=_boolean(data.get("aliases", True), "tools.aliases"),
        enable_session_inventory_alias=_boolean(
            data.get("enable_session_inventory_alias", False),
            "tools.enable_session_inventory_alias",
        ),
    )


def load_adapter_config(path: str | Path) -> AdapterConfig:
    """Load and validate an adapter config without opening an index or socket."""

    target = Path(path).expanduser()
    _secure_regular_file(
        target,
        field_name="adapter_config",
        REDACTED,
    )
    try:
        raw_bytes = target.read_bytes()
    except OSError:
        _fail(
            "adapter config could not be read",
            field_name="adapter_config",
            reason="ADAPTER_CONFIG_UNAVAILABLE",
        )
    try:
        raw = json.loads(
            raw_bytes.decode("utf-8"),
            object_pairs_hook=_duplicate_key_pairs,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError):
        _fail(
            "adapter config is not valid JSON",
            field_name="adapter_config",
            reason="ADAPTER_CONFIG_JSON_INVALID",
        )
    data = _mapping(raw, "adapter_config")
    _reject_unknown(data, _TOP_LEVEL_FIELDS, "adapter_config")
    schema_version = data.get("schema_version", ADAPTER_CONFIG_SCHEMA_VERSION)
    _require(
        schema_version == ADAPTER_CONFIG_SCHEMA_VERSION,
        "schema_version must be 1.0.0",
        field_name="schema_version",
        reason="ADAPTER_CONFIG_VERSION",
    )
    resolved = target.resolve(strict=False)
    base = resolved.parent
    core_config_text = _string(data.get("core_config"), "core_config")
    core_config = Path(core_config_text).expanduser()
    if not core_config.is_absolute():
        core_config = base / core_config
    backend_registry = _string(
        data.get("backend_registry", "builtin:sqlite"), "backend_registry"
    )
    if "auth" not in data:
        _fail(
            "auth.token_file is required",
            field_name="auth.token_file",
            reason="AUTH_TOKEN_FILE_REQUIRED",
        )
    auth = _parse_auth(data.get("auth"), base=base)
    return AdapterConfig(
        core_config=core_config,
        token_file=auth.token_file,
        backend_registry=backend_registry,
        transport=_parse_transport(data.get("transport")),
        auth=auth,
        limits=_parse_limits(data.get("limits")),
        audit=_parse_audit(data.get("audit"), base=base),
        tools=_parse_tools(data.get("tools")),
        config_path=resolved,
    )


__all__ = [
    "ADAPTER_CONFIG_SCHEMA_VERSION",
    "ALLOWED_LOOPBACK_ADDRESSES",
    "AdapterAudit",
    "AdapterAuth",
    "AdapterConfig",
    "AdapterLimits",
    "AdapterTools",
    "AdapterTransport",
    "load_adapter_config",
    "validate_loopback_transport",
]
