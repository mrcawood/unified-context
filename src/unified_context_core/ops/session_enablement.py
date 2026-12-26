"""Session enablement configuration gates, apply, and rollback helpers.

Sessions stay disabled by default.  Enablement requires an explicit chain of
content-safe evidence and an explicit operator approval artifact:

1. D7 archive citation decision recorded;
2. archive preflight, projection build, rollback, and tombstone canary pass,
   all bound to the same archive manifest and D7 record;
3. a configured working backup erasure adapter probe OR an explicit operator
   backup-erasure waiver record (UNSUPPORTED is never counted as passed);
4. operator approval bound to the gate report fingerprint and explicit WP-E
   parity verification.

The apply/rollback helpers write and validate config files only when every
gate and the approval match.  They never mutate a live service; operators
install the validated file and restart the MCP service.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Mapping

from ..config import load_config
from ..errors import CoreError
from ..sessions.backup import (
    backup_adapter_binding,
    load_backup_erasure_waiver,
)
from .archive_projection import (
    BUILD_KIND,
    CANARY_KIND,
    PREFLIGHT_KIND,
    ROLLBACK_KIND as ARCHIVE_ROLLBACK_KIND,
    load_d7_decision,
)

SCHEMA_VERSION = "1.0.0"
GATE_KIND = "session-enablement-gates"
APPROVAL_KIND = "session-enablement-approval"
APPLY_KIND = "session-enablement-apply"
ROLLBACK_KIND = "session-enablement-rollback"
READY_FOR_OPERATOR_APPROVAL = "READY_FOR_OPERATOR_APPROVAL"
BLOCKED = "BLOCKED"
APPROVED = "APPROVED"
GATE_FINGERPRINT_FIELD = "gate_fingerprint"
APPROVAL_FINGERPRINT_FIELD = "approval_fingerprint"
_MAX_JSON_BYTES = 4 * 1024 * 1024
_ALLOWED_SESSION_FIELDS = frozenset(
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
_ROLLBACK_TEXT = (
    'Set "sessions.enabled" to false (or restore the pre-enable config), '
    "restart the MCP service, and keep the active index generation."
)


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _with_fingerprint(payload: dict[str, object], field: str) -> dict[str, object]:
    body = {key: value for key, value in payload.items() if key != field}
    result = dict(payload)
    result[field] = _sha256_text(_canonical_json(body))
    return result


def _verify_fingerprint(payload: Mapping[str, object], field: str) -> bool:
    supplied = payload.get(field)
    if not isinstance(supplied, str) or len(supplied) != 64:
        return False
    body = {key: value for key, value in payload.items() if key != field}
    return _sha256_text(_canonical_json(body)) == supplied


def _load_json_file(path: str | Path, *, label: str) -> dict[str, object]:
    target = Path(path)
    try:
        info = target.lstat()
    except OSError:
        raise ValueError(f"{label} is unavailable") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{label} must be a regular file")
    if info.st_size > _MAX_JSON_BYTES:
        raise ValueError(f"{label} is too large")
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError(f"{label} is not valid JSON") from None
    if not isinstance(payload, dict):
        raise ValueError(f"{label} must be an object")
    return payload


def _atomic_write_json(target_path: str | Path, payload: object) -> Path:
    target = Path(target_path)
    if target.is_symlink():
        raise ValueError("output must not be a symlink")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = target.with_name(
        f".{target.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
    )
    try:
        with open(temporary, "x", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, sort_keys=True, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            temporary.unlink()
    return target


def _validate_operator(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise ValueError("operator is required")
    text = value.strip()
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ValueError("operator contains control characters")
    return text


def _gate(
    status: str,
    reason: str,
    **details: object,
) -> dict[str, object]:
    return {"status": status, "reason": reason, **details}


def _load_evidence(
    path: str | Path | None,
    *,
    label: str,
    expected_kind: str,
    accepted_statuses: set[str],
    status_field: str | None,
) -> tuple[dict[str, object] | None, str | None]:
    if path is None:
        return None, f"{label.upper()}_MISSING"
    try:
        payload = _load_json_file(path, label=label)
    except ValueError:
        return None, f"{label.upper()}_INVALID"
    if payload.get("kind") != expected_kind:
        return None, f"{label.upper()}_KIND_INVALID"
    if payload.get("status") not in accepted_statuses:
        return None, f"{label.upper()}_NOT_PASSED"
    if status_field and payload.get(status_field) is not True:
        return None, f"{label.upper()}_NOT_PASSED"
    if payload.get("content_safe") is not True:
        return None, f"{label.upper()}_NOT_CONTENT_SAFE"
    return payload, None


def _archive_identity(payload: Mapping[str, object] | None) -> tuple[str | None, str | None]:
    if not isinstance(payload, Mapping):
        return None, None
    archive = payload.get("archive")
    d7 = payload.get("d7")
    manifest_sha = None
    d7_fp = None
    if isinstance(archive, Mapping):
        value = archive.get("manifest_sha256")
        if isinstance(value, str) and value:
            manifest_sha = value
    if isinstance(d7, Mapping):
        value = d7.get("record_fingerprint")
        if isinstance(value, str) and value:
            d7_fp = value
    return manifest_sha, d7_fp


def evaluate_session_enablement_gates(
    config_path: str | Path,
    *,
    d7_record_path: str | Path | None,
    preflight_report_path: str | Path | None,
    projection_report_path: str | Path | None,
    rollback_report_path: str | Path | None,
    canary_report_path: str | Path | None,
    erasure_probe_path: str | Path | None = None,
    waiver_path: str | Path | None = None,
    evaluated_at: str | None = None,
) -> dict[str, object]:
    """Evaluate all session enablement gates and return a content-safe report."""

    gates: dict[str, dict[str, object]] = {}
    warnings: list[str] = []
    config = load_config(config_path).config
    config_fingerprint = _sha256_text(_canonical_json(config.to_dict()))
    if config.sessions.enabled:
        gates["sessions_currently_disabled"] = _gate(
            "FAIL", "SESSIONS_ALREADY_ENABLED"
        )
    else:
        gates["sessions_currently_disabled"] = _gate(
            "PASS", "SESSIONS_DISABLED"
        )

    d7_summary = None
    try:
        d7_summary = load_d7_decision(d7_record_path)
        gates["d7_record"] = _gate(
            "PASS",
            "D7_RECORDED",
            record_fingerprint=d7_summary["record_fingerprint"],
            scheme=d7_summary["scheme"],
        )
    except CoreError as exc:
        gates["d7_record"] = _gate(
            "FAIL", exc.reason or "D7_RECORD_INVALID"
        )

    evidence_specs = (
        (
            "archive_preflight",
            preflight_report_path,
            PREFLIGHT_KIND,
            {"PASS"},
            None,
        ),
        (
            "archive_projection",
            projection_report_path,
            BUILD_KIND,
            {"BUILT", "ACTIVATED"},
            "build_passed",
        ),
        (
            "archive_rollback",
            rollback_report_path,
            ARCHIVE_ROLLBACK_KIND,
            {"ROLLED_BACK"},
            "rollback_passed",
        ),
        (
            "tombstone_canary",
            canary_report_path,
            CANARY_KIND,
            {"PASS"},
            "canary_passed",
        ),
    )
    identities: dict[str, tuple[str | None, str | None]] = {}
    evidence_payloads: dict[str, dict[str, object] | None] = {}
    all_evidence_passed = True
    for name, path, expected_kind, statuses, status_field in evidence_specs:
        payload, reason = _load_evidence(
            path,
            label=name,
            expected_kind=expected_kind,
            accepted_statuses=statuses,
            status_field=status_field,
        )
        evidence_payloads[name] = payload
        if payload is None:
            all_evidence_passed = False
            gates[name] = _gate("FAIL", reason or f"{name.upper()}_INVALID")
            identities[name] = (None, None)
            continue
        manifest_sha, d7_fp = _archive_identity(payload)
        identities[name] = (manifest_sha, d7_fp)
        missing = []
        if manifest_sha is None:
            missing.append("manifest_sha256")
        if d7_fp is None:
            missing.append("record_fingerprint")
        if missing:
            all_evidence_passed = False
            gates[name] = _gate(
                "FAIL", "ARCHIVE_IDENTITY_MISSING", missing=missing
            )
        else:
            gates[name] = _gate(
                "PASS",
                f"{name.upper()}_PASSED",
                archive_manifest_sha256=manifest_sha,
                d7_record_fingerprint=d7_fp,
            )

    manifest_shas = {
        value[0] for value in identities.values() if value[0] is not None
    }
    d7_fps = {
        value[1] for value in identities.values() if value[1] is not None
    }
    consistent = (
        all_evidence_passed
        and len(manifest_shas) == 1
        and len(d7_fps) == 1
    )
    if d7_summary is not None and consistent:
        if d7_fps != {d7_summary["record_fingerprint"]}:
            consistent = False
    if consistent:
        gates["archive_evidence_consistency"] = _gate(
            "PASS",
            "ARCHIVE_EVIDENCE_CONSISTENT",
            archive_manifest_sha256=next(iter(manifest_shas)),
            d7_record_fingerprint=next(iter(d7_fps)),
        )
    else:
        gates["archive_evidence_consistency"] = _gate(
            "FAIL",
            "ARCHIVE_EVIDENCE_MISMATCH",
        )

    if waiver_path is not None:
        try:
            waiver = load_backup_erasure_waiver(waiver_path)
            gates["backup_erasure"] = _gate(
                "WAIVED",
                "OPERATOR_WAIVER_RECORDED",
                erasure_status=waiver["erasure_status"],
                erasure_passed=False,
                erasure_verified=False,
                waiver_recorded=True,
                waiver_fingerprint=waiver["waiver_fingerprint"],
                operator=waiver["operator"],
                recorded_at=waiver["recorded_at"],
                scope=waiver["scope"],
            )
            warnings.append("BACKUP_ERASURE_UNSUPPORTED_OPERATOR_WAIVER")
        except ValueError:
            gates["backup_erasure"] = _gate(
                "FAIL", "BACKUP_WAIVER_INVALID"
            )
    elif erasure_probe_path is not None:
        try:
            probe = _load_json_file(erasure_probe_path, label="erasure_probe")
        except ValueError:
            gates["backup_erasure"] = _gate(
                "FAIL", "ERASURE_PROBE_INVALID"
            )
        else:
            configured_adapter = config.sessions.backup_adapter
            expected_binding = backup_adapter_binding(
                configured_adapter,
                config.sessions.backup_adapter_options,
            )
            if (
                probe.get("kind") != "backup-adapter-probe"
                or probe.get("status") != "READY"
                or probe.get("verified_capable") is not True
                or probe.get("delete_or_rewrite_supported") is not True
                or probe.get("verify_supported") is not True
                or configured_adapter is None
                or probe.get("adapter") != configured_adapter
                or probe.get("input_fingerprint") != expected_binding
                or probe.get("content_safe") is not True
            ):
                gates["backup_erasure"] = _gate(
                    "FAIL",
                    "ERASURE_PROBE_MISMATCH",
                    configured_adapter=configured_adapter,
                )
            else:
                gates["backup_erasure"] = _gate(
                    "PASS",
                    "ERASURE_ADAPTER_READY",
                    adapter=configured_adapter,
                    erasure_status="ADAPTER_READY",
                    erasure_passed=False,
                    erasure_verified_capable=True,
                    store_id=probe.get("store_id"),
                    probe_fingerprint=_sha256_text(_canonical_json(probe)),
                )
    else:
        gates["backup_erasure"] = _gate(
            "FAIL",
            "BACKUP_ERASURE_OR_WAIVER_REQUIRED",
            configured_adapter=config.sessions.backup_adapter,
            erasure_status="UNSUPPORTED",
            erasure_passed=False,
        )

    ready = all(
        gate.get("status") in {"PASS", "WAIVED"} for gate in gates.values()
    )
    report: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "kind": GATE_KIND,
        "overall_status": READY_FOR_OPERATOR_APPROVAL if ready else BLOCKED,
        "ready_for_operator_approval": ready,
        "gates": gates,
        "warnings": sorted(warnings),
        "config_fingerprint": config_fingerprint,
        "silo": config.silo,
        "evaluated_at": evaluated_at or _now(),
        "content_safe": True,
    }
    report = _with_fingerprint(report, GATE_FINGERPRINT_FIELD)
    return report


def record_session_enablement_approval(
    gate_report_path: str | Path,
    output_path: str | Path,
    *,
    operator: str,
    wp_e_parity_verified: bool = False,
    note: str = "",
    timestamp: str | None = None,
) -> dict[str, object]:
    """Persist an explicit operator approval bound to a READY gate report."""

    gate_report = _load_json_file(gate_report_path, label="gate_report")
    if gate_report.get("kind") != GATE_KIND:
        raise ValueError("report is not a session enablement gate report")
    if not _verify_fingerprint(gate_report, GATE_FINGERPRINT_FIELD):
        raise ValueError("gate report fingerprint is invalid")
    if (
        gate_report.get("overall_status") != READY_FOR_OPERATOR_APPROVAL
        or gate_report.get("ready_for_operator_approval") is not True
    ):
        raise ValueError("session enablement gates are not ready")
    if wp_e_parity_verified is not True:
        raise ValueError("operator must verify WP-E parity before approval")
    operator_value = _validate_operator(operator)
    if not isinstance(note, str) or len(note) > 512:
        raise ValueError("note must be a bounded string")
    stamp = timestamp or _now()
    parsed = datetime.fromisoformat(stamp)
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include timezone")
    artifact: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "kind": APPROVAL_KIND,
        "decision": APPROVED,
        "operator": operator_value,
        "recorded_at": parsed.astimezone(timezone.utc)
        .replace(microsecond=0)
        .isoformat(),
        "gate_fingerprint": gate_report[GATE_FINGERPRINT_FIELD],
        "overall_status": READY_FOR_OPERATOR_APPROVAL,
        "wp_e_parity_verified": True,
        "warnings": list(gate_report.get("warnings", []) or []),
        "note": note,
        "content_safe": True,
    }
    artifact = _with_fingerprint(artifact, APPROVAL_FINGERPRINT_FIELD)
    _atomic_write_json(output_path, artifact)
    return artifact


def validate_session_enablement_settings(settings: object) -> dict[str, object]:
    """Validate a sessions config block before apply."""

    if not isinstance(settings, Mapping):
        raise ValueError("session settings must be an object")
    if "sessions" in settings and set(settings) <= {"sessions", "schema_version", "kind"}:
        nested = settings.get("sessions")
        if not isinstance(nested, Mapping):
            raise ValueError("session settings block must be an object")
        settings = nested
    unknown = set(settings) - _ALLOWED_SESSION_FIELDS
    if unknown:
        raise ValueError("session settings contains unknown fields")
    if settings.get("enabled") is not True:
        raise ValueError("session settings must set enabled=true")
    authorized = settings.get("authorized_silos")
    if not isinstance(authorized, list) or not all(
        isinstance(item, str) and item for item in authorized
    ):
        raise ValueError("session settings require authorized_silos")
    producers = settings.get("authorized_producers", [])
    if not isinstance(producers, list):
        raise ValueError("session settings authorized_producers must be an array")
    for item in producers:
        if not isinstance(item, Mapping) or set(item) != {
            "silo",
            "source_instance",
            "producer_id",
        }:
            raise ValueError("session settings producer grant is invalid")
        if not all(isinstance(value, str) and value for value in item.values()):
            raise ValueError("session settings producer grant is invalid")
    backup_adapter = settings.get("backup_adapter")
    if backup_adapter is not None and (
        not isinstance(backup_adapter, str)
        or re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", backup_adapter) is None
    ):
        raise ValueError("session settings backup_adapter is invalid")
    options = settings.get("backup_adapter_options", {})
    if not isinstance(options, Mapping):
        raise ValueError("session settings backup_adapter_options must be an object")
    if backup_adapter is None and options:
        raise ValueError("backup_adapter_options requires backup_adapter")
    unknown_options = set(options) - {"root"}
    if unknown_options:
        raise ValueError("backup_adapter_options contains unsupported options")
    if "root" in options and (
        not isinstance(options["root"], str) or not options["root"]
    ):
        raise ValueError("backup_adapter_options.root must be a path")
    normalized = json.loads(json.dumps(settings, sort_keys=True))
    if not isinstance(normalized, dict):
        raise ValueError("session settings must be an object")
    return normalized


def _load_settings(settings: str | Path | Mapping[str, object]) -> dict[str, object]:
    if isinstance(settings, (str, Path)):
        payload = _load_json_file(settings, label="session_settings")
    else:
        payload = dict(settings)
    return validate_session_enablement_settings(payload)


def _load_approval(approval_path: str | Path) -> dict[str, object]:
    approval = _load_json_file(approval_path, label="approval")
    if approval.get("kind") != APPROVAL_KIND:
        raise ValueError("document is not a session enablement approval")
    if approval.get("decision") != APPROVED:
        raise ValueError("session enablement approval decision is invalid")
    if approval.get("wp_e_parity_verified") is not True:
        raise ValueError("session enablement approval lacks WP-E parity verification")
    _validate_operator(approval.get("operator"))
    if not _verify_fingerprint(approval, APPROVAL_FINGERPRINT_FIELD):
        raise ValueError("session enablement approval fingerprint is invalid")
    return approval


def _load_gate_report(gate_report_path: str | Path) -> dict[str, object]:
    report = _load_json_file(gate_report_path, label="gate_report")
    if report.get("kind") != GATE_KIND:
        raise ValueError("report is not a session enablement gate report")
    if report.get("overall_status") != READY_FOR_OPERATOR_APPROVAL:
        raise ValueError("session enablement gates are not ready")
    if report.get("ready_for_operator_approval") is not True:
        raise ValueError("session enablement gates are not ready")
    if not _verify_fingerprint(report, GATE_FINGERPRINT_FIELD):
        raise ValueError("gate report fingerprint is invalid")
    return report


def _read_config_object(config_path: str | Path) -> dict[str, object]:
    target = Path(config_path)
    if target.is_symlink() or not target.is_file():
        raise ValueError("config must be a regular file")
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("config is not valid JSON") from None
    if not isinstance(payload, dict):
        raise ValueError("config must be an object")
    return payload


def _same_directory(left: Path, right: Path) -> bool:
    try:
        return left.resolve().parent == right.resolve().parent
    except OSError:
        return left.absolute().parent == right.absolute().parent


def apply_session_enablement(
    config_path: str | Path,
    *,
    settings: str | Path | Mapping[str, object],
    gate_report_path: str | Path,
    approval_path: str | Path,
    output_path: str | Path,
) -> dict[str, object]:
    """Write a validated config with sessions enabled after explicit approval."""

    config_file = Path(config_path)
    loaded = load_config(config_file).config
    if loaded.sessions.enabled:
        raise ValueError("sessions are already enabled in the input config")
    settings_payload = _load_settings(settings)
    gate_report = _load_gate_report(gate_report_path)
    approval = _load_approval(approval_path)
    if approval.get("gate_fingerprint") != gate_report.get(GATE_FINGERPRINT_FIELD):
        raise ValueError("approval does not match the gate report")
    output = Path(output_path)
    if output.is_symlink():
        raise ValueError("output must not be a symlink")
    if not _same_directory(config_file, output):
        raise ValueError("output must be in the same directory as the config")
    raw = _read_config_object(config_file)
    raw["sessions"] = settings_payload
    temporary = output.with_name(
        f".{output.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
    )
    try:
        with open(temporary, "x", encoding="utf-8") as handle:
            handle.write(json.dumps(raw, sort_keys=True, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        validated = load_config(temporary).config
        if validated.sessions.enabled is not True:
            raise ValueError("validated output config did not enable sessions")
        os.replace(temporary, output)
    finally:
        if temporary.exists():
            temporary.unlink()
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": APPLY_KIND,
        "status": "APPLIED_TO_CONFIG_FILE",
        "applied_to_live": False,
        "sessions_enabled": True,
        "config_validated": True,
        "output_name": output.name,
        "output_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
        "gate_fingerprint": gate_report[GATE_FINGERPRINT_FIELD],
        "approval_fingerprint": approval[APPROVAL_FINGERPRINT_FIELD],
        "operator": approval.get("operator"),
        "wp_e_parity_verified": True,
        "settings_fingerprint": _sha256_text(_canonical_json(settings_payload)),
        "restart_required": True,
        "content_safe": True,
    }


def rollback_session_enablement(
    config_path: str | Path,
    *,
    output_path: str | Path,
    previous_config_path: str | Path | None = None,
) -> dict[str, object]:
    """Write a validated rollback config with sessions disabled."""

    config_file = Path(config_path)
    loaded = load_config(config_file).config
    output = Path(output_path)
    if output.is_symlink():
        raise ValueError("output must not be a symlink")
    if not _same_directory(config_file, output):
        raise ValueError("output must be in the same directory as the config")
    if previous_config_path is not None:
        previous_file = Path(previous_config_path)
        previous_loaded = load_config(previous_file).config
        if previous_loaded.sessions.enabled:
            raise ValueError("previous config does not have sessions disabled")
        if not _same_directory(previous_file, output):
            raise ValueError(
                "previous config and output must share a directory"
            )
        raw = _read_config_object(previous_file)
        restored_previous = True
    else:
        raw = _read_config_object(config_file)
        sessions = raw.get("sessions")
        if not isinstance(sessions, dict):
            sessions = {}
        sessions["enabled"] = False
        raw["sessions"] = sessions
        restored_previous = False
    temporary = output.with_name(
        f".{output.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
    )
    try:
        with open(temporary, "x", encoding="utf-8") as handle:
            handle.write(json.dumps(raw, sort_keys=True, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        validated = load_config(temporary).config
        if validated.sessions.enabled is not False:
            raise ValueError("validated rollback config still enables sessions")
        os.replace(temporary, output)
    finally:
        if temporary.exists():
            temporary.unlink()
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": ROLLBACK_KIND,
        "status": "ROLLED_BACK_TO_CONFIG_FILE",
        "rolled_back": True,
        "applied_to_live": False,
        "sessions_enabled": False,
        "config_validated": True,
        "previous_restored": restored_previous,
        "output_name": output.name,
        "output_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
        "restart_required": True,
        "rollback_text": _ROLLBACK_TEXT,
        "content_safe": True,
    }


__all__ = [
    "APPLY_KIND",
    "APPROVAL_FINGERPRINT_FIELD",
    "APPROVAL_KIND",
    "APPROVED",
    "BLOCKED",
    "GATE_FINGERPRINT_FIELD",
    "GATE_KIND",
    "READY_FOR_OPERATOR_APPROVAL",
    "ROLLBACK_KIND",
    "SCHEMA_VERSION",
    "apply_session_enablement",
    "evaluate_session_enablement_gates",
    "record_session_enablement_approval",
    "rollback_session_enablement",
    "validate_session_enablement_settings",
]
