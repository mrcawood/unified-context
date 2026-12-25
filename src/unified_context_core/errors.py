"""Stable error codes and sanitized error payloads.

Error messages are constructed from fixed, content-free strings.  Raw paths,
queries, record bodies, credentials, and caller-supplied values must never be
interpolated into an error message or detail value.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Mapping


class ErrorCode(StrEnum):
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    NOT_FOUND = "NOT_FOUND"
    AMBIGUOUS_DOCUMENT = "AMBIGUOUS_DOCUMENT"
    AMBIGUOUS_WORKSTREAM = "AMBIGUOUS_WORKSTREAM"
    AMBIGUOUS_SESSION = "AMBIGUOUS_SESSION"
    AMBIGUOUS_SESSION_SOURCE = "AMBIGUOUS_SESSION_SOURCE"
    CAPABILITY_DISABLED = "CAPABILITY_DISABLED"
    INDEX_UNAVAILABLE = "INDEX_UNAVAILABLE"
    INDEX_SCHEMA_UNSUPPORTED = "INDEX_SCHEMA_UNSUPPORTED"
    INDEX_CORRUPT = "INDEX_CORRUPT"
    SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"
    POLICY_VIOLATION = "POLICY_VIOLATION"
    SECRET_PROVIDER_UNAVAILABLE = "SECRET_PROVIDER_UNAVAILABLE"
    SNAPSHOT_INVALID = "SNAPSHOT_INVALID"
    REMOTE_INCOMPATIBLE = "REMOTE_INCOMPATIBLE"
    VECTOR_MODEL_MISMATCH = "VECTOR_MODEL_MISMATCH"
    PRUNE_BLOCKED = "PRUNE_BLOCKED"
    TIMEOUT = "TIMEOUT"
    INTERNAL = "INTERNAL"


@dataclass(frozen=True)
class ErrorDetail:
    """Safe, machine-readable error context."""

    field: str | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, str]:
        result: dict[str, str] = {}
        if self.field is not None:
            result["field"] = self.field
        if self.reason is not None:
            result["reason"] = self.reason
        return result


@dataclass(frozen=True)
class ErrorPayload:
    code: ErrorCode
    message: str
    retryable: bool = False
    source_instance: str | None = None
    silo: str | None = None
    details: ErrorDetail = field(default_factory=ErrorDetail)

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "code": str(self.code),
            "message": self.message,
            "retryable": self.retryable,
        }
        if self.source_instance is not None:
            body["source_instance"] = self.source_instance
        if self.silo is not None:
            body["silo"] = self.silo
        details = self.details.to_dict()
        if details:
            body["details"] = details
        return {"error": body}


class CoreError(Exception):
    """Base exception carrying a stable, sanitized error payload."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        retryable: bool = False,
        source_instance: str | None = None,
        silo: str | None = None,
        field_name: str | None = None,
        reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.payload = ErrorPayload(
            code=code,
            message=message,
            retryable=retryable,
            source_instance=source_instance,
            silo=silo,
            details=ErrorDetail(field=field_name, reason=reason),
        )

    @property
    def code(self) -> ErrorCode:
        return self.payload.code

    @property
    def reason(self) -> str | None:
        return self.payload.details.reason

    def to_dict(self) -> dict[str, Any]:
        return self.payload.to_dict()


class ConfigError(CoreError):
    def __init__(
        self,
        message: str,
        *,
        field_name: str | None = None,
        reason: str = "CONFIG_INVALID",
        code: ErrorCode = ErrorCode.POLICY_VIOLATION,
        source_instance: str | None = None,
        silo: str | None = None,
    ) -> None:
        super().__init__(
            code,
            message,
            source_instance=source_instance,
            silo=silo,
            field_name=field_name,
            reason=reason,
        )


class BackendNotRegisteredError(CoreError):
    def __init__(self, backend_id: str, *, field_name: str = "index.backend") -> None:
        super().__init__(
            ErrorCode.POLICY_VIOLATION,
            "requested index backend is not registered",
            field_name=field_name,
            reason="BACKEND_NOT_REGISTERED",
        )
        self.backend_id = backend_id


class IdentityError(CoreError):
    def __init__(
        self,
        message: str = "identity value is invalid",
        *,
        field_name: str | None = None,
        reason: str = "IDENTITY_INVALID",
        code: ErrorCode = ErrorCode.INVALID_ARGUMENT,
    ) -> None:
        super().__init__(code, message, field_name=field_name, reason=reason)


class AmbiguousAliasError(IdentityError):
    def __init__(
        self,
        alias: str,
        matches: tuple[str, ...],
        *,
        field_name: str | None = None,
    ) -> None:
        # ``matches`` is retained for local diagnostics but never serialized
        # into the sanitized payload.
        super().__init__(
            "legacy alias resolves to multiple identities",
            field_name=field_name,
            reason="AMBIGUOUS_ALIAS",
            code=ErrorCode.AMBIGUOUS_DOCUMENT,
        )
        self.alias = alias
        self.matches = tuple(matches)


class SchemaValidationError(CoreError):
    def __init__(
        self,
        message: str = "record does not satisfy its contract schema",
        *,
        field_name: str | None = None,
        reason: str = "SCHEMA_INVALID",
    ) -> None:
        super().__init__(
            ErrorCode.POLICY_VIOLATION,
            message,
            field_name=field_name,
            reason=reason,
        )


__all__ = [
    "AmbiguousAliasError",
    "BackendNotRegisteredError",
    "ConfigError",
    "CoreError",
    "ErrorCode",
    "ErrorDetail",
    "ErrorPayload",
    "IdentityError",
    "SchemaValidationError",
]
