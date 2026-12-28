"""Typed normalized records and configuration models.

All records are frozen stdlib dataclasses.  JSON Schemas are emitted from this
module (plus the config envelope in :mod:`unified_context_core.config`) and are
the authoritative wire contract; the dataclasses mirror them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import math
import os
import re
from types import MappingProxyType
from typing import Any, Mapping

from ._version import (
    BACKEND_CONTRACT_VERSION,
    CONFIG_SCHEMA_VERSION,
    DOCUMENT_SCHEMA_VERSION,
    IDENTITY_MAP_VERSION,
    POLICY_SCHEMA_VERSION,
    STORAGE_SCHEMA_VERSION,
    TURN_SCHEMA_VERSION,
)
from .identity import (
    MAX_NATIVE_ID_CHARS,
    MAX_SESSION_ID_CHARS,
    MAX_TURN_INDEX,
    MAX_URI_CHARS,
    TOKEN_RE,
    DocumentURI,
    TurnURI,
    decode_native_id,
    document_uri,
    parse_uri,
    session_uri,
    turn_uri,
    validate_native_id,
    validate_silo,
    validate_source_id,
    validate_source_kind,
)

type JsonValue = None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]

ID_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,62}$"
TOKEN_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,63}$"
EXTENSION_KIND_PATTERN = r"^x-[a-z0-9][a-z0-9._-]{0,60}$"
SHA256_PATTERN = r"^[0-9a-f]{64}$"
COMMIT_PATTERN = r"^[0-9a-f]{40}$"

SOURCE_STATUSES = ("OK", "STALE", "DEGRADED", "FAILED", "DISABLED", "NON_CURRENT", "UNKNOWN")
FRESHNESS_STATUSES = (
    "CURRENT",
    "STALE",
    "DEGRADED",
    "UNAVAILABLE",
    "NON_CURRENT",
    "UNKNOWN",
)
PRUNE_STATUSES = (
    "NOT_REQUESTED",
    "BLOCKED_INCOMPLETE_SCAN",
    "BLOCKED_NO_RESTORE_RECEIPT",
    "BLOCKED_STALE_RECEIPT",
    "BLOCKED_COVERAGE",
    "BLOCKED_RESTORE_FAILURE",
    "BLOCKED_FIRST_PRUNE_UNAUTHORIZED",
    "READY",
    "PRUNED",
)


def _fail(field_name: str, message: str) -> None:
    raise ValueError(f"{field_name}: {message}")


def _require(condition: bool, field_name: str, message: str) -> None:
    if not condition:
        _fail(field_name, message)


def _string(value: object, field_name: str, *, allow_empty: bool = False) -> str:
    _require(isinstance(value, str), field_name, "must be a string")
    if not allow_empty:
        _require(bool(value), field_name, "must not be empty")
    return value


def _optional_string(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    return _string(value, field_name)


def _boolean(value: object, field_name: str) -> bool:
    _require(isinstance(value, bool), field_name, "must be a boolean")
    return value


def _integer(value: object, field_name: str, *, minimum: int | None = None) -> int:
    _require(
        isinstance(value, int) and not isinstance(value, bool),
        field_name,
        "must be an integer",
    )
    if minimum is not None:
        _require(value >= minimum, field_name, f"must be >= {minimum}")
    return value


def _finite_number(value: object, field_name: str) -> float:
    _require(
        isinstance(value, (int, float)) and not isinstance(value, bool),
        field_name,
        "must be a number",
    )
    result = float(value)
    _require(math.isfinite(result), field_name, "must be finite")
    return result


def _mapping(value: object, field_name: str) -> Mapping[str, JsonValue]:
    _require(isinstance(value, Mapping), field_name, "must be an object")
    result: dict[str, JsonValue] = {}
    for key, item in value.items():
        _require(isinstance(key, str) and bool(key), field_name, "keys must be strings")
        result[key] = _json_value(item, f"{field_name}.{key}")
    return MappingProxyType(result)


def _json_value(value: object, field_name: str) -> JsonValue:
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float):
        _require(math.isfinite(value), field_name, "must be finite")
        return value
    if isinstance(value, (list, tuple)):
        return [_json_value(item, f"{field_name}[]") for item in value]
    if isinstance(value, Mapping):
        return {
            _string(key, f"{field_name}.key"): _json_value(item, f"{field_name}.{key}")
            for key, item in value.items()
        }
    _fail(field_name, "is not a JSON value")


def _string_tuple(
    value: object,
    field_name: str,
    *,
    allow_empty: bool = True,
) -> tuple[str, ...]:
    if value is None:
        return ()
    _require(isinstance(value, (list, tuple)), field_name, "must be an array")
    result = tuple(_string(item, f"{field_name}[]") for item in value)
    if not allow_empty:
        _require(bool(result), field_name, "must not be empty")
    return result


def _timestamp(value: object, field_name: str, *, nullable: bool = False) -> str | None:
    if value is None and nullable:
        return None
    text = _string(value, field_name)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        _fail(field_name, "must be an RFC 3339 timestamp")
    _require(parsed.tzinfo is not None, field_name, "must include a timezone")
    return text


def _sha256(value: object, field_name: str, *, nullable: bool = False) -> str | None:
    if value is None and nullable:
        return None
    text = _string(value, field_name)
    _require(
        re.fullmatch(SHA256_PATTERN, text) is not None,
        field_name,
        "must be 64 lowercase hex characters",
    )
    return text


def _commit(value: object, field_name: str) -> str:
    text = _string(value, field_name)
    _require(
        re.fullmatch(COMMIT_PATTERN, text) is not None,
        field_name,
        "must be a full 40-character lowercase hex commit",
    )
    return text


# ---------------------------------------------------------------------------
# Policy and configuration models


@dataclass(frozen=True)
class RetrievalLegPolicy:
    required: tuple[str, ...] = ("lexical",)
    optional: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        required = _string_tuple(self.required, "retrieval_legs.required")
        optional = _string_tuple(self.optional, "retrieval_legs.optional")
        allowed = {"lexical", "vector"}
        _require(bool(required), "retrieval_legs.required", "must not be empty")
        _require(
            set(required) <= allowed and set(optional) <= allowed,
            "retrieval_legs",
            "contains an unsupported leg",
        )
        _require(
            "lexical" in required,
            "retrieval_legs.required",
            "must always contain lexical",
        )
        _require(
            len(set(required)) == len(required)
            and len(set(optional)) == len(optional),
            "retrieval_legs",
            "contains duplicate legs",
        )
        _require(
            not set(required) & set(optional),
            "retrieval_legs",
            "a leg cannot be both required and optional",
        )
        object.__setattr__(self, "required", required)
        object.__setattr__(self, "optional", optional)

    def to_dict(self) -> dict[str, list[str]]:
        return {"required": list(self.required), "optional": list(self.optional)}


@dataclass(frozen=True)
class RevisionPin:
    vcs: str = "git"
    commit: str = ""

    def to_dict(self) -> dict[str, str]:
        return {"vcs": self.vcs, "commit": self.commit}


@dataclass(frozen=True)
class PolicyConfig:
    path: Any = None
    expected_sha256: str | None = None
    builtin: str | None = "generic-v1"
    fail_closed: bool = True
    authority_profile: str | None = None
    authority_enabled: bool = False
    reduction_profile: str | None = None
    retrieval_legs: RetrievalLegPolicy = field(default_factory=RetrievalLegPolicy)

    def __post_init__(self) -> None:
        if self.path is not None:
            _require(
                hasattr(self.path, "__fspath__"),
                "policy.path",
                "must be a path",
            )
        if self.expected_sha256 is not None:
            _sha256(self.expected_sha256, "policy.expected_sha256")
            _require(
                self.path is not None,
                "policy.expected_sha256",
                "requires policy.path",
            )
        if self.builtin is not None:
            _require(
                TOKEN_RE.fullmatch(self.builtin) is not None,
                "policy.builtin",
                "must be a policy token",
            )
        _require(
            self.path is not None or self.builtin is not None,
            "policy",
            "requires path or builtin",
        )
        _boolean(self.fail_closed, "policy.fail_closed")
        _boolean(self.authority_enabled, "policy.authority_enabled")
        for name in ("authority_profile", "reduction_profile"):
            value = getattr(self, name)
            if value is not None:
                _require(
                    TOKEN_RE.fullmatch(value) is not None,
                    f"policy.{name}",
                    "must be a policy token",
                )
        if not isinstance(self.retrieval_legs, RetrievalLegPolicy):
            _fail("policy.retrieval_legs", "must be a RetrievalLegPolicy")

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "path": str(self.path) if self.path is not None else None,
            "expected_sha256": self.expected_sha256,
            "builtin": self.builtin,
            "fail_closed": self.fail_closed,
            "authority_profile": self.authority_profile,
            "authority_enabled": self.authority_enabled,
            "reduction_profile": self.reduction_profile,
            "retrieval_legs": self.retrieval_legs.to_dict(),
        }


@dataclass(frozen=True)
class SourceConfig:
    id: str
    kind: str
    root: Any = None
    enabled: bool = True
    required: bool = True
    connector: str = "builtin"
    options: Mapping[str, JsonValue] = field(default_factory=dict)
    policy_ref: str | None = None
    revision_pin: RevisionPin | None = None
    expected_refresh_seconds: int | None = None

    def __post_init__(self) -> None:
        validate_source_id(self.id, field_name="source.id")
        validate_source_kind(self.kind, field_name="source.kind")
        if self.root is not None:
            _require(
                hasattr(self.root, "__fspath__"),
                "source.root",
                "must be a path",
            )
        _boolean(self.enabled, "source.enabled")
        _boolean(self.required, "source.required")
        validate_source_id(self.connector, field_name="source.connector")
        object.__setattr__(self, "options", _mapping(self.options, "source.options"))
        if self.policy_ref is not None:
            validate_source_id(self.policy_ref, field_name="source.policy_ref")
        if self.revision_pin is not None and not isinstance(
            self.revision_pin, RevisionPin
        ):
            _fail("source.revision_pin", "must be a RevisionPin")
        if self.expected_refresh_seconds is not None:
            _integer(
                self.expected_refresh_seconds,
                "source.expected_refresh_seconds",
                minimum=1,
            )

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "id": self.id,
            "kind": self.kind,
            "root": str(self.root) if self.root is not None else None,
            "enabled": self.enabled,
            "required": self.required,
            "connector": self.connector,
            "options": dict(self.options),
            "policy_ref": self.policy_ref,
            "revision_pin": self.revision_pin.to_dict()
            if self.revision_pin is not None
            else None,
            "expected_refresh_seconds": self.expected_refresh_seconds,
        }


@dataclass(frozen=True)
class IndexConfig:
    path: Any
    expected_schema_major: int = 3
    busy_timeout_ms: int = 5_000
    retain_previous: int = 1
    backend: str = "sqlite"
    backend_options: Mapping[str, JsonValue] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _require(hasattr(self.path, "__fspath__"), "index.path", "must be a path")
        _require(
            self.expected_schema_major == 3,
            "index.expected_schema_major",
            "must be 3",
        )
        _integer(self.busy_timeout_ms, "index.busy_timeout_ms", minimum=1)
        _integer(self.retain_previous, "index.retain_previous", minimum=1)
        validate_source_id(self.backend, field_name="index.backend")
        object.__setattr__(
            self,
            "backend_options",
            _mapping(self.backend_options, "index.backend_options"),
        )

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "path": str(self.path),
            "expected_schema_major": self.expected_schema_major,
            "busy_timeout_ms": self.busy_timeout_ms,
            "retain_previous": self.retain_previous,
            "backend": self.backend,
            "backend_options": dict(self.backend_options),
        }


@dataclass(frozen=True)
class ReductionConfig:
    enabled: bool = False
    dry_run: bool = True
    policy_ref: str | None = None
    max_reason_samples: int = 0

    def __post_init__(self) -> None:
        _boolean(self.enabled, "reduction.enabled")
        _boolean(self.dry_run, "reduction.dry_run")
        if self.policy_ref is not None:
            validate_source_id(self.policy_ref, field_name="reduction.policy_ref")
        _integer(
            self.max_reason_samples,
            "reduction.max_reason_samples",
            minimum=0,
        )
        _require(
            self.max_reason_samples <= 16,
            "reduction.max_reason_samples",
            "must be <= 16",
        )

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "enabled": self.enabled,
            "dry_run": self.dry_run,
            "policy_ref": self.policy_ref,
            "max_reason_samples": self.max_reason_samples,
        }


@dataclass(frozen=True)
class TelemetryConfig:
    enabled: bool = False
    path: Any = None
    queue_size: int = 2048
    batch_size: int = 100
    flush_seconds: float = 2.0
    detail_retention_days: int = 30
    evaluation_retention_days: int = 730
    rollup_retention_days: int = 365
    max_detail_bytes: int = 512 * 1024 * 1024
    probe_min_chunks: int | None = None
    key_file: Any = None

    def __post_init__(self) -> None:
        _boolean(self.enabled, "telemetry.enabled")
        if self.path is not None:
            _require(
                hasattr(self.path, "__fspath__"),
                "telemetry.path",
                "must be a path",
            )
        if self.enabled:
            _require(
                self.path is not None,
                "telemetry.path",
                "is required when telemetry is enabled",
            )
        _integer(self.queue_size, "telemetry.queue_size", minimum=1)
        _require(
            self.queue_size <= 1_000_000,
            "telemetry.queue_size",
            "must be <= 1000000",
        )
        _integer(self.batch_size, "telemetry.batch_size", minimum=1)
        _require(
            self.batch_size <= 10_000,
            "telemetry.batch_size",
            "must be <= 10000",
        )
        flush = _finite_number(self.flush_seconds, "telemetry.flush_seconds")
        _require(
            flush > 0.0 and flush <= 3600.0,
            "telemetry.flush_seconds",
            "must be in (0, 3600]",
        )
        object.__setattr__(self, "flush_seconds", flush)
        for name in (
            "detail_retention_days",
            "evaluation_retention_days",
            "rollup_retention_days",
            "max_detail_bytes",
        ):
            _integer(getattr(self, name), f"telemetry.{name}", minimum=1)
        if self.probe_min_chunks is not None:
            _integer(
                self.probe_min_chunks,
                "telemetry.probe_min_chunks",
                minimum=1,
            )
        if self.key_file is not None:
            if isinstance(self.key_file, str) and self.key_file.startswith("env:"):
                name = self.key_file[4:]
                _require(
                    re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) is not None,
                    "telemetry.key_file",
                    "environment reference must be env:NAME",
                )
            else:
                _require(
                    hasattr(self.key_file, "__fspath__")
                    or isinstance(self.key_file, str),
                    "telemetry.key_file",
                    "must be a path or env:NAME reference",
                )

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "enabled": self.enabled,
            "path": str(self.path) if self.path is not None else None,
            "queue_size": self.queue_size,
            "batch_size": self.batch_size,
            "flush_seconds": self.flush_seconds,
            "detail_retention_days": self.detail_retention_days,
            "evaluation_retention_days": self.evaluation_retention_days,
            "rollup_retention_days": self.rollup_retention_days,
            "max_detail_bytes": self.max_detail_bytes,
            "probe_min_chunks": self.probe_min_chunks,
            "key_file": _telemetry_key_file_text(self.key_file),
        }


def _telemetry_key_file_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and value.startswith("env:"):
        return value
    return os.fspath(value)


@dataclass(frozen=True)
class LimitsConfig:
    default_limit: int = 5
    max_limit: int = 50
    max_query_chars: int = 4_096
    max_path_chars: int = 4_096
    max_uri_chars: int = 8_192
    max_native_id_chars: int = 2_048
    max_session_id_chars: int = 512
    max_turn_index: int = 1_000_000
    max_file_bytes: int = 10 * 1024 * 1024
    max_frontmatter_bytes: int = 64 * 1024
    max_documents_per_source: int = 100_000
    max_snapshot_bytes: int = 256 * 1024 * 1024
    max_snapshot_records: int = 100_000
    tool_timeout_ms: int = 10_000

    _MAXIMA = {
        "default_limit": 50,
        "max_limit": 50,
        "max_query_chars": 4_096,
        "max_path_chars": 4_096,
        "max_uri_chars": 8_192,
        "max_native_id_chars": 2_048,
        "max_session_id_chars": 512,
        "max_turn_index": 1_000_000,
        "max_file_bytes": 64 * 1024 * 1024,
        "max_frontmatter_bytes": 64 * 1024,
        "max_documents_per_source": 100_000,
        "max_snapshot_bytes": 256 * 1024 * 1024,
        "max_snapshot_records": 100_000,
        "tool_timeout_ms": 10_000,
    }

    def __post_init__(self) -> None:
        for name, ceiling in self._MAXIMA.items():
            value = _integer(getattr(self, name), f"limits.{name}", minimum=1)
            _require(
                value <= ceiling,
                f"limits.{name}",
                "may lower but not raise the contract maximum",
            )
        _require(
            self.default_limit <= self.max_limit,
            "limits.default_limit",
            "must be <= max_limit",
        )

    def to_dict(self) -> dict[str, int]:
        return {name: getattr(self, name) for name in self._MAXIMA}


@dataclass(frozen=True)
class ClientScope:
    client_id: str
    source_instances: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    session_silos: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        validate_source_id(self.client_id, field_name="client_scope.client_id")
        source_instances = _string_tuple(
            self.source_instances, "client_scope.source_instances"
        )
        for source_id in source_instances:
            validate_source_id(source_id, field_name="client_scope.source_instances")
        tools = _string_tuple(self.tools, "client_scope.tools")
        for tool in tools:
            _require(
                TOKEN_RE.fullmatch(tool) is not None,
                "client_scope.tools",
                "contains an invalid tool token",
            )
        session_silos = _string_tuple(
            self.session_silos, "client_scope.session_silos"
        )
        for silo in session_silos:
            validate_silo(silo, field_name="client_scope.session_silos")
        object.__setattr__(self, "source_instances", source_instances)
        object.__setattr__(self, "tools", tools)
        object.__setattr__(self, "session_silos", session_silos)

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "client_id": self.client_id,
            "source_instances": list(self.source_instances),
            "tools": list(self.tools),
            "session_silos": list(self.session_silos),
        }


@dataclass(frozen=True)
class TransportConfig:
    mode: str = "stdio"
    bind_address: str | None = None
    named_consumer: str | None = None
    authn_ref: str | None = None
    client_scopes: tuple[ClientScope, ...] = ()
    allow_wildcard_bind: bool = False
    audit_content: bool = False
    audit_retention_days: int | None = None

    def __post_init__(self) -> None:
        _require(
            self.mode in {"stdio", "loopback", "non-loopback"},
            "transport.mode",
            "must be stdio, loopback, or non-loopback",
        )
        _boolean(self.allow_wildcard_bind, "transport.allow_wildcard_bind")
        _boolean(self.audit_content, "transport.audit_content")
        if self.audit_retention_days is not None:
            _integer(
                self.audit_retention_days,
                "transport.audit_retention_days",
                minimum=1,
            )
        scopes = tuple(self.client_scopes)
        for scope in scopes:
            if not isinstance(scope, ClientScope):
                _fail("transport.client_scopes", "must contain ClientScope values")
        client_ids = [scope.client_id for scope in scopes]
        _require(
            len(set(client_ids)) == len(client_ids),
            "transport.client_scopes",
            "contains duplicate client_id values",
        )
        object.__setattr__(self, "client_scopes", scopes)

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "mode": self.mode,
            "bind_address": self.bind_address,
            "named_consumer": self.named_consumer,
            "authn_ref": self.authn_ref,
            "client_scopes": [scope.to_dict() for scope in self.client_scopes],
            "allow_wildcard_bind": self.allow_wildcard_bind,
            "audit_content": self.audit_content,
            "audit_retention_days": self.audit_retention_days,
        }


@dataclass(frozen=True)
class ProducerGrant:
    silo: str
    source_instance: str
    producer_id: str

    def __post_init__(self) -> None:
        validate_silo(self.silo, field_name="producer_grant.silo")
        validate_source_id(
            self.source_instance, field_name="producer_grant.source_instance"
        )
        validate_source_id(self.producer_id, field_name="producer_grant.producer_id")

    def to_dict(self) -> dict[str, str]:
        return {
            "silo": self.silo,
            "source_instance": self.source_instance,
            "producer_id": self.producer_id,
        }


@dataclass(frozen=True)
class LegacyV1ProducerGrant:
    silo: str
    source_instance: str
    producer_id: str

    def __post_init__(self) -> None:
        validate_silo(self.silo, field_name="legacy_v1_producer.silo")
        validate_source_id(
            self.source_instance, field_name="legacy_v1_producer.source_instance"
        )
        validate_source_id(
            self.producer_id, field_name="legacy_v1_producer.producer_id"
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "silo": self.silo,
            "source_instance": self.source_instance,
            "producer_id": self.producer_id,
        }


@dataclass(frozen=True)
class SessionConfig:
    enabled: bool = False
    snapshots_dir: Any = None
    authorized_silos: tuple[str, ...] = ()
    authorized_producers: tuple[ProducerGrant, ...] = ()
    legacy_v1_producers: tuple[LegacyV1ProducerGrant, ...] = ()
    tombstones_path: Any = None
    backup_adapter: str | None = None
    backup_adapter_options: Mapping[str, JsonValue] = field(default_factory=dict)
    retention_days: int | None = None
    allow_unqualified_legacy_lookup: bool = False
    legacy_default_silo: str | None = None
    allow_unversioned_remote: bool = False
    canonical_producer_order: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _boolean(self.enabled, "sessions.enabled")
        _boolean(
            self.allow_unqualified_legacy_lookup,
            "sessions.allow_unqualified_legacy_lookup",
        )
        _boolean(
            self.allow_unversioned_remote,
            "sessions.allow_unversioned_remote",
        )
        silos = _string_tuple(self.authorized_silos, "sessions.authorized_silos")
        for silo in silos:
            validate_silo(silo, field_name="sessions.authorized_silos")
        producers = tuple(self.authorized_producers)
        for grant in producers:
            if not isinstance(grant, ProducerGrant):
                _fail(
                    "sessions.authorized_producers",
                    "must contain ProducerGrant values",
                )
        legacy = tuple(self.legacy_v1_producers)
        for grant in legacy:
            if not isinstance(grant, LegacyV1ProducerGrant):
                _fail(
                    "sessions.legacy_v1_producers",
                    "must contain LegacyV1ProducerGrant values",
                )
        if self.backup_adapter is not None:
            _require(
                TOKEN_RE.fullmatch(self.backup_adapter) is not None,
                "sessions.backup_adapter",
                "must be a token",
            )
        options = _mapping(
            self.backup_adapter_options, "sessions.backup_adapter_options"
        )
        object.__setattr__(self, "backup_adapter_options", options)
        if self.retention_days is not None:
            _integer(self.retention_days, "sessions.retention_days", minimum=1)
        if self.legacy_default_silo is not None:
            validate_silo(
                self.legacy_default_silo,
                field_name="sessions.legacy_default_silo",
            )
        order = _string_tuple(
            self.canonical_producer_order, "sessions.canonical_producer_order"
        )
        for source_id in order:
            validate_source_id(
                source_id, field_name="sessions.canonical_producer_order"
            )
        object.__setattr__(self, "authorized_silos", silos)
        object.__setattr__(self, "authorized_producers", producers)
        object.__setattr__(self, "legacy_v1_producers", legacy)
        object.__setattr__(self, "canonical_producer_order", order)

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "enabled": self.enabled,
            "snapshots_dir": str(self.snapshots_dir)
            if self.snapshots_dir is not None
            else None,
            "authorized_silos": list(self.authorized_silos),
            "authorized_producers": [grant.to_dict() for grant in self.authorized_producers],
            "legacy_v1_producers": [
                grant.to_dict() for grant in self.legacy_v1_producers
            ],
            "tombstones_path": str(self.tombstones_path)
            if self.tombstones_path is not None
            else None,
            "backup_adapter": self.backup_adapter,
            "backup_adapter_options": dict(self.backup_adapter_options),
            "retention_days": self.retention_days,
            "allow_unqualified_legacy_lookup": self.allow_unqualified_legacy_lookup,
            "legacy_default_silo": self.legacy_default_silo,
            "allow_unversioned_remote": self.allow_unversioned_remote,
            "canonical_producer_order": list(self.canonical_producer_order),
        }


@dataclass(frozen=True)
class RuntimeConfig:
    read_only: bool = True
    allow_source_sync: bool = False
    log_content: bool = False
    expected_refresh_seconds: int | None = None
    transport: TransportConfig = field(default_factory=TransportConfig)

    def __post_init__(self) -> None:
        _boolean(self.read_only, "runtime.read_only")
        _boolean(self.allow_source_sync, "runtime.allow_source_sync")
        _boolean(self.log_content, "runtime.log_content")
        if self.expected_refresh_seconds is not None:
            _integer(
                self.expected_refresh_seconds,
                "runtime.expected_refresh_seconds",
                minimum=1,
            )
        if not isinstance(self.transport, TransportConfig):
            _fail("runtime.transport", "must be a TransportConfig")

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "read_only": self.read_only,
            "allow_source_sync": self.allow_source_sync,
            "log_content": self.log_content,
            "expected_refresh_seconds": self.expected_refresh_seconds,
            "transport": self.transport.to_dict(),
        }


@dataclass(frozen=True)
class CoreConfig:
    config_version: str
    silo: str
    index: IndexConfig
    sources: tuple[SourceConfig, ...]
    policy_scopes: Mapping[str, PolicyConfig]
    default_policy_ref: str
    limits: LimitsConfig = field(default_factory=LimitsConfig)
    sessions: SessionConfig = field(default_factory=SessionConfig)
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)
    reduction: ReductionConfig = field(default_factory=ReductionConfig)
    telemetry: TelemetryConfig = field(default_factory=TelemetryConfig)
    restore_receipts_dir: Any = None
    restore_receipt_selection: str = "explicit"
    restore_receipt_key_file: Any = None

    def __post_init__(self) -> None:
        _require(
            self.config_version == CONFIG_SCHEMA_VERSION,
            "config_version",
            "must be 1.0.0",
        )
        validate_silo(self.silo, field_name="silo")
        if not isinstance(self.index, IndexConfig):
            _fail("index", "must be an IndexConfig")
        sources = tuple(self.sources)
        for source in sources:
            if not isinstance(source, SourceConfig):
                _fail("sources", "must contain SourceConfig values")
        ids = [source.id for source in sources]
        _require(len(set(ids)) == len(ids), "sources", "contains duplicate IDs")
        _require(
            isinstance(self.policy_scopes, Mapping) and bool(self.policy_scopes),
            "policy_scopes",
            "must be a non-empty object",
        )
        policies: dict[str, PolicyConfig] = {}
        for key, policy in self.policy_scopes.items():
            validate_source_id(key, field_name="policy_scopes")
            if not isinstance(policy, PolicyConfig):
                _fail("policy_scopes", "values must be PolicyConfig objects")
            policies[key] = policy
        validate_source_id(self.default_policy_ref, field_name="default_policy_ref")
        _require(
            self.default_policy_ref in policies,
            "default_policy_ref",
            "must name a configured policy scope",
        )
        for source in sources:
            if source.policy_ref is not None:
                _require(
                    source.policy_ref in policies,
                    "sources.policy_ref",
                    "must name a configured policy scope",
                )
        if not isinstance(self.limits, LimitsConfig):
            _fail("limits", "must be a LimitsConfig")
        if not isinstance(self.sessions, SessionConfig):
            _fail("sessions", "must be a SessionConfig")
        if not isinstance(self.runtime, RuntimeConfig):
            _fail("runtime", "must be a RuntimeConfig")
        if not isinstance(self.reduction, ReductionConfig):
            _fail("reduction", "must be a ReductionConfig")
        if not isinstance(self.telemetry, TelemetryConfig):
            _fail("telemetry", "must be a TelemetryConfig")
        if self.reduction.policy_ref is not None:
            _require(
                self.reduction.policy_ref in policies,
                "reduction.policy_ref",
                "must name a configured policy scope",
            )
        _require(
            self.restore_receipt_selection in {"explicit", "latest_valid"},
            "restore_receipt_selection",
            "must be explicit or latest_valid",
        )
        if self.restore_receipt_key_file is not None:
            _require(
                hasattr(self.restore_receipt_key_file, "__fspath__"),
                "restore_receipt_key_file",
                "must be a path",
            )
            _require(
                self.restore_receipts_dir is not None,
                "restore_receipt_key_file",
                "requires restore_receipts_dir",
            )
        object.__setattr__(self, "sources", sources)
        object.__setattr__(self, "policy_scopes", MappingProxyType(policies))

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "config_version": self.config_version,
            "silo": self.silo,
            "index": self.index.to_dict(),
            "sources": [source.to_dict() for source in self.sources],
            "policy_scopes": {
                key: policy.to_dict() for key, policy in self.policy_scopes.items()
            },
            "default_policy_ref": self.default_policy_ref,
            "limits": self.limits.to_dict(),
            "sessions": self.sessions.to_dict(),
            "runtime": self.runtime.to_dict(),
            "reduction": self.reduction.to_dict(),
            "telemetry": self.telemetry.to_dict(),
            "restore_receipts_dir": str(self.restore_receipts_dir)
            if self.restore_receipts_dir is not None
            else None,
            "restore_receipt_selection": self.restore_receipt_selection,
            "restore_receipt_key_file": str(self.restore_receipt_key_file)
            if self.restore_receipt_key_file is not None
            else None,
        }

    def to_fingerprint_dict(self) -> dict[str, JsonValue]:
        """Return the retrieval/index fingerprint payload without telemetry."""

        return config_fingerprint_payload(self.to_dict())


def config_fingerprint_payload(
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Drop telemetry settings so telemetry changes keep index/cache identity."""

    return {key: value for key, value in payload.items() if key != "telemetry"}


# ---------------------------------------------------------------------------
# Normalized records


@dataclass(frozen=True)
class Identifier:
    value: str
    kind: str
    normalized_value: str | None = None

    def __post_init__(self) -> None:
        _string(self.value, "identifier.value")
        _string(self.kind, "identifier.kind")
        if self.normalized_value is not None:
            _string(self.normalized_value, "identifier.normalized_value")

    def to_dict(self) -> dict[str, JsonValue]:
        result: dict[str, JsonValue] = {"value": self.value, "kind": self.kind}
        if self.normalized_value is not None:
            result["normalized_value"] = self.normalized_value
        return result


@dataclass(frozen=True)
class AuthorityAnnotation:
    authority_tier: str | None = None
    epistemic_status: str | None = None
    warning_code: str | None = None
    ranking_weight: float = 1.0
    presentation_label: str | None = None

    def __post_init__(self) -> None:
        for name in (
            "authority_tier",
            "epistemic_status",
            "warning_code",
            "presentation_label",
        ):
            value = getattr(self, name)
            if value is not None:
                _require(
                    TOKEN_RE.fullmatch(value) is not None,
                    f"authority.{name}",
                    "must be a policy token",
                )
        weight = _finite_number(self.ranking_weight, "authority.ranking_weight")
        _require(
            0.0 <= weight <= 10.0,
            "authority.ranking_weight",
            "must be in [0.0, 10.0]",
        )
        object.__setattr__(self, "ranking_weight", weight)

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "authority_tier": self.authority_tier,
            "epistemic_status": self.epistemic_status,
            "warning_code": self.warning_code,
            "ranking_weight": self.ranking_weight,
            "presentation_label": self.presentation_label,
        }


@dataclass(frozen=True)
class ReductionDecision:
    index_eligible: bool
    artifact_class: str
    content_class: str
    risk_class: str
    reasons: tuple[str, ...]
    policy_id: str
    policy_version: str
    policy_fingerprint: str

    def __post_init__(self) -> None:
        _boolean(self.index_eligible, "reduction.index_eligible")
        for name in ("artifact_class", "content_class", "risk_class"):
            value = getattr(self, name)
            _require(
                TOKEN_RE.fullmatch(value) is not None,
                f"reduction.{name}",
                "must be a policy token",
            )
        reasons = _string_tuple(self.reasons, "reduction.reasons")
        _require(
            len(reasons) <= 16,
            "reduction.reasons",
            "must contain at most 16 reason codes",
        )
        for reason in reasons:
            _require(
                TOKEN_RE.fullmatch(reason) is not None,
                "reduction.reasons",
                "contains an invalid reason token",
            )
        _string(self.policy_id, "reduction.policy_id")
        _string(self.policy_version, "reduction.policy_version")
        _sha256(self.policy_fingerprint, "reduction.policy_fingerprint")
        object.__setattr__(self, "reasons", reasons)

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "index_eligible": self.index_eligible,
            "artifact_class": self.artifact_class,
            "content_class": self.content_class,
            "risk_class": self.risk_class,
            "reasons": list(self.reasons),
            "policy_id": self.policy_id,
            "policy_version": self.policy_version,
            "policy_fingerprint": self.policy_fingerprint,
        }


@dataclass(frozen=True)
class Document:
    schema_version: str
    uri: str
    silo: str
    source_kind: str
    source_instance: str
    native_id: str
    title: str
    body: str
    temporal: str
    status: str
    updated_at: str | None
    observed_at: str
    identifiers: tuple[Identifier, ...] = ()
    display_path: str = ""
    legacy_aliases: tuple[str, ...] = ()
    metadata: Mapping[str, JsonValue] = field(default_factory=dict)
    content_sha256: str = ""
    redaction_count: int = 0
    authority: AuthorityAnnotation | None = None
    epistemic: AuthorityAnnotation | None = None
    reduction: ReductionDecision | None = None

    def __post_init__(self) -> None:
        _require(
            self.schema_version == DOCUMENT_SCHEMA_VERSION,
            "document.schema_version",
            "must be 1.0.0",
        )
        parsed = parse_uri(self.uri, field_name="document.uri")
        _require(
            isinstance(parsed, DocumentURI),
            "document.uri",
            "must be a document URI",
        )
        expected = document_uri(
            self.silo,
            self.source_kind,
            self.source_instance,
            self.native_id,
            field_name="document.uri",
        )
        _require(self.uri == expected, "document.uri", "does not match its components")
        validate_silo(self.silo, field_name="document.silo")
        validate_source_kind(self.source_kind, field_name="document.source_kind")
        validate_source_id(
            self.source_instance, field_name="document.source_instance"
        )
        validate_native_id(self.native_id, field_name="document.native_id")
        _string(self.title, "document.title", allow_empty=True)
        _string(self.body, "document.body", allow_empty=True)
        _require(
            TOKEN_RE.fullmatch(self.temporal) is not None,
            "document.temporal",
            "must be a token",
        )
        _require(
            TOKEN_RE.fullmatch(self.status) is not None,
            "document.status",
            "must be a token",
        )
        _timestamp(self.updated_at, "document.updated_at", nullable=True)
        _timestamp(self.observed_at, "document.observed_at")
        identifiers = tuple(self.identifiers)
        for identifier in identifiers:
            if not isinstance(identifier, Identifier):
                _fail("document.identifiers", "must contain Identifier values")
        aliases = _string_tuple(self.legacy_aliases, "document.legacy_aliases")
        _string(self.display_path, "document.display_path", allow_empty=True)
        _sha256(self.content_sha256, "document.content_sha256")
        _integer(self.redaction_count, "document.redaction_count", minimum=0)
        if self.authority is not None and not isinstance(
            self.authority, AuthorityAnnotation
        ):
            _fail("document.authority", "must be an AuthorityAnnotation")
        if self.epistemic is not None and not isinstance(
            self.epistemic, AuthorityAnnotation
        ):
            _fail("document.epistemic", "must be an AuthorityAnnotation")
        if self.reduction is not None and not isinstance(
            self.reduction, ReductionDecision
        ):
            _fail("document.reduction", "must be a ReductionDecision")
        object.__setattr__(self, "identifiers", identifiers)
        object.__setattr__(self, "legacy_aliases", aliases)
        object.__setattr__(self, "metadata", _mapping(self.metadata, "document.metadata"))

    def to_dict(self) -> dict[str, JsonValue]:
        result: dict[str, JsonValue] = {
            "schema_version": self.schema_version,
            "uri": self.uri,
            "silo": self.silo,
            "source_kind": self.source_kind,
            "source_instance": self.source_instance,
            "native_id": self.native_id,
            "title": self.title,
            "body": self.body,
            "temporal": self.temporal,
            "status": self.status,
            "updated_at": self.updated_at,
            "observed_at": self.observed_at,
            "identifiers": [identifier.to_dict() for identifier in self.identifiers],
            "display_path": self.display_path,
            "legacy_aliases": list(self.legacy_aliases),
            "metadata": dict(self.metadata),
            "content_sha256": self.content_sha256,
            "redaction_count": self.redaction_count,
        }
        if self.authority is not None:
            result["authority"] = self.authority.to_dict()
        if self.epistemic is not None:
            result["epistemic"] = self.epistemic.to_dict()
        if self.reduction is not None:
            result["reduction"] = self.reduction.to_dict()
        return result


@dataclass(frozen=True)
class Turn:
    schema_version: str
    uri: str
    session_uri: str
    silo: str
    session_id: str
    turn_index: int
    timestamp: str | None
    title: str
    prompt: str
    summary: str
    files: tuple[str, ...] = ()
    artifacts: tuple[str, ...] = ()
    low_value: bool = False
    interrupted: bool = False
    identifiers: tuple[Identifier, ...] = ()
    legacy_aliases: tuple[str, ...] = ()
    content_sha256: str = ""
    turn_id: str | None = None

    def __post_init__(self) -> None:
        _require(
            self.schema_version == TURN_SCHEMA_VERSION,
            "turn.schema_version",
            "must be 1.0.0",
        )
        parsed = parse_uri(self.uri, field_name="turn.uri")
        _require(
            isinstance(parsed, TurnURI),
            "turn.uri",
            "must be a turn URI",
        )
        parsed_turn_id = parsed.turn_id if isinstance(parsed, TurnURI) else None
        if self.turn_id is None and parsed_turn_id is not None:
            # A canonical string turn id is self-describing in the URI; derive
            # it for callers that only carry the serialized turn URI.
            object.__setattr__(self, "turn_id", parsed_turn_id)
        if self.turn_id is not None:
            validate_native_id(
                self.turn_id,
                field_name="turn.turn_id",
                max_chars=MAX_NATIVE_ID_CHARS,
            )
            expected = turn_uri(
                self.silo,
                self.session_id,
                turn_id=self.turn_id,
                field_name="turn.uri",
            )
        else:
            expected = turn_uri(
                self.silo,
                self.session_id,
                self.turn_index,
                field_name="turn.uri",
            )
        _require(self.uri == expected, "turn.uri", "does not match its components")
        expected_session = session_uri(
            self.silo, self.session_id, field_name="turn.session_uri"
        )
        _require(
            self.session_uri == expected_session,
            "turn.session_uri",
            "does not match its components",
        )
        validate_silo(self.silo, field_name="turn.silo")
        validate_native_id(
            self.session_id,
            field_name="turn.session_id",
            max_chars=MAX_SESSION_ID_CHARS,
        )
        _integer(self.turn_index, "turn.turn_index", minimum=0)
        _require(
            self.turn_index <= MAX_TURN_INDEX,
            "turn.turn_index",
            "exceeds the contract maximum",
        )
        _timestamp(self.timestamp, "turn.timestamp", nullable=True)
        _string(self.title, "turn.title", allow_empty=True)
        _string(self.prompt, "turn.prompt", allow_empty=True)
        _string(self.summary, "turn.summary", allow_empty=True)
        files = _string_tuple(self.files, "turn.files")
        artifacts = _string_tuple(self.artifacts, "turn.artifacts")
        _boolean(self.low_value, "turn.low_value")
        _boolean(self.interrupted, "turn.interrupted")
        identifiers = tuple(self.identifiers)
        for identifier in identifiers:
            if not isinstance(identifier, Identifier):
                _fail("turn.identifiers", "must contain Identifier values")
        aliases = _string_tuple(self.legacy_aliases, "turn.legacy_aliases")
        _sha256(self.content_sha256, "turn.content_sha256")
        object.__setattr__(self, "files", files)
        object.__setattr__(self, "artifacts", artifacts)
        object.__setattr__(self, "identifiers", identifiers)
        object.__setattr__(self, "legacy_aliases", aliases)

    def to_dict(self) -> dict[str, JsonValue]:
        result: dict[str, JsonValue] = {
            "schema_version": self.schema_version,
            "uri": self.uri,
            "session_uri": self.session_uri,
            "silo": self.silo,
            "session_id": self.session_id,
            "turn_index": self.turn_index,
            "timestamp": self.timestamp,
            "title": self.title,
            "prompt": self.prompt,
            "summary": self.summary,
            "files": list(self.files),
            "artifacts": list(self.artifacts),
            "low_value": self.low_value,
            "interrupted": self.interrupted,
            "identifiers": [identifier.to_dict() for identifier in self.identifiers],
            "legacy_aliases": list(self.legacy_aliases),
            "content_sha256": self.content_sha256,
        }
        if self.turn_id is not None:
            result["turn_id"] = self.turn_id
        return result


@dataclass(frozen=True)
class Completeness:
    complete: bool
    coverage: str
    missing_scopes: tuple[str, ...] = ()
    reason_codes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _boolean(self.complete, "completeness.complete")
        _require(
            self.coverage in {"full", "partial", "unknown"},
            "completeness.coverage",
            "must be full, partial, or unknown",
        )
        object.__setattr__(
            self,
            "missing_scopes",
            _string_tuple(self.missing_scopes, "completeness.missing_scopes"),
        )
        object.__setattr__(
            self,
            "reason_codes",
            _string_tuple(self.reason_codes, "completeness.reason_codes"),
        )

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "complete": self.complete,
            "coverage": self.coverage,
            "missing_scopes": list(self.missing_scopes),
            "reason_codes": list(self.reason_codes),
        }


@dataclass(frozen=True)
class RunCounters:
    scanned: int = 0
    indexed: int = 0
    skipped: int = 0
    removed: int = 0
    embed_errors: int = 0
    pruned: int = 0

    def __post_init__(self) -> None:
        for name in (
            "scanned",
            "indexed",
            "skipped",
            "removed",
            "embed_errors",
            "pruned",
        ):
            _integer(getattr(self, name), f"counters.{name}", minimum=0)

    def to_dict(self) -> dict[str, int]:
        return {
            name: getattr(self, name)
            for name in (
                "scanned",
                "indexed",
                "skipped",
                "removed",
                "embed_errors",
                "pruned",
            )
        }


@dataclass(frozen=True)
class PruneOutcome:
    status: str
    reason_codes: tuple[str, ...] = ()
    restore_receipt_id: str | None = None
    restore_receipt_expires_at: str | None = None
    first_prune_authorized: bool = False

    def __post_init__(self) -> None:
        _require(
            self.status in PRUNE_STATUSES,
            "prune_outcome.status",
            "is not a valid prune status",
        )
        object.__setattr__(
            self,
            "reason_codes",
            _string_tuple(self.reason_codes, "prune_outcome.reason_codes"),
        )
        if self.restore_receipt_expires_at is not None:
            _timestamp(
                self.restore_receipt_expires_at,
                "prune_outcome.restore_receipt_expires_at",
            )
        _boolean(
            self.first_prune_authorized,
            "prune_outcome.first_prune_authorized",
        )

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "status": self.status,
            "reason_codes": list(self.reason_codes),
            "restore_receipt_id": self.restore_receipt_id,
            "restore_receipt_expires_at": self.restore_receipt_expires_at,
            "first_prune_authorized": self.first_prune_authorized,
        }


@dataclass(frozen=True)
class ResolvedRevision:
    vcs: str
    commit: str
    dirty: bool
    observed_at: str

    def __post_init__(self) -> None:
        _require(self.vcs == "git", "resolved_revision.vcs", "must be git")
        _commit(self.commit, "resolved_revision.commit")
        _boolean(self.dirty, "resolved_revision.dirty")
        _timestamp(self.observed_at, "resolved_revision.observed_at")

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "vcs": self.vcs,
            "commit": self.commit,
            "dirty": self.dirty,
            "observed_at": self.observed_at,
        }


@dataclass(frozen=True)
class SourceState:
    source_instance: str
    connector: str
    connector_version: str
    status: str
    started_at: str
    completed_at: str | None
    watermark: str | None
    checkpoint_fingerprint: str | None
    record_count: int
    error_codes: tuple[str, ...]
    refresh_owner: str | None
    expected_refresh_seconds: int | None
    freshness_deadline: str | None
    policy_fingerprint: str
    resolved_revision: ResolvedRevision | None
    dirty: bool | None
    completeness: Completeness
    counters: RunCounters
    prune_outcome: PruneOutcome

    def __post_init__(self) -> None:
        validate_source_id(self.source_instance, field_name="source_state.source_instance")
        validate_source_id(self.connector, field_name="source_state.connector")
        _string(self.connector_version, "source_state.connector_version")
        _require(
            self.status in SOURCE_STATUSES,
            "source_state.status",
            "is not a valid source status",
        )
        _timestamp(self.started_at, "source_state.started_at")
        _timestamp(self.completed_at, "source_state.completed_at", nullable=True)
        if self.watermark is not None:
            _string(self.watermark, "source_state.watermark")
        if self.checkpoint_fingerprint is not None:
            _sha256(
                self.checkpoint_fingerprint,
                "source_state.checkpoint_fingerprint",
            )
        _integer(self.record_count, "source_state.record_count", minimum=0)
        object.__setattr__(
            self,
            "error_codes",
            _string_tuple(self.error_codes, "source_state.error_codes"),
        )
        if self.refresh_owner is not None:
            _string(self.refresh_owner, "source_state.refresh_owner")
        if self.expected_refresh_seconds is not None:
            _integer(
                self.expected_refresh_seconds,
                "source_state.expected_refresh_seconds",
                minimum=1,
            )
        if self.freshness_deadline is not None:
            _timestamp(
                self.freshness_deadline,
                "source_state.freshness_deadline",
            )
        _sha256(self.policy_fingerprint, "source_state.policy_fingerprint")
        if self.resolved_revision is not None and not isinstance(
            self.resolved_revision, ResolvedRevision
        ):
            _fail(
                "source_state.resolved_revision",
                "must be a ResolvedRevision",
            )
        if self.dirty is not None:
            _boolean(self.dirty, "source_state.dirty")
        if not isinstance(self.completeness, Completeness):
            _fail("source_state.completeness", "must be a Completeness")
        if not isinstance(self.counters, RunCounters):
            _fail("source_state.counters", "must be RunCounters")
        if not isinstance(self.prune_outcome, PruneOutcome):
            _fail("source_state.prune_outcome", "must be a PruneOutcome")

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "source_instance": self.source_instance,
            "connector": self.connector,
            "connector_version": self.connector_version,
            "status": self.status,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "watermark": self.watermark,
            "checkpoint_fingerprint": self.checkpoint_fingerprint,
            "record_count": self.record_count,
            "error_codes": list(self.error_codes),
            "refresh_owner": self.refresh_owner,
            "expected_refresh_seconds": self.expected_refresh_seconds,
            "freshness_deadline": self.freshness_deadline,
            "policy_fingerprint": self.policy_fingerprint,
            "resolved_revision": self.resolved_revision.to_dict()
            if self.resolved_revision is not None
            else None,
            "dirty": self.dirty,
            "completeness": self.completeness.to_dict(),
            "counters": self.counters.to_dict(),
            "prune_outcome": self.prune_outcome.to_dict(),
        }


@dataclass(frozen=True)
class SessionSourceState:
    silo: str
    session_id: str
    source_instance: str
    producer_id: str
    complete: bool
    turn_count: int
    content_sha256: str
    source_revision: str | None
    observed_at: str

    def __post_init__(self) -> None:
        validate_silo(self.silo, field_name="session_source_state.silo")
        validate_native_id(
            self.session_id,
            field_name="session_source_state.session_id",
            max_chars=MAX_SESSION_ID_CHARS,
        )
        validate_source_id(
            self.source_instance,
            field_name="session_source_state.source_instance",
        )
        validate_source_id(
            self.producer_id, field_name="session_source_state.producer_id"
        )
        _boolean(self.complete, "session_source_state.complete")
        _integer(self.turn_count, "session_source_state.turn_count", minimum=0)
        _sha256(self.content_sha256, "session_source_state.content_sha256")
        if self.source_revision is not None:
            _string(self.source_revision, "session_source_state.source_revision")
        _timestamp(self.observed_at, "session_source_state.observed_at")

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "silo": self.silo,
            "session_id": self.session_id,
            "source_instance": self.source_instance,
            "producer_id": self.producer_id,
            "complete": self.complete,
            "turn_count": self.turn_count,
            "content_sha256": self.content_sha256,
            "source_revision": self.source_revision,
            "observed_at": self.observed_at,
        }


@dataclass(frozen=True)
class SessionConflict:
    silo: str
    session_id: str
    source_instances: tuple[str, ...]
    producer_ids: tuple[str, ...]
    content_sha256_values: tuple[str, ...]
    reason: str
    detected_at: str

    def __post_init__(self) -> None:
        validate_silo(self.silo, field_name="session_conflict.silo")
        validate_native_id(
            self.session_id,
            field_name="session_conflict.session_id",
            max_chars=MAX_SESSION_ID_CHARS,
        )
        source_instances = _string_tuple(
            self.source_instances, "session_conflict.source_instances"
        )
        for source_id in source_instances:
            validate_source_id(
                source_id, field_name="session_conflict.source_instances"
            )
        producer_ids = _string_tuple(
            self.producer_ids, "session_conflict.producer_ids"
        )
        for producer_id in producer_ids:
            validate_source_id(producer_id, field_name="session_conflict.producer_ids")
        hashes = _string_tuple(
            self.content_sha256_values,
            "session_conflict.content_sha256_values",
        )
        for value in hashes:
            _sha256(value, "session_conflict.content_sha256_values")
        _require(
            self.reason == "AMBIGUOUS_SESSION_SOURCE",
            "session_conflict.reason",
            "must be AMBIGUOUS_SESSION_SOURCE",
        )
        _timestamp(self.detected_at, "session_conflict.detected_at")
        object.__setattr__(self, "source_instances", source_instances)
        object.__setattr__(self, "producer_ids", producer_ids)
        object.__setattr__(self, "content_sha256_values", hashes)

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "silo": self.silo,
            "session_id": self.session_id,
            "source_instances": list(self.source_instances),
            "producer_ids": list(self.producer_ids),
            "content_sha256_values": list(self.content_sha256_values),
            "reason": self.reason,
            "detected_at": self.detected_at,
        }


@dataclass(frozen=True)
class EmbedderBinding:
    id: str
    version: str
    fingerprint: str
    dimensions: int
    normalization: str

    def __post_init__(self) -> None:
        _string(self.id, "embedder_binding.id")
        _string(self.version, "embedder_binding.version")
        _sha256(self.fingerprint, "embedder_binding.fingerprint")
        _integer(self.dimensions, "embedder_binding.dimensions", minimum=1)
        _string(self.normalization, "embedder_binding.normalization")

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "id": self.id,
            "version": self.version,
            "fingerprint": self.fingerprint,
            "dimensions": self.dimensions,
            "normalization": self.normalization,
        }


@dataclass(frozen=True)
class RetrievalLegState:
    required: tuple[str, ...] = ("lexical",)
    optional: tuple[str, ...] = ()
    configured: tuple[str, ...] = ("lexical",)

    def __post_init__(self) -> None:
        required = _string_tuple(self.required, "retrieval_legs.required")
        optional = _string_tuple(self.optional, "retrieval_legs.optional")
        configured = _string_tuple(self.configured, "retrieval_legs.configured")
        _require(
            "lexical" in required,
            "retrieval_legs.required",
            "must contain lexical",
        )
        _require(
            set(configured) == set(required) | set(optional),
            "retrieval_legs.configured",
            "must equal required plus optional",
        )
        object.__setattr__(self, "required", required)
        object.__setattr__(self, "optional", optional)
        object.__setattr__(self, "configured", configured)

    def to_dict(self) -> dict[str, list[str]]:
        return {
            "required": list(self.required),
            "optional": list(self.optional),
            "configured": list(self.configured),
        }


@dataclass(frozen=True)
class PrunePlan:
    build_id: str
    additions: int
    updates: int
    absence_candidates: int
    absence_candidate_uris: tuple[str, ...]
    explicit_deletions: int
    explicit_deletion_uris: tuple[str, ...]
    carry_forward: int
    content_fingerprint: str
    coverage_fingerprint: str
    content_coverage_fingerprint: str
    required_store_ids: tuple[str, ...] = ()
    required_realm_ids: tuple[str, ...] = ()
    first_prune_required: bool = False
    outcome: PruneOutcome = field(default_factory=lambda: PruneOutcome("NOT_REQUESTED"))

    def __post_init__(self) -> None:
        _string(self.build_id, "prune_plan.build_id")
        for name in (
            "additions",
            "updates",
            "absence_candidates",
            "explicit_deletions",
            "carry_forward",
        ):
            _integer(getattr(self, name), f"prune_plan.{name}", minimum=0)
        object.__setattr__(
            self,
            "absence_candidate_uris",
            _string_tuple(
                self.absence_candidate_uris,
                "prune_plan.absence_candidate_uris",
            ),
        )
        object.__setattr__(
            self,
            "explicit_deletion_uris",
            _string_tuple(
                self.explicit_deletion_uris,
                "prune_plan.explicit_deletion_uris",
            ),
        )
        for name in (
            "content_fingerprint",
            "coverage_fingerprint",
            "content_coverage_fingerprint",
        ):
            _sha256(getattr(self, name), f"prune_plan.{name}")
        object.__setattr__(
            self,
            "required_store_ids",
            _string_tuple(self.required_store_ids, "prune_plan.required_store_ids"),
        )
        object.__setattr__(
            self,
            "required_realm_ids",
            _string_tuple(self.required_realm_ids, "prune_plan.required_realm_ids"),
        )
        _boolean(self.first_prune_required, "prune_plan.first_prune_required")
        if not isinstance(self.outcome, PruneOutcome):
            _fail("prune_plan.outcome", "must be a PruneOutcome")

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "build_id": self.build_id,
            "additions": self.additions,
            "updates": self.updates,
            "absence_candidates": self.absence_candidates,
            "absence_candidate_uris": list(self.absence_candidate_uris),
            "explicit_deletions": self.explicit_deletions,
            "explicit_deletion_uris": list(self.explicit_deletion_uris),
            "carry_forward": self.carry_forward,
            "content_fingerprint": self.content_fingerprint,
            "coverage_fingerprint": self.coverage_fingerprint,
            "content_coverage_fingerprint": self.content_coverage_fingerprint,
            "required_store_ids": list(self.required_store_ids),
            "required_realm_ids": list(self.required_realm_ids),
            "first_prune_required": self.first_prune_required,
            "outcome": self.outcome.to_dict(),
        }


@dataclass(frozen=True)
class IndexMetadata:
    index_build_id: str
    built_at: str
    core_version: str
    contract_version: str
    storage_schema_version: str
    backend_id: str
    config_fingerprint: str
    policy_fingerprint: str
    source_states: tuple[SourceState, ...]
    document_count: int
    session_turn_count: int
    redaction_count: int
    identity_map_version: str
    retrieval_legs: RetrievalLegState
    reduction_policy_fingerprint: str | None
    embedder_bindings: tuple[EmbedderBinding, ...]
    build_modes: Mapping[str, str]
    prune_plan: PrunePlan
    content_fingerprint: str
    coverage_fingerprint: str
    content_coverage_fingerprint: str
    publishable: bool = True
    degraded: bool = False
    warnings: tuple[str, ...] = ()
    source_requirements: Mapping[str, bool] = field(default_factory=dict)
    source_completeness: Mapping[str, Completeness] = field(default_factory=dict)
    chunk_count: int = 0
    chunker_version: str = "chunker-v1"
    tokenizer_id: str = "core-lexemes-v1"

    def __post_init__(self) -> None:
        _string(self.index_build_id, "index_metadata.index_build_id")
        _timestamp(self.built_at, "index_metadata.built_at")
        _string(self.core_version, "index_metadata.core_version")
        _string(self.contract_version, "index_metadata.contract_version")
        _require(
            self.storage_schema_version == STORAGE_SCHEMA_VERSION,
            "index_metadata.storage_schema_version",
            "must be 3.1.0",
        )
        validate_source_id(self.backend_id, field_name="index_metadata.backend_id")
        _sha256(self.config_fingerprint, "index_metadata.config_fingerprint")
        _sha256(self.policy_fingerprint, "index_metadata.policy_fingerprint")
        states = tuple(self.source_states)
        for state in states:
            if not isinstance(state, SourceState):
                _fail(
                    "index_metadata.source_states",
                    "must contain SourceState values",
                )
        _integer(
            self.document_count,
            "index_metadata.document_count",
            minimum=0,
        )
        _integer(
            self.session_turn_count,
            "index_metadata.session_turn_count",
            minimum=0,
        )
        _integer(
            self.redaction_count,
            "index_metadata.redaction_count",
            minimum=0,
        )
        _string(
            self.identity_map_version,
            "index_metadata.identity_map_version",
        )
        if not isinstance(self.retrieval_legs, RetrievalLegState):
            _fail(
                "index_metadata.retrieval_legs",
                "must be a RetrievalLegState",
            )
        if self.reduction_policy_fingerprint is not None:
            _sha256(
                self.reduction_policy_fingerprint,
                "index_metadata.reduction_policy_fingerprint",
            )
        bindings = tuple(self.embedder_bindings)
        for binding in bindings:
            if not isinstance(binding, EmbedderBinding):
                _fail(
                    "index_metadata.embedder_bindings",
                    "must contain EmbedderBinding values",
                )
        _require(
            isinstance(self.build_modes, Mapping),
            "index_metadata.build_modes",
            "must be an object",
        )
        modes: dict[str, str] = {}
        for source_id, mode in self.build_modes.items():
            validate_source_id(source_id, field_name="index_metadata.build_modes")
            _require(
                mode in {"FULL_SNAPSHOT", "DELTA"},
                "index_metadata.build_modes",
                "contains an invalid mode",
            )
            modes[source_id] = mode
        if not isinstance(self.prune_plan, PrunePlan):
            _fail("index_metadata.prune_plan", "must be a PrunePlan")
        _sha256(
            self.content_fingerprint,
            "index_metadata.content_fingerprint",
        )
        _sha256(
            self.coverage_fingerprint,
            "index_metadata.coverage_fingerprint",
        )
        _sha256(
            self.content_coverage_fingerprint,
            "index_metadata.content_coverage_fingerprint",
        )
        _boolean(self.publishable, "index_metadata.publishable")
        _boolean(self.degraded, "index_metadata.degraded")
        warnings = _string_tuple(self.warnings, "index_metadata.warnings")
        requirements: dict[str, bool] = {}
        _require(
            isinstance(self.source_requirements, Mapping),
            "index_metadata.source_requirements",
            "must be an object",
        )
        for source_id, required in self.source_requirements.items():
            validate_source_id(
                source_id, field_name="index_metadata.source_requirements"
            )
            _boolean(
                required,
                f"index_metadata.source_requirements.{source_id}",
            )
            requirements[source_id] = required
        completeness_by_source: dict[str, Completeness] = {}
        _require(
            isinstance(self.source_completeness, Mapping),
            "index_metadata.source_completeness",
            "must be an object",
        )
        for source_id, completeness in self.source_completeness.items():
            validate_source_id(
                source_id, field_name="index_metadata.source_completeness"
            )
            if not isinstance(completeness, Completeness):
                _fail(
                    "index_metadata.source_completeness",
                    "must contain Completeness values",
                )
            completeness_by_source[source_id] = completeness
        _integer(self.chunk_count, "index_metadata.chunk_count", minimum=0)
        _string(self.chunker_version, "index_metadata.chunker_version")
        _string(self.tokenizer_id, "index_metadata.tokenizer_id")
        object.__setattr__(self, "source_states", states)
        object.__setattr__(self, "embedder_bindings", bindings)
        object.__setattr__(self, "build_modes", MappingProxyType(modes))
        object.__setattr__(self, "warnings", warnings)
        object.__setattr__(
            self, "source_requirements", MappingProxyType(requirements)
        )
        object.__setattr__(
            self,
            "source_completeness",
            MappingProxyType(completeness_by_source),
        )

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "index_build_id": self.index_build_id,
            "built_at": self.built_at,
            "core_version": self.core_version,
            "contract_version": self.contract_version,
            "storage_schema_version": self.storage_schema_version,
            "backend_id": self.backend_id,
            "config_fingerprint": self.config_fingerprint,
            "policy_fingerprint": self.policy_fingerprint,
            "source_states": [state.to_dict() for state in self.source_states],
            "document_count": self.document_count,
            "session_turn_count": self.session_turn_count,
            "redaction_count": self.redaction_count,
            "identity_map_version": self.identity_map_version,
            "retrieval_legs": self.retrieval_legs.to_dict(),
            "reduction_policy_fingerprint": self.reduction_policy_fingerprint,
            "embedder_bindings": [
                binding.to_dict() for binding in self.embedder_bindings
            ],
            "build_modes": dict(self.build_modes),
            "prune_plan": self.prune_plan.to_dict(),
            "content_fingerprint": self.content_fingerprint,
            "coverage_fingerprint": self.coverage_fingerprint,
            "content_coverage_fingerprint": self.content_coverage_fingerprint,
            "publishable": self.publishable,
            "degraded": self.degraded,
            "warnings": list(self.warnings),
            "source_requirements": dict(self.source_requirements),
            "source_completeness": {
                source_id: completeness.to_dict()
                for source_id, completeness in self.source_completeness.items()
            },
            "chunk_count": self.chunk_count,
            "chunker_version": self.chunker_version,
            "tokenizer_id": self.tokenizer_id,
        }


@dataclass(frozen=True)
class Freshness:
    index_build_id: str | None
    built_at: str | None
    status: str
    source_states: tuple[SourceState, ...] = ()
    session_states: tuple[SessionSourceState, ...] = ()
    expected_refresh_seconds: int | None = None
    retrieval_legs: RetrievalLegState = field(default_factory=RetrievalLegState)
    embedder_bindings: tuple[EmbedderBinding, ...] = ()
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.index_build_id is not None:
            _string(self.index_build_id, "freshness.index_build_id")
        _timestamp(self.built_at, "freshness.built_at", nullable=True)
        _require(
            self.status in FRESHNESS_STATUSES,
            "freshness.status",
            "is not a valid freshness status",
        )
        states = tuple(self.source_states)
        for state in states:
            if not isinstance(state, SourceState):
                _fail("freshness.source_states", "must contain SourceState values")
        session_states = tuple(self.session_states)
        for state in session_states:
            if not isinstance(state, SessionSourceState):
                _fail(
                    "freshness.session_states",
                    "must contain SessionSourceState values",
                )
        if self.expected_refresh_seconds is not None:
            _integer(
                self.expected_refresh_seconds,
                "freshness.expected_refresh_seconds",
                minimum=1,
            )
        if not isinstance(self.retrieval_legs, RetrievalLegState):
            _fail("freshness.retrieval_legs", "must be a RetrievalLegState")
        bindings = tuple(self.embedder_bindings)
        for binding in bindings:
            if not isinstance(binding, EmbedderBinding):
                _fail(
                    "freshness.embedder_bindings",
                    "must contain EmbedderBinding values",
                )
        object.__setattr__(self, "source_states", states)
        object.__setattr__(self, "session_states", session_states)
        object.__setattr__(self, "embedder_bindings", bindings)
        object.__setattr__(
            self, "warnings", _string_tuple(self.warnings, "freshness.warnings")
        )

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "index_build_id": self.index_build_id,
            "built_at": self.built_at,
            "status": self.status,
            "source_states": [state.to_dict() for state in self.source_states],
            "session_states": [state.to_dict() for state in self.session_states],
            "expected_refresh_seconds": self.expected_refresh_seconds,
            "retrieval_legs": self.retrieval_legs.to_dict(),
            "embedder_bindings": [
                binding.to_dict() for binding in self.embedder_bindings
            ],
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class ConnectorDescriptor:
    id: str
    version: str
    source_kinds: tuple[str, ...]
    document_schema_versions: tuple[str, ...]
    turn_schema_versions: tuple[str, ...]
    capabilities: frozenset[str]
    network_access: bool = False
    mutates_sources: bool = False

    def __post_init__(self) -> None:
        validate_source_id(self.id, field_name="connector.id")
        _string(self.version, "connector.version")
        kinds = _string_tuple(self.source_kinds, "connector.source_kinds")
        for kind in kinds:
            validate_source_kind(kind, field_name="connector.source_kinds")
        document_versions = _string_tuple(
            self.document_schema_versions,
            "connector.document_schema_versions",
        )
        turn_versions = _string_tuple(
            self.turn_schema_versions,
            "connector.turn_schema_versions",
        )
        capabilities = frozenset(
            _string_tuple(tuple(self.capabilities), "connector.capabilities")
        )
        _boolean(self.network_access, "connector.network_access")
        _boolean(self.mutates_sources, "connector.mutates_sources")
        object.__setattr__(self, "source_kinds", kinds)
        object.__setattr__(self, "document_schema_versions", document_versions)
        object.__setattr__(self, "turn_schema_versions", turn_versions)
        object.__setattr__(self, "capabilities", capabilities)

    def to_dict(self) -> dict[str, JsonValue]:
        # Both declaration fields are always serialized, even when the safe
        # Python default is used.  The JSON Schema requires them explicitly.
        return {
            "id": self.id,
            "version": self.version,
            "source_kinds": list(self.source_kinds),
            "document_schema_versions": list(self.document_schema_versions),
            "turn_schema_versions": list(self.turn_schema_versions),
            "capabilities": sorted(self.capabilities),
            "network_access": self.network_access,
            "mutates_sources": self.mutates_sources,
        }


@dataclass(frozen=True)
class RestoreStoreCheck:
    store_id: str
    realm_id: str
    document_count: int
    chunk_count: int
    integrity_check: str
    read_query_check: str
    verified_at: str

    def __post_init__(self) -> None:
        _string(self.store_id, "restore_store_check.store_id")
        _string(self.realm_id, "restore_store_check.realm_id")
        _integer(
            self.document_count,
            "restore_store_check.document_count",
            minimum=0,
        )
        _integer(
            self.chunk_count,
            "restore_store_check.chunk_count",
            minimum=0,
        )
        _require(
            self.integrity_check in {"PASS", "FAIL"},
            "restore_store_check.integrity_check",
            "must be PASS or FAIL",
        )
        _require(
            self.read_query_check in {"PASS", "FAIL"},
            "restore_store_check.read_query_check",
            "must be PASS or FAIL",
        )
        _timestamp(self.verified_at, "restore_store_check.verified_at")

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "store_id": self.store_id,
            "realm_id": self.realm_id,
            "document_count": self.document_count,
            "chunk_count": self.chunk_count,
            "integrity_check": self.integrity_check,
            "read_query_check": self.read_query_check,
            "verified_at": self.verified_at,
        }


@dataclass(frozen=True)
class RestoreReceipt:
    receipt_id: str
    covered_store_ids: tuple[str, ...]
    covered_realm_ids: tuple[str, ...]
    dump_artifact_sha256: str
    source_build_id: str
    restore_target: str
    verified_at: str
    expires_at: str
    document_count: int
    chunk_count: int
    integrity_check_result: str
    read_query_check_result: str
    owner: str
    signature_ref: str | None = None
    store_checks: tuple[RestoreStoreCheck, ...] = ()

    def __post_init__(self) -> None:
        _string(self.receipt_id, "restore_receipt.receipt_id")
        object.__setattr__(
            self,
            "covered_store_ids",
            _string_tuple(
                self.covered_store_ids,
                "restore_receipt.covered_store_ids",
                allow_empty=False,
            ),
        )
        object.__setattr__(
            self,
            "covered_realm_ids",
            _string_tuple(
                self.covered_realm_ids,
                "restore_receipt.covered_realm_ids",
                allow_empty=False,
            ),
        )
        _sha256(
            self.dump_artifact_sha256,
            "restore_receipt.dump_artifact_sha256",
        )
        _string(self.source_build_id, "restore_receipt.source_build_id")
        _string(self.restore_target, "restore_receipt.restore_target")
        _timestamp(self.verified_at, "restore_receipt.verified_at")
        _timestamp(self.expires_at, "restore_receipt.expires_at")
        _integer(
            self.document_count,
            "restore_receipt.document_count",
            minimum=0,
        )
        _integer(
            self.chunk_count,
            "restore_receipt.chunk_count",
            minimum=0,
        )
        _require(
            self.integrity_check_result in {"PASS", "FAIL"},
            "restore_receipt.integrity_check_result",
            "must be PASS or FAIL",
        )
        _require(
            self.read_query_check_result in {"PASS", "FAIL"},
            "restore_receipt.read_query_check_result",
            "must be PASS or FAIL",
        )
        _string(self.owner, "restore_receipt.owner")
        if self.signature_ref is not None:
            _string(self.signature_ref, "restore_receipt.signature_ref")
        checks = tuple(self.store_checks)
        for check in checks:
            if not isinstance(check, RestoreStoreCheck):
                _fail(
                    "restore_receipt.store_checks",
                    "must contain RestoreStoreCheck values",
                )
        object.__setattr__(self, "store_checks", checks)

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "receipt_id": self.receipt_id,
            "covered_store_ids": list(self.covered_store_ids),
            "covered_realm_ids": list(self.covered_realm_ids),
            "dump_artifact_sha256": self.dump_artifact_sha256,
            "source_build_id": self.source_build_id,
            "restore_target": self.restore_target,
            "verified_at": self.verified_at,
            "expires_at": self.expires_at,
            "document_count": self.document_count,
            "chunk_count": self.chunk_count,
            "integrity_check_result": self.integrity_check_result,
            "read_query_check_result": self.read_query_check_result,
            "owner": self.owner,
            "signature_ref": self.signature_ref,
            "store_checks": [check.to_dict() for check in self.store_checks],
        }


# ---------------------------------------------------------------------------
# JSON Schema emission for normalized records


def _nullable(schema: dict[str, Any]) -> dict[str, Any]:
    return {"anyOf": [schema, {"type": "null"}]}


def _string_schema(*, min_length: int = 1, max_length: int | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {"type": "string", "minLength": min_length}
    if max_length is not None:
        result["maxLength"] = max_length
    return result


def _id_schema() -> dict[str, Any]:
    return {"type": "string", "pattern": ID_PATTERN}


def _token_schema() -> dict[str, Any]:
    return {"type": "string", "pattern": TOKEN_PATTERN}


def _sha256_schema() -> dict[str, Any]:
    return {"type": "string", "pattern": SHA256_PATTERN}


def _timestamp_schema() -> dict[str, Any]:
    return {"type": "string", "format": "date-time", "minLength": 1}


def _string_array_schema(*, max_items: int | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "type": "array",
        "items": _string_schema(),
    }
    if max_items is not None:
        result["maxItems"] = max_items
    return result


def _identifier_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["value", "kind"],
        "properties": {
            "value": _string_schema(),
            "kind": _string_schema(),
            "normalized_value": _string_schema(),
        },
    }


def _authority_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "authority_tier": _nullable(_token_schema()),
            "epistemic_status": _nullable(_token_schema()),
            "warning_code": _nullable(_token_schema()),
            "ranking_weight": {
                "type": "number",
                "minimum": 0.0,
                "maximum": 10.0,
                "default": 1.0,
            },
            "presentation_label": _nullable(_token_schema()),
        },
    }


def _reduction_decision_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "index_eligible",
            "artifact_class",
            "content_class",
            "risk_class",
            "reasons",
            "policy_id",
            "policy_version",
            "policy_fingerprint",
        ],
        "properties": {
            "index_eligible": {"type": "boolean"},
            "artifact_class": _token_schema(),
            "content_class": _token_schema(),
            "risk_class": _token_schema(),
            "reasons": {
                "type": "array",
                "maxItems": 16,
                "items": _token_schema(),
            },
            "policy_id": _string_schema(),
            "policy_version": _string_schema(),
            "policy_fingerprint": _sha256_schema(),
        },
    }


def _completeness_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["complete", "coverage"],
        "properties": {
            "complete": {"type": "boolean"},
            "coverage": {"type": "string", "enum": ["full", "partial", "unknown"]},
            "missing_scopes": _string_array_schema(),
            "reason_codes": _string_array_schema(),
        },
    }


def _counters_schema() -> dict[str, Any]:
    names = (
        "scanned",
        "indexed",
        "skipped",
        "removed",
        "embed_errors",
        "pruned",
    )
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(names),
        "properties": {
            name: {"type": "integer", "minimum": 0} for name in names
        },
    }


def _prune_outcome_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["status"],
        "properties": {
            "status": {"type": "string", "enum": list(PRUNE_STATUSES)},
            "reason_codes": _string_array_schema(),
            "restore_receipt_id": _nullable(_string_schema()),
            "restore_receipt_expires_at": _nullable(_timestamp_schema()),
            "first_prune_authorized": {"type": "boolean"},
        },
    }


def _resolved_revision_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["vcs", "commit", "dirty", "observed_at"],
        "properties": {
            "vcs": {"type": "string", "const": "git"},
            "commit": {"type": "string", "pattern": COMMIT_PATTERN},
            "dirty": {"type": "boolean"},
            "observed_at": _timestamp_schema(),
        },
    }


def _source_state_schema() -> dict[str, Any]:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "urn:unified-context:core:source-state:1.0.0",
        "title": "SourceState",
        "type": "object",
        "additionalProperties": False,
        "required": [
            "source_instance",
            "connector",
            "connector_version",
            "status",
            "started_at",
            "completed_at",
            "watermark",
            "checkpoint_fingerprint",
            "record_count",
            "error_codes",
            "refresh_owner",
            "expected_refresh_seconds",
            "freshness_deadline",
            "policy_fingerprint",
            "resolved_revision",
            "dirty",
            "completeness",
            "counters",
            "prune_outcome",
        ],
        "properties": {
            "source_instance": _id_schema(),
            "connector": _id_schema(),
            "connector_version": _string_schema(),
            "status": {"type": "string", "enum": list(SOURCE_STATUSES)},
            "started_at": _timestamp_schema(),
            "completed_at": _nullable(_timestamp_schema()),
            "watermark": _nullable(_string_schema()),
            "checkpoint_fingerprint": _nullable(_sha256_schema()),
            "record_count": {"type": "integer", "minimum": 0},
            "error_codes": _string_array_schema(),
            "refresh_owner": _nullable(_string_schema()),
            "expected_refresh_seconds": _nullable(
                {"type": "integer", "minimum": 1}
            ),
            "freshness_deadline": _nullable(_timestamp_schema()),
            "policy_fingerprint": _sha256_schema(),
            "resolved_revision": _nullable(_resolved_revision_schema()),
            "dirty": _nullable({"type": "boolean"}),
            "completeness": _completeness_schema(),
            "counters": _counters_schema(),
            "prune_outcome": _prune_outcome_schema(),
        },
    }


def record_schemas() -> dict[str, dict[str, Any]]:
    """Return filename -> JSON Schema for every non-config contract."""

    document = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "urn:unified-context:core:document:1.0.0",
        "title": "Document",
        "type": "object",
        "additionalProperties": False,
        "required": [
            "schema_version",
            "uri",
            "silo",
            "source_kind",
            "source_instance",
            "native_id",
            "title",
            "body",
            "temporal",
            "status",
            "updated_at",
            "observed_at",
            "identifiers",
            "display_path",
            "legacy_aliases",
            "metadata",
            "content_sha256",
            "redaction_count",
        ],
        "properties": {
            "schema_version": {"type": "string", "const": DOCUMENT_SCHEMA_VERSION},
            "uri": _string_schema(max_length=MAX_URI_CHARS),
            "silo": _id_schema(),
            "source_kind": {
                "type": "string",
                "pattern": rf"^(?:kb|git|workstream|session|{EXTENSION_KIND_PATTERN[1:-1]})$",
            },
            "source_instance": _id_schema(),
            "native_id": _string_schema(max_length=MAX_NATIVE_ID_CHARS),
            "title": _string_schema(min_length=0),
            "body": _string_schema(min_length=0),
            "temporal": _token_schema(),
            "status": _token_schema(),
            "updated_at": _nullable(_timestamp_schema()),
            "observed_at": _timestamp_schema(),
            "identifiers": {"type": "array", "items": _identifier_schema()},
            "display_path": _string_schema(min_length=0),
            "legacy_aliases": _string_array_schema(),
            "metadata": {"type": "object"},
            "content_sha256": _sha256_schema(),
            "redaction_count": {"type": "integer", "minimum": 0},
            "authority": _authority_schema(),
            "epistemic": _authority_schema(),
            "reduction": _reduction_decision_schema(),
        },
    }

    turn = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "urn:unified-context:core:turn:1.0.0",
        "title": "Turn",
        "type": "object",
        "additionalProperties": False,
        "required": [
            "schema_version",
            "uri",
            "session_uri",
            "silo",
            "session_id",
            "turn_index",
            "timestamp",
            "title",
            "prompt",
            "summary",
            "files",
            "artifacts",
            "low_value",
            "interrupted",
            "identifiers",
            "legacy_aliases",
            "content_sha256",
        ],
        "properties": {
            "schema_version": {"type": "string", "const": TURN_SCHEMA_VERSION},
            "uri": _string_schema(max_length=MAX_URI_CHARS),
            "session_uri": _string_schema(max_length=MAX_URI_CHARS),
            "silo": _id_schema(),
            "session_id": _string_schema(max_length=MAX_SESSION_ID_CHARS),
            "turn_index": {
                "type": "integer",
                "minimum": 0,
                "maximum": MAX_TURN_INDEX,
            },
            "turn_id": _string_schema(max_length=MAX_NATIVE_ID_CHARS),
            "timestamp": _nullable(_timestamp_schema()),
            "title": _string_schema(min_length=0),
            "prompt": _string_schema(min_length=0),
            "summary": _string_schema(min_length=0),
            "files": _string_array_schema(),
            "artifacts": _string_array_schema(),
            "low_value": {"type": "boolean"},
            "interrupted": {"type": "boolean"},
            "identifiers": {"type": "array", "items": _identifier_schema()},
            "legacy_aliases": _string_array_schema(),
            "content_sha256": _sha256_schema(),
        },
    }

    embedder_binding = {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "id",
            "version",
            "fingerprint",
            "dimensions",
            "normalization",
        ],
        "properties": {
            "id": _string_schema(),
            "version": _string_schema(),
            "fingerprint": _sha256_schema(),
            "dimensions": {"type": "integer", "minimum": 1},
            "normalization": _string_schema(),
        },
    }
    retrieval_leg_state = {
        "type": "object",
        "additionalProperties": False,
        "required": ["required", "optional", "configured"],
        "properties": {
            "required": _string_array_schema(),
            "optional": _string_array_schema(),
            "configured": _string_array_schema(),
        },
    }
    prune_plan = {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "build_id",
            "additions",
            "updates",
            "absence_candidates",
            "absence_candidate_uris",
            "explicit_deletions",
            "explicit_deletion_uris",
            "carry_forward",
            "content_fingerprint",
            "coverage_fingerprint",
            "content_coverage_fingerprint",
            "required_store_ids",
            "required_realm_ids",
            "first_prune_required",
            "outcome",
        ],
        "properties": {
            "build_id": _string_schema(),
            "additions": {"type": "integer", "minimum": 0},
            "updates": {"type": "integer", "minimum": 0},
            "absence_candidates": {"type": "integer", "minimum": 0},
            "absence_candidate_uris": _string_array_schema(),
            "explicit_deletions": {"type": "integer", "minimum": 0},
            "explicit_deletion_uris": _string_array_schema(),
            "carry_forward": {"type": "integer", "minimum": 0},
            "content_fingerprint": _sha256_schema(),
            "coverage_fingerprint": _sha256_schema(),
            "content_coverage_fingerprint": _sha256_schema(),
            "required_store_ids": _string_array_schema(),
            "required_realm_ids": _string_array_schema(),
            "first_prune_required": {"type": "boolean"},
            "outcome": _prune_outcome_schema(),
        },
    }
    index_metadata = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "urn:unified-context:core:index-metadata:1.0.0",
        "title": "IndexMetadata",
        "type": "object",
        "additionalProperties": False,
        "required": [
            "index_build_id",
            "built_at",
            "core_version",
            "contract_version",
            "storage_schema_version",
            "backend_id",
            "config_fingerprint",
            "policy_fingerprint",
            "source_states",
            "document_count",
            "session_turn_count",
            "redaction_count",
            "identity_map_version",
            "retrieval_legs",
            "reduction_policy_fingerprint",
            "embedder_bindings",
            "build_modes",
            "prune_plan",
            "content_fingerprint",
            "coverage_fingerprint",
            "content_coverage_fingerprint",
            "publishable",
            "degraded",
            "warnings",
            "source_requirements",
            "source_completeness",
            "chunk_count",
            "chunker_version",
            "tokenizer_id",
        ],
        "properties": {
            "index_build_id": _string_schema(),
            "built_at": _timestamp_schema(),
            "core_version": _string_schema(),
            "contract_version": _string_schema(),
            "storage_schema_version": {
                "type": "string",
                "const": STORAGE_SCHEMA_VERSION,
            },
            "backend_id": _id_schema(),
            "config_fingerprint": _sha256_schema(),
            "policy_fingerprint": _sha256_schema(),
            "source_states": {
                "type": "array",
                "items": {"$ref": "urn:unified-context:core:source-state:1.0.0"},
            },
            "document_count": {"type": "integer", "minimum": 0},
            "session_turn_count": {"type": "integer", "minimum": 0},
            "redaction_count": {"type": "integer", "minimum": 0},
            "identity_map_version": _string_schema(),
            "retrieval_legs": retrieval_leg_state,
            "reduction_policy_fingerprint": _nullable(_sha256_schema()),
            "embedder_bindings": {
                "type": "array",
                "items": embedder_binding,
            },
            "build_modes": {
                "type": "object",
                "propertyNames": _id_schema(),
                "additionalProperties": {
                    "type": "string",
                    "enum": ["FULL_SNAPSHOT", "DELTA"],
                },
            },
            "prune_plan": prune_plan,
            "content_fingerprint": _sha256_schema(),
            "coverage_fingerprint": _sha256_schema(),
            "content_coverage_fingerprint": _sha256_schema(),
            "publishable": {"type": "boolean"},
            "degraded": {"type": "boolean"},
            "warnings": _string_array_schema(),
            "source_requirements": {
                "type": "object",
                "propertyNames": _id_schema(),
                "additionalProperties": {"type": "boolean"},
            },
            "source_completeness": {
                "type": "object",
                "propertyNames": _id_schema(),
                "additionalProperties": _completeness_schema(),
            },
            "chunk_count": {"type": "integer", "minimum": 0},
            "chunker_version": _string_schema(),
            "tokenizer_id": _string_schema(),
        },
    }

    connector_descriptor = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "urn:unified-context:core:connector-descriptor:1.0.0",
        "title": "ConnectorDescriptor",
        "type": "object",
        "additionalProperties": False,
        "required": [
            "id",
            "version",
            "source_kinds",
            "document_schema_versions",
            "turn_schema_versions",
            "capabilities",
            "network_access",
            "mutates_sources",
        ],
        "properties": {
            "id": _id_schema(),
            "version": _string_schema(),
            "source_kinds": {
                "type": "array",
                "items": {
                    "type": "string",
                    "pattern": rf"^(?:kb|git|workstream|session|{EXTENSION_KIND_PATTERN[1:-1]})$",
                },
            },
            "document_schema_versions": _string_array_schema(),
            "turn_schema_versions": _string_array_schema(),
            "capabilities": {
                "type": "array",
                "uniqueItems": True,
                "items": _string_schema(),
            },
            "network_access": {"type": "boolean"},
            "mutates_sources": {"type": "boolean"},
        },
    }

    restore_store_check = {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "store_id",
            "realm_id",
            "document_count",
            "chunk_count",
            "integrity_check",
            "read_query_check",
            "verified_at",
        ],
        "properties": {
            "store_id": _string_schema(),
            "realm_id": _string_schema(),
            "document_count": {"type": "integer", "minimum": 0},
            "chunk_count": {"type": "integer", "minimum": 0},
            "integrity_check": {"type": "string", "enum": ["PASS", "FAIL"]},
            "read_query_check": {"type": "string", "enum": ["PASS", "FAIL"]},
            "verified_at": _timestamp_schema(),
        },
    }
    restore_receipt = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "urn:unified-context:core:restore-receipt:1.0.0",
        "title": "RestoreReceipt",
        "type": "object",
        "additionalProperties": False,
        "required": [
            "receipt_id",
            "covered_store_ids",
            "covered_realm_ids",
            "dump_artifact_sha256",
            "source_build_id",
            "restore_target",
            "verified_at",
            "expires_at",
            "document_count",
            "chunk_count",
            "integrity_check_result",
            "read_query_check_result",
            "owner",
            "signature_ref",
            "store_checks",
        ],
        "properties": {
            "receipt_id": _string_schema(),
            "covered_store_ids": {
                "type": "array",
                "minItems": 1,
                "items": _string_schema(),
            },
            "covered_realm_ids": {
                "type": "array",
                "minItems": 1,
                "items": _string_schema(),
            },
            "dump_artifact_sha256": _sha256_schema(),
            "source_build_id": _string_schema(),
            "restore_target": _string_schema(),
            "verified_at": _timestamp_schema(),
            "expires_at": _timestamp_schema(),
            "document_count": {"type": "integer", "minimum": 0},
            "chunk_count": {"type": "integer", "minimum": 0},
            "integrity_check_result": {
                "type": "string",
                "enum": ["PASS", "FAIL"],
            },
            "read_query_check_result": {
                "type": "string",
                "enum": ["PASS", "FAIL"],
            },
            "owner": _string_schema(),
            "signature_ref": _nullable(_string_schema()),
            "store_checks": {
                "type": "array",
                "items": restore_store_check,
            },
        },
    }

    error = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "urn:unified-context:core:error:1.0.0",
        "title": "ErrorEnvelope",
        "type": "object",
        "additionalProperties": False,
        "required": ["error"],
        "properties": {
            "error": {
                "type": "object",
                "additionalProperties": False,
                "required": ["code", "message", "retryable"],
                "properties": {
                    "code": {
                        "type": "string",
                        "enum": [
                            "INVALID_ARGUMENT",
                            "NOT_FOUND",
                            "AMBIGUOUS_DOCUMENT",
                            "AMBIGUOUS_WORKSTREAM",
                            "AMBIGUOUS_SESSION",
                            "AMBIGUOUS_SESSION_SOURCE",
                            "CAPABILITY_DISABLED",
                            "INDEX_UNAVAILABLE",
                            "INDEX_SCHEMA_UNSUPPORTED",
                            "INDEX_CORRUPT",
                            "SOURCE_UNAVAILABLE",
                            "POLICY_VIOLATION",
                            "SECRET_PROVIDER_UNAVAILABLE",
                            "SNAPSHOT_INVALID",
                            "REMOTE_INCOMPATIBLE",
                            "VECTOR_MODEL_MISMATCH",
                            "PRUNE_BLOCKED",
                            "TIMEOUT",
                            "INTERNAL",
                        ],
                    },
                    "message": _string_schema(),
                    "retryable": {"type": "boolean"},
                    "source_instance": _id_schema(),
                    "silo": _id_schema(),
                    "details": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "field": _string_schema(),
                            "reason": _string_schema(),
                        },
                    },
                },
            }
        },
    }

    identity_map = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "urn:unified-context:core:identity-map:1.0.0",
        "title": "IdentityMap",
        "type": "object",
        "additionalProperties": False,
        "required": ["version", "uris", "aliases"],
        "properties": {
            "version": {"type": "string", "const": IDENTITY_MAP_VERSION},
            "uris": {
                "type": "array",
                "uniqueItems": True,
                "items": _string_schema(max_length=MAX_URI_CHARS),
            },
            "aliases": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["alias", "uri"],
                    "properties": {
                        "alias": _string_schema(max_length=MAX_URI_CHARS),
                        "uri": _string_schema(max_length=MAX_URI_CHARS),
                    },
                },
            },
        },
    }

    policy = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "urn:unified-context:core:policy:1.0.0",
        "title": "PolicyConfig",
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "path": _nullable(_string_schema()),
            "expected_sha256": _nullable(_sha256_schema()),
            "builtin": _nullable(_token_schema()),
            "fail_closed": {"type": "boolean"},
            "authority_profile": _nullable(_token_schema()),
            "reduction_profile": _nullable(_token_schema()),
            "retrieval_legs": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "required": _string_array_schema(),
                    "optional": _string_array_schema(),
                },
            },
        },
    }

    return {
        "document.schema.json": document,
        "turn.schema.json": turn,
        "source-state.schema.json": _source_state_schema(),
        "index-metadata.schema.json": index_metadata,
        "connector-descriptor.schema.json": connector_descriptor,
        "restore-receipt.schema.json": restore_receipt,
        "error.schema.json": error,
        "identity-map.schema.json": identity_map,
        "policy.schema.json": policy,
    }


__all__ = [
    "AuthorityAnnotation",
    "COMMIT_PATTERN",
    "Completeness",
    "ConnectorDescriptor",
    "CoreConfig",
    "DOCUMENT_SCHEMA_VERSION",
    "Document",
    "EmbedderBinding",
    "FRESHNESS_STATUSES",
    "Freshness",
    "ID_PATTERN",
    "IDENTITY_MAP_VERSION",
    "Identifier",
    "IndexConfig",
    "IndexMetadata",
    "JsonValue",
    "LimitsConfig",
    "PRUNE_STATUSES",
    "PolicyConfig",
    "PruneOutcome",
    "PrunePlan",
    "ReductionConfig",
    "ReductionDecision",
    "ResolvedRevision",
    "RestoreReceipt",
    "RestoreStoreCheck",
    "RetrievalLegPolicy",
    "RetrievalLegState",
    "RevisionPin",
    "RunCounters",
    "SOURCE_STATUSES",
    "SHA256_PATTERN",
    "STORAGE_SCHEMA_VERSION",
    "SessionConfig",
    "SessionConflict",
    "SessionSourceState",
    "SourceConfig",
    "SourceState",
    "TOKEN_PATTERN",
    "TURN_SCHEMA_VERSION",
    "TelemetryConfig",
    "TransportConfig",
    "Turn",
    "ClientScope",
    "config_fingerprint_payload",
    "LegacyV1ProducerGrant",
    "ProducerGrant",
    "RuntimeConfig",
    "record_schemas",
]
