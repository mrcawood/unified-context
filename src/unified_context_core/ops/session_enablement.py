"""Session enablement configuration gates, apply, and rollback helpers.

Sessions stay disabled by default.  Enablement requires an explicit chain of
content-safe evidence and an explicit operator approval artifact:

1. archive citation decision recorded;
2. archive preflight, projection build, rollback, and tombstone canary pass,
   all bound to the same archive manifest and CITATION record;
3. a configured working backup erasure adapter probe OR an explicit operator
   backup-erasure waiver record (UNSUPPORTED is never counted as passed);
4. operator approval bound to the gate report fingerprint and explicit parity
   parity verification.

Every archive evidence report is fingerprinted by the archive tool that
produced it and the gate evaluator verifies the fingerprint plus the report
internals (not only caller-supplied overall/status flags).  Gate reports,
approvals, evidence, and waiver timestamps carry a bounded freshness policy
with an injectable clock for tests.  ``apply`` binds the gate report to the
current configuration fingerprint.

The apply/rollback helpers write and validate config files only when every
gate and the approval match.  They never mutate a live service; operators
install the validated file and restart the MCP service.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
from typing import Callable, Mapping

from ..config import load_config
from ..connectors.conversation_archive import MANIFEST_NAME
from ..errors import CoreError
from ..report_auth import (
    ReportAuthenticationError,
    load_report_signing_key,
    verify_keyed_fingerprint,
    with_keyed_fingerprint,
)
from ..sessions.backup import (
    backup_adapter_binding,
    load_backup_erasure_waiver,
)
from ..storage.sqlite import DB_FILENAME
from .archive_projection import (
    BUILD_KIND,
    CANARY_CHECK_NAMES,
    CANARY_KIND,
    CITATION_ALLOWED_SCHEME,
    CITATION_FORMAT,
    CITATION_DECISION_ID,
    CITATION_REQUIRED_SCHEME,
    PREFLIGHT_KIND,
    PROJECTION_MANIFEST_NAME,
    REPORT_FINGERPRINT_FIELD,
    ROLLBACK_KIND as ARCHIVE_ROLLBACK_KIND,
    load_citation_decision,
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
DEFAULT_MAX_AGE_SECONDS = 24 * 60 * 60
MAX_ALLOWED_AGE_SECONDS = 30 * 24 * 60 * 60
MAX_FUTURE_SKEW_SECONDS = 300
PROBE_FINGERPRINT_FIELD = "probe_fingerprint"
REQUIRED_GATE_KEYS = frozenset(
    {
        "sessions_currently_disabled",
        "citation_record",
        "archive_preflight",
        "archive_projection",
        "archive_rollback",
        "tombstone_canary",
        "archive_evidence_consistency",
        "backup_erasure",
    }
)
_EVIDENCE_GATE_KEYS = frozenset(
    {
        "archive_preflight",
        "archive_projection",
        "archive_rollback",
        "tombstone_canary",
    }
)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_BUILD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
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


def _clock_now(
    clock: Callable[[], datetime | str] | None = None,
) -> datetime:
    if clock is None:
        return datetime.now(timezone.utc).replace(microsecond=0)
    raw = clock()
    if isinstance(raw, str):
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            raise ValueError("clock value is not a valid ISO timestamp") from None
    elif isinstance(raw, datetime):
        parsed = raw
    else:
        raise ValueError("clock must return an ISO timestamp or datetime")
    if parsed.tzinfo is None:
        raise ValueError("clock value must include timezone")
    return parsed.astimezone(timezone.utc).replace(microsecond=0)


def _now(clock: Callable[[], datetime | str] | None = None) -> str:
    return _clock_now(clock).isoformat()


def _resolve_max_age(value: object) -> int:
    if value is None:
        return DEFAULT_MAX_AGE_SECONDS
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("max_age_seconds must be a positive integer")
    if value > MAX_ALLOWED_AGE_SECONDS:
        raise ValueError("max_age_seconds exceeds the maximum freshness bound")
    return value


def _parse_timestamp(value: object, *, label: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} is required")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{label} is invalid") from None
    if parsed.tzinfo is None:
        raise ValueError(f"{label} must include timezone")
    return parsed.astimezone(timezone.utc)


def _validate_freshness_dt(
    parsed: datetime,
    *,
    label: str,
    now: datetime,
    max_age_seconds: int,
) -> datetime:
    if parsed > now + timedelta(seconds=MAX_FUTURE_SKEW_SECONDS):
        raise ValueError(f"{label} is in the future")
    if now - parsed > timedelta(seconds=max_age_seconds):
        raise ValueError(f"{label} is stale")
    return parsed


def _validate_freshness(
    value: object,
    *,
    label: str,
    now: datetime,
    max_age_seconds: int,
) -> datetime:
    parsed = _parse_timestamp(value, label=label)
    return _validate_freshness_dt(
        parsed, label=label, now=now, max_age_seconds=max_age_seconds
    )


def _is_hex64(value: object) -> bool:
    return isinstance(value, str) and _HEX64_RE.fullmatch(value) is not None


def _nonnegative_int(value: object) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value >= 0
    )


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _with_fingerprint(
    payload: dict[str, object], field: str, *, signing_key: bytes
) -> dict[str, object]:
    return with_keyed_fingerprint(payload, field, signing_key=signing_key)


def _verify_fingerprint(
    payload: Mapping[str, object], field: str, *, signing_key: bytes
) -> bool:
    return verify_keyed_fingerprint(payload, field, signing_key=signing_key)


def _load_signing_key(key_file: str | Path | None) -> bytes:
    try:
        return load_report_signing_key(key_file)
    except ReportAuthenticationError as exc:
        raise ValueError(str(exc)) from None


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


def _archive_summary_valid(archive: object) -> bool:
    if not isinstance(archive, Mapping):
        return False
    if archive.get("manifest_path") != MANIFEST_NAME:
        return False
    if not _is_hex64(archive.get("manifest_sha256")):
        return False
    shards = archive.get("shards")
    if not isinstance(shards, list) or not shards:
        return False
    seen: set[str] = set()
    for shard in shards:
        if not isinstance(shard, Mapping):
            return False
        file_value = shard.get("file")
        sha_value = shard.get("sha256")
        records_value = shard.get("records")
        if not isinstance(file_value, str) or not file_value:
            return False
        if file_value in seen or not _is_hex64(sha_value):
            return False
        if not _nonnegative_int(records_value):
            return False
        seen.add(file_value)
    counts = archive.get("counts")
    if not isinstance(counts, Mapping):
        return False
    for key in ("canonical_conversations", "turns_total"):
        if not _nonnegative_int(counts.get(key)):
            return False
    return True


def _citation_summary_valid(citation_record: object) -> bool:
    if not isinstance(citation_record, Mapping):
        return False
    if citation_record.get("decision_id") != CITATION_DECISION_ID or citation_record.get("status") != "ACCEPTED":
        return False
    if not _is_hex64(citation_record.get("record_fingerprint")):
        return False
    recorded_at = citation_record.get("recorded_at")
    if not isinstance(recorded_at, str) or not recorded_at:
        return False
    try:
        parsed = datetime.fromisoformat(recorded_at)
    except ValueError:
        return False
    if parsed.tzinfo is None:
        return False
    recorder = citation_record.get("recorded_by")
    if not isinstance(recorder, str) or not recorder.strip():
        return False
    scheme = citation_record.get("scheme")
    if not isinstance(scheme, list) or not all(
        isinstance(item, str) and item for item in scheme
    ):
        return False
    if len(set(scheme)) != len(scheme):
        return False
    if set(scheme) - CITATION_ALLOWED_SCHEME:
        return False
    if any(item not in scheme for item in CITATION_REQUIRED_SCHEME):
        return False
    if citation_record.get("citation_format") != CITATION_FORMAT:
        return False
    if citation_record.get("content_safe") is not True:
        return False
    return True


def _citation_valid(citation: object, archive: Mapping[str, object]) -> bool:
    if not isinstance(citation, Mapping):
        return False
    if citation.get("manifest_path") != MANIFEST_NAME:
        return False
    if citation.get("manifest_sha256") != archive.get("manifest_sha256"):
        return False
    shards_raw = archive.get("shards")
    if not isinstance(shards_raw, list):
        return False
    shards = {
        str(shard.get("file")): shard.get("sha256")
        for shard in shards_raw
        if isinstance(shard, Mapping)
    }
    shard_path = citation.get("shard_path")
    if not isinstance(shard_path, str) or shard_path not in shards:
        return False
    if citation.get("shard_sha256") != shards[shard_path]:
        return False
    record_id = citation.get("record_id")
    if not isinstance(record_id, str) or not record_id:
        return False
    turn_ids = citation.get("turn_ids")
    if (
        not isinstance(turn_ids, list)
        or not turn_ids
        or not all(isinstance(item, str) and item for item in turn_ids)
        or len(set(turn_ids)) != len(turn_ids)
    ):
        return False
    return True


def _citations_valid(
    citations: object, archive: Mapping[str, object]
) -> tuple[bool, set[str], int]:
    if not isinstance(citations, list):
        return False, set(), 0
    record_ids: set[str] = set()
    turn_total = 0
    for citation in citations:
        if not _citation_valid(citation, archive):
            return False, record_ids, turn_total
        assert isinstance(citation, Mapping)
        record_id = str(citation["record_id"])
        if record_id in record_ids:
            return False, record_ids, turn_total
        record_ids.add(record_id)
        turn_ids = citation["turn_ids"]
        assert isinstance(turn_ids, list)
        turn_total += len(turn_ids)
    return True, record_ids, turn_total


def _evidence_timestamp_failure(
    payload: Mapping[str, object],
    *,
    now: datetime,
    max_age_seconds: int,
) -> str | None:
    raw = payload.get("generated_at")
    if not isinstance(raw, str) or not raw:
        return "TIMESTAMP_MISSING"
    try:
        parsed = _parse_timestamp(raw, label="generated_at")
    except ValueError:
        return "TIMESTAMP_INVALID"
    if parsed > now + timedelta(seconds=MAX_FUTURE_SKEW_SECONDS):
        return "TIMESTAMP_FUTURE"
    if now - parsed > timedelta(seconds=max_age_seconds):
        return "TIMESTAMP_STALE"
    return None


def _load_evidence(
    path: str | Path | None,
    *,
    label: str,
    expected_kind: str,
    accepted_statuses: set[str],
    status_field: str | None,
    signing_key: bytes,
) -> tuple[dict[str, object] | None, str | None]:
    if path is None:
        return None, f"{label.upper()}_MISSING"
    try:
        payload = _load_json_file(path, label=label)
    except ValueError:
        return None, f"{label.upper()}_INVALID"
    if payload.get("kind") != expected_kind:
        return None, f"{label.upper()}_KIND_INVALID"
    if not _verify_fingerprint(
        payload, REPORT_FINGERPRINT_FIELD, signing_key=signing_key
    ):
        return None, f"{label.upper()}_REPORT_FINGERPRINT_INVALID"
    if payload.get("status") not in accepted_statuses:
        return None, f"{label.upper()}_NOT_PASSED"
    if status_field and payload.get(status_field) is not True:
        return None, f"{label.upper()}_NOT_PASSED"
    if payload.get("content_safe") is not True:
        return None, f"{label.upper()}_NOT_CONTENT_SAFE"
    return payload, None


def _validate_preflight_evidence(
    payload: Mapping[str, object],
    archive: Mapping[str, object] | None,
    failures: list[str],
) -> None:
    if payload.get("status") != "PASS":
        failures.append("STATUS_NOT_PASSED")
    if payload.get("expected_match") is not True:
        failures.append("EXPECTED_MATCH_NOT_TRUE")
    if payload.get("mutation") is not False:
        failures.append("MUTATION_FLAG_INVALID")
    if payload.get("dry_run") is not True:
        failures.append("DRY_RUN_FLAG_INVALID")
    expected = payload.get("expected")
    projection = payload.get("projection")
    if not isinstance(expected, Mapping):
        failures.append("EXPECTED_MISSING")
    if not isinstance(projection, Mapping):
        failures.append("PROJECTION_INVALID")
    else:
        total = projection.get("conversations_total")
        post = projection.get("conversations_post_tombstone")
        included = projection.get("conversations_included_planned")
        excluded = projection.get("conversations_excluded_planned")
        turns_total = projection.get("turns_total")
        turns_scanned = projection.get("turns_scanned_post_tombstone")
        turns_planned = projection.get("turns_indexed_planned")
        tombstoned = projection.get("tombstoned_sessions")
        if not all(
            _nonnegative_int(value)
            for value in (
                total,
                post,
                included,
                excluded,
                turns_total,
                turns_scanned,
                turns_planned,
                tombstoned,
            )
        ):
            failures.append("PROJECTION_INVALID")
        else:
            assert isinstance(total, int)
            assert isinstance(post, int)
            assert isinstance(included, int)
            assert isinstance(excluded, int)
            assert isinstance(turns_total, int)
            assert isinstance(turns_scanned, int)
            assert isinstance(turns_planned, int)
            if not (
                total >= post
                and post >= 0
                and included + excluded == post
                and turns_total >= turns_scanned >= turns_planned >= 0
            ):
                failures.append("PROJECTION_COUNTS_INVALID")
        if isinstance(expected, Mapping):
            observed_conversations = expected.get("observed_conversations")
            observed_turns = expected.get("observed_turns")
            if (
                observed_conversations != projection.get("conversations_total")
                or observed_turns != projection.get("turns_total")
            ):
                failures.append("EXPECTED_OBSERVED_MISMATCH")
            expected_conversations = expected.get("conversations")
            expected_turns = expected.get("turns")
            if (
                expected_conversations is not None
                and expected_conversations != observed_conversations
            ):
                failures.append("EXPECTED_COUNT_MISMATCH")
            if expected_turns is not None and expected_turns != observed_turns:
                failures.append("EXPECTED_COUNT_MISMATCH")
    citations = payload.get("citations")
    if not isinstance(citations, Mapping):
        failures.append("CITATIONS_INVALID")
    else:
        if citations.get("manifest_path") != MANIFEST_NAME:
            failures.append("CITATIONS_INVALID")
        if archive is not None:
            if citations.get("manifest_sha256") != archive.get("manifest_sha256"):
                failures.append("CITATIONS_INVALID")
            shards_raw = archive.get("shards")
            if isinstance(shards_raw, list) and citations.get("shard_count") != len(
                shards_raw
            ):
                failures.append("CITATIONS_INVALID")
        scheme = citations.get("scheme")
        if not isinstance(scheme, list) or any(
            item not in scheme for item in CITATION_REQUIRED_SCHEME
        ):
            failures.append("CITATIONS_INVALID")
        record_count = citations.get("record_count")
        sample = citations.get("sample")
        if not _nonnegative_int(record_count) or not isinstance(sample, list):
            failures.append("CITATIONS_INVALID")
        elif archive is not None and not all(
            _citation_valid(item, archive) for item in sample
        ):
            failures.append("CITATIONS_INVALID")
        elif isinstance(sample, list) and len(sample) > int(record_count or 0):
            failures.append("CITATIONS_INVALID")
    reduction = payload.get("reduction")
    if (
        not isinstance(reduction, Mapping)
        or reduction.get("dry_run") is not True
        or reduction.get("enforced") is not False
        or reduction.get("operator_authorized") is not False
    ):
        failures.append("REDUCTION_INVALID")


def _validate_build_evidence(
    payload: Mapping[str, object],
    archive: Mapping[str, object] | None,
    failures: list[str],
) -> None:
    if payload.get("status") not in {"BUILT", "ACTIVATED"}:
        failures.append("STATUS_NOT_PASSED")
    if payload.get("build_passed") is not True:
        failures.append("STATUS_NOT_PASSED")
    generation = payload.get("generation")
    projection = payload.get("projection")
    reduction = payload.get("reduction")
    deterministic = payload.get("deterministic")
    if not isinstance(generation, Mapping):
        failures.append("GENERATION_INVALID")
    else:
        build_id = generation.get("build_id")
        if not isinstance(build_id, str) or _BUILD_ID_RE.fullmatch(build_id) is None:
            failures.append("GENERATION_INVALID")
        if generation.get("db_filename") != DB_FILENAME:
            failures.append("GENERATION_INVALID")
        if not _is_hex64(generation.get("db_sha256")):
            failures.append("GENERATION_INVALID")
        if not _is_hex64(generation.get("projection_digest")):
            failures.append("GENERATION_INVALID")
        if generation.get("projection_manifest") != PROJECTION_MANIFEST_NAME:
            failures.append("GENERATION_INVALID")
        if not _is_hex64(generation.get("projection_manifest_sha256")):
            failures.append("GENERATION_INVALID")
        validation = generation.get("validation")
        if not isinstance(validation, Mapping) or validation.get("valid") is not True:
            failures.append("GENERATION_VALIDATION_INVALID")
        elif not (
            _nonnegative_int(validation.get("session_turn_count"))
            and _nonnegative_int(validation.get("document_count"))
            and isinstance(validation.get("schema_version"), str)
            and bool(validation.get("schema_version"))
        ):
            failures.append("GENERATION_VALIDATION_INVALID")
    if not isinstance(projection, Mapping):
        failures.append("PROJECTION_INVALID")
    else:
        total = projection.get("conversations_total")
        post = projection.get("conversations_post_tombstone")
        included = projection.get("conversations_included")
        excluded = projection.get("conversations_excluded")
        turns_scanned = projection.get("turns_scanned_post_tombstone")
        turns_indexed = projection.get("turns_indexed")
        tombstoned = projection.get("tombstoned_sessions")
        if not all(
            _nonnegative_int(value)
            for value in (
                total,
                post,
                included,
                excluded,
                turns_scanned,
                turns_indexed,
                tombstoned,
            )
        ):
            failures.append("PROJECTION_INVALID")
        else:
            assert isinstance(total, int)
            assert isinstance(post, int)
            assert isinstance(included, int)
            assert isinstance(excluded, int)
            assert isinstance(turns_scanned, int)
            assert isinstance(turns_indexed, int)
            if not (
                total >= post >= included >= 0
                and excluded == post - included
                and turns_scanned >= turns_indexed >= 0
            ):
                failures.append("PROJECTION_COUNTS_INVALID")
            if isinstance(generation, Mapping):
                validation = generation.get("validation")
                if (
                    isinstance(validation, Mapping)
                    and validation.get("session_turn_count") != turns_indexed
                ):
                    failures.append("VALIDATION_COUNT_MISMATCH")
    citations = payload.get("citations")
    citation_ids: set[str] = set()
    citation_turns = 0
    citations_ok = False
    if archive is not None:
        citations_ok, citation_ids, citation_turns = _citations_valid(
            citations, archive
        )
    if not citations_ok:
        failures.append("CITATIONS_INVALID")
    excluded_records = payload.get("excluded_records")
    excluded_ids: set[str] = set()
    if not isinstance(excluded_records, list):
        failures.append("EXCLUDED_RECORDS_INVALID")
    else:
        for record in excluded_records:
            if not isinstance(record, Mapping):
                failures.append("EXCLUDED_RECORDS_INVALID")
                break
            record_id = record.get("record_id")
            if (
                not isinstance(record_id, str)
                or not record_id
                or record_id in excluded_ids
            ):
                failures.append("EXCLUDED_RECORDS_INVALID")
                break
            excluded_ids.add(record_id)
    if isinstance(projection, Mapping):
        included_count = projection.get("conversations_included")
        excluded_count = projection.get("conversations_excluded")
        turns_indexed = projection.get("turns_indexed")
        if _nonnegative_int(included_count) and citations_ok:
            if len(citation_ids) != included_count:
                failures.append("CITATIONS_COUNT_MISMATCH")
        if _nonnegative_int(turns_indexed) and citations_ok:
            if citation_turns != turns_indexed:
                failures.append("CITATIONS_COUNT_MISMATCH")
        if _nonnegative_int(excluded_count) and isinstance(excluded_records, list):
            if len(excluded_records) != excluded_count:
                failures.append("EXCLUDED_RECORDS_INVALID")
        if citation_ids and excluded_ids and citation_ids & excluded_ids:
            failures.append("CITATIONS_EXCLUDED_OVERLAP")
    if (
        not isinstance(reduction, Mapping)
        or reduction.get("enforced") is not True
        or reduction.get("dry_run") is not False
        or reduction.get("operator_authorized") is not True
        or reduction.get("operator_gate_required") is not False
    ):
        failures.append("REDUCTION_INVALID")
    if (
        not isinstance(deterministic, Mapping)
        or deterministic.get("fixed_clock") is not True
    ):
        failures.append("DETERMINISTIC_INVALID")
    else:
        try:
            _parse_timestamp(deterministic.get("built_at"), label="built_at")
        except ValueError:
            failures.append("DETERMINISTIC_INVALID")
        if isinstance(generation, Mapping) and deterministic.get(
            "projection_digest"
        ) != generation.get("projection_digest"):
            failures.append("DETERMINISTIC_INVALID")


def _validate_rollback_evidence(
    payload: Mapping[str, object],
    failures: list[str],
) -> None:
    if (
        payload.get("status") != "ROLLED_BACK"
        or payload.get("rollback_passed") is not True
    ):
        failures.append("STATUS_NOT_PASSED")
    if payload.get("original_unchanged") is not True:
        failures.append("ORIGINAL_NOT_UNCHANGED")
    if payload.get("generation_hash_verified") is not True:
        failures.append("GENERATION_HASH_NOT_VERIFIED")
    build_id = payload.get("build_id")
    if (
        not isinstance(build_id, str)
        or _BUILD_ID_RE.fullmatch(build_id) is None
        or payload.get("source_build_id") != build_id
    ):
        failures.append("BUILD_ID_INVALID")
    if payload.get("refusal_code") is not None:
        failures.append("ROLLBACK_REFUSED")
    generation = payload.get("generation")
    if not isinstance(generation, Mapping):
        failures.append("GENERATION_INVALID")
    else:
        if generation.get("db_filename") != DB_FILENAME:
            failures.append("GENERATION_INVALID")
        if not _is_hex64(generation.get("db_sha256")):
            failures.append("GENERATION_INVALID")
        if not _is_hex64(generation.get("projection_digest")):
            failures.append("GENERATION_INVALID")
        if (
            not _is_hex64(payload.get("verified_db_sha256"))
            or payload.get("verified_db_sha256") != generation.get("db_sha256")
        ):
            failures.append("GENERATION_HASH_NOT_VERIFIED")
    activation = payload.get("activation")
    if not isinstance(activation, Mapping):
        failures.append("ACTIVATION_INVALID")
    else:
        if activation.get("status") != "ROLLED_BACK":
            failures.append("ACTIVATION_INVALID")
        if isinstance(generation, Mapping) and activation.get(
            "db_sha256"
        ) != generation.get("db_sha256"):
            failures.append("ACTIVATION_INVALID")
        if payload.get("build_id") not in (None, activation.get("build_id")):
            failures.append("ACTIVATION_INVALID")
    tombstoned = payload.get("tombstoned_sessions")
    if not isinstance(tombstoned, list) or not all(
        isinstance(item, Mapping)
        and isinstance(item.get("silo"), str)
        and isinstance(item.get("session_id"), str)
        for item in tombstoned
    ):
        failures.append("TOMBSTONE_LIST_INVALID")


def _validate_canary_evidence(
    payload: Mapping[str, object],
    failures: list[str],
) -> None:
    if payload.get("status") != "PASS" or payload.get("canary_passed") is not True:
        failures.append("STATUS_NOT_PASSED")
    checks = payload.get("checks")
    if not isinstance(checks, Mapping) or set(checks) != CANARY_CHECK_NAMES:
        failures.append("CHECKS_INVALID")
    if not isinstance(checks, Mapping) or not all(
        isinstance(value, bool) and value is True
        for value in checks.values()
    ):
        failures.append("CHECKS_NOT_ALL_TRUE")
    if payload.get("failures") != []:
        failures.append("CHECKS_NOT_ALL_TRUE")
    rollback = payload.get("rollback")
    if (
        not isinstance(rollback, Mapping)
        or rollback.get("status") != "ROLLED_BACK"
        or rollback.get("original_unchanged") is not True
        or rollback.get("tombstone_filtered") is not True
        or rollback.get("direct_activation_refused") is not True
        or rollback.get("error") is not None
    ):
        failures.append("ROLLBACK_CHECK_FAILED")
    elif not isinstance(rollback.get("replacement_build_id"), str):
        failures.append("ROLLBACK_CHECK_FAILED")
    baseline_digest = payload.get("baseline_projection_digest")
    filtered_digest = payload.get("filtered_projection_digest")
    if (
        not _is_hex64(baseline_digest)
        or not _is_hex64(filtered_digest)
        or baseline_digest == filtered_digest
    ):
        failures.append("PROJECTION_DIGEST_INVALID")
    session_id = payload.get("canary_session_id")
    if not isinstance(session_id, str) or not session_id:
        failures.append("CANARY_SESSION_INVALID")
    if payload.get("canary_record_id") != session_id:
        failures.append("CANARY_SESSION_INVALID")
    tombstone_key = payload.get("tombstone_key")
    if (
        not isinstance(tombstone_key, list)
        or len(tombstone_key) != 2
        or not all(isinstance(item, str) and item for item in tombstone_key)
    ):
        failures.append("CANARY_SESSION_INVALID")
    remaining = payload.get("remaining_sessions")
    if not isinstance(remaining, list) or not all(
        isinstance(item, str) and item for item in remaining
    ):
        failures.append("CANARY_SESSION_INVALID")


def _validate_evidence_payload(
    name: str,
    payload: Mapping[str, object],
    *,
    citation_summary: Mapping[str, object] | None,
    now: datetime,
    max_age_seconds: int,
) -> tuple[dict[str, object] | None, dict[str, object] | None, list[str]]:
    failures: list[str] = []
    archive_raw = payload.get("archive")
    archive_valid = _archive_summary_valid(archive_raw)
    if not archive_valid:
        failures.append("ARCHIVE_INVALID")
    archive = archive_raw if archive_valid and isinstance(archive_raw, Mapping) else None
    citation_raw = payload.get("citation")
    if not _citation_summary_valid(citation_raw):
        failures.append("CITATION_INVALID")
    if citation_summary is not None and citation_raw != citation_summary:
        failures.append("CITATION_MISMATCH")
    timestamp_failure = _evidence_timestamp_failure(
        payload, now=now, max_age_seconds=max_age_seconds
    )
    if timestamp_failure is not None:
        failures.append(timestamp_failure)
    if name == "archive_preflight":
        _validate_preflight_evidence(payload, archive, failures)
    elif name == "archive_projection":
        _validate_build_evidence(payload, archive, failures)
    elif name == "archive_rollback":
        _validate_rollback_evidence(payload, failures)
    elif name == "tombstone_canary":
        _validate_canary_evidence(payload, failures)
    citation_record = citation_raw if isinstance(citation_raw, Mapping) else None
    return archive, citation_record, sorted(set(failures))


def evaluate_session_enablement_gates(
    config_path: str | Path,
    *,
    citation_record_path: str | Path | None,
    preflight_report_path: str | Path | None,
    projection_report_path: str | Path | None,
    rollback_report_path: str | Path | None,
    canary_report_path: str | Path | None,
    erasure_probe_path: str | Path | None = None,
    waiver_path: str | Path | None = None,
    evaluated_at: str | None = None,
    clock: Callable[[], datetime | str] | None = None,
    max_age_seconds: int | None = None,
    key_file: str | Path | None = None,
) -> dict[str, object]:
    """Evaluate all session enablement gates and return a content-safe report."""

    signing_key = _load_signing_key(key_file)
    current = _clock_now(clock)
    max_age = _resolve_max_age(max_age_seconds)
    started = time.monotonic()
    if evaluated_at is not None:
        evaluated_dt = _validate_freshness(
            evaluated_at,
            label="evaluated_at",
            now=current,
            max_age_seconds=max_age,
        )
    else:
        evaluated_dt = current
    evaluated_value = evaluated_dt.replace(microsecond=0).isoformat()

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

    citation_summary = None
    try:
        citation_summary = load_citation_decision(citation_record_path, now=current)
        gates["citation_record"] = _gate(
            "PASS",
            "CITATION_RECORDED",
            record_fingerprint=citation_summary["record_fingerprint"],
            scheme=citation_summary["scheme"],
        )
    except CoreError as exc:
        gates["citation_record"] = _gate(
            "FAIL", exc.reason or "CITATION_RECORD_INVALID"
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
    archives: dict[str, dict[str, object] | None] = {}
    evidence_citation_record: dict[str, dict[str, object] | None] = {}
    report_fingerprints: dict[str, str | None] = {}
    all_evidence_passed = True
    for name, path, expected_kind, statuses, status_field in evidence_specs:
        payload, reason = _load_evidence(
            path,
            label=name,
            expected_kind=expected_kind,
            accepted_statuses=statuses,
            status_field=status_field,
            signing_key=signing_key,
        )
        if payload is None:
            all_evidence_passed = False
            gates[name] = _gate("FAIL", reason or f"{name.upper()}_INVALID")
            identities[name] = (None, None)
            archives[name] = None
            evidence_citation_record[name] = None
            report_fingerprints[name] = None
            continue
        archive, citation_record, failures = _validate_evidence_payload(
            name,
            payload,
            citation_summary=citation_summary,
            now=current,
            max_age_seconds=max_age,
        )
        if failures:
            all_evidence_passed = False
            gates[name] = _gate(
                "FAIL",
                f"{name.upper()}_{failures[0]}",
                failed_checks=failures,
            )
            identities[name] = (None, None)
            archives[name] = None
            evidence_citation_record[name] = None
            report_fingerprints[name] = None
            continue
        assert archive is not None and citation_record is not None
        manifest_sha = str(archive["manifest_sha256"])
        citation_fp = str(citation_record["record_fingerprint"])
        identities[name] = (manifest_sha, citation_fp)
        archives[name] = archive
        evidence_citation_record[name] = citation_record
        report_fingerprints[name] = str(payload[REPORT_FINGERPRINT_FIELD])
        gates[name] = _gate(
            "PASS",
            f"{name.upper()}_PASSED",
            archive_manifest_sha256=manifest_sha,
            citation_record_fingerprint=citation_fp,
            report_fingerprint=report_fingerprints[name],
            evidence_generated_at=str(payload["generated_at"]),
            failed_checks=[],
        )

    manifest_shas = {
        value[0] for value in identities.values() if value[0] is not None
    }
    citation_fps = {
        value[1] for value in identities.values() if value[1] is not None
    }
    archives_consistent = (
        all(value is not None for value in archives.values())
        and len({_canonical_json(value) for value in archives.values()}) == 1
    )
    citation_consistent = (
        all(value is not None for value in evidence_citation_record.values())
        and len({_canonical_json(value) for value in evidence_citation_record.values()}) == 1
    )
    consistent = (
        all_evidence_passed
        and citation_summary is not None
        and len(manifest_shas) == 1
        and len(citation_fps) == 1
        and archives_consistent
        and citation_consistent
    )
    if citation_summary is not None and consistent:
        if citation_fps != {citation_summary["record_fingerprint"]}:
            consistent = False
        if len({_canonical_json(value) for value in evidence_citation_record.values()}) == 1:
            sample_citation_record = next(
                value for value in evidence_citation_record.values() if value is not None
            )
            if sample_citation_record != citation_summary:
                consistent = False
    if consistent:
        gates["archive_evidence_consistency"] = _gate(
            "PASS",
            "ARCHIVE_EVIDENCE_CONSISTENT",
            archive_manifest_sha256=next(iter(manifest_shas)),
            citation_record_fingerprint=next(iter(citation_fps)),
            evidence_report_fingerprints=sorted(
                value for value in report_fingerprints.values() if value
            ),
        )
    else:
        gates["archive_evidence_consistency"] = _gate(
            "FAIL",
            "ARCHIVE_EVIDENCE_MISMATCH",
        )

    if waiver_path is not None:
        try:
            waiver = load_backup_erasure_waiver(waiver_path, signing_key=signing_key)
            _validate_freshness(
                waiver["recorded_at"],
                label="backup erasure waiver recorded_at",
                now=current,
                max_age_seconds=max_age,
            )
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
            probe_failures: list[str] = []
            if probe.get("kind") != "backup-adapter-probe":
                probe_failures.append("KIND_INVALID")
            if not _verify_fingerprint(
                probe, PROBE_FINGERPRINT_FIELD, signing_key=signing_key
            ):
                probe_failures.append("PROBE_FINGERPRINT_INVALID")
            if (
                probe.get("status") != "READY"
                or probe.get("verified_capable") is not True
                or probe.get("delete_or_rewrite_supported") is not True
                or probe.get("verify_supported") is not True
                or probe.get("content_safe") is not True
                or probe.get("erasure_passed") is not False
            ):
                probe_failures.append("PROBE_FLAGS_INVALID")
            if (
                configured_adapter is None
                or probe.get("adapter") != configured_adapter
                or probe.get("input_fingerprint") != expected_binding
            ):
                probe_failures.append("PROBE_BINDING_MISMATCH")
            timestamp_failure = _evidence_timestamp_failure(
                probe, now=current, max_age_seconds=max_age
            )
            if timestamp_failure is not None:
                probe_failures.append(timestamp_failure)
            if probe_failures:
                gates["backup_erasure"] = _gate(
                    "FAIL",
                    "ERASURE_PROBE_MISMATCH",
                    configured_adapter=configured_adapter,
                    failed_checks=sorted(set(probe_failures)),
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
                    probe_fingerprint=probe.get(PROBE_FINGERPRINT_FIELD),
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
        gate.get("status") == "PASS"
        or (name == "backup_erasure" and gate.get("status") == "WAIVED")
        for name, gate in gates.items()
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
        "evaluated_at": evaluated_value,
        "content_safe": True,
    }
    report = _with_fingerprint(
        report, GATE_FINGERPRINT_FIELD, signing_key=signing_key
    )
    from ..telemetry.writers import emit_ops_event_for_config_path

    gate_fingerprint = report.get(GATE_FINGERPRINT_FIELD)
    emit_ops_event_for_config_path(
        config_path,
        "session_enablement",
        status="ok" if ready else "error",
        error_code=None if ready else "POLICY_VIOLATION",
        duration_ms=(time.monotonic() - started) * 1000.0,
        receipt_fingerprint=gate_fingerprint
        if isinstance(gate_fingerprint, str) and len(gate_fingerprint) == 64
        else None,
    )
    return report


def _validate_gate_report_structure(
    report: Mapping[str, object],
    *,
    now: datetime,
    max_age_seconds: int,
    signing_key: bytes,
) -> None:
    if report.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("gate report schema is unsupported")
    if report.get("kind") != GATE_KIND:
        raise ValueError("report is not a session enablement gate report")
    if not _verify_fingerprint(
        report, GATE_FINGERPRINT_FIELD, signing_key=signing_key
    ):
        raise ValueError("gate report fingerprint is invalid")
    if report.get("content_safe") is not True:
        raise ValueError("gate report is not content-safe")
    _validate_freshness(
        report.get("evaluated_at"),
        label="gate report evaluated_at",
        now=now,
        max_age_seconds=max_age_seconds,
    )
    if not _is_hex64(report.get("config_fingerprint")):
        raise ValueError("gate report config fingerprint is invalid")
    if not isinstance(report.get("silo"), str) or not report.get("silo"):
        raise ValueError("gate report silo is invalid")
    warnings = report.get("warnings")
    if not isinstance(warnings, list) or not all(
        isinstance(item, str) for item in warnings
    ):
        raise ValueError("gate report warnings are invalid")
    gates = report.get("gates")
    if not isinstance(gates, Mapping):
        raise ValueError("gate report gates are missing")
    if set(gates) != REQUIRED_GATE_KEYS:
        raise ValueError("gate report gates are incomplete")
    derived_ready = True
    identities: set[str] = set()
    citation_fingerprints: set[str] = set()
    for key, gate in gates.items():
        if not isinstance(gate, Mapping):
            raise ValueError(f"gate report gate {key} is invalid")
        status = gate.get("status")
        reason = gate.get("reason")
        allowed_statuses = (
            {"PASS", "WAIVED", "FAIL"}
            if key == "backup_erasure"
            else {"PASS", "FAIL"}
        )
        if status not in allowed_statuses:
            raise ValueError(f"gate report gate {key} status is invalid")
        if status == "WAIVED" and key != "backup_erasure":
            raise ValueError(f"gate report gate {key} cannot be waived")
        if not isinstance(reason, str) or not reason:
            raise ValueError(f"gate report gate {key} reason is invalid")
        if status == "FAIL":
            derived_ready = False
            continue
        if key in _EVIDENCE_GATE_KEYS:
            if not _is_hex64(gate.get("report_fingerprint")):
                raise ValueError(
                    f"gate report gate {key} evidence fingerprint is invalid"
                )
            if not _is_hex64(gate.get("archive_manifest_sha256")) or not _is_hex64(
                gate.get("citation_record_fingerprint")
            ):
                raise ValueError(
                    f"gate report gate {key} archive identity is invalid"
                )
            identities.add(str(gate["archive_manifest_sha256"]))
            citation_fingerprints.add(str(gate["citation_record_fingerprint"]))
        elif key == "citation_record":
            if not _is_hex64(gate.get("record_fingerprint")):
                raise ValueError("gate report CITATION fingerprint is invalid")
        elif key == "archive_evidence_consistency":
            if not _is_hex64(gate.get("archive_manifest_sha256")) or not _is_hex64(
                gate.get("citation_record_fingerprint")
            ):
                raise ValueError("gate report archive identity is invalid")
            identities.add(str(gate["archive_manifest_sha256"]))
            citation_fingerprints.add(str(gate["citation_record_fingerprint"]))
        elif key == "sessions_currently_disabled":
            if gate.get("reason") != "SESSIONS_DISABLED":
                raise ValueError("gate report sessions-disabled gate is invalid")
        elif key == "backup_erasure":
            if gate.get("erasure_passed") is not False:
                raise ValueError("gate report backup erasure gate is invalid")
            if status == "PASS":
                if (
                    not _is_hex64(gate.get("probe_fingerprint"))
                    or gate.get("reason") != "ERASURE_ADAPTER_READY"
                    or gate.get("erasure_status") != "ADAPTER_READY"
                ):
                    raise ValueError("gate report probe fingerprint is invalid")
            else:
                if (
                    not _is_hex64(gate.get("waiver_fingerprint"))
                    or gate.get("erasure_verified") is not False
                    or gate.get("erasure_status") != "UNSUPPORTED"
                    or gate.get("waiver_recorded") is not True
                    or gate.get("reason") != "OPERATOR_WAIVER_RECORDED"
                    or not isinstance(gate.get("operator"), str)
                    or not str(gate.get("operator")).strip()
                ):
                    raise ValueError("gate report waiver fingerprint is invalid")
    if report.get("overall_status") != READY_FOR_OPERATOR_APPROVAL:
        raise ValueError("session enablement gates are not ready")
    if report.get("ready_for_operator_approval") is not True:
        raise ValueError("session enablement gates are not ready")
    if not derived_ready:
        raise ValueError("gate report readiness does not match its gate statuses")
    if gates["archive_evidence_consistency"].get("status") != "PASS":
        raise ValueError("gate report consistency gate is not passed")
    if len(identities) != 1 or len(citation_fingerprints) != 1:
        raise ValueError("gate report archive identity is inconsistent")
    if gates["citation_record"].get("record_fingerprint") not in citation_fingerprints:
        raise ValueError("gate report CITATION identity is inconsistent")


def _load_gate_report(
    gate_report_path: str | Path,
    *,
    signing_key: bytes,
    now: datetime | None = None,
    max_age_seconds: int | None = None,
    clock: Callable[[], datetime | str] | None = None,
) -> dict[str, object]:
    current = now if now is not None else _clock_now(clock)
    max_age = _resolve_max_age(max_age_seconds)
    report = _load_json_file(gate_report_path, label="gate_report")
    if report.get("kind") != GATE_KIND:
        raise ValueError("report is not a session enablement gate report")
    if not _verify_fingerprint(
        report, GATE_FINGERPRINT_FIELD, signing_key=signing_key
    ):
        raise ValueError("gate report fingerprint is invalid")
    _validate_gate_report_structure(
        report,
        now=current,
        max_age_seconds=max_age,
        signing_key=signing_key,
    )
    return report


def _load_approval(
    approval_path: str | Path,
    *,
    signing_key: bytes,
    now: datetime | None = None,
    max_age_seconds: int | None = None,
    clock: Callable[[], datetime | str] | None = None,
) -> dict[str, object]:
    current = now if now is not None else _clock_now(clock)
    max_age = _resolve_max_age(max_age_seconds)
    approval = _load_json_file(approval_path, label="approval")
    if approval.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("session enablement approval schema is unsupported")
    if approval.get("kind") != APPROVAL_KIND:
        raise ValueError("document is not a session enablement approval")
    if approval.get("decision") != APPROVED:
        raise ValueError("session enablement approval decision is invalid")
    if approval.get("overall_status") != READY_FOR_OPERATOR_APPROVAL:
        raise ValueError("session enablement approval status is invalid")
    if approval.get("parity_verified") is not True:
        raise ValueError("session enablement approval lacks parity verification")
    if approval.get("content_safe") is not True:
        raise ValueError("session enablement approval is not content-safe")
    _validate_operator(approval.get("operator"))
    if not _is_hex64(approval.get("gate_fingerprint")):
        raise ValueError("session enablement approval gate fingerprint is invalid")
    warnings = approval.get("warnings")
    if not isinstance(warnings, list) or not all(
        isinstance(item, str) for item in warnings
    ):
        raise ValueError("session enablement approval warnings are invalid")
    note = approval.get("note")
    if not isinstance(note, str) or len(note) > 512:
        raise ValueError("session enablement approval note is invalid")
    if not _verify_fingerprint(
        approval, APPROVAL_FINGERPRINT_FIELD, signing_key=signing_key
    ):
        raise ValueError("session enablement approval fingerprint is invalid")
    _validate_freshness(
        approval.get("recorded_at"),
        label="approval recorded_at",
        now=current,
        max_age_seconds=max_age,
    )
    return approval


def record_session_enablement_approval(
    gate_report_path: str | Path,
    output_path: str | Path,
    *,
    operator: str,
    parity_verified: bool = False,
    note: str = "",
    timestamp: str | None = None,
    clock: Callable[[], datetime | str] | None = None,
    max_age_seconds: int | None = None,
    key_file: str | Path | None = None,
) -> dict[str, object]:
    """Persist an explicit operator approval bound to a READY gate report."""

    signing_key = _load_signing_key(key_file)
    current = _clock_now(clock)
    max_age = _resolve_max_age(max_age_seconds)
    gate_report = _load_gate_report(
        gate_report_path,
        signing_key=signing_key,
        now=current,
        max_age_seconds=max_age,
    )
    if parity_verified is not True:
        raise ValueError("operator must verify parity before approval")
    operator_value = _validate_operator(operator)
    if not isinstance(note, str) or len(note) > 512:
        raise ValueError("note must be a bounded string")
    if timestamp is None:
        recorded_dt = current
    else:
        recorded_dt = _validate_freshness(
            timestamp,
            label="approval timestamp",
            now=current,
            max_age_seconds=max_age,
        )
    artifact: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "kind": APPROVAL_KIND,
        "decision": APPROVED,
        "operator": operator_value,
        "recorded_at": recorded_dt.astimezone(timezone.utc)
        .replace(microsecond=0)
        .isoformat(),
        "gate_fingerprint": gate_report[GATE_FINGERPRINT_FIELD],
        "overall_status": READY_FOR_OPERATOR_APPROVAL,
        "parity_verified": True,
        "warnings": list(gate_report.get("warnings", []) or []),
        "note": note,
        "content_safe": True,
    }
    artifact = _with_fingerprint(
        artifact, APPROVAL_FINGERPRINT_FIELD, signing_key=signing_key
    )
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
    clock: Callable[[], datetime | str] | None = None,
    max_age_seconds: int | None = None,
    key_file: str | Path | None = None,
) -> dict[str, object]:
    """Write a validated config with sessions enabled after explicit approval."""

    signing_key = _load_signing_key(key_file)
    current = _clock_now(clock)
    max_age = _resolve_max_age(max_age_seconds)
    config_file = Path(config_path)
    loaded = load_config(config_file).config
    if loaded.sessions.enabled:
        raise ValueError("sessions are already enabled in the input config")
    started = time.monotonic()
    config_fingerprint = _sha256_text(_canonical_json(loaded.to_dict()))
    settings_payload = _load_settings(settings)
    gate_report = _load_gate_report(
        gate_report_path,
        signing_key=signing_key,
        now=current,
        max_age_seconds=max_age,
    )
    approval = _load_approval(
        approval_path,
        signing_key=signing_key,
        now=current,
        max_age_seconds=max_age,
    )
    if approval.get("gate_fingerprint") != gate_report.get(GATE_FINGERPRINT_FIELD):
        raise ValueError("approval does not match the gate report")
    if gate_report.get("config_fingerprint") != config_fingerprint:
        raise ValueError("gate report does not match the current configuration")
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
    result_payload = {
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
        "parity_verified": True,
        "settings_fingerprint": _sha256_text(_canonical_json(settings_payload)),
        "restart_required": True,
        "content_safe": True,
    }
    from ..telemetry.writers import emit_ops_event_for_config_path

    artifact = result_payload.get("output_sha256")
    emit_ops_event_for_config_path(
        config_path,
        "session_enablement",
        status="ok",
        duration_ms=(time.monotonic() - started) * 1000.0,
        receipt_fingerprint=gate_report.get(GATE_FINGERPRINT_FIELD)
        if isinstance(gate_report.get(GATE_FINGERPRINT_FIELD), str)
        and len(str(gate_report.get(GATE_FINGERPRINT_FIELD))) == 64
        else None,
        artifact_fingerprint=artifact if isinstance(artifact, str) else None,
    )
    return result_payload


def rollback_session_enablement(
    config_path: str | Path,
    *,
    output_path: str | Path,
    previous_config_path: str | Path | None = None,
) -> dict[str, object]:
    """Write a validated rollback config with sessions disabled."""

    started = time.monotonic()
    config_file = Path(config_path)
    load_config(config_file)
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
    result_payload = {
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
    from ..telemetry.writers import emit_ops_event_for_config_path

    artifact = result_payload.get("output_sha256")
    emit_ops_event_for_config_path(
        config_path,
        "session_enablement",
        status="ok",
        duration_ms=(time.monotonic() - started) * 1000.0,
        artifact_fingerprint=artifact if isinstance(artifact, str) else None,
    )
    return result_payload


__all__ = [
    "APPLY_KIND",
    "APPROVAL_FINGERPRINT_FIELD",
    "APPROVAL_KIND",
    "APPROVED",
    "BLOCKED",
    "DEFAULT_MAX_AGE_SECONDS",
    "GATE_FINGERPRINT_FIELD",
    "GATE_KIND",
    "MAX_ALLOWED_AGE_SECONDS",
    "READY_FOR_OPERATOR_APPROVAL",
    "ROLLBACK_KIND",
    "SCHEMA_VERSION",
    "apply_session_enablement",
    "evaluate_session_enablement_gates",
    "record_session_enablement_approval",
    "rollback_session_enablement",
    "validate_session_enablement_settings",
]
