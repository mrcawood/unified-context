"""Transport validation, caller authorization, and content-free audit.

The validator is deliberately side-effect free: it never creates a socket.  A
caller may pass ``socket_factory`` to prove an invalid configuration fails
before any listener construction is attempted.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import ipaddress
import re
from typing import Mapping, Protocol, Sequence

from ..config import validate_transport_matrix
from ..errors import CoreError, ErrorCode
from ..models import ClientScope, TransportConfig

_TOKEN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_AUDIT_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_RFC3339_TIMESTAMP = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?"
    r"(?:Z|[+-]\d{2}:\d{2})$"
)
_MAX_TIMESTAMP_CHARS = 64


def _valid_audit_timestamp(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    if len(value) > _MAX_TIMESTAMP_CHARS:
        return False
    if _RFC3339_TIMESTAMP.fullmatch(value) is None:
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() is not None


@dataclass(frozen=True)
class ValidatedTransport:
    """Validated transport state; private fields never enter reports."""

    mode: str
    bind_address: str | None
    listener_required: bool
    authn_enabled: bool
    authz_enabled: bool
    audit_content: bool
    audit_retention_days: int | None
    scoped_client_count: int
    named_consumer: str | None = None

    def public_dict(self) -> dict[str, object]:
        return public_transport_report(
            TransportConfig(
                mode=self.mode,
                bind_address=self.bind_address,
                named_consumer=self.named_consumer,
                authn_ref="configured" if self.authn_enabled else None,
                client_scopes=tuple(
                    ClientScope(
                        client_id=f"client-{index}",
                        source_instances=("configured",),
                        tools=("configured",),
                    )
                    for index in range(self.scoped_client_count)
                ),
                audit_content=self.audit_content,
                audit_retention_days=self.audit_retention_days,
            )
        )


class CallerAuthenticator(Protocol):
    def authenticate(self, credentials: object) -> "CallerIdentity | None": ...


@dataclass(frozen=True)
class CallerIdentity:
    client_id: str

    def __post_init__(self) -> None:
        if _TOKEN.fullmatch(self.client_id) is None:
            raise ValueError("client_id is invalid")


class FakeCallerAuthenticator:
    """Deterministic test authenticator; contains no credential material."""

    def __init__(self, tokens: Mapping[str, str]) -> None:
        self._tokens = dict(tokens)

    def authenticate(self, credentials: object) -> CallerIdentity | None:
        if isinstance(credentials, str):
            token = credentials
        elif isinstance(credentials, Mapping):
            token = credentials.get("token")
        else:
            return None
        if not isinstance(token, str):
            return None
        client_id = self._tokens.get(token)
        if client_id is None:
            return None
        try:
            return CallerIdentity(client_id)
        except ValueError:
            return None


def _transport_error(message: str, reason: str) -> CoreError:
    return CoreError(
        ErrorCode.POLICY_VIOLATION,
        message,
        field_name="runtime.transport",
        reason=reason,
    )


def validate_transport_security(
    transport: TransportConfig,
    *,
    authn_resolver: object = None,
    strict_profile: bool = False,
    socket_factory: object = None,
) -> ValidatedTransport:
    """Validate the complete transport matrix without creating a socket.

    ``socket_factory`` is intentionally never invoked.  It exists so callers
    and tests can prove that validation failures precede listener creation.
    """

    del socket_factory
    validate_transport_matrix(transport)
    if strict_profile and transport.audit_content:
        raise _transport_error(
            "raw-content audit is forbidden in strict profiles",
            "STRICT_AUDIT_CONTENT",
        )
    if transport.audit_content and transport.audit_retention_days is None:
        raise _transport_error(
            "raw-content audit requires a retention policy",
            "AUDIT_RETENTION_REQUIRED",
        )

    bind = transport.bind_address
    listener_required = transport.mode in {"loopback", "non-loopback"}
    if transport.mode == "loopback" and bind is None:
        bind = "127.0.0.1"
    if transport.mode == "stdio":
        bind = None

    authn_enabled = transport.mode == "non-loopback"
    authz_enabled = transport.mode == "non-loopback"
    if transport.mode == "non-loopback":
        assert bind is not None
        if not transport.named_consumer or not transport.named_consumer.strip():
            raise _transport_error(
                "non-loopback transport requires a named consumer",
                "NAMED_CONSUMER_REQUIRED",
            )
        if not transport.authn_ref or not transport.authn_ref.strip():
            raise _transport_error(
                "non-loopback transport requires an authentication reference",
                "AUTHN_REQUIRED",
            )
        if not transport.client_scopes:
            raise _transport_error(
                "non-loopback transport requires client scopes",
                "CLIENT_SCOPES_REQUIRED",
            )
        for scope in transport.client_scopes:
            if not scope.tools or not scope.source_instances:
                raise _transport_error(
                    "client scopes require explicit tools and source instances",
                    "CLIENT_SCOPE_EMPTY",
                )
        address = ipaddress.ip_address(bind)
        if address.is_unspecified and not transport.allow_wildcard_bind:
            raise _transport_error(
                "wildcard bind requires explicit opt-in",
                "WILDCARD_BIND_OPT_IN_REQUIRED",
            )
        if isinstance(authn_resolver, Mapping):
            authenticator = authn_resolver.get(transport.authn_ref)
        elif callable(authn_resolver):
            authenticator = authn_resolver(transport.authn_ref)
        else:
            raise _transport_error(
                "non-loopback authentication reference is not resolvable",
                "AUTHN_UNRESOLVED",
            )
        if authenticator is None:
            raise _transport_error(
                "non-loopback authentication reference is not resolvable",
                "AUTHN_UNRESOLVED",
            )
        if not callable(getattr(authenticator, "authenticate", None)):
            raise _transport_error(
                "resolved authenticator is invalid",
                "AUTHN_INVALID",
            )

    return ValidatedTransport(
        mode=transport.mode,
        bind_address=bind,
        listener_required=listener_required,
        authn_enabled=authn_enabled,
        authz_enabled=authz_enabled,
        audit_content=transport.audit_content,
        audit_retention_days=transport.audit_retention_days,
        scoped_client_count=len(transport.client_scopes),
        named_consumer=transport.named_consumer,
    )


def public_transport_report(transport: TransportConfig) -> dict[str, object]:
    """Public transport flags; never include bind/authn/private endpoints."""

    mode = transport.mode
    return {
        "mode": mode,
        "authn_enabled": mode == "non-loopback",
        "authz_enabled": mode == "non-loopback",
        "audit_content": bool(transport.audit_content),
        "scoped_client_count": len(transport.client_scopes),
    }


def non_disclosure_error() -> dict[str, object]:
    """One stable denial shape for absent and out-of-scope resources."""

    return {
        "error": {
            "code": "POLICY_VIOLATION",
            "message": "requested context is not available",
            "retryable": False,
        }
    }


@dataclass(frozen=True)
class AuthorizationDecision:
    allowed: bool
    client_id: str | None
    tool: str
    source_instances: tuple[str, ...] = ()
    session_silos: tuple[str, ...] = ()
    error: dict[str, object] | None = None


class AuthorizationPolicy:
    """Server-side tool/source/silo authorization for a transport profile."""

    def __init__(self, transport: TransportConfig) -> None:
        self.transport = transport
        self._scopes = {scope.client_id: scope for scope in transport.client_scopes}

    def scope_for(self, client_id: str) -> ClientScope | None:
        return self._scopes.get(client_id)

    def authorize(
        self,
        client_id: str,
        tool: str,
        *,
        requested_sources: Sequence[str] = (),
        requested_silos: Sequence[str] = (),
        available_sources: Sequence[str] = (),
        available_silos: Sequence[str] = (),
        source_required: bool = False,
    ) -> AuthorizationDecision:
        scope = self._scopes.get(client_id)
        if scope is None or tool not in scope.tools:
            return AuthorizationDecision(
                allowed=False,
                client_id=client_id if scope is not None else None,
                tool=tool,
                error=non_disclosure_error(),
            )

        scoped_sources = set(scope.source_instances)
        available_source_set = set(available_sources)
        if available_source_set:
            scoped_sources &= available_source_set
        if requested_sources:
            selected_sources = tuple(
                source
                for source in requested_sources
                if source in scoped_sources
            )
            if not selected_sources:
                return AuthorizationDecision(
                    allowed=False,
                    client_id=client_id,
                    tool=tool,
                    error=non_disclosure_error(),
                )
        else:
            selected_sources = tuple(sorted(scoped_sources))
            if source_required and not selected_sources:
                return AuthorizationDecision(
                    allowed=False,
                    client_id=client_id,
                    tool=tool,
                    error=non_disclosure_error(),
                )

        available_silo_set = set(available_silos)
        # Session-silo grants are independent of source-instance grants.  An
        # empty scope or empty intersection yields no session silos; it must
        # never fall back to every available silo.
        scope_silos = set(getattr(scope, "session_silos", ())) & available_silo_set
        if requested_silos:
            selected_silos = tuple(
                silo for silo in requested_silos if silo in scope_silos
            )
            if not selected_silos:
                return AuthorizationDecision(
                    allowed=False,
                    client_id=client_id,
                    tool=tool,
                    error=non_disclosure_error(),
                )
        else:
            selected_silos = tuple(sorted(scope_silos))
        return AuthorizationDecision(
            allowed=True,
            client_id=client_id,
            tool=tool,
            source_instances=tuple(dict.fromkeys(selected_sources)),
            session_silos=tuple(dict.fromkeys(selected_silos)),
        )


_AUDIT_FIELDS = frozenset(
    {
        "timestamp",
        "client_id",
        "tool",
        "source_instances",
        "silo",
        "outcome",
        "error_code",
        "latency_ms",
        "result_count",
        "index_build_id",
    }
)


def _safe_token(value: object, fallback: str = "redacted") -> str:
    if isinstance(value, str) and _TOKEN.fullmatch(value):
        return value
    return fallback


def _safe_audit_code(value: object, fallback: str = "redacted") -> str:
    if isinstance(value, str) and _AUDIT_TOKEN.fullmatch(value):
        return value
    return fallback


def build_audit_record(
    payload: Mapping[str, object] | None = None,
    **fields: object,
) -> dict[str, object]:
    """Build a content-free audit record, ignoring all non-contract fields."""

    values = dict(payload or {})
    values.update(fields)
    timestamp = values.get("timestamp")
    if not _valid_audit_timestamp(timestamp):
        timestamp = datetime.now(timezone.utc).isoformat()
    source_values = values.get("source_instances", ())
    if isinstance(source_values, str):
        source_values = (source_values,)
    if not isinstance(source_values, Sequence):
        source_values = ()
    latency = values.get("latency_ms", 0)
    if isinstance(latency, bool) or not isinstance(latency, int) or latency < 0:
        latency = 0
    record = {
        "timestamp": timestamp,
        "client_id": _safe_token(values.get("client_id")),
        "tool": _safe_token(values.get("tool")),
        "source_instances": sorted(
            {
                _safe_token(value)
                for value in source_values
                if isinstance(value, str) and _TOKEN.fullmatch(value)
            }
        ),
        "outcome": _safe_audit_code(values.get("outcome", "OK"), "ERROR"),
        "latency_ms": latency,
    }
    if values.get("silo") is not None:
        record["silo"] = _safe_token(values.get("silo"))
    if values.get("error_code") is not None:
        record["error_code"] = _safe_audit_code(values.get("error_code"), "INTERNAL")
    if values.get("index_build_id") is not None:
        record["index_build_id"] = _safe_audit_code(
            values.get("index_build_id"), "redacted"
        )
    result_count = values.get("result_count")
    if isinstance(result_count, int) and not isinstance(result_count, bool) and result_count >= 0:
        record["result_count"] = result_count
    assert_content_free_audit(record)
    return record


def assert_content_free_audit(record: Mapping[str, object]) -> None:
    """Raise if an audit record contains a non-contract or unsafe value."""

    unknown = set(record) - _AUDIT_FIELDS
    if unknown:
        raise ValueError("audit record contains non-contract fields")
    for key, value in record.items():
        if key == "source_instances":
            if not isinstance(value, (list, tuple)):
                raise ValueError("audit source_instances must be a list")
            for item in value:
                if not isinstance(item, str) or _TOKEN.fullmatch(item) is None:
                    raise ValueError("audit source identifier is unsafe")
            continue
        if isinstance(value, str) and _CONTROL.search(value):
            raise ValueError("audit value contains a control character")
        if key == "timestamp":
            if not _valid_audit_timestamp(value):
                raise ValueError("audit timestamp is invalid")
            continue
        if key in {"client_id", "tool", "silo"}:
            if not isinstance(value, str) or _TOKEN.fullmatch(value) is None:
                raise ValueError("audit token is unsafe")
        if key in {"outcome", "error_code"}:
            if not isinstance(value, str) or _AUDIT_TOKEN.fullmatch(value) is None:
                raise ValueError("audit token is unsafe")
        if key == "result_count":
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError("audit result_count is invalid")


__all__ = [
    "AuthorizationDecision",
    "AuthorizationPolicy",
    "CallerAuthenticator",
    "CallerIdentity",
    "FakeCallerAuthenticator",
    "ValidatedTransport",
    "assert_content_free_audit",
    "build_audit_record",
    "non_disclosure_error",
    "public_transport_report",
    "validate_transport_security",
]
