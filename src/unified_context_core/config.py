"""Strict JSON configuration loading and validation.

The loader is deliberately side-effect free: it never creates directories,
changes modes, invokes Git, resolves environment variables, or contacts a
secret provider.  Paths written in a config file are relative to that file,
not the caller's working directory.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import stat
from typing import Any, Mapping

from ._version import CONFIG_SCHEMA_VERSION
from .errors import BackendNotRegisteredError, ConfigError, CoreError, ErrorCode
from .identity import validate_silo, validate_source_id, validate_source_kind
from .models import (
    ClientScope,
    CoreConfig,
    IndexConfig,
    LegacyV1ProducerGrant,
    LimitsConfig,
    PolicyConfig,
    ProducerGrant,
    ReductionConfig,
    RetrievalLegPolicy,
    RevisionPin,
    RuntimeConfig,
    SessionConfig,
    SourceConfig,
    TelemetryConfig,
    TransportConfig,
)
from .storage.registry import BackendRegistry, load_backend_registry
from .screening import resolve_screening_settings

CONFIG_FILE_MAX_BYTES = 1024 * 1024
POLICY_FILE_MAX_BYTES = 1024 * 1024
RESTORE_RECEIPT_MAX_BYTES = 1024 * 1024

#: Directory source kinds whose bytes can be read from a Git tree at a pin.
GIT_BACKED_DIRECTORY_KINDS = frozenset({"kb", "workstream"})

#: ``kind=git`` options that imply commits/refs beyond the single pinned commit.
GIT_PIN_CONFLICT_OPTIONS = frozenset(
    {
        "all",
        "branches",
        "discovery",
        "discovery_roots",
        "exclude_refs",
        "extra_args",
        "follow",
        "glob",
        "max_commits",
        "paths",
        "refs",
        "remotes",
        "rev_walk",
        "since",
        "tags",
        "until",
    }
)

_TOP_LEVEL_FIELDS = frozenset(
    {
        "config_version",
        "silo",
        "index",
        "sources",
        "policy_scopes",
        "default_policy_ref",
        "limits",
        "sessions",
        "runtime",
        "reduction",
        "telemetry",
        "restore_receipts_dir",
        "restore_receipt_selection",
        "restore_receipt_key_file",
    }
)
_INDEX_FIELDS = frozenset(
    {
        "path",
        "expected_schema_major",
        "busy_timeout_ms",
        "retain_previous",
        "backend",
        "backend_options",
    }
)
_SOURCE_FIELDS = frozenset(
    {
        "id",
        "kind",
        "root",
        "enabled",
        "required",
        "connector",
        "options",
        "policy_ref",
        "revision_pin",
        "expected_refresh_seconds",
    }
)
_REVISION_PIN_FIELDS = frozenset({"vcs", "commit"})
_POLICY_FIELDS = frozenset(
    {
        "path",
        "expected_sha256",
        "builtin",
        "fail_closed",
        "authority_profile",
        "authority_enabled",
        "reduction_profile",
        "retrieval_legs",
    }
)
_RETRIEVAL_LEG_FIELDS = frozenset({"required", "optional"})
_LIMIT_FIELDS = frozenset(
    {
        "default_limit",
        "max_limit",
        "max_query_chars",
        "max_path_chars",
        "max_uri_chars",
        "max_native_id_chars",
        "max_session_id_chars",
        "max_turn_index",
        "max_file_bytes",
        "max_frontmatter_bytes",
        "max_documents_per_source",
        "max_snapshot_bytes",
        "max_snapshot_records",
        "tool_timeout_ms",
    }
)
_SESSION_FIELDS = frozenset(
    {
        "enabled",
        "snapshots_dir",
        "authorized_silos",
        "authorized_producers",
        "legacy_v1_producers",
        "tombstones_path",
        "backup_adapter",
        "backup_adapter_options",
        "retention_days",
        "allow_unqualified_legacy_lookup",
        "legacy_default_silo",
        "allow_unversioned_remote",
        "canonical_producer_order",
    }
)
_GRANT_FIELDS = frozenset({"silo", "source_instance", "producer_id"})
_RUNTIME_FIELDS = frozenset(
    {
        "read_only",
        "allow_source_sync",
        "log_content",
        "expected_refresh_seconds",
        "transport",
    }
)
_TRANSPORT_FIELDS = frozenset(
    {
        "mode",
        "bind_address",
        "named_consumer",
        "authn_ref",
        "client_scopes",
        "allow_wildcard_bind",
        "audit_content",
        "audit_retention_days",
    }
)
_CLIENT_SCOPE_FIELDS = frozenset(
    {"client_id", "source_instances", "tools", "session_silos"}
)
_REDUCTION_FIELDS = frozenset(
    {"enabled", "dry_run", "policy_ref", "max_reason_samples"}
)
_TELEMETRY_FIELDS = frozenset(
    {
        "enabled",
        "path",
        "queue_size",
        "batch_size",
        "flush_seconds",
        "detail_retention_days",
        "evaluation_retention_days",
        "rollup_retention_days",
        "max_detail_bytes",
        "probe_min_chunks",
        "key_file",
    }
)


@dataclass(frozen=True)
class ConfigLoadResult:
    """A validated config plus its content-safe effective report."""

    config: CoreConfig
    effective: Mapping[str, Any]
    backend_id: str
    registry_spec: str

    def to_dict(self) -> dict[str, Any]:
        return dict(self.effective)


@dataclass(frozen=True)
class RestoreReceiptFile:
    """Validated receipt location; the receipt body is parsed by the storage layer."""

    path: Path
    size: int
    sha256: str


def _fail(
    message: str,
    *,
    field_name: str | None = None,
    reason: str = "CONFIG_INVALID",
    code: ErrorCode = ErrorCode.POLICY_VIOLATION,
) -> None:
    raise ConfigError(message, field_name=field_name, reason=reason, code=code)


def _require(condition: bool, message: str, **kwargs: Any) -> None:
    if not condition:
        _fail(message, **kwargs)


def _mapping(value: object, field_name: str) -> Mapping[str, Any]:
    _require(isinstance(value, Mapping), f"{field_name} must be an object",
             field_name=field_name, reason="CONFIG_TYPE")
    return value  # type: ignore[return-value]


def _reject_unknown(
    value: Mapping[str, Any], allowed: frozenset[str], field_name: str
) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        _fail(
            f"{field_name} contains an unknown field",
            field_name=field_name,
            reason="CONFIG_UNKNOWN_FIELD",
        )


def _string(value: object, field_name: str, *, allow_empty: bool = False) -> str:
    _require(isinstance(value, str), f"{field_name} must be a string",
             field_name=field_name, reason="CONFIG_TYPE")
    if not allow_empty:
        _require(bool(value), f"{field_name} must not be empty",
                 field_name=field_name, reason="CONFIG_VALUE")
    return value


def _optional_string(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    return _string(value, field_name)


def _boolean(value: object, field_name: str) -> bool:
    _require(isinstance(value, bool), f"{field_name} must be a boolean",
             field_name=field_name, reason="CONFIG_TYPE")
    return value


def _integer(value: object, field_name: str, *, minimum: int = 0) -> int:
    _require(
        isinstance(value, int) and not isinstance(value, bool),
        f"{field_name} must be an integer",
        field_name=field_name,
        reason="CONFIG_TYPE",
    )
    _require(value >= minimum, f"{field_name} is below its minimum",
             field_name=field_name, reason="CONFIG_VALUE")
    return value


def _number(value: object, field_name: str, *, minimum: float = 0.0) -> float:
    _require(
        isinstance(value, (int, float)) and not isinstance(value, bool),
        f"{field_name} must be a number",
        field_name=field_name,
        reason="CONFIG_TYPE",
    )
    number = float(value)
    _require(
        number == number and number not in (float("inf"), float("-inf")),
        f"{field_name} must be finite",
        field_name=field_name,
        reason="CONFIG_VALUE",
    )
    _require(
        number > minimum,
        f"{field_name} is below its minimum",
        field_name=field_name,
        reason="CONFIG_VALUE",
    )
    return number


def _parse_telemetry(
    raw: object, *, base: Path, roots: tuple[Path, ...], field_name: str
) -> TelemetryConfig:
    if raw is None:
        raw = {}
    data = _mapping(raw, field_name)
    _reject_unknown(data, _TELEMETRY_FIELDS, field_name)
    enabled = _boolean(data.get("enabled", False), f"{field_name}.enabled")
    path = None
    if data.get("path") is not None:
        path = _resolve_output_path(data["path"], base, f"{field_name}.path")
        _ensure_outside_roots(path, roots, f"{field_name}.path")
    if enabled and path is None:
        _fail(
            "telemetry.path is required when telemetry is enabled",
            field_name=f"{field_name}.path",
            reason="CONFIG_VALUE",
        )
    key_file = None
    raw_key_file = data.get("key_file")
    if raw_key_file is not None:
        key_text = _string(raw_key_file, f"{field_name}.key_file")
        if key_text.startswith("env:"):
            import re

            if re.fullmatch(r"env:[A-Za-z_][A-Za-z0-9_]*", key_text) is None:
                _fail(
                    "telemetry.key_file env reference must be env:NAME",
                    field_name=f"{field_name}.key_file",
                    reason="CONFIG_VALUE",
                )
            key_file = key_text
        else:
            key_file = _resolve_output_path(
                key_text, base, f"{field_name}.key_file"
            )
            _ensure_outside_roots(key_file, roots, f"{field_name}.key_file")
    queue_size = _integer(
        data.get("queue_size", 2048), f"{field_name}.queue_size", minimum=1
    )
    _require(
        queue_size <= 1_000_000,
        "telemetry.queue_size must be <= 1000000",
        field_name=f"{field_name}.queue_size",
        reason="CONFIG_VALUE",
    )
    batch_size = _integer(
        data.get("batch_size", 100), f"{field_name}.batch_size", minimum=1
    )
    _require(
        batch_size <= 10_000,
        "telemetry.batch_size must be <= 10000",
        field_name=f"{field_name}.batch_size",
        reason="CONFIG_VALUE",
    )
    flush_seconds = _number(
        data.get("flush_seconds", 2.0), f"{field_name}.flush_seconds", minimum=0.0
    )
    _require(
        flush_seconds <= 3600.0,
        "telemetry.flush_seconds must be <= 3600",
        field_name=f"{field_name}.flush_seconds",
        reason="CONFIG_VALUE",
    )
    probe_min_chunks = None
    if data.get("probe_min_chunks") is not None:
        probe_min_chunks = _integer(
            data["probe_min_chunks"], f"{field_name}.probe_min_chunks", minimum=1
        )
    return TelemetryConfig(
        enabled=enabled,
        path=path,
        queue_size=queue_size,
        batch_size=batch_size,
        flush_seconds=flush_seconds,
        detail_retention_days=_integer(
            data.get("detail_retention_days", 30),
            f"{field_name}.detail_retention_days",
            minimum=1,
        ),
        evaluation_retention_days=_integer(
            data.get("evaluation_retention_days", 730),
            f"{field_name}.evaluation_retention_days",
            minimum=1,
        ),
        rollup_retention_days=_integer(
            data.get("rollup_retention_days", 365),
            f"{field_name}.rollup_retention_days",
            minimum=1,
        ),
        max_detail_bytes=_integer(
            data.get("max_detail_bytes", 512 * 1024 * 1024),
            f"{field_name}.max_detail_bytes",
            minimum=1,
        ),
        probe_min_chunks=probe_min_chunks,
        key_file=key_file,
    )


def _string_tuple(value: object, field_name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    _require(isinstance(value, (list, tuple)), f"{field_name} must be an array",
             field_name=field_name, reason="CONFIG_TYPE")
    return tuple(_string(item, f"{field_name}[]") for item in value)


def _object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            _fail(
                "JSON object contains a duplicate key",
                field_name=key,
                reason="DUPLICATE_JSON_KEY",
            )
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    _fail(
        "JSON contains a non-finite number",
        field_name=value,
        reason="CONFIG_NON_FINITE_NUMBER",
    )


def _secure_regular_file(
    path: Path,
    *,
    field_name: str,
    max_bytes: int,
    trusted_uids: frozenset[int] = frozenset(),
) -> os.stat_result:
    """Validate a local input file without following a final symlink."""

    try:
        info = path.lstat()
    except OSError:
        _fail(
            f"{field_name} is not accessible",
            field_name=field_name,
            reason="CONFIG_FILE_UNAVAILABLE",
        )
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        _fail(
            f"{field_name} must be a regular non-symlink file",
            field_name=field_name,
            reason="CONFIG_FILE_UNSAFE",
        )
    if os.name == "posix":
        allowed_uids = {os.getuid(), 0, *trusted_uids}
        if info.st_uid not in allowed_uids:
            _fail(
                f"{field_name} has an untrusted owner",
                field_name=field_name,
                reason="CONFIG_FILE_UNSAFE",
            )
        if info.st_mode & 0o022:
            _fail(
                f"{field_name} must not be group/world writable",
                field_name=field_name,
                reason="CONFIG_FILE_UNSAFE",
            )
    elif os.name != "posix":
        _fail(
            "secure config/receipt modes are unsupported on this platform",
            field_name=field_name,
            reason="UNSUPPORTED_PLATFORM",
        )
    if info.st_size > max_bytes:
        _fail(
            f"{field_name} exceeds its size limit",
            field_name=field_name,
            reason="CONFIG_FILE_TOO_LARGE",
        )
    return info


def _read_json(path: Path, *, field_name: str, max_bytes: int) -> Any:
    _secure_regular_file(path, field_name=field_name, max_bytes=max_bytes)
    try:
        raw = path.read_bytes()
    except OSError:
        _fail(
            f"{field_name} could not be read",
            field_name=field_name,
            reason="CONFIG_FILE_UNAVAILABLE",
        )
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_object_pairs,
            parse_constant=_reject_json_constant,
        )
    except ConfigError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError):
        _fail(
            f"{field_name} is not valid UTF-8 JSON",
            field_name=field_name,
            reason="CONFIG_JSON_INVALID",
        )


def _resolve_input_path(raw: object, base: Path, field_name: str) -> Path:
    text = _string(raw, field_name)
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = base / candidate
    try:
        return candidate.resolve(strict=True)
    except OSError:
        _fail(
            f"{field_name} does not resolve",
            field_name=field_name,
            reason="CONFIG_PATH_INVALID",
        )


def _resolve_output_path(raw: object, base: Path, field_name: str) -> Path:
    text = _string(raw, field_name)
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = base / candidate
    try:
        return candidate.resolve(strict=False)
    except OSError:
        _fail(
            f"{field_name} could not be canonicalized",
            field_name=field_name,
            reason="CONFIG_PATH_INVALID",
        )


def _inside(path: Path, root: Path) -> bool:
    try:
        return path.is_relative_to(root)
    except ValueError:
        return False


def _ensure_outside_roots(
    path: Path, roots: tuple[Path, ...], field_name: str
) -> None:
    for root in roots:
        if _inside(path, root):
            _fail(
                f"{field_name} must be outside source roots",
                field_name=field_name,
                reason="CONFIG_PATH_INSIDE_SOURCE",
            )


def _parse_policy(
    raw: object,
    *,
    base: Path,
    field_name: str,
    roots: tuple[Path, ...],
) -> PolicyConfig:
    data = _mapping(raw, field_name)
    _reject_unknown(data, _POLICY_FIELDS, field_name)
    path_value = data.get("path")
    path = None
    if path_value is not None:
        path = _resolve_input_path(path_value, base, f"{field_name}.path")
        _secure_regular_file(
            path,
            field_name=f"{field_name}.path",
            max_bytes=POLICY_FILE_MAX_BYTES,
        )
    expected_sha256 = data.get("expected_sha256")
    if expected_sha256 is not None:
        expected_sha256 = _string(
            expected_sha256, f"{field_name}.expected_sha256"
        )
        if path is None:
            _fail(
                "policy.expected_sha256 requires policy.path",
                field_name=f"{field_name}.expected_sha256",
                reason="POLICY_HASH_UNRESOLVED",
            )
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != expected_sha256:
            _fail(
                "policy file digest does not match expected_sha256",
                field_name=f"{field_name}.expected_sha256",
                reason="POLICY_HASH_MISMATCH",
            )
    legs_raw = data.get("retrieval_legs", {})
    legs_data = _mapping(legs_raw, f"{field_name}.retrieval_legs")
    _reject_unknown(
        legs_data, _RETRIEVAL_LEG_FIELDS, f"{field_name}.retrieval_legs"
    )
    legs = RetrievalLegPolicy(
        required=_string_tuple(
            legs_data.get("required", ("lexical",)),
            f"{field_name}.retrieval_legs.required",
        ),
        optional=_string_tuple(
            legs_data.get("optional", ()),
            f"{field_name}.retrieval_legs.optional",
        ),
    )
    return PolicyConfig(
        path=path,
        expected_sha256=expected_sha256,
        builtin=data.get("builtin", "generic-v1"),
        fail_closed=data.get("fail_closed", True),
        authority_profile=data.get("authority_profile"),
        authority_enabled=_boolean(
            data.get("authority_enabled", False),
            f"{field_name}.authority_enabled",
        ),
        reduction_profile=data.get("reduction_profile"),
        retrieval_legs=legs,
    )


def _parse_revision_pin(
    raw: object, *, source_kind: str, source_options: Mapping[str, Any], field_name: str
) -> RevisionPin | None:
    if raw is None:
        return None
    data = _mapping(raw, field_name)
    _reject_unknown(data, _REVISION_PIN_FIELDS, field_name)
    vcs = data.get("vcs", "git")
    commit = data.get("commit")
    if vcs != "git":
        _fail(
            "revision_pin.vcs must be git",
            field_name=f"{field_name}.vcs",
            reason="REVISION_PIN_INVALID",
        )
    if source_kind == "git":
        conflicts = sorted(set(source_options) & GIT_PIN_CONFLICT_OPTIONS)
        if conflicts:
            _fail(
                "kind=git revision pin conflicts with discovery/ref options",
                field_name=f"{field_name}.commit",
                reason="REVISION_PIN_INVALID",
            )
    elif source_kind not in GIT_BACKED_DIRECTORY_KINDS:
        _fail(
            "revision_pin is only valid for Git-backed directory kinds or kind=git",
            field_name=field_name,
            reason="REVISION_PIN_INVALID",
        )
    if not isinstance(commit, str) or not commit:
        _fail(
            "revision_pin.commit is required",
            field_name=f"{field_name}.commit",
            reason="REVISION_PIN_INVALID",
        )
    import re

    if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        _fail(
            "revision_pin.commit must be a full 40-character lowercase hex commit",
            field_name=f"{field_name}.commit",
            reason="REVISION_PIN_INVALID",
        )
    return RevisionPin(vcs="git", commit=commit)


def _parse_source(
    raw: object, *, base: Path, field_name: str
) -> tuple[SourceConfig, Path | None]:
    data = _mapping(raw, field_name)
    _reject_unknown(data, _SOURCE_FIELDS, field_name)
    source_id = _string(data.get("id"), f"{field_name}.id")
    kind = _string(data.get("kind"), f"{field_name}.kind")
    validate_source_id(source_id, field_name=f"{field_name}.id")
    validate_source_kind(kind, field_name=f"{field_name}.kind")

    root = None
    root_value = data.get("root")
    if root_value is not None:
        root = _resolve_input_path(root_value, base, f"{field_name}.root")
        if not root.is_dir():
            _fail(
                "source.root must be a directory",
                field_name=f"{field_name}.root",
                reason="CONFIG_ROOT_INVALID",
            )
    options_raw = data.get("options", {})
    options = _mapping(options_raw, f"{field_name}.options")
    # Options must remain JSON values; reject non-finite numbers early.
    json.dumps(options, allow_nan=False)
    if "reduction_policy" in options:
        policy_field = f"{field_name}.options.reduction_policy"
        connector_name = data.get("connector")
        if isinstance(connector_name, str) and connector_name.startswith("firstparty."):
            _fail(
                "source.options.reduction_policy is not supported by first-party adapters",
                field_name=policy_field,
                reason="SOURCE_OPTION_UNSUPPORTED",
            )
        policy_value = options["reduction_policy"]
        if not isinstance(policy_value, str) or not policy_value.strip():
            _fail(
                f"{policy_field} must be a non-empty path",
                field_name=policy_field,
                reason="REDUCTION_POLICY_INVALID",
            )
        options = dict(options)
        options["reduction_policy"] = str(
            _resolve_input_path(policy_value, base, policy_field)
        )
    try:
        resolve_screening_settings(options, field_name=f"{field_name}.options")
    except ConfigError:
        raise
    except CoreError as exc:
        details = exc.payload.details
        _fail(
            "source screening options are invalid",
            field_name=details.field or f"{field_name}.options",
            reason=exc.reason or "SCREENING_CONFIG_INVALID",
        )

    policy_ref = data.get("policy_ref")
    if policy_ref is not None:
        policy_ref = _string(policy_ref, f"{field_name}.policy_ref")
        validate_source_id(policy_ref, field_name=f"{field_name}.policy_ref")

    expected_refresh = data.get("expected_refresh_seconds")
    if expected_refresh is not None:
        expected_refresh = _integer(
            expected_refresh,
            f"{field_name}.expected_refresh_seconds",
            minimum=1,
        )

    revision_pin = _parse_revision_pin(
        data.get("revision_pin"),
        source_kind=kind,
        source_options=options,
        field_name=f"{field_name}.revision_pin",
    )
    connector = _string(
        data.get("connector", "builtin"), f"{field_name}.connector"
    )
    if connector != "builtin":
        from .connectors.registry import default_connector_registry

        if connector not in default_connector_registry().ids():
            _fail(
                "source.connector is not a registered connector",
                field_name=f"{field_name}.connector",
                reason="CONNECTOR_NOT_REGISTERED",
            )
    return (
        SourceConfig(
            id=source_id,
            kind=kind,
            root=root,
            enabled=data.get("enabled", True),
            required=data.get("required", True),
            connector=connector,
            options=options,
            policy_ref=policy_ref,
            revision_pin=revision_pin,
            expected_refresh_seconds=expected_refresh,
        ),
        root,
    )


def _parse_transport(raw: object, *, field_name: str) -> TransportConfig:
    if raw is None:
        raw = {}
    data = _mapping(raw, field_name)
    _reject_unknown(data, _TRANSPORT_FIELDS, field_name)
    scopes: list[ClientScope] = []
    scopes_raw = data.get("client_scopes", ())
    _require(
        isinstance(scopes_raw, (list, tuple)),
        "transport.client_scopes must be an array",
        field_name=f"{field_name}.client_scopes",
        reason="CONFIG_TYPE",
    )
    for index, scope_raw in enumerate(scopes_raw):
        scope_field = f"{field_name}.client_scopes[{index}]"
        scope_data = _mapping(scope_raw, scope_field)
        _reject_unknown(scope_data, _CLIENT_SCOPE_FIELDS, scope_field)
        scopes.append(
            ClientScope(
                client_id=_string(
                    scope_data.get("client_id"), f"{scope_field}.client_id"
                ),
                source_instances=_string_tuple(
                    scope_data.get("source_instances", ()),
                    f"{scope_field}.source_instances",
                ),
                tools=_string_tuple(
                    scope_data.get("tools", ()),
                    f"{scope_field}.tools",
                ),
                session_silos=_string_tuple(
                    scope_data.get("session_silos", ()),
                    f"{scope_field}.session_silos",
                ),
            )
        )
    transport = TransportConfig(
        mode=_string(data.get("mode", "stdio"), f"{field_name}.mode"),
        bind_address=_optional_string(
            data.get("bind_address"), f"{field_name}.bind_address"
        ),
        named_consumer=_optional_string(
            data.get("named_consumer"), f"{field_name}.named_consumer"
        ),
        authn_ref=_optional_string(
            data.get("authn_ref"), f"{field_name}.authn_ref"
        ),
        client_scopes=tuple(scopes),
        allow_wildcard_bind=_boolean(
            data.get("allow_wildcard_bind", False),
            f"{field_name}.allow_wildcard_bind",
        ),
        audit_content=_boolean(
            data.get("audit_content", False), f"{field_name}.audit_content"
        ),
        audit_retention_days=(
            _integer(
                data["audit_retention_days"],
                f"{field_name}.audit_retention_days",
                minimum=1,
            )
            if data.get("audit_retention_days") is not None
            else None
        ),
    )
    validate_transport_matrix(transport, field_name=field_name)
    return transport


def validate_transport_matrix(
    transport: TransportConfig, *, field_name: str = "transport"
) -> None:
    """Enforce the §6.1 cross-field matrix without creating a socket."""

    reason = "TRANSPORT_CROSS_FIELD_INVALID"
    mode = transport.mode
    bind = transport.bind_address

    def reject(message: str) -> None:
        _fail(message, field_name=field_name, reason=reason)

    if bind is not None and not isinstance(bind, str):
        reject("bind address must be a string")
    if transport.named_consumer is not None and not isinstance(
        transport.named_consumer, str
    ):
        reject("named consumer must be a string")
    if transport.authn_ref is not None and not isinstance(transport.authn_ref, str):
        reject("authentication reference must be a string")

    if mode == "stdio":
        if bind is not None:
            reject("stdio transport must not configure a bind address")
        if transport.allow_wildcard_bind:
            reject("stdio transport cannot allow a wildcard bind")
    elif mode == "loopback":
        if bind is None:
            # The documented default loopback bind; no listener is opened here.
            bind = "127.0.0.1"
        if bind not in {"127.0.0.1", "::1"}:
            reject("loopback transport requires 127.0.0.1 or ::1")
        if transport.allow_wildcard_bind:
            reject("loopback transport cannot allow a wildcard bind")
    elif mode == "non-loopback":
        if bind is None:
            reject("non-loopback transport requires an explicit bind address")
        if not transport.named_consumer:
            reject("non-loopback transport requires a named consumer")
        if not transport.authn_ref:
            reject("non-loopback transport requires an authn reference")
        if not transport.client_scopes:
            reject("non-loopback transport requires at least one client scope")
        try:
            address = ipaddress.ip_address(bind)
        except ValueError:
            reject("non-loopback transport requires an IP bind address")
        if address.is_loopback:
            reject("non-loopback transport cannot use a loopback bind")
        if address.is_unspecified and not transport.allow_wildcard_bind:
            reject("wildcard bind requires allow_wildcard_bind=true")
    else:  # pragma: no cover - TransportConfig rejects this first
        reject("unknown transport mode")

    if transport.audit_content and transport.audit_retention_days is None:
        reject("audit_content requires audit_retention_days")


def _parse_sessions(
    raw: object, *, base: Path, roots: tuple[Path, ...], field_name: str
) -> SessionConfig:
    if raw is None:
        raw = {}
    data = _mapping(raw, field_name)
    _reject_unknown(data, _SESSION_FIELDS, field_name)

    snapshots_dir = None
    if data.get("snapshots_dir") is not None:
        snapshots_dir = _resolve_output_path(
            data["snapshots_dir"], base, f"{field_name}.snapshots_dir"
        )
        _ensure_outside_roots(
            snapshots_dir, roots, f"{field_name}.snapshots_dir"
        )
    tombstones_path = None
    if data.get("tombstones_path") is not None:
        tombstones_path = _resolve_output_path(
            data["tombstones_path"], base, f"{field_name}.tombstones_path"
        )
        _ensure_outside_roots(
            tombstones_path, roots, f"{field_name}.tombstones_path"
        )

    producers: list[ProducerGrant] = []
    producers_raw = data.get("authorized_producers", ())
    _require(
        isinstance(producers_raw, (list, tuple)),
        "sessions.authorized_producers must be an array",
        field_name=f"{field_name}.authorized_producers",
        reason="CONFIG_TYPE",
    )
    for index, grant_raw in enumerate(producers_raw):
        grant_field = f"{field_name}.authorized_producers[{index}]"
        grant = _mapping(grant_raw, grant_field)
        _reject_unknown(grant, _GRANT_FIELDS, grant_field)
        producers.append(
            ProducerGrant(
                silo=_string(grant.get("silo"), f"{grant_field}.silo"),
                source_instance=_string(
                    grant.get("source_instance"),
                    f"{grant_field}.source_instance",
                ),
                producer_id=_string(
                    grant.get("producer_id"), f"{grant_field}.producer_id"
                ),
            )
        )
    legacy: list[LegacyV1ProducerGrant] = []
    legacy_raw = data.get("legacy_v1_producers", ())
    _require(
        isinstance(legacy_raw, (list, tuple)),
        "sessions.legacy_v1_producers must be an array",
        field_name=f"{field_name}.legacy_v1_producers",
        reason="CONFIG_TYPE",
    )
    for index, grant_raw in enumerate(legacy_raw):
        grant_field = f"{field_name}.legacy_v1_producers[{index}]"
        grant = _mapping(grant_raw, grant_field)
        _reject_unknown(grant, _GRANT_FIELDS, grant_field)
        legacy.append(
            LegacyV1ProducerGrant(
                silo=_string(grant.get("silo"), f"{grant_field}.silo"),
                source_instance=_string(
                    grant.get("source_instance"),
                    f"{grant_field}.source_instance",
                ),
                producer_id=_string(
                    grant.get("producer_id"), f"{grant_field}.producer_id"
                ),
            )
        )

    backup_options_raw = _mapping(
        data.get("backup_adapter_options", {}),
        f"{field_name}.backup_adapter_options",
    )
    if data.get("backup_adapter") is None and backup_options_raw:
        _fail(
            "sessions.backup_adapter_options requires sessions.backup_adapter",
            field_name=f"{field_name}.backup_adapter_options",
            reason="CONFIG_VALUE",
        )
    backup_options: dict[str, object] = dict(backup_options_raw)
    if backup_options:
        unknown_options = set(backup_options) - {"root"}
        if unknown_options:
            _fail(
                "sessions.backup_adapter_options contains unsupported options",
                field_name=f"{field_name}.backup_adapter_options",
                reason="CONFIG_VALUE",
            )
        if "root" in backup_options:
            root_value = backup_options["root"]
            if not isinstance(root_value, str) or not root_value:
                _fail(
                    "sessions.backup_adapter_options.root must be a path",
                    field_name=f"{field_name}.backup_adapter_options.root",
                    reason="CONFIG_TYPE",
                )
            resolved_root = _resolve_output_path(
                root_value,
                base,
                f"{field_name}.backup_adapter_options.root",
            )
            _ensure_outside_roots(
                resolved_root,
                roots,
                f"{field_name}.backup_adapter_options.root",
            )
            backup_options["root"] = str(resolved_root)

    return SessionConfig(
        enabled=data.get("enabled", False),
        snapshots_dir=snapshots_dir,
        authorized_silos=_string_tuple(
            data.get("authorized_silos", ()),
            f"{field_name}.authorized_silos",
        ),
        authorized_producers=tuple(producers),
        legacy_v1_producers=tuple(legacy),
        tombstones_path=tombstones_path,
        backup_adapter=data.get("backup_adapter"),
        backup_adapter_options=backup_options,
        retention_days=data.get("retention_days"),
        allow_unqualified_legacy_lookup=data.get(
            "allow_unqualified_legacy_lookup", False
        ),
        legacy_default_silo=_optional_string(
            data.get("legacy_default_silo"),
            f"{field_name}.legacy_default_silo",
        ),
        allow_unversioned_remote=data.get("allow_unversioned_remote", False),
        canonical_producer_order=_string_tuple(
            data.get("canonical_producer_order", ()),
            f"{field_name}.canonical_producer_order",
        ),
    )


def _effective_report(
    config: CoreConfig,
    *,
    backend_id: str,
    registry_spec: str,
) -> dict[str, Any]:
    report = config.to_dict()
    default_ref = config.default_policy_ref
    report["policy"] = config.policy_scopes[default_ref].to_dict()
    report["backend_registry"] = registry_spec
    report["index"]["backend"] = backend_id
    resolved_sources = []
    for source in config.sources:
        source_dict = source.to_dict()
        source_dict["policy_ref"] = source.policy_ref or default_ref
        source_dict["policy_ref_source"] = (
            "explicit" if source.policy_ref is not None else "default"
        )
        resolved_sources.append(source_dict)
    report["sources"] = resolved_sources
    report["reduction"]["policy_ref"] = (
        config.reduction.policy_ref or default_ref
    )
    report["reduction"]["policy_ref_source"] = (
        "explicit" if config.reduction.policy_ref is not None else "default"
    )
    report["ok"] = True
    return report


def load_config(
    path: str | os.PathLike[str],
    *,
    backend_registry: BackendRegistry | None = None,
    registry_spec: str = "builtin:sqlite",
    trusted_uids: frozenset[int] = frozenset(),
) -> ConfigLoadResult:
    """Load and validate a config file.

    ``path`` is read once as a regular non-symlink file.  No directory, Git
    command, environment expansion, or secret provider is touched.
    """

    raw_path = Path(path)
    try:
        resolved = raw_path.resolve(strict=True)
    except OSError:
        _fail(
            "config file does not exist",
            field_name="config",
            reason="CONFIG_FILE_UNAVAILABLE",
        )
    if raw_path.is_symlink():
        # A symlinked config path is never a valid secure input.
        _fail(
            "config path must not be a symlink",
            field_name="config",
            reason="CONFIG_FILE_UNSAFE",
        )
    data = _read_json(
        resolved, field_name="config", max_bytes = CONFIG_FILE_MAX_BYTES
    )
    root = _mapping(data, "config")
    _reject_unknown(root, _TOP_LEVEL_FIELDS, "config")

    config_version = _string(root.get("config_version"), "config_version")
    if config_version != CONFIG_SCHEMA_VERSION:
        _fail(
            "config_version must be 1.0.0",
            field_name="config_version",
            reason="CONFIG_VERSION_UNSUPPORTED",
        )
    silo = _string(root.get("silo"), "silo")
    validate_silo(silo, field_name="silo")

    index_raw = _mapping(root.get("index"), "index")
    _reject_unknown(index_raw, _INDEX_FIELDS, "index")
    index_path = _resolve_output_path(
        index_raw.get("path"), resolved.parent, "index.path"
    )
    backend_id = _string(index_raw.get("backend", "sqlite"), "index.backend")
    index = IndexConfig(
        path=index_path,
        expected_schema_major=index_raw.get("expected_schema_major", 3),
        busy_timeout_ms=index_raw.get("busy_timeout_ms", 5_000),
        retain_previous=index_raw.get("retain_previous", 1),
        backend=backend_id,
        backend_options=_mapping(
            index_raw.get("backend_options", {}), "index.backend_options"
        ),
    )

    sources_raw = root.get("sources")
    _require(
        isinstance(sources_raw, list) and bool(sources_raw),
        "sources must be a non-empty array",
        field_name="sources",
        reason="CONFIG_VALUE",
    )
    sources: list[SourceConfig] = []
    source_roots: list[Path] = []
    for position, source_raw in enumerate(sources_raw):
        source, source_root = _parse_source(
            source_raw, base=resolved.parent, field_name=f"sources[{position}]"
        )
        sources.append(source)
        if source_root is not None:
            source_roots.append(source_root)
    roots = tuple(source_roots)
    _ensure_outside_roots(index_path, roots, "index.path")

    policy_scopes_raw = _mapping(root.get("policy_scopes"), "policy_scopes")
    if not policy_scopes_raw:
        _fail(
            "policy_scopes must be a non-empty object",
            field_name="policy_scopes",
            reason="POLICY_SCOPE_INVALID",
        )
    policy_scopes: dict[str, PolicyConfig] = {}
    for scope_id, policy_raw in policy_scopes_raw.items():
        validate_source_id(scope_id, field_name="policy_scopes")
        policy_scopes[scope_id] = _parse_policy(
            policy_raw,
            base=resolved.parent,
            field_name=f"policy_scopes.{scope_id}",
            roots=roots,
        )
    default_policy_ref = _string(
        root.get("default_policy_ref"), "default_policy_ref"
    )
    validate_source_id(default_policy_ref, field_name="default_policy_ref")
    if default_policy_ref not in policy_scopes:
        _fail(
            "default_policy_ref does not name a configured policy scope",
            field_name="default_policy_ref",
            reason="POLICY_REF_UNRESOLVED",
        )
    for source in sources:
        if source.policy_ref is not None and source.policy_ref not in policy_scopes:
            _fail(
                "source policy_ref does not name a configured policy scope",
                field_name="sources.policy_ref",
                reason="POLICY_REF_UNRESOLVED",
            )

    limits_raw = _mapping(root.get("limits", {}), "limits")
    _reject_unknown(limits_raw, _LIMIT_FIELDS, "limits")
    limits = LimitsConfig(**dict(limits_raw))

    sessions = _parse_sessions(
        root.get("sessions"), base=resolved.parent, roots=roots, field_name="sessions"
    )

    runtime_raw = _mapping(root.get("runtime", {}), "runtime")
    _reject_unknown(runtime_raw, _RUNTIME_FIELDS, "runtime")
    transport = _parse_transport(
        runtime_raw.get("transport"), field_name="runtime.transport"
    )
    runtime = RuntimeConfig(
        read_only=runtime_raw.get("read_only", True),
        allow_source_sync=runtime_raw.get("allow_source_sync", False),
        log_content=runtime_raw.get("log_content", False),
        expected_refresh_seconds=runtime_raw.get("expected_refresh_seconds"),
        transport=transport,
    )

    reduction_raw = _mapping(root.get("reduction", {}), "reduction")
    _reject_unknown(reduction_raw, _REDUCTION_FIELDS, "reduction")
    reduction_ref = reduction_raw.get("policy_ref")
    if reduction_ref is not None:
        reduction_ref = _string(reduction_ref, "reduction.policy_ref")
        validate_source_id(reduction_ref, field_name="reduction.policy_ref")
        if reduction_ref not in policy_scopes:
            _fail(
                "reduction policy_ref does not name a configured policy scope",
                field_name="reduction.policy_ref",
                reason="POLICY_REF_UNRESOLVED",
            )
    reduction = ReductionConfig(
        enabled=reduction_raw.get("enabled", False),
        dry_run=reduction_raw.get("dry_run", True),
        policy_ref=reduction_ref,
        max_reason_samples=reduction_raw.get("max_reason_samples", 0),
    )

    telemetry = _parse_telemetry(
        root.get("telemetry"),
        base=resolved.parent,
        roots=roots,
        field_name="telemetry",
    )

    restore_receipts_dir = None
    if root.get("restore_receipts_dir") is not None:
        restore_receipts_dir = _resolve_output_path(
            root["restore_receipts_dir"],
            resolved.parent,
            "restore_receipts_dir",
        )
        _ensure_outside_roots(
            restore_receipts_dir, roots, "restore_receipts_dir"
        )
        if restore_receipts_dir.exists() or restore_receipts_dir.is_symlink():
            validate_restore_receipts_directory(
                restore_receipts_dir, source_roots=roots
            )

    restore_receipt_selection = _string(
        root.get("restore_receipt_selection", "explicit"),
        "restore_receipt_selection",
    )
    if restore_receipt_selection not in {"explicit", "latest_valid"}:
        _fail(
            "restore_receipt_selection must be explicit or latest_valid",
            field_name="restore_receipt_selection",
            reason="CONFIG_VALUE",
        )
    restore_receipt_key_file = None
    if root.get("restore_receipt_key_file") is not None:
        restore_receipt_key_file = _resolve_input_path(
            root["restore_receipt_key_file"],
            resolved.parent,
            "restore_receipt_key_file",
        )
        _secure_regular_file(
            restore_receipt_key_file,
            field_name="restore_receipt_key_file",
            max_bytes=4096,
        )
        if os.name == "posix" and restore_receipt_key_file.stat().st_mode & 0o077:
            _fail(
                "restore_receipt_key_file permissions must be 0600/0400",
                field_name="restore_receipt_key_file",
                reason="RESTORE_RECEIPT_KEY_UNSAFE",
            )
        if restore_receipts_dir is None:
            _fail(
                "restore_receipt_key_file requires restore_receipts_dir",
                field_name="restore_receipt_key_file",
                reason="CONFIG_VALUE",
            )

    config = CoreConfig(
        config_version=config_version,
        silo=silo,
        index=index,
        sources=tuple(sources),
        policy_scopes=policy_scopes,
        default_policy_ref=default_policy_ref,
        limits=limits,
        sessions=sessions,
        runtime=runtime,
        reduction=reduction,
        telemetry=telemetry,
        restore_receipts_dir=restore_receipts_dir,
        restore_receipt_selection=restore_receipt_selection,
        restore_receipt_key_file=restore_receipt_key_file,
    )

    registry = backend_registry or load_backend_registry(registry_spec)
    try:
        registry.resolve(config.index.backend)
    except BackendNotRegisteredError:
        raise
    except Exception:
        _fail(
            "index.backend could not be resolved",
            field_name="index.backend",
            reason="BACKEND_NOT_REGISTERED",
        )

    effective = _effective_report(
        config, backend_id=config.index.backend, registry_spec=registry_spec
    )
    return ConfigLoadResult(
        config=config,
        effective=effective,
        backend_id=config.index.backend,
        registry_spec=registry_spec,
    )


def validate_restore_receipt_file(
    path: str | os.PathLike[str],
    *,
    restore_receipts_dir: str | os.PathLike[str],
    max_bytes: int = RESTORE_RECEIPT_MAX_BYTES,
    trusted_uids: frozenset[int] = frozenset(),
) -> RestoreReceiptFile:
    """Validate a receipt path without reading or trusting its contents.

    The file must resolve beneath the configured private directory, be a
    regular non-symlink owned by the current/trusted UID, and not be
    group/world writable.  Callers must still validate the receipt schema,
    authenticity, freshness, and coverage.
    """

    directory = Path(restore_receipts_dir)
    try:
        directory = directory.resolve(strict=True)
    except OSError:
        _fail(
            "restore_receipts_dir is unavailable",
            field_name="restore_receipts_dir",
            reason="RESTORE_RECEIPT_DIR_UNAVAILABLE",
        )
    if not directory.is_dir():
        _fail(
            "restore_receipts_dir must be a directory",
            field_name="restore_receipts_dir",
            reason="RESTORE_RECEIPT_DIR_UNAVAILABLE",
        )
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = directory / candidate
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        _fail(
            "restore receipt is unavailable",
            field_name="restore_receipt",
            reason="RESTORE_RECEIPT_UNAVAILABLE",
        )
    if not _inside(resolved, directory):
        _fail(
            "restore receipt must resolve beneath restore_receipts_dir",
            field_name="restore_receipt",
            reason="RESTORE_RECEIPT_OUTSIDE_PRIVATE_DIR",
        )
    info = _secure_regular_file(
        candidate,
        field_name="restore_receipt",
        max_bytes=max_bytes,
        trusted_uids=trusted_uids,
    )
    digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
    return RestoreReceiptFile(path=resolved, size=info.st_size, sha256=digest)


def validate_restore_receipts_directory(
    path: str | os.PathLike[str],
    *,
    source_roots: tuple[str | os.PathLike[str], ...] = (),
    trusted_uids: frozenset[int] = frozenset(),
) -> Path:
    """Validate the configured private restore-receipt directory."""

    directory = Path(path)
    try:
        resolved = directory.resolve(strict=True)
    except OSError:
        _fail(
            "restore_receipts_dir is unavailable",
            field_name="restore_receipts_dir",
            reason="RESTORE_RECEIPT_DIR_UNAVAILABLE",
        )
    if not resolved.is_dir():
        _fail(
            "restore_receipts_dir must be a directory",
            field_name="restore_receipts_dir",
            reason="RESTORE_RECEIPT_DIR_UNAVAILABLE",
        )
    roots_list = []
    for item in source_roots:
        try:
            roots_list.append(Path(item).resolve(strict=True))
        except OSError:
            _fail(
                "source root does not resolve",
                field_name="source_roots",
                reason="CONFIG_ROOT_INVALID",
            )
    roots = tuple(roots_list)
    _ensure_outside_roots(resolved, roots, "restore_receipts_dir")
    if os.name == "posix":
        info = resolved.stat()
        if info.st_uid not in {os.getuid(), 0, *trusted_uids}:
            _fail(
                "restore_receipts_dir has an untrusted owner",
                field_name="restore_receipts_dir",
                reason="RESTORE_RECEIPT_DIR_UNSAFE",
            )
        if info.st_mode & 0o022:
            _fail(
                "restore_receipts_dir must not be group/world writable",
                field_name="restore_receipts_dir",
                reason="RESTORE_RECEIPT_DIR_UNSAFE",
            )
    else:
        _fail(
            "secure restore receipt modes are unsupported on this platform",
            field_name="restore_receipts_dir",
            reason="UNSUPPORTED_PLATFORM",
        )
    return resolved


def config_json_schema() -> dict[str, Any]:
    """Return the draft 2020-12 schema for the JSON config envelope."""

    id_schema = {"type": "string", "pattern": r"^[a-z0-9][a-z0-9._-]{0,62}$"}
    token_schema = {"type": "string", "pattern": r"^[a-z0-9][a-z0-9._-]{0,63}$"}
    string_schema = {"type": "string", "minLength": 1}
    nullable_string = {"anyOf": [string_schema, {"type": "null"}]}
    path_schema = {"type": "string", "minLength": 1}
    sha_schema = {"type": "string", "pattern": r"^[0-9a-f]{64}$"}
    commit_schema = {"type": "string", "pattern": r"^[0-9a-f]{40}$"}

    def object_schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
        return {
            "type": "object",
            "additionalProperties": False,
            "required": required,
            "properties": properties,
        }

    revision_pin = object_schema(
        {
            "vcs": {"type": "string", "const": "git", "default": "git"},
            "commit": commit_schema,
        },
        ["commit"],
    )
    retrieval_legs = object_schema(
        {
            "required": {"type": "array", "items": token_schema},
            "optional": {
                "anyOf": [
                    {"type": "array", "items": token_schema},
                    {"type": "null"},
                ]
            },
        },
        [],
    )
    policy = object_schema(
        {
            "path": nullable_string,
            "expected_sha256": {"anyOf": [sha_schema, {"type": "null"}]},
            "builtin": {"anyOf": [token_schema, {"type": "null"}]},
            "fail_closed": {"type": "boolean"},
            "authority_profile": {"anyOf": [token_schema, {"type": "null"}]},
            "authority_enabled": {"type": "boolean"},
            "reduction_profile": {"anyOf": [token_schema, {"type": "null"}]},
            "retrieval_legs": retrieval_legs,
        },
        [],
    )
    source = object_schema(
        {
            "id": id_schema,
            "kind": {
                "type": "string",
                "pattern": r"^(?:kb|git|workstream|session|x-[a-z0-9][a-z0-9._-]{0,60})$",
            },
            "root": {"anyOf": [path_schema, {"type": "null"}]},
            "enabled": {"type": "boolean"},
            "required": {"type": "boolean"},
            "connector": id_schema,
            "options": {"type": "object"},
            "policy_ref": {"anyOf": [id_schema, {"type": "null"}]},
            "revision_pin": {"anyOf": [revision_pin, {"type": "null"}]},
            "expected_refresh_seconds": {
                "anyOf": [
                    {"type": "integer", "minimum": 1},
                    {"type": "null"},
                ]
            },
        },
        ["id", "kind"],
    )
    client_scope = object_schema(
        {
            "client_id": id_schema,
            "source_instances": {
                "anyOf": [
                    {"type": "array", "items": id_schema},
                    {"type": "null"},
                ]
            },
            "tools": {
                "anyOf": [
                    {"type": "array", "items": token_schema},
                    {"type": "null"},
                ]
            },
            "session_silos": {
                "anyOf": [
                    {"type": "array", "items": id_schema},
                    {"type": "null"},
                ]
            },
        },
        ["client_id"],
    )
    transport = object_schema(
        {
            "mode": {"type": "string", "enum": ["stdio", "loopback", "non-loopback"]},
            "bind_address": nullable_string,
            "named_consumer": nullable_string,
            "authn_ref": nullable_string,
            "client_scopes": {"type": "array", "items": client_scope},
            "allow_wildcard_bind": {"type": "boolean"},
            "audit_content": {"type": "boolean"},
            "audit_retention_days": {
                "anyOf": [
                    {"type": "integer", "minimum": 1},
                    {"type": "null"},
                ]
            },
        },
        [],
    )
    grant = object_schema(
        {
            "silo": id_schema,
            "source_instance": id_schema,
            "producer_id": id_schema,
        },
        ["silo", "source_instance", "producer_id"],
    )
    sessions = object_schema(
        {
            "enabled": {"type": "boolean"},
            "snapshots_dir": {"anyOf": [path_schema, {"type": "null"}]},
            "authorized_silos": {
                "anyOf": [
                    {"type": "array", "items": id_schema},
                    {"type": "null"},
                ]
            },
            "authorized_producers": {"type": "array", "items": grant},
            "legacy_v1_producers": {"type": "array", "items": grant},
            "tombstones_path": {"anyOf": [path_schema, {"type": "null"}]},
            "backup_adapter": {"anyOf": [token_schema, {"type": "null"}]},
            "backup_adapter_options": {"type": "object"},
            "retention_days": {
                "anyOf": [
                    {"type": "integer", "minimum": 1},
                    {"type": "null"},
                ]
            },
            "allow_unqualified_legacy_lookup": {"type": "boolean"},
            "legacy_default_silo": {
                "anyOf": [id_schema, {"type": "null"}]
            },
            "allow_unversioned_remote": {"type": "boolean"},
            "canonical_producer_order": {
                "anyOf": [
                    {"type": "array", "items": id_schema},
                    {"type": "null"},
                ]
            },
        },
        [],
    )
    limits = object_schema(
        {
            name: {
                "type": "integer",
                "minimum": 1,
                "maximum": LimitsConfig._MAXIMA[name],
            }
            for name in sorted(_LIMIT_FIELDS)
        },
        [],
    )
    index = object_schema(
        {
            "path": path_schema,
            "expected_schema_major": {"type": "integer", "const": 3},
            "busy_timeout_ms": {"type": "integer", "minimum": 1},
            "retain_previous": {"type": "integer", "minimum": 1},
            "backend": id_schema,
            "backend_options": {"type": "object"},
        },
        ["path"],
    )
    runtime = object_schema(
        {
            "read_only": {"type": "boolean"},
            "allow_source_sync": {"type": "boolean"},
            "log_content": {"type": "boolean"},
            "expected_refresh_seconds": {
                "anyOf": [
                    {"type": "integer", "minimum": 1},
                    {"type": "null"},
                ]
            },
            "transport": {"anyOf": [transport, {"type": "null"}]},
        },
        [],
    )
    reduction = object_schema(
        {
            "enabled": {"type": "boolean"},
            "dry_run": {"type": "boolean"},
            "policy_ref": {"anyOf": [id_schema, {"type": "null"}]},
            "max_reason_samples": {"type": "integer", "minimum": 0, "maximum": 16},
        },
        [],
    )
    telemetry = object_schema(
        {
            "enabled": {"type": "boolean"},
            "path": {"anyOf": [path_schema, {"type": "null"}]},
            "queue_size": {"type": "integer", "minimum": 1, "maximum": 1_000_000},
            "batch_size": {"type": "integer", "minimum": 1, "maximum": 10_000},
            "flush_seconds": {"type": "number", "exclusiveMinimum": 0, "maximum": 3600},
            "detail_retention_days": {"type": "integer", "minimum": 1},
            "evaluation_retention_days": {"type": "integer", "minimum": 1},
            "rollup_retention_days": {"type": "integer", "minimum": 1},
            "max_detail_bytes": {"type": "integer", "minimum": 1},
            "probe_min_chunks": {
                "anyOf": [
                    {"type": "integer", "minimum": 1},
                    {"type": "null"},
                ]
            },
            "key_file": {"anyOf": [path_schema, {"type": "null"}]},
        },
        [],
    )
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "urn:unified-context:core:config:1.0.0",
        "title": "CoreConfig",
        "type": "object",
        "additionalProperties": False,
        "required": [
            "config_version",
            "silo",
            "index",
            "sources",
            "policy_scopes",
            "default_policy_ref",
        ],
        "properties": {
            "config_version": {"type": "string", "const": CONFIG_SCHEMA_VERSION},
            "silo": id_schema,
            "index": index,
            "sources": {"type": "array", "minItems": 1, "items": source},
            "policy_scopes": {
                "type": "object",
                "minProperties": 1,
                "propertyNames": id_schema,
                "additionalProperties": policy,
            },
            "default_policy_ref": id_schema,
            "limits": limits,
            "sessions": {"anyOf": [sessions, {"type": "null"}]},
            "runtime": runtime,
            "reduction": reduction,
            "telemetry": telemetry,
            "restore_receipts_dir": {
                "anyOf": [path_schema, {"type": "null"}]
            },
            "restore_receipt_selection": {
                "type": "string",
                "enum": ["explicit", "latest_valid"],
            },
            "restore_receipt_key_file": {
                "anyOf": [path_schema, {"type": "null"}]
            },
        },
    }


__all__ = [
    "CONFIG_FILE_MAX_BYTES",
    "GIT_BACKED_DIRECTORY_KINDS",
    "GIT_PIN_CONFLICT_OPTIONS",
    "POLICY_FILE_MAX_BYTES",
    "RESTORE_RECEIPT_MAX_BYTES",
    "ConfigLoadResult",
    "RestoreReceiptFile",
    "config_json_schema",
    "load_config",
    "validate_restore_receipt_file",
    "validate_restore_receipts_directory",
    "validate_transport_matrix",
]