"""Stable MCP response envelopes and schema metadata."""

from __future__ import annotations

import re
from typing import Mapping

from .._version import CORE_VERSION, MCP_CONTRACT_VERSION
from ..errors import CoreError, ErrorCode

LEGACY_TOOL_NAMES = (
    "search_context",
    "kb_get_page",
    "workstream_get",
    "session_get",
)
STRUCTURED_TOOL_NAMES = (
    "context_capabilities_v1",
    "context_health_v1",
    "context_search_v1",
    "context_get_document_v1",
    "context_get_session_v1",
)

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_SAFE_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SAFE_CODE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

_SAFE_ERROR_MESSAGES = {
    "INVALID_ARGUMENT": "invalid argument",
    "NOT_FOUND": "resource was not found",
    "AMBIGUOUS_DOCUMENT": "document alias is ambiguous",
    "AMBIGUOUS_WORKSTREAM": "workstream is ambiguous",
    "AMBIGUOUS_SESSION": "session is ambiguous",
    "AMBIGUOUS_SESSION_SOURCE": "session source is ambiguous",
    "CAPABILITY_DISABLED": "capability is disabled",
    "INDEX_UNAVAILABLE": "index is unavailable",
    "INDEX_SCHEMA_UNSUPPORTED": "index schema is not supported",
    "INDEX_CORRUPT": "index is corrupt",
    "SOURCE_UNAVAILABLE": "source is unavailable",
    "POLICY_VIOLATION": "operation is not permitted",
    "SECRET_PROVIDER_UNAVAILABLE": "secret provider is unavailable",
    "SNAPSHOT_INVALID": "snapshot is invalid",
    "REMOTE_INCOMPATIBLE": "remote contract is incompatible",
    "VECTOR_MODEL_MISMATCH": "vector model binding does not match",
    "PRUNE_BLOCKED": "prune is blocked by safety gates",
    "TIMEOUT": "operation timed out",
    "INTERNAL": "an internal operation failed",
}


def stable_error_message(code: str | ErrorCode) -> str:
    return _SAFE_ERROR_MESSAGES.get(str(code), "operation failed")


def bounded_text(value: object, *, limit: int = 200, fallback: str = "<invalid-id>") -> str:
    if not isinstance(value, str) or not value:
        return fallback
    cleaned = _CONTROL.sub("", value)
    if not cleaned:
        return fallback
    return cleaned[:limit]


def safe_id(value: object, *, fallback: str = "<invalid-id>") -> str:
    if isinstance(value, str) and _SAFE_ID.fullmatch(value):
        return value
    return fallback


def safe_code(value: object, *, fallback: str = "<invalid-id>") -> str:
    if isinstance(value, str) and _SAFE_CODE.fullmatch(value):
        return value
    return fallback


def error_payload(
    code: str | ErrorCode,
    message: str,
    *,
    retryable: bool = False,
    source_instance: str | None = None,
    silo: str | None = None,
    field: str | None = None,
    reason: str | None = None,
) -> dict[str, object]:
    body: dict[str, object] = {
        "code": str(code),
        "message": bounded_text(message, limit=240, fallback="operation failed"),
        "retryable": bool(retryable),
    }
    if source_instance is not None:
        body["source_instance"] = safe_id(source_instance)
    if silo is not None:
        body["silo"] = safe_id(silo)
    details: dict[str, str] = {}
    if field is not None:
        details["field"] = safe_code(field)
    if reason is not None:
        details["reason"] = safe_code(reason)
    if details:
        body["details"] = details
    return body


def error_envelope(
    code: str | ErrorCode,
    message: str,
    *,
    retryable: bool = False,
    source_instance: str | None = None,
    silo: str | None = None,
    field: str | None = None,
    reason: str | None = None,
    warnings: tuple[str, ...] | list[str] = (),
    freshness: Mapping[str, object] | None = None,
) -> dict[str, object]:
    return {
        "contract_version": MCP_CONTRACT_VERSION,
        "core_version": CORE_VERSION,
        "ok": False,
        "data": None,
        "error": error_payload(
            code,
            message,
            retryable=retryable,
            source_instance=source_instance,
            silo=silo,
            field=field,
            reason=reason,
        ),
        "warnings": list(warnings),
        "freshness": dict(freshness or {"status": "UNAVAILABLE"}),
    }


def success_envelope(
    data: object,
    *,
    warnings: tuple[str, ...] | list[str] = (),
    freshness: Mapping[str, object] | None = None,
) -> dict[str, object]:
    return {
        "contract_version": MCP_CONTRACT_VERSION,
        "core_version": CORE_VERSION,
        "ok": True,
        "data": data,
        "error": None,
        "warnings": list(warnings),
        "freshness": dict(freshness or {"status": "UNKNOWN"}),
    }


def exception_envelope(exc: BaseException) -> dict[str, object]:
    if isinstance(exc, CoreError):
        payload = exc.payload
        return error_envelope(
            payload.code,
            stable_error_message(payload.code),
            retryable=payload.retryable,
            source_instance=payload.source_instance,
            silo=payload.silo,
            field=payload.details.field,
            reason=payload.details.reason,
        )
    return error_envelope(ErrorCode.INTERNAL, "an internal operation failed")


def schema_catalog() -> dict[str, object]:
    """Static contract metadata; concrete argument schemas come from FastMCP."""

    return {
        "contract_version": MCP_CONTRACT_VERSION,
        "core_version": CORE_VERSION,
        "legacy_tools": list(LEGACY_TOOL_NAMES),
        "structured_tools": list(STRUCTURED_TOOL_NAMES),
        "error_codes": [code.value for code in ErrorCode],
        "envelope": [
            "contract_version",
            "core_version",
            "ok",
            "data",
            "error",
            "warnings",
            "freshness",
        ],
    }


__all__ = [
    "LEGACY_TOOL_NAMES",
    "STRUCTURED_TOOL_NAMES",
    "bounded_text",
    "error_envelope",
    "error_payload",
    "exception_envelope",
    "safe_id",
    "schema_catalog",
    "stable_error_message",
    "success_envelope",
]
