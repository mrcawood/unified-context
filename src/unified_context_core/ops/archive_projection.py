"""Archive projection tooling (repository/offline scope).

This module implements the operator-gated canonical archive projection path:

* archive citation decision validation (manifest path, shard sha256, record identifier);
* preflight/dry-run (no writes) over a ``conversation-archive-v1`` archive;
* reduced projection build into a side-by-side SQLite generation with a
  content-free projection manifest and resolution-ready archive citations;
* deterministic build (fixed clock/``built_at``), rollback, and drop helpers;
* isolated tombstone canary check (baseline -> tombstone -> filtered ->
  rollback through tombstone reconciliation).

No live personal archive path, raw export directory, or host-specific path is
referenced in core.  Reports are content-free: they carry counts, hashes,
record identifiers, and policy tokens only, never conversation text, titles,
prompts, or raw paths.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import time
from typing import Mapping, Sequence

from ..archive_reduction import archive_records, filter_archive_batch
from ..config import load_config
from ..connectors.base import ConnectorBatch, SystemClock
from ..connectors.conversation_archive import (
    ARCHIVE_SCHEMA_VERSION,
    ArchiveCitation,
    MANIFEST_NAME,
)
from ..connectors.registry import collect_source
from ..errors import CoreError, ErrorCode
from ..models import CoreConfig, SourceConfig
from ..report_auth import (
    ReportAuthenticationError,
    load_report_signing_key,
    verify_keyed_fingerprint,
    with_keyed_fingerprint,
)
from ..policy.reduction import (
    ReductionContext,
    assert_content_safe_plan,
    build_reduction_plan,
)
from ..screening import (
    SCREENING_PERMISSIVE_ACK_OPTION,
    SCREENING_PRESET_OPTION,
    resolve_screening_settings,
)
from ..sessions.reconciliation import TombstoneReconciler
from ..sessions.tombstones import TombstoneStore
from ..storage.activation import SQLiteActivation
from ..storage.build_planner import StorageBuildPlanner, metadata_for_plan
from ..storage.sqlite import (
    DB_FILENAME,
    SQLiteIndexAdmin,
    SQLiteIndexReader,
    SQLiteIndexWriter,
    file_sha256,
)
from .reduction_review import load_reduction_rule_pack

SCHEMA_VERSION = "1.0.0"
PREFLIGHT_KIND = "archive-projection-preflight"
BUILD_KIND = "archive-projection-build"
ROLLBACK_KIND = "archive-projection-rollback"
DROP_KIND = "archive-projection-drop"
CANARY_KIND = "archive-projection-tombstone-canary"
PROJECTION_MANIFEST_KIND = "archive-projection-manifest"
PROJECTION_MANIFEST_NAME = "projection.json"
CITATION_KIND = "archive-citation-decision"
CITATION_DECISION_ID = "archive-citation"
CITATION_REQUIRED_SCHEME = ("manifest_path", "shard_sha256", "record_id")
CITATION_ALLOWED_SCHEME = frozenset(
    {"manifest_path", "shard_sha256", "record_id", "shard_path", "turn_id"}
)
CITATION_FORMAT = (
    "manifest_path#sha256=<manifest_sha256>;"
    "shard_path#sha256=<shard_sha256>;record=<record_id>;turn=<turn_id>"
)
CITATION_FUTURE_SKEW_SECONDS = 300
REPORT_FINGERPRINT_FIELD = "report_fingerprint"
MANIFEST_FINGERPRINT_FIELD = "manifest_fingerprint"
CANARY_CHECK_NAMES = frozenset(
    {
        "baseline_readable",
        "baseline_activated",
        "filtered_activated",
        "tombstoned_removed",
        "tombstoned_absent_from_generation",
        "remaining_sessions_present",
        "rollback_filtered",
        "original_unchanged",
        "tombstone_survives_rollback",
    }
)
_BUILD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_JSON_BYTES = 8 * 1024 * 1024
_RAW_EXPORT_NAME_RE = re.compile(r"^conversations(?:-[0-9]+)?\.json$")


def _error(
    reason: str,
    message: str,
    *,
    field_name: str | None = None,
    code: ErrorCode = ErrorCode.POLICY_VIOLATION,
) -> CoreError:
    return CoreError(code, message, field_name=field_name, reason=reason)


class FixedClock:
    """Deterministic clock for reproducible projection builds/canaries."""

    def __init__(self, value: str) -> None:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError("fixed clock timestamp must include timezone")
        self._value = parsed.astimezone(timezone.utc)

    def now(self) -> datetime:
        return self._value


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().replace(microsecond=0).isoformat()


def _load_signing_key(key_file: str | Path | None) -> bytes:
    try:
        return load_report_signing_key(key_file)
    except ReportAuthenticationError as exc:
        raise _error(
            exc.reason,
            str(exc),
            field_name=exc.field_name,
        ) from None


def _with_report_fingerprint(
    payload: dict[str, object], *, signing_key: bytes
) -> dict[str, object]:
    return with_keyed_fingerprint(
        payload,
        REPORT_FINGERPRINT_FIELD,
        signing_key=signing_key,
    )


def _with_manifest_fingerprint(
    payload: dict[str, object], *, signing_key: bytes
) -> dict[str, object]:
    return with_keyed_fingerprint(
        payload,
        MANIFEST_FINGERPRINT_FIELD,
        signing_key=signing_key,
    )


def _read_json_object(path: str | Path, *, label: str, reason: str) -> dict[str, object]:
    target = Path(path)
    try:
        info = target.lstat()
    except OSError:
        raise _error(reason, f"{label} is unavailable", field_name=label) from None
    if target.is_symlink() or not target.is_file():
        raise _error(reason, f"{label} must be a regular file", field_name=label)
    if info.st_size > _MAX_JSON_BYTES:
        raise _error(reason, f"{label} is too large", field_name=label)
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise _error(reason, f"{label} is not valid JSON", field_name=label) from None
    if not isinstance(payload, dict):
        raise _error(reason, f"{label} must be an object", field_name=label)
    return payload


def validate_citation_decision(
    payload: object,
    *,
    now: datetime | str | None = None,
) -> dict[str, object]:
    """Validate a recorded archive citation decision."""

    if not isinstance(payload, Mapping):
        raise _error(
            "CITATION_RECORD_INVALID",
            "archive citation decision record must be an object",
            field_name="citation_record",
        )
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise _error(
            "CITATION_RECORD_INVALID",
            "archive citation decision record schema is unsupported",
            field_name="citation_record.schema_version",
        )
    if payload.get("kind") != CITATION_KIND:
        raise _error(
            "CITATION_RECORD_INVALID",
            "document is not a archive citation decision record",
            field_name="citation_record.kind",
        )
    if payload.get("decision_id") != CITATION_DECISION_ID:
        raise _error(
            "CITATION_RECORD_INVALID",
            "archive citation decision id is invalid",
            field_name="citation_record.decision_id",
        )
    if payload.get("status") != "ACCEPTED":
        raise _error(
            "CITATION_RECORD_INVALID",
            "archive citation decision must be recorded as ACCEPTED",
            field_name="citation_record.status",
        )
    recorded_at = payload.get("recorded_at")
    if not isinstance(recorded_at, str) or not recorded_at:
        raise _error(
            "CITATION_RECORD_INVALID",
            "archive citation decision recorded_at is required",
            field_name="citation_record.recorded_at",
        )
    try:
        parsed_recorded = datetime.fromisoformat(recorded_at)
    except ValueError:
        raise _error(
            "CITATION_RECORD_INVALID",
            "archive citation decision recorded_at is invalid",
            field_name="citation_record.recorded_at",
        ) from None
    if parsed_recorded.tzinfo is None:
        raise _error(
            "CITATION_RECORD_INVALID",
            "archive citation decision recorded_at must include timezone",
            field_name="citation_record.recorded_at",
        )
    if now is None:
        current = _utc_now()
    elif isinstance(now, str):
        try:
            current = datetime.fromisoformat(now)
        except ValueError:
            raise _error(
                "CITATION_RECORD_INVALID",
                "CITATION clock value is invalid",
                field_name="citation_record.recorded_at",
            ) from None
        if current.tzinfo is None:
            raise _error(
                "CITATION_RECORD_INVALID",
                "CITATION clock value must include timezone",
                field_name="citation_record.recorded_at",
            )
    elif isinstance(now, datetime):
        current = now
        if current.tzinfo is None:
            raise _error(
                "CITATION_RECORD_INVALID",
                "CITATION clock value must include timezone",
                field_name="citation_record.recorded_at",
            )
    else:
        raise _error(
            "CITATION_RECORD_INVALID",
            "CITATION clock value is invalid",
            field_name="citation_record.recorded_at",
        )
    if parsed_recorded.astimezone(timezone.utc) > (
        current.astimezone(timezone.utc)
        + timedelta(seconds=CITATION_FUTURE_SKEW_SECONDS)
    ):
        raise _error(
            "CITATION_RECORD_INVALID",
            "archive citation decision recorded_at is in the future",
            field_name="citation_record.recorded_at",
        )
    scheme = payload.get("scheme")
    if not isinstance(scheme, list) or not all(
        isinstance(item, str) and item for item in scheme
    ):
        raise _error(
            "CITATION_RECORD_INVALID",
            "archive citation decision scheme must be an array of field names",
            field_name="citation_record.scheme",
        )
    if len(set(scheme)) != len(scheme):
        raise _error(
            "CITATION_RECORD_INVALID",
            "archive citation decision scheme contains duplicate fields",
            field_name="citation_record.scheme",
        )
    unknown_scheme = sorted(set(scheme) - CITATION_ALLOWED_SCHEME)
    if unknown_scheme:
        raise _error(
            "CITATION_RECORD_INVALID",
            "archive citation decision scheme contains unsupported fields",
            field_name="citation_record.scheme",
        )
    missing = [item for item in CITATION_REQUIRED_SCHEME if item not in scheme]
    if missing:
        raise _error(
            "CITATION_RECORD_INVALID",
            "archive citation scheme is incomplete",
            field_name="citation_record.scheme",
        )
    citation_format = payload.get("citation_format")
    if citation_format != CITATION_FORMAT:
        raise _error(
            "CITATION_RECORD_INVALID",
            "archive citation format is invalid",
            field_name="citation_record.citation_format",
        )
    operator = payload.get("recorded_by")
    if not isinstance(operator, str) or not operator.strip():
        raise _error(
            "CITATION_RECORD_INVALID",
            "archive citation decision recorder is invalid",
            field_name="citation_record.recorded_by",
        )
    body = {
        key: value
        for key, value in payload.items()
        if key != "record_fingerprint"
    }
    fingerprint = _sha256_text(_canonical_json(body))
    supplied = payload.get("record_fingerprint")
    if supplied is not None and supplied != fingerprint:
        raise _error(
            "CITATION_RECORD_INVALID",
            "archive citation decision record fingerprint does not match",
            field_name="citation_record.record_fingerprint",
        )
    return {
        "decision_id": CITATION_DECISION_ID,
        "status": "ACCEPTED",
        "recorded_at": parsed_recorded.astimezone(timezone.utc)
        .replace(microsecond=0)
        .isoformat(),
        "recorded_by": operator.strip(),
        "scheme": list(scheme),
        "citation_format": citation_format,
        "record_fingerprint": fingerprint,
        "content_safe": True,
    }


def load_citation_decision(
    path: str | Path | None,
    *,
    now: datetime | str | None = None,
) -> dict[str, object]:
    if path is None:
        raise _error(
            "CITATION_RECORD_REQUIRED",
            "archive citation decision record is required before projection",
            field_name="citation_record",
        )
    payload = _read_json_object(
        path, label="citation_record", reason="CITATION_RECORD_INVALID"
    )
    return validate_citation_decision(payload, now=now)


def _resolve_policy(config: CoreConfig) -> object:
    from ..conformance.runner import load_profile

    scope = config.policy_scopes[config.default_policy_ref]
    path = getattr(scope, "path", None)
    builtin = getattr(scope, "builtin", None) or "generic-v1"
    fail_closed = bool(getattr(scope, "fail_closed", True))
    try:
        if path is not None:
            return load_profile(Path(path)).policy
        return load_profile(str(builtin)).policy
    except Exception as exc:
        if fail_closed:
            if isinstance(exc, CoreError):
                raise
            raise _error(
                "POLICY_LOAD_FAILED",
                "configured policy could not be loaded",
                field_name="policy_scopes",
            ) from exc
        return load_profile("generic-v1").policy


def _projection_config(
    base: CoreConfig,
    *,
    archive_root: Path,
    source_id: str,
    work_dir: Path | None = None,
    tombstones_path: Path | None = None,
    sessions_enabled: bool | None = None,
) -> CoreConfig:
    candidate_source = next(
        (source for source in base.sources if source.id == source_id), None
    )
    if candidate_source is None:
        candidate_source = next(
            (source for source in base.sources if source.kind == "session"), None
        )
    screening_options: dict[str, object] = {}
    if candidate_source is not None:
        for option_key in (
            SCREENING_PRESET_OPTION,
            SCREENING_PERMISSIVE_ACK_OPTION,
        ):
            if option_key in candidate_source.options:
                screening_options[option_key] = candidate_source.options[option_key]
    archive_source = SourceConfig(
        id=source_id,
        kind="session",
        root=archive_root,
        required=True,
        options=screening_options,
    )
    index = base.index
    if work_dir is not None:
        index = replace(index, path=work_dir / DB_FILENAME)
    sessions = base.sessions
    updates: dict[str, object] = {}
    if tombstones_path is not None:
        updates["tombstones_path"] = tombstones_path
    if sessions_enabled is not None:
        updates["enabled"] = sessions_enabled
    if updates:
        sessions = replace(sessions, **updates)
    return replace(
        base,
        sources=(archive_source,),
        index=index,
        sessions=sessions,
    )


def _screening_report(
    source: SourceConfig, batch: ConnectorBatch
) -> dict[str, object]:
    """Content-safe screening summary for a projection scope."""

    settings = resolve_screening_settings(
        source.options, field_name="source.options"
    )
    return {
        "preset": settings.preset,
        "permissive_acknowledged": settings.permissive_acknowledged,
        "excluded_conversations": int(
            batch.stats.get("screening_excluded_conversations", 0)
        ),
    }


def _check_work_dir(work_dir: str | Path, archive_root: str | Path) -> Path:
    target = Path(work_dir)
    if target.is_symlink():
        raise _error(
            "WORK_DIR_UNSAFE",
            "projection work directory must not be a symlink",
            field_name="work_dir",
        )
    try:
        resolved_archive = Path(archive_root).resolve(strict=True)
    except OSError:
        raise _error(
            "SOURCE_UNAVAILABLE",
            "conversation archive root is unavailable",
            field_name="archive_root",
            code=ErrorCode.SOURCE_UNAVAILABLE,
        ) from None
    try:
        target.resolve().relative_to(resolved_archive)
    except ValueError:
        pass
    else:
        raise _error(
            "WORK_DIR_INSIDE_ARCHIVE",
            "projection work directory must be outside the archive root",
            field_name="work_dir",
        )
    return target


def _read_archive_manifest(
    archive_root: Path,
    *,
    source: SourceConfig,
    silo: str,
    policy: object,
    limits: object,
    tombstones: object,
) -> tuple[dict[str, object], str]:
    manifest_path = archive_root / MANIFEST_NAME
    if manifest_path.is_symlink() or not manifest_path.is_file():
        # Delegate typed errors (RAW_EXPORT_REFUSED, MANIFEST_MISSING) to the
        # connector without parsing raw export files here.
        collect_source(
            source,
            silo=silo,
            policy=policy,
            limits=limits,
            tombstones=tombstones,
        )
        raise _error(
            "MANIFEST_MISSING",
            "conversation archive manifest is missing",
            field_name="manifest",
            code=ErrorCode.SOURCE_UNAVAILABLE,
        )
    try:
        manifest_path.resolve(strict=True).relative_to(archive_root.resolve(strict=True))
    except (OSError, ValueError):
        raise _error(
            "SOURCE_CONTAINMENT",
            "conversation archive manifest escapes the archive root",
            field_name="manifest",
        ) from None
    try:
        info = manifest_path.lstat()
    except OSError:
        raise _error(
            "MANIFEST_MISSING",
            "conversation archive manifest is missing",
            field_name="manifest",
            code=ErrorCode.SOURCE_UNAVAILABLE,
        ) from None
    if info.st_size > _MAX_JSON_BYTES:
        raise _error(
            "FILE_TOO_LARGE",
            "conversation archive manifest exceeds its size limit",
            field_name="manifest",
        )
    raw = manifest_path.read_bytes()
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise _error(
            "MANIFEST_INVALID",
            "conversation archive manifest is not valid UTF-8 JSON",
            field_name="manifest",
        ) from None
    if not isinstance(payload, dict):
        raise _error(
            "MANIFEST_INVALID",
            "conversation archive manifest must be a JSON object",
            field_name="manifest",
        )
    if payload.get("schema_version") != ARCHIVE_SCHEMA_VERSION:
        raise _error(
            "ARCHIVE_SCHEMA_UNSUPPORTED",
            "conversation archive schema version is unsupported",
            field_name="manifest.schema_version",
        )
    return payload, hashlib.sha256(raw).hexdigest()


def _shards_summary(manifest: Mapping[str, object]) -> list[dict[str, object]]:
    raw_shards = manifest.get("shards")
    if not isinstance(raw_shards, list) or not raw_shards:
        raise _error(
            "MANIFEST_INVALID",
            "conversation archive manifest must declare canonical shards",
            field_name="manifest.shards",
        )
    result: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in raw_shards:
        if not isinstance(item, Mapping):
            raise _error(
                "MANIFEST_INVALID",
                "conversation archive shard entry must be an object",
                field_name="manifest.shards",
            )
        file_value = item.get("file")
        sha_value = item.get("sha256")
        records_value = item.get("records")
        if (
            not isinstance(file_value, str)
            or not file_value
            or isinstance(records_value, bool)
            or not isinstance(records_value, int)
            or records_value < 0
            or not isinstance(sha_value, str)
            or _HEX64_RE.fullmatch(sha_value) is None
        ):
            raise _error(
                "MANIFEST_INVALID",
                "conversation archive shard entry is invalid",
                field_name="manifest.shards",
            )
        if file_value in seen:
            raise _error(
                "DUPLICATE_SHARD_PATH",
                "conversation archive manifest lists a shard twice",
                field_name="manifest.shards",
            )
        seen.add(file_value)
        result.append(
            {
                "file": file_value,
                "sha256": sha_value,
                "records": records_value,
            }
        )
    return result


def _manifest_counts(manifest: Mapping[str, object]) -> dict[str, object]:
    counts = manifest.get("counts")
    if not isinstance(counts, Mapping):
        raise _error(
            "MANIFEST_INVALID",
            "conversation archive manifest counts are missing",
            field_name="manifest.counts",
        )
    result: dict[str, object] = {}
    for key, value in counts.items():
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value >= 0:
            result[str(key)] = value
        elif isinstance(value, Mapping):
            nested: dict[str, int] = {}
            for child_key, child in value.items():
                if (
                    isinstance(child_key, str)
                    and isinstance(child, int)
                    and not isinstance(child, bool)
                    and child >= 0
                ):
                    nested[child_key] = child
            result[str(key)] = nested
    return dict(sorted(result.items()))


def _archive_summary(
    shards: Sequence[Mapping[str, object]],
    manifest: Mapping[str, object],
    manifest_sha256: str,
) -> dict[str, object]:
    counts = _manifest_counts(manifest)
    return {
        "manifest_path": MANIFEST_NAME,
        "manifest_sha256": manifest_sha256,
        "shards": [dict(shard) for shard in shards],
        "counts": counts,
    }


def _citation_manifest(
    turns: Sequence[object],
    *,
    manifest_sha256: str,
    shards: Sequence[Mapping[str, object]],
) -> list[dict[str, object]]:
    shard_hashes = {str(shard["file"]): str(shard["sha256"]) for shard in shards}
    records: dict[str, dict[str, object]] = {}
    for turn in turns:
        citation_value = None
        for identifier in getattr(turn, "identifiers", ()):
            if getattr(identifier, "kind", None) == "archive_citation":
                citation_value = getattr(identifier, "value", None)
                break
        if not isinstance(citation_value, str):
            raise _error(
                "ARCHIVE_CITATION_INVALID",
                "projected turn is missing a archive citation",
                field_name="citations",
            )
        try:
            citation = ArchiveCitation.parse(citation_value)
        except ValueError:
            raise _error(
                "ARCHIVE_CITATION_INVALID",
                "projected turn has an invalid archive citation",
                field_name="citations",
            ) from None
        if (
            citation.manifest_path != MANIFEST_NAME
            or citation.manifest_sha256 != manifest_sha256
            or citation.record_id != getattr(turn, "session_id", None)
        ):
            raise _error(
                "ARCHIVE_CITATION_INVALID",
                "projected turn archive citation does not match the archive manifest",
                field_name="citations",
            )
        turn_id = getattr(turn, "turn_id", None)
        if citation.turn_id is not None and citation.turn_id != turn_id:
            raise _error(
                "ARCHIVE_CITATION_INVALID",
                "projected turn archive citation turn id mismatch",
                field_name="citations",
            )
        declared = shard_hashes.get(citation.shard_path)
        if declared is None or declared != citation.shard_sha256:
            raise _error(
                "ARCHIVE_CITATION_INVALID",
                "projected turn archive citation shard hash mismatch",
                field_name="citations",
            )
        entry = records.get(citation.record_id)
        if entry is None:
            entry = {
                "manifest_path": citation.manifest_path,
                "manifest_sha256": citation.manifest_sha256,
                "shard_path": citation.shard_path,
                "shard_sha256": citation.shard_sha256,
                "record_id": citation.record_id,
                "turn_ids": [],
            }
            records[citation.record_id] = entry
        elif (
            entry["shard_path"] != citation.shard_path
            or entry["shard_sha256"] != citation.shard_sha256
        ):
            raise _error(
                "ARCHIVE_CITATION_INVALID",
                "archive record spans multiple CITATION shards",
                field_name="citations",
            )
        turn_ids = entry["turn_ids"]
        assert isinstance(turn_ids, list)
        if isinstance(turn_id, str) and turn_id not in turn_ids:
            turn_ids.append(turn_id)
    result: list[dict[str, object]] = []
    for record_id in sorted(records):
        entry = records[record_id]
        turn_ids = entry["turn_ids"]
        assert isinstance(turn_ids, list)
        result.append({**entry, "turn_ids": sorted(turn_ids)})
    return result


def _decisions_for(
    records: Sequence[Mapping[str, object]],
    reduction_policy: object,
    *,
    silo: str,
    source_id: str,
) -> dict[str, object]:
    context = ReductionContext(
        silo=silo,
        source_instance=source_id,
        source_kind="session",
        dry_run=True,
    )
    return {
        str(record["session_id"]): reduction_policy.decide(record, context)  # type: ignore[attr-defined]
        for record in records
    }


def _reduction_plan_payload(
    decisions: Mapping[str, object],
    reduction_policy: object,
    *,
    configured_enabled: bool,
    plan_enabled: bool,
    dry_run: bool,
    enforced: bool,
    operator_authorized: bool,
    max_reason_samples: int,
) -> dict[str, object]:
    ordered = tuple(decisions[key] for key in sorted(decisions))
    plan = build_reduction_plan(
        ordered,
        enabled=plan_enabled,
        dry_run=dry_run,
        enforced=enforced,
        max_reason_samples=max_reason_samples,
    )
    payload = plan.to_dict()
    assert_content_safe_plan(payload)
    payload.pop("enabled", None)
    descriptor = reduction_policy.describe()  # type: ignore[attr-defined]
    result: dict[str, object] = {
        **payload,
        "policy_id": descriptor.policy_id,
        "policy_version": descriptor.version,
        "policy_fingerprint": descriptor.fingerprint,
        "configured_enabled": configured_enabled,
        "plan_enabled": plan_enabled,
        "dry_run": dry_run,
        "enforced": enforced,
        "operator_gate_required": bool(plan_enabled and not enforced),
        "operator_authorized": operator_authorized,
    }
    return result


def _sharded_turns_count(turns: Sequence[object]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for turn in turns:
        session_id = str(getattr(turn, "session_id", ""))
        counts[session_id] = counts.get(session_id, 0) + 1
    return counts


def _preflight(
    *,
    config: CoreConfig,
    policy: object,
    reduction_policy: object,
    citation_record: Mapping[str, object],
    archive_root: Path,
    source_id: str,
    expected_conversations: int | None,
    expected_turns: int | None,
    synthetic_only: bool,
    tombstones_path: Path | None,
    work_dir: Path | None,
) -> tuple[dict[str, object], dict[str, object]]:
    """Shared collection/reduction for preflight and build."""
    projection_config = _projection_config(
        config,
        archive_root=archive_root,
        source_id=source_id,
        work_dir=work_dir,
        tombstones_path=tombstones_path,
    )
    source = projection_config.sources[0]
    tombstones = TombstoneStore(
        tombstones_path
        if tombstones_path is not None
        else getattr(projection_config.sessions, "tombstones_path", None)
    )
    manifest, manifest_sha256 = _read_archive_manifest(
        archive_root,
        source=source,
        silo=projection_config.silo,
        policy=policy,
        limits=projection_config.limits,
        tombstones=tombstones,
    )
    shards = _shards_summary(manifest)
    archive_summary = _archive_summary(shards, manifest, manifest_sha256)
    batch = collect_source(
        source,
        silo=projection_config.silo,
        policy=policy,
        limits=projection_config.limits,
        tombstones=tombstones,
        clock=SystemClock(),
    )
    if batch.state.watermark != manifest_sha256:
        raise _error(
            "ARCHIVE_MANIFEST_HASH_MISMATCH",
            "collected archive revision does not match the manifest",
            field_name="manifest",
        )
    records = archive_records(batch)
    decisions = _decisions_for(
        records,
        reduction_policy,
        silo=projection_config.silo,
        source_id=source_id,
    )
    plan_payload = _reduction_plan_payload(
        decisions,
        reduction_policy,
        configured_enabled=False,
        plan_enabled=True,
        dry_run=True,
        enforced=False,
        operator_authorized=False,
        max_reason_samples=getattr(config.reduction, "max_reason_samples", 0),
    )
    included_ids = [
        session_id
        for session_id, decision in decisions.items()
        if bool(getattr(decision, "index_eligible", False))
    ]
    included_set = set(included_ids)
    excluded_records = [
        {
            "record_id": session_id,
            "content_class": str(getattr(decisions[session_id], "content_class")),
            "risk_class": str(getattr(decisions[session_id], "risk_class")),
            "reasons": list(getattr(decisions[session_id], "reasons")),
        }
        for session_id in sorted(decisions)
        if session_id not in included_set
    ]
    turn_counts = _sharded_turns_count(batch.turns)
    planned_turns = sum(turn_counts.get(session_id, 0) for session_id in included_ids)
    citations_all = _citation_manifest(
        batch.turns,
        manifest_sha256=manifest_sha256,
        shards=shards,
    )
    counts = _manifest_counts(manifest)
    observed_conversations = counts.get("canonical_conversations")
    if not isinstance(observed_conversations, int):
        observed_conversations = len(records)
    observed_turns = counts.get("turns_total")
    if not isinstance(observed_turns, int):
        observed_turns = len(batch.turns)
    expected_payload: dict[str, object] | None = None
    expected_match: bool | None = None
    status = "PASS"
    reason = None
    if expected_conversations is not None or expected_turns is not None:
        expected_payload = {
            "conversations": expected_conversations,
            "turns": expected_turns,
            "observed_conversations": observed_conversations,
            "observed_turns": observed_turns,
        }
        matches = True
        if (
            expected_conversations is not None
            and observed_conversations != expected_conversations
        ):
            matches = False
        if expected_turns is not None and observed_turns != expected_turns:
            matches = False
        expected_match = matches
        if not matches:
            status = "BLOCKED"
            reason = "EXPECTED_COUNT_MISMATCH"
    report: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "kind": PREFLIGHT_KIND,
        "status": status,
        "reason": reason,
        "silo": projection_config.silo,
        "source_id": source_id,
        "archive": archive_summary,
        "citation": dict(citation_record),
        "citations": {
            "scheme": CITATION_REQUIRED_SCHEME,
            "manifest_path": MANIFEST_NAME,
            "manifest_sha256": manifest_sha256,
            "shard_count": len(shards),
            "record_count": len(citations_all),
            "sample": citations_all[:5],
        },
        "projection": {
            "conversations_total": observed_conversations,
            "conversations_post_tombstone": len(records),
            "conversations_included_planned": len(included_ids),
            "conversations_excluded_planned": len(excluded_records),
            "turns_total": observed_turns,
            "turns_scanned_post_tombstone": len(batch.turns),
            "turns_indexed_planned": planned_turns,
            "tombstoned_sessions": int(batch.stats.get("tombstoned_sessions", 0)),
            "excluded_records": excluded_records,
        },
        "screening": _screening_report(source, batch),
        "reduction": plan_payload,
        "expected": expected_payload,
        "expected_match": expected_match,
        "mutation": False,
        "dry_run": True,
        "content_safe": True,
        "synthetic_only": synthetic_only,
        "warnings": list(batch.warnings),
    }
    context = {
        "projection_config": projection_config,
        "source": source,
        "tombstones": tombstones,
        "manifest": manifest,
        "manifest_sha256": manifest_sha256,
        "shards": shards,
        "archive_summary": archive_summary,
        "batch": batch,
        "records": records,
        "decisions": decisions,
        "included_ids": included_ids,
        "included_set": included_set,
        "excluded_records": excluded_records,
        "citations_all": citations_all,
    }
    return report, context


def _resolve_built_at(value: str | None, manifest: Mapping[str, object]) -> str:
    candidate = value
    if candidate is None:
        raw = manifest.get("generated_at")
        if isinstance(raw, str) and raw:
            candidate = raw
    if candidate is None:
        raise _error(
            "BUILD_TIMESTAMP_REQUIRED",
            "archive build requires a deterministic built_at timestamp",
            field_name="built_at",
        )
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        raise _error(
            "BUILD_TIMESTAMP_INVALID",
            "archive build built_at timestamp is invalid",
            field_name="built_at",
        ) from None
    if parsed.tzinfo is None:
        raise _error(
            "BUILD_TIMESTAMP_INVALID",
            "archive build built_at timestamp must include timezone",
            field_name="built_at",
        )
    return parsed.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def preflight_archive_projection(
    config_path: str | Path,
    *,
    archive_root: str | Path,
    reduction_policy_path: str | Path,
    citation_record_path: str | Path,
    source_id: str = "archive-main",
    expected_conversations: int | None = None,
    expected_turns: int | None = None,
    synthetic_only: bool = False,
    key_file: str | Path | None = None,
) -> dict[str, object]:
    """Read-only preflight/dry-run of a canonical archive projection."""

    signing_key = _load_signing_key(key_file)
    citation_record = load_citation_decision(citation_record_path)
    config = load_config(config_path).config
    policy = _resolve_policy(config)
    reduction_policy = load_reduction_rule_pack(reduction_policy_path)
    archive = Path(archive_root)
    if not archive.is_dir():
        raise _error(
            "SOURCE_UNAVAILABLE",
            "conversation archive root is unavailable",
            field_name="archive_root",
            code=ErrorCode.SOURCE_UNAVAILABLE,
        )
    tombstones_path = getattr(config.sessions, "tombstones_path", None)
    report, _context = _preflight(
        config=config,
        policy=policy,
        reduction_policy=reduction_policy,
        citation_record=citation_record,
        archive_root=archive,
        source_id=source_id,
        expected_conversations=expected_conversations,
        expected_turns=expected_turns,
        synthetic_only=synthetic_only,
        tombstones_path=tombstones_path,
        work_dir=None,
    )
    report["generated_at"] = _utc_now_iso()
    return _with_report_fingerprint(report, signing_key=signing_key)


def _build_generation(
    *,
    config: CoreConfig,
    policy: object,
    reduction_policy: object,
    archive_root: Path,
    source_id: str,
    work_dir: Path,
    build_id: str,
    built_at: str,
    authorize_reduction: bool,
    tombstones_path: Path | None,
    citation_record: Mapping[str, object],
    signing_key: bytes,
    expected_conversations: int | None = None,
    expected_turns: int | None = None,
    is_canary: bool = False,
) -> dict[str, object]:
    if _BUILD_ID_RE.fullmatch(build_id) is None:
        raise _error(
            "BUILD_ID_INVALID",
            "projection build ID is invalid",
            field_name="build_id",
        )
    projection_config = _projection_config(
        config,
        archive_root=archive_root,
        source_id=source_id,
        work_dir=work_dir,
        tombstones_path=tombstones_path,
    )
    source = projection_config.sources[0]
    tombstones = TombstoneStore(
        tombstones_path
        if tombstones_path is not None
        else getattr(projection_config.sessions, "tombstones_path", None)
    )
    manifest, manifest_sha256 = _read_archive_manifest(
        archive_root,
        source=source,
        silo=projection_config.silo,
        policy=policy,
        limits=projection_config.limits,
        tombstones=tombstones,
    )
    shards = _shards_summary(manifest)
    archive_summary = _archive_summary(shards, manifest, manifest_sha256)
    if expected_conversations is not None or expected_turns is not None:
        counts = _manifest_counts(manifest)
        observed_conversations = counts.get("canonical_conversations")
        observed_turns = counts.get("turns_total")
        if (
            expected_conversations is not None
            and observed_conversations != expected_conversations
        ):
            raise _error(
                "EXPECTED_COUNT_MISMATCH",
                "archive conversation count does not match expected count",
                field_name="expected_conversations",
            )
        if expected_turns is not None and observed_turns != expected_turns:
            raise _error(
                "EXPECTED_COUNT_MISMATCH",
                "archive turn count does not match expected count",
                field_name="expected_turns",
            )
    clock = FixedClock(built_at)
    batch = collect_source(
        source,
        silo=projection_config.silo,
        policy=policy,
        limits=projection_config.limits,
        tombstones=tombstones,
        clock=clock,
    )
    if batch.state.watermark != manifest_sha256:
        raise _error(
            "ARCHIVE_MANIFEST_HASH_MISMATCH",
            "collected archive revision does not match the manifest",
            field_name="manifest",
        )
    screening_report = _screening_report(source, batch)
    records = archive_records(batch)
    if not authorize_reduction:
        # Preserve the reduction operator gate: no enforcement without
        # explicit authorization.
        raise _error(
            "REDUCTION_OPERATOR_GATE_REQUIRED",
            "reduction enforcement requires explicit operator authorization",
            field_name="reduction",
        )
    context = ReductionContext(
        silo=projection_config.silo,
        source_instance=source_id,
        source_kind="session",
        dry_run=False,
    )
    decisions = {
        str(record["session_id"]): reduction_policy.decide(record, context)  # type: ignore[attr-defined]
        for record in records
    }
    reduction_outcome = filter_archive_batch(
        batch,
        reduction_policy,
        silo=projection_config.silo,
        source_instance=source_id,
        max_reason_samples=getattr(config.reduction, "max_reason_samples", 0),
        records=records,
    )
    included_ids = list(reduction_outcome.included_ids)
    included_set = set(included_ids)
    included_count = len(included_set)
    kept_decision_map = dict(decisions)
    plan_payload = _reduction_plan_payload(
        kept_decision_map,
        reduction_policy,
        configured_enabled=False,
        plan_enabled=True,
        dry_run=False,
        enforced=True,
        operator_authorized=True,
        max_reason_samples=getattr(config.reduction, "max_reason_samples", 0),
    )
    excluded_records = [
        {
            "record_id": session_id,
            "content_class": str(getattr(decisions[session_id], "content_class")),
            "risk_class": str(getattr(decisions[session_id], "risk_class")),
            "reasons": list(getattr(decisions[session_id], "reasons")),
        }
        for session_id in sorted(decisions)
        if session_id not in included_set
    ]
    excluded_count = reduction_outcome.excluded_count
    filtered_turns = reduction_outcome.batch.turns
    filtered_batch = reduction_outcome.batch
    planner = StorageBuildPlanner(silo=projection_config.silo)
    plan = planner.plan(
        (),
        (filtered_batch,),
        sources=projection_config.sources,
    )
    metadata = metadata_for_plan(
        build_id=build_id,
        built_at=built_at,
        config=replace(projection_config, index=config.index),
        policy_fingerprint=policy.describe().fingerprint,  # type: ignore[attr-defined]
        plan=plan,
        documents=(),
        turns=plan.turns,
        reduction_policy_fingerprint=plan_payload["policy_fingerprint"],
    )
    generation_dir = work_dir / "generations" / build_id
    if generation_dir.exists() or generation_dir.is_symlink():
        raise _error(
            "GENERATION_EXISTS",
            "projection generation destination already exists",
            field_name="build_id",
        )
    writer = SQLiteIndexWriter(policy=policy)
    receipt = writer.build(plan, (), plan.turns, metadata, generation_dir)
    validation = SQLiteIndexAdmin(policy=policy).validate(receipt.index_path)
    if not validation.valid:
        raise _error(
            "PROJECTION_VALIDATION_FAILED",
            "projected generation failed validation",
            field_name="generation",
            code=ErrorCode.INDEX_CORRUPT,
        )
    citations = _citation_manifest(
        filtered_turns,
        manifest_sha256=manifest_sha256,
        shards=shards,
    )
    # Content digest uses stable turn identity/hash/citation only, never text.
    citation_by_record = {str(item["record_id"]): item for item in citations}
    content_lines = [
        f"{turn.uri}\t{turn.content_sha256}\t"
        f"{citation_by_record.get(turn.session_id, {}).get('shard_sha256', '')}"
        for turn in sorted(
            filtered_turns, key=lambda t: (t.session_id, t.turn_index)
        )
    ]
    projection_digest = _sha256_text(
        _canonical_json(
            {
                "silo": projection_config.silo,
                "source_id": source_id,
                "build_id": build_id,
                "built_at": built_at,
                "manifest_sha256": manifest_sha256,
                "policy_fingerprint": policy.describe().fingerprint,  # type: ignore[attr-defined]
                "reduction_policy_fingerprint": plan_payload["policy_fingerprint"],
                "turns": content_lines,
                "citations": citations,
                "excluded_records": excluded_records,
            }
        )
    )
    db_sha256 = file_sha256(receipt.index_path)
    counts = _manifest_counts(manifest)
    projection_payload: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "kind": PROJECTION_MANIFEST_KIND,
        "status": "BUILT",
        "silo": projection_config.silo,
        "source_id": source_id,
        "build_id": build_id,
        "built_at": built_at,
        "archive": archive_summary,
        "citation": dict(citation_record),
        "reduction": plan_payload,
        "projection": {
            "conversations_total": counts.get("canonical_conversations", len(records)),
            "conversations_post_tombstone": len(records),
            "conversations_included": included_count,
            "conversations_excluded": excluded_count,
            "turns_scanned_post_tombstone": len(batch.turns),
            "turns_indexed": len(filtered_turns),
            "tombstoned_sessions": int(batch.stats.get("tombstoned_sessions", 0)),
        },
        "screening": screening_report,
        "citations": citations,
        "excluded_records": excluded_records,
        "generation": {
            "db_filename": DB_FILENAME,
            "db_sha256": db_sha256,
            "projection_digest": projection_digest,
        },
        "content_safe": True,
    }
    assert_content_safe_plan({"reduction": plan_payload})
    projection_path = generation_dir / PROJECTION_MANIFEST_NAME
    signed_projection_payload = _with_manifest_fingerprint(
        projection_payload, signing_key=signing_key
    )
    projected_bytes = (
        json.dumps(signed_projection_payload, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")
    temp_path = generation_dir / f".{PROJECTION_MANIFEST_NAME}.{os.getpid()}.tmp"
    try:
        with open(temp_path, "xb") as handle:
            handle.write(projected_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, projection_path)
    finally:
        if temp_path.exists():
            temp_path.unlink()
    projection_manifest_sha256 = hashlib.sha256(projected_bytes).hexdigest()
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": BUILD_KIND,
        "status": "BUILT",
        "build_passed": True,
        "silo": projection_config.silo,
        "source_id": source_id,
        "archive": archive_summary,
        "citation": dict(citation_record),
        "reduction": plan_payload,
        "projection": projection_payload["projection"],
        "screening": screening_report,
        "citations": citations,
        "excluded_records": excluded_records,
        "generation": {
            "build_id": build_id,
            "db_filename": DB_FILENAME,
            "db_sha256": db_sha256,
            "projection_digest": projection_digest,
            "projection_manifest": PROJECTION_MANIFEST_NAME,
            "projection_manifest_sha256": projection_manifest_sha256,
            "validation": {
                "valid": validation.valid,
                "session_turn_count": validation.session_turn_count,
                "document_count": validation.document_count,
                "schema_version": validation.schema_version,
            },
        },
        "deterministic": {
            "built_at": built_at,
            "projection_digest": projection_digest,
            "fixed_clock": True,
        },
        "canary": is_canary,
        "content_safe": True,
    }


def build_archive_projection(
    config_path: str | Path,
    *,
    archive_root: str | Path,
    reduction_policy_path: str | Path,
    citation_record_path: str | Path,
    work_dir: str | Path,
    build_id: str,
    authorize_reduction: bool = False,
    activate: bool = False,
    built_at: str | None = None,
    source_id: str = "archive-main",
    expected_conversations: int | None = None,
    expected_turns: int | None = None,
    synthetic_only: bool = False,
    key_file: str | Path | None = None,
) -> dict[str, object]:
    """Build a deterministic reduced archive projection generation."""

    signing_key = _load_signing_key(key_file)
    citation_record = load_citation_decision(citation_record_path)
    config = load_config(config_path).config
    policy = _resolve_policy(config)
    reduction_policy = load_reduction_rule_pack(reduction_policy_path)
    archive = Path(archive_root)
    if not archive.is_dir():
        raise _error(
            "SOURCE_UNAVAILABLE",
            "conversation archive root is unavailable",
            field_name="archive_root",
            code=ErrorCode.SOURCE_UNAVAILABLE,
        )
    target_work = _check_work_dir(work_dir, archive)
    if target_work.exists() and not target_work.is_dir():
        raise _error(
            "WORK_DIR_UNSAFE",
            "projection work directory is not a directory",
            field_name="work_dir",
        )
    # Read manifest safely to resolve default deterministic built_at.
    tombstones_path = getattr(config.sessions, "tombstones_path", None)
    projection_config = _projection_config(
        config,
        archive_root=archive,
        source_id=source_id,
        work_dir=target_work,
        tombstones_path=tombstones_path,
    )
    manifest, _manifest_sha = _read_archive_manifest(
        archive,
        source=projection_config.sources[0],
        silo=projection_config.silo,
        policy=policy,
        limits=projection_config.limits,
        tombstones=TombstoneStore(tombstones_path),
    )
    resolved_built_at = _resolve_built_at(built_at, manifest)
    if not authorize_reduction:
        raise _error(
            "REDUCTION_OPERATOR_GATE_REQUIRED",
            "reduction enforcement requires explicit operator authorization",
            field_name="reduction",
        )
    target_work.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        try:
            os.chmod(target_work, 0o700)
        except OSError:
            pass
    report = _build_generation(
        config=config,
        policy=policy,
        reduction_policy=reduction_policy,
        archive_root=archive,
        source_id=source_id,
        work_dir=target_work,
        build_id=build_id,
        built_at=resolved_built_at,
        authorize_reduction=authorize_reduction,
        tombstones_path=tombstones_path,
        citation_record=citation_record,
        signing_key=signing_key,
        expected_conversations=expected_conversations,
        expected_turns=expected_turns,
    )
    report["synthetic_only"] = bool(synthetic_only)
    if activate:
        activation = SQLiteActivation(
            projection_config,
            target_work,
            policy=policy,
        )
        result = activation.activate(build_id)
        report["status"] = "ACTIVATED"
        report["activation"] = {
            "status": result.status,
            "build_id": result.build_id,
            "db_sha256": result.db_sha256,
        }
    else:
        report["activation"] = None
    report["generated_at"] = _utc_now_iso()
    return _with_report_fingerprint(report, signing_key=signing_key)


def _projection_manifest_path(work_dir: Path, build_id: str) -> Path:
    if _BUILD_ID_RE.fullmatch(build_id) is None:
        raise _error(
            "BUILD_ID_INVALID",
            "projection build ID is invalid",
            field_name="build_id",
        )
    generations = (work_dir / "generations").resolve()
    target = (work_dir / "generations" / build_id / PROJECTION_MANIFEST_NAME)
    try:
        target.parent.resolve().relative_to(generations)
    except (OSError, ValueError):
        raise _error(
            "GENERATION_PATH_UNSAFE",
            "projection generation path escapes the work directory",
            field_name="build_id",
        ) from None
    return target


def _load_projection_manifest(work_dir: Path, build_id: str) -> dict[str, object]:
    path = _projection_manifest_path(work_dir, build_id)
    if not path.is_file() or path.is_symlink():
        raise _error(
            "PROJECTION_MANIFEST_MISSING",
            "archive projection manifest is missing",
            field_name="build_id",
        )
    payload = _read_json_object(
        path, label="projection_manifest", reason="PROJECTION_MANIFEST_INVALID"
    )
    if (
        payload.get("schema_version") != SCHEMA_VERSION
        or payload.get("kind") != PROJECTION_MANIFEST_KIND
        or payload.get("build_id") != build_id
    ):
        raise _error(
            "PROJECTION_MANIFEST_INVALID",
            "archive projection manifest is invalid",
            field_name="projection_manifest",
        )
    return payload


def _verify_projection_generation(
    work_dir: Path,
    build_id: str,
    manifest: Mapping[str, object],
    *,
    signing_key: bytes,
) -> tuple[dict[str, object], Path, str]:
    """Verify projection manifest archive/CITATION binding and generation hash."""

    generation_meta = manifest.get("generation")
    if not isinstance(generation_meta, Mapping):
        raise _error(
            "PROJECTION_MANIFEST_INVALID",
            "archive projection manifest generation fields are missing",
            field_name="projection_manifest",
        )
    recorded_sha = generation_meta.get("db_sha256")
    if not isinstance(recorded_sha, str) or _HEX64_RE.fullmatch(recorded_sha) is None:
        raise _error(
            "PROJECTION_MANIFEST_INVALID",
            "archive projection manifest db hash is invalid",
            field_name="projection_manifest",
        )
    projection_digest = generation_meta.get("projection_digest")
    if (
        not isinstance(projection_digest, str)
        or _HEX64_RE.fullmatch(projection_digest) is None
    ):
        raise _error(
            "PROJECTION_MANIFEST_INVALID",
            "archive projection manifest digest is invalid",
            field_name="projection_manifest",
        )
    if generation_meta.get("db_filename") != DB_FILENAME:
        raise _error(
            "PROJECTION_MANIFEST_INVALID",
            "archive projection manifest database filename is invalid",
            field_name="projection_manifest",
        )
    archive = manifest.get("archive")
    citation_record = manifest.get("citation")
    if (
        not isinstance(archive, Mapping)
        or not isinstance(archive.get("manifest_sha256"), str)
        or _HEX64_RE.fullmatch(str(archive.get("manifest_sha256"))) is None
        or not isinstance(citation_record, Mapping)
        or not isinstance(citation_record.get("record_fingerprint"), str)
        or _HEX64_RE.fullmatch(str(citation_record.get("record_fingerprint"))) is None
    ):
        raise _error(
            "PROJECTION_MANIFEST_INVALID",
            "archive projection manifest archive/CITATION binding is invalid",
            field_name="projection_manifest",
        )
    generation_dir = work_dir / "generations" / build_id
    if generation_dir.is_symlink() or not generation_dir.is_dir():
        raise _error(
            "GENERATION_UNAVAILABLE",
            "archive projection generation is unavailable",
            field_name="build_id",
        )
    db_path = generation_dir / DB_FILENAME
    if db_path.is_symlink() or not db_path.is_file():
        raise _error(
            "GENERATION_UNAVAILABLE",
            "archive projection generation database is unavailable",
            field_name="build_id",
        )
    actual_sha = file_sha256(db_path)
    if actual_sha != recorded_sha:
        raise _error(
            "GENERATION_HASH_MISMATCH",
            "archive projection generation hash does not match the projection manifest",
            field_name="generation",
        )
    build_manifest_path = generation_dir / "build-manifest.json"
    if build_manifest_path.is_symlink() or not build_manifest_path.is_file():
        raise _error(
            "GENERATION_UNAVAILABLE",
            "archive projection generation manifest is unavailable",
            field_name="build_id",
        )
    build_manifest = _read_json_object(
        build_manifest_path,
        label="build_manifest",
        reason="GENERATION_MANIFEST_INVALID",
    )
    if (
        build_manifest.get("build_id") != build_id
        or build_manifest.get("db_sha256") != recorded_sha
    ):
        raise _error(
            "GENERATION_HASH_MISMATCH",
            "archive projection generation manifest does not match its identity",
            field_name="generation",
        )
    try:
        reader = SQLiteIndexReader(db_path, policy=None)
        try:
            db_metadata = reader.metadata()
        finally:
            reader.close()
    except (OSError, ValueError, CoreError):
        raise _error(
            "GENERATION_UNAVAILABLE",
            "archive projection generation database metadata is unavailable",
            field_name="build_id",
        ) from None
    if (
        db_metadata.index_build_id != build_id
        or db_metadata.built_at != manifest.get("built_at")
    ):
        raise _error(
            "GENERATION_HASH_MISMATCH",
            "archive projection database identity does not match the projection manifest",
            field_name="generation",
        )
    if not verify_keyed_fingerprint(
        manifest,
        MANIFEST_FINGERPRINT_FIELD,
        signing_key=signing_key,
    ):
        raise _error(
            "PROJECTION_MANIFEST_SIGNATURE_INVALID",
            "archive projection manifest authentication is invalid",
            field_name="projection_manifest",
        )
    return dict(generation_meta), db_path, actual_sha


def rollback_archive_generation(
    config_path: str | Path,
    *,
    work_dir: str | Path,
    build_id: str,
    synthetic_only: bool = False,
    key_file: str | Path | None = None,
) -> dict[str, object]:
    """Roll back the active archive projection to an earlier generation."""

    signing_key = _load_signing_key(key_file)
    config = load_config(config_path).config
    policy = _resolve_policy(config)
    target_work = Path(work_dir)
    if target_work.is_symlink() or not target_work.is_dir():
        raise _error(
            "WORK_DIR_UNSAFE",
            "projection work directory is unavailable",
            field_name="work_dir",
        )
    manifest = _load_projection_manifest(target_work, build_id)
    generation_meta, _db_path, actual_sha = _verify_projection_generation(
        target_work, build_id, manifest, signing_key=signing_key
    )
    projection_config = replace(
        config,
        index=replace(config.index, path=target_work / DB_FILENAME),
    )
    tombstones = TombstoneStore(
        getattr(projection_config.sessions, "tombstones_path", None)
    )
    activation = SQLiteActivation(
        projection_config,
        target_work,
        policy=policy,
    )
    reconciler = TombstoneReconciler(
        projection_config,
        tombstones,
        target_work,
        policy=policy,
    )
    result = reconciler.activate(build_id, activation, rollback=True)
    status = str(result.activation_status or "")
    archive = manifest.get("archive")
    citation_record = manifest.get("citation")
    generation = manifest.get("generation")
    report: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "kind": ROLLBACK_KIND,
        "status": "ROLLED_BACK" if status == "ROLLED_BACK" else "FAILED",
        "rollback_passed": status == "ROLLED_BACK",
        "build_id": build_id,
        "source_build_id": build_id,
        "tombstone_filtered": bool(result.tombstoned_sessions),
        "tombstoned_sessions": [
            {"silo": silo, "session_id": session_id}
            for silo, session_id in result.tombstoned_sessions
        ],
        "replacement_build_id": result.replacement_build_id,
        "original_unchanged": result.original_unchanged,
        "direct_activation_refused": result.direct_activation_refused,
        "refusal_code": result.refusal_code,
        "archive": archive if isinstance(archive, Mapping) else None,
        "citation": citation_record if isinstance(citation_record, Mapping) else None,
        "generation": generation if isinstance(generation, Mapping) else None,
        "generation_hash_verified": True,
        "verified_db_sha256": actual_sha,
        "content_safe": True,
        "synthetic_only": bool(synthetic_only),
    }
    if result.activation_result is not None:
        report["activation"] = {
            "status": getattr(result.activation_result, "status", None),
            "build_id": getattr(result.activation_result, "build_id", None),
            "db_sha256": getattr(result.activation_result, "db_sha256", None),
        }
    report["generated_at"] = _utc_now_iso()
    return _with_report_fingerprint(report, signing_key=signing_key)


def drop_archive_generation(
    config_path: str | Path,
    *,
    work_dir: str | Path,
    build_id: str,
    confirm_drop: bool = False,
    synthetic_only: bool = False,
    key_file: str | Path | None = None,
) -> dict[str, object]:
    """Drop a non-active archive projection generation after verification."""

    signing_key = _load_signing_key(key_file)
    if not confirm_drop:
        raise _error(
            "DROP_CONFIRMATION_REQUIRED",
            "dropping an archive generation requires explicit confirmation",
            field_name="confirm_drop",
        )
    config = load_config(config_path).config
    policy = _resolve_policy(config)
    target_work = Path(work_dir)
    if target_work.is_symlink() or not target_work.is_dir():
        raise _error(
            "WORK_DIR_UNSAFE",
            "projection work directory is unavailable",
            field_name="work_dir",
        )
    manifest = _load_projection_manifest(target_work, build_id)
    generation_meta, _db_path, actual_sha = _verify_projection_generation(
        target_work, build_id, manifest, signing_key=signing_key
    )
    projection_config = replace(
        config,
        index=replace(config.index, path=target_work / DB_FILENAME),
    )
    activation = SQLiteActivation(projection_config, target_work, policy=policy)
    active = activation._active_state()  # read-only inspection of active pointer
    if isinstance(active, Mapping) and active.get("build_id") == build_id:
        raise _error(
            "ACTIVE_GENERATION_NOT_DROPPABLE",
            "active archive projection generation cannot be dropped",
            field_name="build_id",
        )
    quarantine = target_work / "generations" / (
        f".dropping-{build_id}-{os.getpid()}"
    )
    if quarantine.exists() or quarantine.is_symlink():
        raise _error(
            "GENERATION_DROP_UNSAFE",
            "drop quarantine path already exists",
            field_name="build_id",
        )
    generation_dir = target_work / "generations" / build_id
    os.replace(generation_dir, quarantine)
    shutil.rmtree(quarantine)
    if generation_dir.exists():
        raise _error(
            "GENERATION_DROP_FAILED",
            "archive projection generation could not be removed",
            field_name="build_id",
        )
    report: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "kind": DROP_KIND,
        "status": "DROPPED",
        "dropped": True,
        "build_id": build_id,
        "db_sha256": actual_sha,
        "projection_digest": generation_meta.get("projection_digest"),
        "archive": manifest.get("archive"),
        "citation": manifest.get("citation"),
        "content_safe": True,
        "synthetic_only": bool(synthetic_only),
    }
    report["generated_at"] = _utc_now_iso()
    return _with_report_fingerprint(report, signing_key=signing_key)


def run_tombstone_canary(
    config_path: str | Path,
    *,
    archive_root: str | Path,
    reduction_policy_path: str | Path,
    citation_record_path: str | Path,
    work_dir: str | Path,
    authorize_reduction: bool = False,
    canary_session_id: str | None = None,
    built_at: str | None = None,
    source_id: str = "archive-main",
    synthetic_only: bool = False,
    key_file: str | Path | None = None,
) -> dict[str, object]:
    """Run the isolated tombstone canary against a canonical archive.

    The work directory must be fresh/empty so the canary never mutates a
    production projection or production tombstone store.
    """

    started = time.monotonic()
    signing_key = _load_signing_key(key_file)
    citation_record = load_citation_decision(citation_record_path)
    config = load_config(config_path).config
    policy = _resolve_policy(config)
    reduction_policy = load_reduction_rule_pack(reduction_policy_path)
    archive = Path(archive_root)
    if not archive.is_dir():
        raise _error(
            "SOURCE_UNAVAILABLE",
            "conversation archive root is unavailable",
            field_name="archive_root",
            code=ErrorCode.SOURCE_UNAVAILABLE,
        )
    target_work = _check_work_dir(work_dir, archive)
    if not authorize_reduction:
        raise _error(
            "REDUCTION_OPERATOR_GATE_REQUIRED",
            "reduction enforcement requires explicit operator authorization",
            field_name="reduction",
        )
    if target_work.exists():
        if target_work.is_symlink() or not target_work.is_dir():
            raise _error(
                "CANARY_WORKDIR_NOT_ISOLATED",
                "canary work directory must be an empty directory",
                field_name="work_dir",
            )
        if any(target_work.iterdir()):
            raise _error(
                "CANARY_WORKDIR_NOT_ISOLATED",
                "canary work directory must be empty",
                field_name="work_dir",
            )
    else:
        target_work.mkdir(parents=True, mode=0o700)
    if os.name == "posix":
        try:
            os.chmod(target_work, 0o700)
        except OSError:
            pass
    canary_tombstones = target_work / "tombstones.json"
    projection_config = _projection_config(
        config,
        archive_root=archive,
        source_id=source_id,
        work_dir=target_work,
        tombstones_path=canary_tombstones,
        sessions_enabled=False,
    )
    source = projection_config.sources[0]
    manifest, manifest_sha256 = _read_archive_manifest(
        archive,
        source=source,
        silo=projection_config.silo,
        policy=policy,
        limits=projection_config.limits,
        tombstones=TombstoneStore(canary_tombstones),
    )
    shards = _shards_summary(manifest)
    archive_summary = _archive_summary(shards, manifest, manifest_sha256)
    resolved_built_at = _resolve_built_at(built_at, manifest)
    baseline_report = _build_generation(
        config=config,
        policy=policy,
        reduction_policy=reduction_policy,
        archive_root=archive,
        source_id=source_id,
        work_dir=target_work,
        build_id="canary-baseline",
        built_at=resolved_built_at,
        authorize_reduction=authorize_reduction,
        tombstones_path=canary_tombstones,
        citation_record=citation_record,
        signing_key=signing_key,
        is_canary=True,
    )
    baseline_ids = {
        str(item["record_id"]) for item in baseline_report["citations"]
    }
    if canary_session_id is None:
        if not baseline_ids:
            raise _error(
                "CANARY_NO_ELIGIBLE_SESSION",
                "archive projection has no eligible session for the tombstone canary",
                field_name="canary_session_id",
            )
        selected = sorted(baseline_ids)[0]
    else:
        selected = canary_session_id
        if selected not in baseline_ids:
            raise _error(
                "CANARY_SESSION_NOT_ELIGIBLE",
                "requested canary session is not in the reduced projection",
                field_name="canary_session_id",
            )
    silo = projection_config.silo
    activation = SQLiteActivation(projection_config, target_work, policy=policy)
    baseline_activation = activation.activate("canary-baseline")
    baseline_reader = SQLiteIndexReader(
        target_work / DB_FILENAME,
        policy=policy,
    )
    try:
        baseline_turns = baseline_reader.get_session(silo, selected)
    finally:
        baseline_reader.close()
    checks: dict[str, bool] = {
        "baseline_readable": bool(baseline_turns),
        "baseline_activated": baseline_activation.status == "ACTIVATED",
    }
    tombstones = TombstoneStore(canary_tombstones)
    tombstone = tombstones.add(silo, selected, reason="canary-tombstone")
    filtered_report = _build_generation(
        config=config,
        policy=policy,
        reduction_policy=reduction_policy,
        archive_root=archive,
        source_id=source_id,
        work_dir=target_work,
        build_id="canary-filtered",
        built_at=resolved_built_at,
        authorize_reduction=authorize_reduction,
        tombstones_path=canary_tombstones,
        citation_record=citation_record,
        signing_key=signing_key,
        is_canary=True,
    )
    filtered_activation = activation.activate("canary-filtered")
    checks["filtered_activated"] = filtered_activation.status == "ACTIVATED"
    filtered_reader = SQLiteIndexReader(
        target_work / DB_FILENAME,
        policy=policy,
        tombstones=tombstones,
    )
    try:
        filtered_canary = filtered_reader.get_session(silo, selected)
        filtered_all = filtered_reader.all_turns()
    finally:
        filtered_reader.close()
    checks["tombstoned_removed"] = filtered_canary == ()
    checks["tombstoned_absent_from_generation"] = all(
        not (
            turn.silo == silo and turn.session_id == selected
        )
        for turn in filtered_all
    )
    remaining_sessions = sorted(
        {
            turn.session_id
            for turn in filtered_all
            if turn.session_id != selected
        }
    )
    checks["remaining_sessions_present"] = bool(remaining_sessions) or (
        len(baseline_ids) <= 1
    )
    baseline_db_path = target_work / "generations" / "canary-baseline" / DB_FILENAME
    baseline_hash_before = file_sha256(baseline_db_path)
    reconciler = TombstoneReconciler(
        projection_config,
        tombstones,
        target_work,
        policy=policy,
        clock=FixedClock(resolved_built_at),
    )
    try:
        rollback_result = reconciler.activate(
            "canary-baseline", activation, rollback=True
        )
        rollback_error = None
    except CoreError as exc:
        rollback_result = None
        rollback_error = exc.reason or "ROLLBACK_FAILED"
    checks["rollback_filtered"] = bool(
        rollback_result is not None
        and rollback_result.activation_status == "ROLLED_BACK"
        and rollback_result.status == "FILTERED_REPLACEMENT"
    )
    checks["original_unchanged"] = (
        file_sha256(baseline_db_path) == baseline_hash_before
    )
    after_reader = SQLiteIndexReader(
        target_work / DB_FILENAME,
        policy=policy,
        tombstones=tombstones,
    )
    try:
        after_canary = after_reader.get_session(silo, selected)
        after_all = after_reader.all_turns()
    finally:
        after_reader.close()
    checks["tombstone_survives_rollback"] = after_canary == () and all(
        not (turn.silo == silo and turn.session_id == selected)
        for turn in after_all
    )
    passed = all(checks.values())
    assert frozenset(checks) == CANARY_CHECK_NAMES
    report: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "kind": CANARY_KIND,
        "status": "PASS" if passed else "FAIL",
        "canary_passed": passed,
        "silo": silo,
        "source_id": source_id,
        "archive": archive_summary,
        "citation": dict(citation_record),
        "canary_session_id": selected,
        "canary_record_id": selected,
        "tombstone_key": list(tombstone.key),
        "baseline_build_id": "canary-baseline",
        "filtered_build_id": "canary-filtered",
        "baseline_turns": len(baseline_turns),
        "filtered_turns": len(filtered_all),
        "remaining_sessions": remaining_sessions,
        "baseline_projection_digest": baseline_report["generation"][
            "projection_digest"
        ],
        "filtered_projection_digest": filtered_report["generation"][
            "projection_digest"
        ],
        "rollback": {
            "status": (
                rollback_result.activation_status
                if rollback_result is not None
                else "ERROR"
            ),
            "error": rollback_error,
            "tombstone_filtered": bool(
                rollback_result is not None and rollback_result.tombstoned_sessions
            ),
            "replacement_build_id": (
                rollback_result.replacement_build_id
                if rollback_result is not None
                else None
            ),
            "direct_activation_refused": bool(
                rollback_result is not None
                and rollback_result.direct_activation_refused
            ),
            "original_unchanged": bool(
                rollback_result is not None and rollback_result.original_unchanged
            ),
        },
        "checks": checks,
        "failures": sorted(key for key, ok in checks.items() if not ok),
        "built_at": resolved_built_at,
        "content_safe": True,
        "synthetic_only": bool(synthetic_only),
    }
    report["generated_at"] = _utc_now_iso()
    report = _with_report_fingerprint(report, signing_key=signing_key)
    from ..telemetry.writers import emit_ops_event_for_config_path

    fingerprint = report.get(REPORT_FINGERPRINT_FIELD)
    baseline_digest = report.get("baseline_projection_digest")
    emit_ops_event_for_config_path(
        config_path,
        "deletion_canary",
        status="ok" if passed else "error",
        error_code=None if passed else "INTERNAL",
        duration_ms=(time.monotonic() - started) * 1000.0,
        receipt_fingerprint=fingerprint
        if isinstance(fingerprint, str) and len(fingerprint) == 64
        else None,
        artifact_fingerprint=baseline_digest
        if isinstance(baseline_digest, str) and len(baseline_digest) == 64
        else None,
    )
    return report


def is_erasure_waiver_document(payload: object) -> bool:
    return isinstance(payload, Mapping) and payload.get("kind") == "backup-erasure-waiver"


__all__ = [
    "BUILD_KIND",
    "CANARY_CHECK_NAMES",
    "CANARY_KIND",
    "CITATION_ALLOWED_SCHEME",
    "CITATION_FORMAT",
    "CITATION_KIND",
    "CITATION_REQUIRED_SCHEME",
    "DROP_KIND",
    "PREFLIGHT_KIND",
    "PROJECTION_MANIFEST_KIND",
    "PROJECTION_MANIFEST_NAME",
    "REPORT_FINGERPRINT_FIELD",
    "ROLLBACK_KIND",
    "FixedClock",
    "build_archive_projection",
    "drop_archive_generation",
    "load_citation_decision",
    "preflight_archive_projection",
    "rollback_archive_generation",
    "run_tombstone_canary",
    "validate_citation_decision",
]
