"""session enablement gates, approval, apply/rollback, and CLI tests."""

from __future__ import annotations

from contextlib import redirect_stdout
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path

import pytest

from unified_context_core.cli import main as cli_main
from unified_context_core.config import load_config
from unified_context_core.ops.archive_projection import (
    build_archive_projection,
    load_citation_decision,
    preflight_archive_projection,
    rollback_archive_generation,
    run_tombstone_canary,
)
from unified_context_core.ops.session_enablement import (
    DEFAULT_MAX_AGE_SECONDS,
    MAX_ALLOWED_AGE_SECONDS,
    READY_FOR_OPERATOR_APPROVAL,
    apply_session_enablement,
    evaluate_session_enablement_gates,
    record_session_enablement_approval,
    rollback_session_enablement,
    validate_session_enablement_settings,
)
from unified_context_core.report_auth import (
    load_report_signing_key,
    with_keyed_fingerprint,
)
from unified_context_core.sessions.backup import (
    LOCAL_ADAPTER,
    probe_backup_adapter,
    record_backup_erasure_waiver,
)

from tests.session_support import (
    SECRET_BODY_MARKER,
    SECRET_TITLE_MARKER,
    now_iso,
    synthetic_conversations,
    write_archive,
    write_config,
    write_citation_record,
    write_signing_key,
)

REDUCTION = "examples/reduction/chatgpt-default-v1.json"


def _write_json(path: Path, payload: object) -> Path:
    path.write_text(json.dumps(payload, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return path


def _with_test_fingerprint(payload: dict[str, object], field: str) -> dict[str, object]:
    body = {key: value for key, value in payload.items() if key != field}
    result = dict(payload)
    result[field] = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    ).hexdigest()
    return result


def _with_keyed_test_fingerprint(
    payload: dict[str, object], field: str, key_file: Path
) -> dict[str, object]:
    return with_keyed_fingerprint(
        payload,
        field,
        signing_key=load_report_signing_key(key_file),
    )


def _settings_file(tmp_path: Path) -> Path:
    settings = {
        "enabled": True,
        "authorized_silos": ["silo-a"],
        "authorized_producers": [
            {
                "silo": "silo-a",
                "source_instance": "archive-main",
                "producer_id": "archive-producer",
            }
        ],
        "legacy_v1_producers": [],
        "snapshots_dir": "session/snapshots",
        "tombstones_path": "session/tombstones.jsonl",
        "retention_days": 90,
        "backup_adapter": None,
        "backup_adapter_options": {},
        "allow_unqualified_legacy_lookup": False,
        "allow_unversioned_remote": False,
    }
    return _write_json(tmp_path / "settings.json", settings)


def _make_evidence(
    repo_root: Path,
    tmp_path: Path,
    *,
    sessions: dict[str, object] | None = None,
):
    archive = tmp_path / "archive"
    manifest = write_archive(
        archive,
        records=synthetic_conversations(include_excluded=True),
        shard_count=2,
    )
    config = write_config(tmp_path, sessions=sessions)
    citation_record = write_citation_record(tmp_path / "citation_record.json")
    reduction = repo_root / REDUCTION
    key_file = write_signing_key(tmp_path / "keys")
    preflight = preflight_archive_projection(
        config,
        archive_root=archive,
        reduction_policy_path=reduction,
        citation_record_path=citation_record,
        expected_conversations=3,
        expected_turns=6,
        synthetic_only=True,
        key_file=key_file,
    )
    work = tmp_path / "work"
    built_at = "2026-01-02T00:00:00+00:00"
    build_a = build_archive_projection(
        config,
        archive_root=archive,
        reduction_policy_path=reduction,
        citation_record_path=citation_record,
        work_dir=work,
        build_id="gen-a",
        authorize_reduction=True,
        activate=True,
        built_at=built_at,
        synthetic_only=True,
        key_file=key_file,
    )
    build_b = build_archive_projection(
        config,
        archive_root=archive,
        reduction_policy_path=reduction,
        citation_record_path=citation_record,
        work_dir=work,
        build_id="gen-b",
        authorize_reduction=True,
        activate=True,
        built_at=built_at,
        synthetic_only=True,
        key_file=key_file,
    )
    rollback = rollback_archive_generation(
        config,
        work_dir=work,
        build_id="gen-a",
        synthetic_only=True,
        key_file=key_file,
    )
    canary = run_tombstone_canary(
        config,
        archive_root=archive,
        reduction_policy_path=reduction,
        citation_record_path=citation_record,
        work_dir=tmp_path / "canary",
        authorize_reduction=True,
        canary_session_id="conv-eligible-001",
        built_at=built_at,
        synthetic_only=True,
        key_file=key_file,
    )
    assert preflight["status"] == "PASS"
    assert build_a["status"] == "ACTIVATED"
    assert build_b["status"] == "ACTIVATED"
    assert rollback["status"] == "ROLLED_BACK"
    assert canary["status"] == "PASS"
    reports = {
        "preflight": _write_json(tmp_path / "preflight.json", preflight),
        "projection": _write_json(tmp_path / "projection.json", build_a),
        "rollback": _write_json(tmp_path / "rollback.json", rollback),
        "canary": _write_json(tmp_path / "canary.json", canary),
    }
    return {
        "archive": archive,
        "manifest": manifest,
        "config": config,
        "citation": citation_record,
        "reduction": reduction,
        "key_file": key_file,
        "reports": reports,
        "preflight": preflight,
        "projection": build_a,
        "rollback": rollback,
        "canary": canary,
    }


def _gate(tmp_path: Path, data: dict[str, object], **kwargs):
    kwargs.setdefault("key_file", data["key_file"])
    return evaluate_session_enablement_gates(
        data["config"],
        citation_record_path=data["citation"],
        preflight_report_path=data["reports"]["preflight"],
        projection_report_path=data["reports"]["projection"],
        rollback_report_path=data["reports"]["rollback"],
        canary_report_path=data["reports"]["canary"],
        **kwargs,
    )


def test_gate_blocks_without_erasure_or_waiver_and_on_evidence_mismatch(
    repo_root: Path, tmp_path: Path
) -> None:
    data = _make_evidence(repo_root, tmp_path)
    report = _gate(tmp_path, data)
    assert report["kind"] == "session-enablement-gates"
    assert report["overall_status"] == "BLOCKED"
    assert report["ready_for_operator_approval"] is False
    assert report["content_safe"] is True
    assert report["gates"]["citation_record"]["status"] == "PASS"
    assert report["gates"]["archive_preflight"]["status"] == "PASS"
    assert report["gates"]["archive_projection"]["status"] == "PASS"
    assert report["gates"]["archive_rollback"]["status"] == "PASS"
    assert report["gates"]["tombstone_canary"]["status"] == "PASS"
    assert report["gates"]["archive_evidence_consistency"]["status"] == "PASS"
    assert report["gates"]["backup_erasure"]["status"] == "FAIL"
    assert report["gates"]["backup_erasure"]["reason"] == (
        "BACKUP_ERASURE_OR_WAIVER_REQUIRED"
    )
    assert report["gates"]["backup_erasure"]["erasure_passed"] is False
    rendered = json.dumps(report, sort_keys=True)
    assert SECRET_TITLE_MARKER not in rendered
    assert SECRET_BODY_MARKER not in rendered

    mismatch = json.loads(Path(data["reports"]["canary"]).read_text())
    mismatch["archive"]["manifest_sha256"] = "0" * 64
    mismatch_path = _write_json(tmp_path / "canary-mismatch.json", mismatch)
    blocked = evaluate_session_enablement_gates(
        data["config"],
        citation_record_path=data["citation"],
        preflight_report_path=data["reports"]["preflight"],
        projection_report_path=data["reports"]["projection"],
        rollback_report_path=data["reports"]["rollback"],
        canary_report_path=mismatch_path,
        key_file=data["key_file"],
    )
    assert blocked["overall_status"] == "BLOCKED"
    assert blocked["gates"]["archive_evidence_consistency"]["status"] == "FAIL"
    assert blocked["gates"]["archive_evidence_consistency"]["reason"] == (
        "ARCHIVE_EVIDENCE_MISMATCH"
    )

    blocked_citation_record = evaluate_session_enablement_gates(
        data["config"],
        citation_record_path=None,
        preflight_report_path=data["reports"]["preflight"],
        projection_report_path=data["reports"]["projection"],
        rollback_report_path=data["reports"]["rollback"],
        canary_report_path=data["reports"]["canary"],
        key_file=data["key_file"],
    )
    assert blocked_citation_record["overall_status"] == "BLOCKED"
    assert blocked_citation_record["gates"]["citation_record"]["status"] == "FAIL"


def test_gate_accepts_explicit_waiver_without_claiming_erasure_passed(
    repo_root: Path, tmp_path: Path
) -> None:
    data = _make_evidence(repo_root, tmp_path)
    waiver_path = tmp_path / "waiver.json"
    waiver = record_backup_erasure_waiver(
        waiver_path,
        operator="operator",
        decision="WAIVE_BACKUP_ERASURE",
        recorded_at=datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        acknowledge_unsupported=True,
        key_file=data["key_file"],
    )
    report = _gate(tmp_path, data, waiver_path=waiver_path)
    assert report["overall_status"] == READY_FOR_OPERATOR_APPROVAL
    assert report["ready_for_operator_approval"] is True
    backup = report["gates"]["backup_erasure"]
    assert backup["status"] == "WAIVED"
    assert backup["reason"] == "OPERATOR_WAIVER_RECORDED"
    assert backup["erasure_status"] == "UNSUPPORTED"
    assert backup["erasure_passed"] is False
    assert backup["waiver_recorded"] is True
    assert backup["waiver_fingerprint"] == waiver["waiver_fingerprint"]
    assert "BACKUP_ERASURE_UNSUPPORTED_OPERATOR_WAIVER" in report["warnings"]
    assert len(report["gate_fingerprint"]) == 64

    tampered = dict(waiver)
    tampered["erasure_passed"] = True
    bad_path = _write_json(tmp_path / "waiver-tampered.json", tampered)
    blocked = _gate(tmp_path, data, waiver_path=bad_path)
    assert blocked["overall_status"] == "BLOCKED"
    assert blocked["gates"]["backup_erasure"]["reason"] == "BACKUP_WAIVER_INVALID"


def test_gate_accepts_working_adapter_probe_and_rejects_mismatch(
    repo_root: Path, tmp_path: Path
) -> None:
    backup_root = tmp_path / "backup-mirror"
    backup_root.mkdir(mode=0o700)
    os.chmod(backup_root, 0o700)
    index = {
        "schema_version": "1.0.0",
        "kind": "session-backup-index",
        "store_id": "managed-backups",
        "entries": [],
    }
    index_path = backup_root / "backup-index.json"
    index_path.write_text(json.dumps(index, sort_keys=True, indent=2) + "\n")
    os.chmod(index_path, 0o600)
    data = _make_evidence(
        repo_root,
        tmp_path,
        sessions={
            "enabled": False,
            "tombstones_path": "../session/tombstones.json",
            "backup_adapter": LOCAL_ADAPTER,
            "backup_adapter_options": {"root": "../backup-mirror"},
        },
    )
    loaded = load_config(data["config"]).config
    probe = probe_backup_adapter(
        loaded.sessions.backup_adapter,
        loaded.sessions.backup_adapter_options,
        key_file=data["key_file"],
    )
    assert probe["status"] == "READY"
    probe_path = _write_json(tmp_path / "probe.json", probe)
    report = _gate(tmp_path, data, erasure_probe_path=probe_path)
    assert report["overall_status"] == READY_FOR_OPERATOR_APPROVAL
    backup = report["gates"]["backup_erasure"]
    assert backup["status"] == "PASS"
    assert backup["reason"] == "ERASURE_ADAPTER_READY"
    assert backup["erasure_status"] == "ADAPTER_READY"
    assert backup["erasure_passed"] is False
    assert backup["adapter"] == LOCAL_ADAPTER

    mismatched = dict(probe)
    mismatched["input_fingerprint"] = "0" * 64
    bad_probe = _write_json(tmp_path / "probe-mismatch.json", mismatched)
    blocked = _gate(tmp_path, data, erasure_probe_path=bad_probe)
    assert blocked["overall_status"] == "BLOCKED"
    assert blocked["gates"]["backup_erasure"]["status"] == "FAIL"
    assert blocked["gates"]["backup_erasure"]["reason"] == "ERASURE_PROBE_MISMATCH"


def test_approval_apply_and_rollback_helpers_require_gates_and_validate_config(
    repo_root: Path, tmp_path: Path
) -> None:
    data = _make_evidence(repo_root, tmp_path)
    waiver_path = tmp_path / "waiver.json"
    record_backup_erasure_waiver(
        waiver_path,
        operator="operator",
        decision="WAIVE_BACKUP_ERASURE",
        recorded_at=datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        acknowledge_unsupported=True,
        key_file=data["key_file"],
    )
    gate_report = _gate(tmp_path, data, waiver_path=waiver_path)
    assert gate_report["overall_status"] == READY_FOR_OPERATOR_APPROVAL
    gate_path = _write_json(tmp_path / "gates.json", gate_report)

    approval_path = tmp_path / "approval.json"
    with pytest.raises(ValueError):
        record_session_enablement_approval(
            gate_path,
            approval_path,
            operator="operator",
            parity_verified=False,
            key_file=data["key_file"],
        )
    approval = record_session_enablement_approval(
        gate_path,
        approval_path,
        operator="operator",
        parity_verified=True,
        timestamp=now_iso(),
        key_file=data["key_file"],
    )
    assert approval["kind"] == "session-enablement-approval"
    assert approval["decision"] == "APPROVED"
    assert approval["parity_verified"] is True
    assert approval["gate_fingerprint"] == gate_report["gate_fingerprint"]
    assert len(approval["approval_fingerprint"]) == 64

    blocked_gate = _gate(tmp_path, data)
    blocked_path = _write_json(tmp_path / "gates-blocked.json", blocked_gate)
    with pytest.raises(ValueError):
        record_session_enablement_approval(
            blocked_path,
            tmp_path / "blocked-approval.json",
            operator="operator",
            parity_verified=True,
            key_file=data["key_file"],
        )

    tampered_gate = json.loads(gate_path.read_text())
    tampered_gate["gates"]["backup_erasure"]["status"] = "FAIL"
    tampered_gate_path = _write_json(tmp_path / "gates-tampered.json", tampered_gate)
    with pytest.raises(ValueError):
        record_session_enablement_approval(
            tampered_gate_path,
            tmp_path / "tampered-approval.json",
            operator="operator",
            parity_verified=True,
            key_file=data["key_file"],
        )

    committed_settings = json.loads(
        (repo_root / "examples" / "session" / "session-enablement.json").read_text()
    )
    validated_settings = validate_session_enablement_settings(committed_settings)
    assert validated_settings["enabled"] is True
    for mutation in (
        {"enabled": False},
        {"unknown_field": "value"},
        {"backup_adapter": None, "backup_adapter_options": {"root": "x"}},
        {"authorized_silos": "not-a-list"},
    ):
        settings = dict(committed_settings)
        settings.update(mutation)
        with pytest.raises(ValueError):
            validate_session_enablement_settings(settings)

    synthetic_settings = {
        "enabled": True,
        "authorized_silos": ["silo-a"],
        "authorized_producers": [
            {
                "silo": "silo-a",
                "source_instance": "archive-main",
                "producer_id": "archive-producer",
            }
        ],
        "legacy_v1_producers": [],
        "snapshots_dir": "session/snapshots",
        "tombstones_path": "session/tombstones.jsonl",
        "retention_days": 90,
        "backup_adapter": None,
        "backup_adapter_options": {},
        "allow_unqualified_legacy_lookup": False,
        "allow_unversioned_remote": False,
    }
    settings_path = _write_json(tmp_path / "settings.json", synthetic_settings)
    output_path = data["config"].parent / "config.enabled.json"
    with pytest.raises(ValueError):
        apply_session_enablement(
            data["config"],
            settings=settings_path,
            gate_report_path=blocked_path,
            approval_path=approval_path,
            output_path=output_path,
            key_file=data["key_file"],
        )
    assert not output_path.exists()
    applied = apply_session_enablement(
        data["config"],
        settings=settings_path,
        gate_report_path=gate_path,
        approval_path=approval_path,
        output_path=output_path,
        key_file=data["key_file"],
    )
    assert applied["kind"] == "session-enablement-apply"
    assert applied["status"] == "APPLIED_TO_CONFIG_FILE"
    assert applied["applied_to_live"] is False
    assert applied["sessions_enabled"] is True
    assert applied["config_validated"] is True
    assert applied["restart_required"] is True
    loaded_enabled = load_config(output_path).config
    assert loaded_enabled.sessions.enabled is True
    assert loaded_enabled.sessions.authorized_silos == ("silo-a",)
    assert loaded_enabled.sessions.retention_days == 90
    # Re-applying to an already enabled config is refused.
    with pytest.raises(ValueError):
        apply_session_enablement(
            output_path,
            settings=settings_path,
            gate_report_path=gate_path,
            approval_path=approval_path,
            output_path=data["config"].parent / "config.enabled-twice.json",
            key_file=data["key_file"],
        )
    # Different directory output is refused to keep relative paths stable.
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    with pytest.raises(ValueError):
        apply_session_enablement(
            data["config"],
            settings=settings_path,
            gate_report_path=gate_path,
            approval_path=approval_path,
            output_path=other_dir / "config.enabled.json",
            key_file=data["key_file"],
        )

    rollback_path = data["config"].parent / "config.rollback.json"
    rolled = rollback_session_enablement(output_path, output_path=rollback_path)
    assert rolled["kind"] == "session-enablement-rollback"
    assert rolled["status"] == "ROLLED_BACK_TO_CONFIG_FILE"
    assert rolled["rolled_back"] is True
    assert rolled["sessions_enabled"] is False
    assert rolled["applied_to_live"] is False
    assert rolled["config_validated"] is True
    assert rolled["previous_restored"] is False
    assert "sessions.enabled" in rolled["rollback_text"]
    assert load_config(rollback_path).config.sessions.enabled is False

    previous_path = data["config"].parent / "config.previous.json"
    restored = rollback_session_enablement(
        output_path,
        output_path=previous_path,
        previous_config_path=data["config"],
    )
    assert restored["previous_restored"] is True
    assert load_config(previous_path).config.sessions.enabled is False


def test_session_config_text_matches_machine_readable_settings(
    repo_root: Path,
) -> None:
    enable_text = (repo_root / "examples" / "session" / "config.sessions-enable.txt").read_text()
    rollback_text = (
        repo_root / "examples" / "session" / "config.sessions-rollback.txt"
    ).read_text()
    assert '"enabled": true' in enable_text
    assert '"enabled": false' in rollback_text
    assert "WAIVE_BACKUP_ERASURE" in enable_text
    assert "erasure_passed: false" in enable_text
    assert "UNSUPPORTED" in enable_text
    assert "restart the MCP service" in rollback_text
    committed = json.loads(
        (repo_root / "examples" / "session" / "session-enablement.json").read_text()
    )
    extracted = enable_text[
        enable_text.index('"sessions"') : enable_text.index("Gate note:")
    ]
    block = extracted[extracted.index("{") : extracted.rindex("}") + 1]
    assert json.loads(block) == committed
    validate_session_enablement_settings(committed)


def test_session_cli_surface(repo_root: Path, tmp_path: Path) -> None:
    data = _make_evidence(repo_root, tmp_path)

    def _run(argv: list[str]) -> tuple[int, dict[str, object]]:
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli_main(argv)
        text = out.getvalue().strip()
        return code, json.loads(text) if text else {}

    code, payload = _run(
        [
            "ops",
            "archive",
            "preflight",
            "--config",
            str(data["config"]),
            "--archive-root",
            str(data["archive"]),
            "--reduction-policy",
            str(data["reduction"]),
            "--citation-record",
            str(data["citation"]),
            "--expected-conversations",
            "3",
            "--expected-turns",
            "6",
            "--synthetic-only",
            "--key-file",
            str(data["key_file"]),
            "--json",
        ]
    )
    assert code == 0
    assert payload["kind"] == "archive-projection-preflight"
    assert payload["status"] == "PASS"

    code, built = _run(
        [
            "ops",
            "archive",
            "build",
            "--config",
            str(data["config"]),
            "--archive-root",
            str(data["archive"]),
            "--reduction-policy",
            str(data["reduction"]),
            "--citation-record",
            str(data["citation"]),
            "--work-dir",
            str(tmp_path / "cli-work"),
            "--build-id",
            "cli-gen",
            "--authorize-reduction",
            "--activate",
            "--built-at",
            "2026-01-02T00:00:00+00:00",
            "--key-file",
            str(data["key_file"]),
            "--json",
        ]
    )
    assert code == 0
    assert built["kind"] == "archive-projection-build"
    assert built["status"] == "ACTIVATED"

    waiver_path = tmp_path / "cli-waiver.json"
    code, waiver = _run(
        [
            "ops",
            "erasure-waiver",
            "record",
            "--output",
            str(waiver_path),
            "--operator",
            "operator",
            "--decision",
            "WAIVE_BACKUP_ERASURE",
            "--acknowledge-unsupported",
            "--key-file",
            str(data["key_file"]),
            "--json",
        ]
    )
    assert code == 0
    assert waiver["kind"] == "backup-erasure-waiver"
    assert waiver["erasure_passed"] is False

    gate_path = tmp_path / "cli-gates.json"
    code, gate = _run(
        [
            "ops",
            "session-enablement",
            "gates",
            "--config",
            str(data["config"]),
            "--citation-record",
            str(data["citation"]),
            "--preflight-report",
            str(data["reports"]["preflight"]),
            "--projection-report",
            str(data["reports"]["projection"]),
            "--rollback-report",
            str(data["reports"]["rollback"]),
            "--canary-report",
            str(data["reports"]["canary"]),
            "--waiver",
            str(waiver_path),
            "--key-file",
            str(data["key_file"]),
            "--json",
        ]
    )
    assert code == 0
    assert gate["overall_status"] == READY_FOR_OPERATOR_APPROVAL
    _write_json(gate_path, gate)

    approval_path = tmp_path / "cli-approval.json"
    code, approval = _run(
        [
            "ops",
            "session-enablement",
            "approve",
            "--gate-report",
            str(gate_path),
            "--output",
            str(approval_path),
            "--operator",
            "operator",
            "--parity-verified",
            "--key-file",
            str(data["key_file"]),
            "--json",
        ]
    )
    assert code == 0
    assert approval["kind"] == "session-enablement-approval"

    cli_settings = {
        "enabled": True,
        "authorized_silos": ["silo-a"],
        "authorized_producers": [
            {
                "silo": "silo-a",
                "source_instance": "archive-main",
                "producer_id": "archive-producer",
            }
        ],
        "legacy_v1_producers": [],
        "snapshots_dir": "session/snapshots",
        "tombstones_path": "session/tombstones.jsonl",
        "retention_days": 90,
        "backup_adapter": None,
        "backup_adapter_options": {},
        "allow_unqualified_legacy_lookup": False,
        "allow_unversioned_remote": False,
    }
    settings_path = _write_json(tmp_path / "cli-settings.json", cli_settings)
    enabled_path = data["config"].parent / "config.cli-enabled.json"
    code, applied = _run(
        [
            "ops",
            "session-enablement",
            "apply",
            "--config",
            str(data["config"]),
            "--settings",
            str(settings_path),
            "--gate-report",
            str(gate_path),
            "--approval",
            str(approval_path),
            "--output",
            str(enabled_path),
            "--key-file",
            str(data["key_file"]),
            "--json",
        ]
    )
    assert code == 0
    assert applied["kind"] == "session-enablement-apply"
    assert load_config(enabled_path).config.sessions.enabled is True
    rollback_path = data["config"].parent / "config.cli-rollback.json"
    code, rolled = _run(
        [
            "ops",
            "session-enablement",
            "rollback",
            "--config",
            str(enabled_path),
            "--output",
            str(rollback_path),
            "--json",
        ]
    )
    assert code == 0
    assert rolled["kind"] == "session-enablement-rollback"
    assert load_config(rollback_path).config.sessions.enabled is False

    probe_config_path = write_config(
        tmp_path / "probe-config",
        sessions={"enabled": False, "backup_adapter": None},
    )
    code, probe = _run(
        [
            "ops",
            "backup-adapter",
            "probe",
            "--config",
            str(probe_config_path),
            "--key-file",
            str(data["key_file"]),
            "--json",
        ]
    )
    assert code == 1
    assert probe["status"] == "UNSUPPORTED"
    assert probe["erasure_passed"] is False


def test_gate_rejects_tampered_status_internals_and_fabricated_reports(
    repo_root: Path, tmp_path: Path
) -> None:
    data = _make_evidence(repo_root, tmp_path)
    waiver_path = tmp_path / "waiver.json"
    record_backup_erasure_waiver(
        waiver_path,
        operator="operator",
        decision="WAIVE_BACKUP_ERASURE",
        recorded_at=now_iso(),
        acknowledge_unsupported=True,
        key_file=data["key_file"],
    )
    ready = _gate(tmp_path, data, waiver_path=waiver_path)
    assert ready["overall_status"] == READY_FOR_OPERATOR_APPROVAL

    # P1: genuinely BLOCKED preflight with status edited to PASS is rejected.
    blocked_preflight = preflight_archive_projection(
        data["config"],
        archive_root=data["archive"],
        reduction_policy_path=data["reduction"],
        citation_record_path=data["citation"],
        expected_conversations=99,
        expected_turns=6,
        synthetic_only=True,
        key_file=data["key_file"],
    )
    assert blocked_preflight["status"] == "BLOCKED"
    forged_preflight = copy.deepcopy(blocked_preflight)
    forged_preflight["status"] = "PASS"
    forged_preflight["reason"] = None
    forged_path = _write_json(tmp_path / "preflight-forged.json", forged_preflight)
    report = evaluate_session_enablement_gates(
        data["config"],
        citation_record_path=data["citation"],
        preflight_report_path=forged_path,
        projection_report_path=data["reports"]["projection"],
        rollback_report_path=data["reports"]["rollback"],
        canary_report_path=data["reports"]["canary"],
        waiver_path=waiver_path,
        key_file=data["key_file"],
    )
    assert report["overall_status"] == "BLOCKED"
    assert report["gates"]["archive_preflight"]["status"] == "FAIL"
    assert (
        report["gates"]["archive_preflight"]["reason"]
        == "ARCHIVE_PREFLIGHT_REPORT_FINGERPRINT_INVALID"
    )
    # Even with a correctly keyed recomputed report fingerprint, internal
    # evidence checks fail.
    forged_preflight["report_fingerprint"] = _with_keyed_test_fingerprint(
        forged_preflight, "report_fingerprint", data["key_file"]
    )["report_fingerprint"]
    forged_path = _write_json(tmp_path / "preflight-forged-refp.json", forged_preflight)
    report = evaluate_session_enablement_gates(
        data["config"],
        citation_record_path=data["citation"],
        preflight_report_path=forged_path,
        projection_report_path=data["reports"]["projection"],
        rollback_report_path=data["reports"]["rollback"],
        canary_report_path=data["reports"]["canary"],
        waiver_path=waiver_path,
        key_file=data["key_file"],
    )
    assert report["overall_status"] == "BLOCKED"
    preflight_gate = report["gates"]["archive_preflight"]
    assert preflight_gate["status"] == "FAIL"
    assert "EXPECTED_MATCH_NOT_TRUE" in preflight_gate["failed_checks"]

    # P9: tampered projection internals rejected with and without re-fingerprint.
    tampered_projection = json.loads(
        Path(data["reports"]["projection"]).read_text(encoding="utf-8")
    )
    tampered_projection["generation"]["validation"]["valid"] = False
    tampered_projection["generation"]["db_sha256"] = "0" * 64
    tampered_projection["projection"]["conversations_included"] = 999
    tampered_path = _write_json(tmp_path / "projection-tampered.json", tampered_projection)
    report = evaluate_session_enablement_gates(
        data["config"],
        citation_record_path=data["citation"],
        preflight_report_path=data["reports"]["preflight"],
        projection_report_path=tampered_path,
        rollback_report_path=data["reports"]["rollback"],
        canary_report_path=data["reports"]["canary"],
        waiver_path=waiver_path,
        key_file=data["key_file"],
    )
    assert report["overall_status"] == "BLOCKED"
    assert report["gates"]["archive_projection"]["status"] == "FAIL"
    tampered_projection["report_fingerprint"] = _with_keyed_test_fingerprint(
        tampered_projection, "report_fingerprint", data["key_file"]
    )["report_fingerprint"]
    tampered_path = _write_json(
        tmp_path / "projection-tampered-refp.json", tampered_projection
    )
    report = evaluate_session_enablement_gates(
        data["config"],
        citation_record_path=data["citation"],
        preflight_report_path=data["reports"]["preflight"],
        projection_report_path=tampered_path,
        rollback_report_path=data["reports"]["rollback"],
        canary_report_path=data["reports"]["canary"],
        waiver_path=waiver_path,
        key_file=data["key_file"],
    )
    assert report["overall_status"] == "BLOCKED"
    projection_gate = report["gates"]["archive_projection"]
    assert projection_gate["status"] == "FAIL"
    assert "GENERATION_VALIDATION_INVALID" in projection_gate["failed_checks"]
    assert "PROJECTION_COUNTS_INVALID" in projection_gate["failed_checks"]

    # Tampered canary checks with recomputed report fingerprint are rejected.
    tampered_canary = json.loads(
        Path(data["reports"]["canary"]).read_text(encoding="utf-8")
    )
    tampered_canary["checks"]["tombstoned_removed"] = False
    tampered_canary["report_fingerprint"] = _with_keyed_test_fingerprint(
        tampered_canary, "report_fingerprint", data["key_file"]
    )["report_fingerprint"]
    canary_path = _write_json(tmp_path / "canary-tampered.json", tampered_canary)
    report = evaluate_session_enablement_gates(
        data["config"],
        citation_record_path=data["citation"],
        preflight_report_path=data["reports"]["preflight"],
        projection_report_path=data["reports"]["projection"],
        rollback_report_path=data["reports"]["rollback"],
        canary_report_path=canary_path,
        waiver_path=waiver_path,
        key_file=data["key_file"],
    )
    assert report["overall_status"] == "BLOCKED"
    canary_gate = report["gates"]["tombstone_canary"]
    assert canary_gate["status"] == "FAIL"
    assert "CHECKS_NOT_ALL_TRUE" in canary_gate["failed_checks"]

    # P2: wholly fabricated minimal reports with valid self-fingerprints fail.
    fake_root = tmp_path / "fabricated"
    fake_root.mkdir()
    fake_archive = fake_root / "archive"
    write_archive(fake_archive, records=synthetic_conversations(), shard_count=1)
    fake_config = write_config(fake_root)
    fake_citation_record = write_citation_record(fake_root / "citation_record.json")
    citation_summary = load_citation_decision(fake_citation_record)
    fake_waiver = fake_root / "waiver.json"
    record_backup_erasure_waiver(
        fake_waiver,
        operator="operator",
        decision="WAIVE_BACKUP_ERASURE",
        recorded_at=now_iso(),
        acknowledge_unsupported=True,
        key_file=data["key_file"],
    )
    fake_manifest_sha = "a" * 64

    def _fake(
        kind: str, status: str, status_field: str, **extra: object
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "schema_version": "1.0.0",
            "kind": kind,
            "status": status,
            "content_safe": True,
            status_field: True,
            "archive": {"manifest_sha256": fake_manifest_sha},
            "citation": {"record_fingerprint": citation_summary["record_fingerprint"]},
            "generated_at": now_iso(),
            **extra,
        }
        return _with_test_fingerprint(payload, "report_fingerprint")

    fake_paths = {
        "preflight": _write_json(
            fake_root / "fake-preflight.json",
            _fake(
                "archive-projection-preflight",
                "PASS",
                "dry_run",
                expected_match=True,
                mutation=False,
            ),
        ),
        "projection": _write_json(
            fake_root / "fake-projection.json",
            _fake("archive-projection-build", "BUILT", "build_passed"),
        ),
        "rollback": _write_json(
            fake_root / "fake-rollback.json",
            _fake("archive-projection-rollback", "ROLLED_BACK", "rollback_passed"),
        ),
        "canary": _write_json(
            fake_root / "fake-canary.json",
            _fake("archive-projection-tombstone-canary", "PASS", "canary_passed"),
        ),
    }
    fake_gate = evaluate_session_enablement_gates(
        fake_config,
        citation_record_path=fake_citation_record,
        preflight_report_path=fake_paths["preflight"],
        projection_report_path=fake_paths["projection"],
        rollback_report_path=fake_paths["rollback"],
        canary_report_path=fake_paths["canary"],
        waiver_path=fake_waiver,
        key_file=data["key_file"],
    )
    assert fake_gate["overall_status"] == "BLOCKED"
    for key in (
        "archive_preflight",
        "archive_projection",
        "archive_rollback",
        "tombstone_canary",
        "archive_evidence_consistency",
    ):
        assert fake_gate["gates"][key]["status"] == "FAIL", key
    fake_gate_path = _write_json(fake_root / "fake-gates.json", fake_gate)
    with pytest.raises(ValueError):
        record_session_enablement_approval(
            fake_gate_path,
            fake_root / "fake-approval.json",
            operator="operator",
            parity_verified=True,
            key_file=data["key_file"],
        )
    fake_output = fake_config.parent / "config.enabled.json"
    with pytest.raises(ValueError):
        apply_session_enablement(
            fake_config,
            settings=_settings_file(fake_root),
            gate_report_path=fake_gate_path,
            approval_path=fake_root / "fake-approval.json",
            output_path=fake_output,
            key_file=data["key_file"],
        )
    assert not fake_output.exists()


def test_gate_report_structure_timestamps_and_config_binding(
    repo_root: Path, tmp_path: Path
) -> None:
    data = _make_evidence(repo_root, tmp_path)
    waiver_path = tmp_path / "waiver.json"
    record_backup_erasure_waiver(
        waiver_path,
        operator="operator",
        decision="WAIVE_BACKUP_ERASURE",
        recorded_at=now_iso(),
        acknowledge_unsupported=True,
        key_file=data["key_file"],
    )
    gate_report = _gate(tmp_path, data, waiver_path=waiver_path)
    assert gate_report["overall_status"] == READY_FOR_OPERATOR_APPROVAL
    gate_path = _write_json(tmp_path / "gates.json", gate_report)
    approval_path = tmp_path / "approval.json"
    approval = record_session_enablement_approval(
        gate_path,
        approval_path,
        operator="operator",
        parity_verified=True,
        timestamp=now_iso(),
        key_file=data["key_file"],
    )
    settings_path = _settings_file(tmp_path)

    # P3: every gate FAIL but overall READY with a recomputed fingerprint.
    bad_gate = copy.deepcopy(gate_report)
    for gate in bad_gate["gates"].values():
        gate["status"] = "FAIL"
    bad_gate["overall_status"] = READY_FOR_OPERATOR_APPROVAL
    bad_gate["ready_for_operator_approval"] = True
    bad_gate = _with_keyed_test_fingerprint(
        bad_gate, "gate_fingerprint", data["key_file"]
    )
    bad_gate_path = _write_json(tmp_path / "gates-all-fail-ready.json", bad_gate)
    with pytest.raises(ValueError):
        record_session_enablement_approval(
            bad_gate_path,
            tmp_path / "bad-approval.json",
            operator="operator",
            parity_verified=True,
            key_file=data["key_file"],
        )
    output_path = data["config"].parent / "config.enabled-bad.json"
    with pytest.raises(ValueError):
        apply_session_enablement(
            data["config"],
            settings=settings_path,
            gate_report_path=bad_gate_path,
            approval_path=approval_path,
            output_path=output_path,
            key_file=data["key_file"],
        )
    assert not output_path.exists()

    # Missing approval required fields are rejected even with re-fingerprint.
    for field in ("schema_version", "recorded_at", "overall_status"):
        tampered_approval = copy.deepcopy(approval)
        del tampered_approval[field]
        tampered_approval = _with_keyed_test_fingerprint(
            tampered_approval, "approval_fingerprint", data["key_file"]
        )
        tampered_path = _write_json(
            tmp_path / f"approval-missing-{field}.json", tampered_approval
        )
        with pytest.raises(ValueError):
            apply_session_enablement(
                data["config"],
                settings=settings_path,
                gate_report_path=gate_path,
                approval_path=tampered_path,
                output_path=output_path,
                key_file=data["key_file"],
            )
        assert not output_path.exists()

    # Stale/future/naive/invalid gate report timestamps are rejected.
    for index, timestamp in enumerate(
        (
            "2020-01-01T00:00:00+00:00",
            "2099-01-01T00:00:00+00:00",
            "2026-12-26T00:00:00",
            "not-a-timestamp",
        )
    ):
        tampered_gate = copy.deepcopy(gate_report)
        tampered_gate["evaluated_at"] = timestamp
        tampered_gate = _with_keyed_test_fingerprint(
            tampered_gate, "gate_fingerprint", data["key_file"]
        )
        tampered_path = _write_json(
            tmp_path / f"gates-timestamp-{index}.json", tampered_gate
        )
        with pytest.raises(ValueError):
            record_session_enablement_approval(
                tampered_path,
                tmp_path / f"approval-timestamp-{index}.json",
                operator="operator",
                parity_verified=True,
                key_file=data["key_file"],
            )

    # P4: apply refuses a gate report evaluated for a different config.
    raw = json.loads(data["config"].read_text(encoding="utf-8"))
    raw["limits"]["default_limit"] = 5
    data["config"].write_text(
        json.dumps(raw, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="configuration"):
        apply_session_enablement(
            data["config"],
            settings=settings_path,
            gate_report_path=gate_path,
            approval_path=approval_path,
            output_path=output_path,
            key_file=data["key_file"],
        )
    assert not output_path.exists()


def test_freshness_policy_clock_injection_and_bounds(
    repo_root: Path, tmp_path: Path
) -> None:
    data = _make_evidence(repo_root, tmp_path)
    waiver_path = tmp_path / "waiver.json"
    record_backup_erasure_waiver(
        waiver_path,
        operator="operator",
        decision="WAIVE_BACKUP_ERASURE",
        recorded_at=now_iso(),
        acknowledge_unsupported=True,
        key_file=data["key_file"],
    )
    settings_path = _settings_file(tmp_path)
    t0 = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=5)
    gate_report = evaluate_session_enablement_gates(
        data["config"],
        citation_record_path=data["citation"],
        preflight_report_path=data["reports"]["preflight"],
        projection_report_path=data["reports"]["projection"],
        rollback_report_path=data["reports"]["rollback"],
        canary_report_path=data["reports"]["canary"],
        waiver_path=waiver_path,
        clock=lambda: t0,
        max_age_seconds=DEFAULT_MAX_AGE_SECONDS,
        key_file=data["key_file"],
    )
    assert gate_report["overall_status"] == READY_FOR_OPERATOR_APPROVAL
    assert gate_report["evaluated_at"] == t0.isoformat()
    gate_path = _write_json(tmp_path / "gates-fresh.json", gate_report)

    for bad_evaluated_at in (
        "2020-01-01T00:00:00+00:00",
        (t0 - timedelta(seconds=DEFAULT_MAX_AGE_SECONDS + 1)).isoformat(),
        (t0 + timedelta(hours=1)).isoformat(),
        "2026-12-26T00:00:00",
        "not-a-timestamp",
    ):
        with pytest.raises(ValueError):
            evaluate_session_enablement_gates(
                data["config"],
                citation_record_path=data["citation"],
                preflight_report_path=data["reports"]["preflight"],
                projection_report_path=data["reports"]["projection"],
                rollback_report_path=data["reports"]["rollback"],
                canary_report_path=data["reports"]["canary"],
                waiver_path=waiver_path,
                evaluated_at=bad_evaluated_at,
                clock=lambda: t0,
                key_file=data["key_file"],
            )

    for bad_age in (0, -1, True, MAX_ALLOWED_AGE_SECONDS + 1):
        with pytest.raises(ValueError):
            evaluate_session_enablement_gates(
                data["config"],
                citation_record_path=data["citation"],
                preflight_report_path=data["reports"]["preflight"],
                projection_report_path=data["reports"]["projection"],
                rollback_report_path=data["reports"]["rollback"],
                canary_report_path=data["reports"]["canary"],
                waiver_path=waiver_path,
                clock=lambda: t0,
                max_age_seconds=bad_age,
                key_file=data["key_file"],
            )

    old_approval_timestamp = (t0 - timedelta(seconds=120)).isoformat()
    with pytest.raises(ValueError, match="stale"):
        record_session_enablement_approval(
            gate_path,
            tmp_path / "approval-too-old.json",
            operator="operator",
            parity_verified=True,
            timestamp=old_approval_timestamp,
            clock=lambda: t0,
            max_age_seconds=60,
            key_file=data["key_file"],
        )
    approval_path = tmp_path / "approval-fresh.json"
    approval = record_session_enablement_approval(
        gate_path,
        approval_path,
        operator="operator",
        parity_verified=True,
        timestamp=old_approval_timestamp,
        clock=lambda: t0,
        max_age_seconds=300,
        key_file=data["key_file"],
    )
    assert approval["recorded_at"] == old_approval_timestamp
    for index, bad_timestamp in enumerate(
        (
            (t0 + timedelta(hours=1)).isoformat(),
            "2026-12-26T00:00:00",
            "not-a-timestamp",
        )
    ):
        with pytest.raises(ValueError):
            record_session_enablement_approval(
                gate_path,
                tmp_path / f"approval-bad-{index}.json",
                operator="operator",
                parity_verified=True,
                timestamp=bad_timestamp,
                clock=lambda: t0,
                key_file=data["key_file"],
            )

    output_path = data["config"].parent / "config.enabled-fresh.json"
    with pytest.raises(ValueError, match="stale"):
        apply_session_enablement(
            data["config"],
            settings=settings_path,
            gate_report_path=gate_path,
            approval_path=approval_path,
            output_path=output_path,
            clock=lambda: t0 + timedelta(seconds=3601),
            max_age_seconds=3600,
            key_file=data["key_file"],
        )
    assert not output_path.exists()
    with pytest.raises(ValueError, match="stale"):
        apply_session_enablement(
            data["config"],
            settings=settings_path,
            gate_report_path=gate_path,
            approval_path=approval_path,
            output_path=output_path,
            clock=lambda: t0,
            max_age_seconds=60,
            key_file=data["key_file"],
        )
    assert not output_path.exists()
    applied = apply_session_enablement(
        data["config"],
        settings=settings_path,
        gate_report_path=gate_path,
        approval_path=approval_path,
        output_path=output_path,
        clock=lambda: t0,
        max_age_seconds=300,
        key_file=data["key_file"],
    )
    assert applied["status"] == "APPLIED_TO_CONFIG_FILE"
    assert load_config(output_path).config.sessions.enabled is True


def test_session_cli_regressions_reject_unauthorized_tampered_and_stale(
    repo_root: Path, tmp_path: Path
) -> None:
    data = _make_evidence(repo_root, tmp_path)

    def _run(argv: list[str]) -> tuple[int, dict[str, object]]:
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli_main(argv)
        text = out.getvalue().strip()
        return code, json.loads(text) if text else {}

    unauth_work = tmp_path / "cli-unauth"
    code, payload = _run(
        [
            "ops",
            "archive",
            "build",
            "--config",
            str(data["config"]),
            "--archive-root",
            str(data["archive"]),
            "--reduction-policy",
            str(data["reduction"]),
            "--citation-record",
            str(data["citation"]),
            "--work-dir",
            str(unauth_work),
            "--build-id",
            "cli-unauth",
            "--built-at",
            "2026-01-02T00:00:00+00:00",
            "--key-file",
            str(data["key_file"]),
            "--json",
        ]
    )
    assert code == 2
    assert payload["error"] == "REDUCTION_OPERATOR_GATE_REQUIRED"
    assert not unauth_work.exists()

    code, payload = _run(
        [
            "ops",
            "archive",
            "preflight",
            "--config",
            str(data["config"]),
            "--archive-root",
            str(data["archive"]),
            "--reduction-policy",
            str(data["reduction"]),
            "--citation-record",
            str(data["citation"]),
            "--expected-conversations",
            "99",
            "--key-file",
            str(data["key_file"]),
            "--json",
        ]
    )
    assert code == 1
    assert payload["status"] == "BLOCKED"
    assert payload["reason"] == "EXPECTED_COUNT_MISMATCH"

    waiver_path = tmp_path / "cli-regression-waiver.json"
    record_backup_erasure_waiver(
        waiver_path,
        operator="operator",
        decision="WAIVE_BACKUP_ERASURE",
        recorded_at=now_iso(),
        acknowledge_unsupported=True,
        key_file=data["key_file"],
    )
    code, gate = _run(
        [
            "ops",
            "session-enablement",
            "gates",
            "--config",
            str(data["config"]),
            "--citation-record",
            str(data["citation"]),
            "--preflight-report",
            str(data["reports"]["preflight"]),
            "--projection-report",
            str(data["reports"]["projection"]),
            "--rollback-report",
            str(data["reports"]["rollback"]),
            "--canary-report",
            str(data["reports"]["canary"]),
            "--waiver",
            str(waiver_path),
            "--key-file",
            str(data["key_file"]),
            "--json",
        ]
    )
    assert code == 0
    assert gate["overall_status"] == READY_FOR_OPERATOR_APPROVAL
    _write_json(tmp_path / "cli-gates-regression.json", gate)

    tampered_projection = json.loads(
        Path(data["reports"]["projection"]).read_text(encoding="utf-8")
    )
    tampered_projection["generation"]["validation"]["valid"] = False
    tampered_path = _write_json(
        tmp_path / "cli-projection-tampered.json", tampered_projection
    )
    code, blocked = _run(
        [
            "ops",
            "session-enablement",
            "gates",
            "--config",
            str(data["config"]),
            "--citation-record",
            str(data["citation"]),
            "--preflight-report",
            str(data["reports"]["preflight"]),
            "--projection-report",
            str(tampered_path),
            "--rollback-report",
            str(data["reports"]["rollback"]),
            "--canary-report",
            str(data["reports"]["canary"]),
            "--waiver",
            str(waiver_path),
            "--key-file",
            str(data["key_file"]),
            "--json",
        ]
    )
    assert code == 1
    assert blocked["overall_status"] == "BLOCKED"
    assert blocked["gates"]["archive_projection"]["status"] == "FAIL"

    all_fail = copy.deepcopy(gate)
    for item in all_fail["gates"].values():
        item["status"] = "FAIL"
    all_fail = _with_test_fingerprint(all_fail, "gate_fingerprint")
    all_fail_path = _write_json(tmp_path / "cli-gates-all-fail.json", all_fail)
    code, payload = _run(
        [
            "ops",
            "session-enablement",
            "approve",
            "--gate-report",
            str(all_fail_path),
            "--output",
            str(tmp_path / "cli-approval-bad.json"),
            "--operator",
            "operator",
            "--parity-verified",
            "--key-file",
            str(data["key_file"]),
            "--json",
        ]
    )
    assert code == 2
    assert "error" in payload

    # CLI rollback refuses a swapped generation hash with a typed error.
    gen_a_db = data["config"].parent.parent / "work" / "generations" / "gen-a" / "context_index.db"
    gen_b_db = data["config"].parent.parent / "work" / "generations" / "gen-b" / "context_index.db"
    os.chmod(gen_a_db, 0o600)
    gen_a_db.write_bytes(gen_b_db.read_bytes())
    os.chmod(gen_a_db, 0o400)
    code, payload = _run(
        [
            "ops",
            "archive",
            "rollback",
            "--config",
            str(data["config"]),
            "--work-dir",
            str(data["config"].parent.parent / "work"),
            "--build-id",
            "gen-a",
            "--key-file",
            str(data["key_file"]),
            "--json",
        ]
    )
    assert code == 2
    assert payload["error"] == "GENERATION_HASH_MISMATCH"


def test_gate_rejects_unsigned_legacy_and_wrong_key_hand_authored_reports(
    repo_root: Path, tmp_path: Path
) -> None:
    data = _make_evidence(repo_root, tmp_path)
    waiver_path = tmp_path / "waiver.json"
    record_backup_erasure_waiver(
        waiver_path,
        operator="operator",
        decision="WAIVE_BACKUP_ERASURE",
        recorded_at=now_iso(),
        acknowledge_unsupported=True,
        key_file=data["key_file"],
    )
    ready = _gate(tmp_path, data, waiver_path=waiver_path)
    assert ready["overall_status"] == READY_FOR_OPERATOR_APPROVAL
    wrong_key = write_signing_key(tmp_path / "wrong-keys")
    for mode in ("legacy", "wrong_key", "unsigned"):
        forged_root = tmp_path / f"coherent-{mode}"
        forged_root.mkdir()
        forged_paths: dict[str, Path] = {}
        for name in ("preflight", "projection", "rollback", "canary"):
            payload = json.loads(
                Path(data["reports"][name]).read_text(encoding="utf-8")
            )
            if mode == "legacy":
                payload = _with_test_fingerprint(payload, "report_fingerprint")
            elif mode == "wrong_key":
                payload = _with_keyed_test_fingerprint(
                    payload, "report_fingerprint", wrong_key
                )
            else:
                payload.pop("report_fingerprint", None)
            forged_paths[name] = _write_json(
                forged_root / f"{name}.json", payload
            )
        report = evaluate_session_enablement_gates(
            data["config"],
            citation_record_path=data["citation"],
            preflight_report_path=forged_paths["preflight"],
            projection_report_path=forged_paths["projection"],
            rollback_report_path=forged_paths["rollback"],
            canary_report_path=forged_paths["canary"],
            waiver_path=waiver_path,
            key_file=data["key_file"],
        )
        assert report["overall_status"] == "BLOCKED", mode
        for gate_name in (
            "archive_preflight",
            "archive_projection",
            "archive_rollback",
            "tombstone_canary",
        ):
            gate = report["gates"][gate_name]
            assert gate["status"] == "FAIL", (mode, gate_name)
            assert gate["reason"].endswith("_REPORT_FINGERPRINT_INVALID")
        assert report["gates"]["archive_evidence_consistency"]["status"] == "FAIL"

    # Missing/invalid key fails closed at the gate boundary.
    with pytest.raises(ValueError):
        evaluate_session_enablement_gates(
            data["config"],
            citation_record_path=data["citation"],
            preflight_report_path=data["reports"]["preflight"],
            projection_report_path=data["reports"]["projection"],
            rollback_report_path=data["reports"]["rollback"],
            canary_report_path=data["reports"]["canary"],
            waiver_path=waiver_path,
        )
    loose_key = write_signing_key(tmp_path / "loose-keys")
    os.chmod(loose_key, 0o644)
    with pytest.raises(ValueError):
        evaluate_session_enablement_gates(
            data["config"],
            citation_record_path=data["citation"],
            preflight_report_path=data["reports"]["preflight"],
            projection_report_path=data["reports"]["projection"],
            rollback_report_path=data["reports"]["rollback"],
            canary_report_path=data["reports"]["canary"],
            waiver_path=waiver_path,
            key_file=loose_key,
        )


def test_gate_and_approval_reject_unkeyed_legacy_and_wrong_key_artifacts(
    repo_root: Path, tmp_path: Path
) -> None:
    data = _make_evidence(repo_root, tmp_path)
    waiver_path = tmp_path / "waiver.json"
    record_backup_erasure_waiver(
        waiver_path,
        operator="operator",
        decision="WAIVE_BACKUP_ERASURE",
        recorded_at=now_iso(),
        acknowledge_unsupported=True,
        key_file=data["key_file"],
    )
    gate_report = _gate(tmp_path, data, waiver_path=waiver_path)
    gate_path = _write_json(tmp_path / "gates.json", gate_report)
    wrong_key = write_signing_key(tmp_path / "wrong-keys")

    legacy_gate = _with_test_fingerprint(gate_report, "gate_fingerprint")
    legacy_gate_path = _write_json(tmp_path / "gates-legacy.json", legacy_gate)
    wrong_gate = _with_keyed_test_fingerprint(
        gate_report, "gate_fingerprint", wrong_key
    )
    wrong_gate_path = _write_json(tmp_path / "gates-wrong-key.json", wrong_gate)
    unsigned_gate = copy.deepcopy(gate_report)
    unsigned_gate.pop("gate_fingerprint", None)
    unsigned_gate_path = _write_json(tmp_path / "gates-unsigned.json", unsigned_gate)
    for bad_path in (legacy_gate_path, wrong_gate_path, unsigned_gate_path):
        with pytest.raises(ValueError):
            record_session_enablement_approval(
                bad_path,
                tmp_path / "bad-approval.json",
                operator="operator",
                parity_verified=True,
                key_file=data["key_file"],
            )
    with pytest.raises(ValueError):
        record_session_enablement_approval(
            gate_path,
            tmp_path / "no-key-approval.json",
            operator="operator",
            parity_verified=True,
        )

    approval = record_session_enablement_approval(
        gate_path,
        tmp_path / "approval.json",
        operator="operator",
        parity_verified=True,
        timestamp=now_iso(),
        key_file=data["key_file"],
    )
    settings_path = _settings_file(tmp_path)
    output_path = data["config"].parent / "config.enabled-auth.json"
    legacy_approval = _with_test_fingerprint(
        approval, "approval_fingerprint"
    )
    legacy_approval_path = _write_json(
        tmp_path / "approval-legacy.json", legacy_approval
    )
    wrong_approval = _with_keyed_test_fingerprint(
        approval, "approval_fingerprint", wrong_key
    )
    wrong_approval_path = _write_json(
        tmp_path / "approval-wrong-key.json", wrong_approval
    )
    for bad_approval in (legacy_approval_path, wrong_approval_path):
        with pytest.raises(ValueError):
            apply_session_enablement(
                data["config"],
                settings=settings_path,
                gate_report_path=gate_path,
                approval_path=bad_approval,
                output_path=output_path,
                key_file=data["key_file"],
            )
        assert not output_path.exists()
    with pytest.raises(ValueError):
        apply_session_enablement(
            data["config"],
            settings=settings_path,
            gate_report_path=gate_path,
            approval_path=tmp_path / "approval.json",
            output_path=output_path,
        )
    assert not output_path.exists()


def test_gate_report_rejects_waived_status_outside_backup_erasure(
    repo_root: Path, tmp_path: Path
) -> None:
    data = _make_evidence(repo_root, tmp_path)
    waiver_path = tmp_path / "waiver.json"
    record_backup_erasure_waiver(
        waiver_path,
        operator="operator",
        decision="WAIVE_BACKUP_ERASURE",
        recorded_at=now_iso(),
        acknowledge_unsupported=True,
        key_file=data["key_file"],
    )
    gate_report = _gate(tmp_path, data, waiver_path=waiver_path)
    gate_path = _write_json(tmp_path / "gates.json", gate_report)
    approval = record_session_enablement_approval(
        gate_path,
        tmp_path / "approval.json",
        operator="operator",
        parity_verified=True,
        timestamp=now_iso(),
        key_file=data["key_file"],
    )
    assert approval["gate_fingerprint"] == gate_report["gate_fingerprint"]
    waived_gate = copy.deepcopy(gate_report)
    waived_gate["gates"]["archive_preflight"]["status"] = "WAIVED"
    waived_gate = _with_keyed_test_fingerprint(
        waived_gate, "gate_fingerprint", data["key_file"]
    )
    waived_path = _write_json(tmp_path / "gates-waived-preflight.json", waived_gate)
    with pytest.raises(ValueError):
        record_session_enablement_approval(
            waived_path,
            tmp_path / "waived-approval.json",
            operator="operator",
            parity_verified=True,
            key_file=data["key_file"],
        )
    output_path = data["config"].parent / "config.enabled-waived.json"
    with pytest.raises(ValueError):
        apply_session_enablement(
            data["config"],
            settings=_settings_file(tmp_path),
            gate_report_path=waived_path,
            approval_path=tmp_path / "approval.json",
            output_path=output_path,
            key_file=data["key_file"],
        )
    assert not output_path.exists()


def test_gate_rejects_arbitrary_canary_checks_and_missing_rollback_hash(
    repo_root: Path, tmp_path: Path
) -> None:
    data = _make_evidence(repo_root, tmp_path)
    waiver_path = tmp_path / "waiver.json"
    record_backup_erasure_waiver(
        waiver_path,
        operator="operator",
        decision="WAIVE_BACKUP_ERASURE",
        recorded_at=now_iso(),
        acknowledge_unsupported=True,
        key_file=data["key_file"],
    )
    assert _gate(tmp_path, data, waiver_path=waiver_path)["overall_status"] == (
        READY_FOR_OPERATOR_APPROVAL
    )

    canary = json.loads(
        Path(data["reports"]["canary"]).read_text(encoding="utf-8")
    )
    canary["checks"] = {"totally_fake_check": True}
    canary["failures"] = []
    canary = _with_keyed_test_fingerprint(
        canary, "report_fingerprint", data["key_file"]
    )
    canary_path = _write_json(tmp_path / "canary-arbitrary-checks.json", canary)
    report = evaluate_session_enablement_gates(
        data["config"],
        citation_record_path=data["citation"],
        preflight_report_path=data["reports"]["preflight"],
        projection_report_path=data["reports"]["projection"],
        rollback_report_path=data["reports"]["rollback"],
        canary_report_path=canary_path,
        waiver_path=waiver_path,
        key_file=data["key_file"],
    )
    assert report["overall_status"] == "BLOCKED"
    canary_gate = report["gates"]["tombstone_canary"]
    assert canary_gate["status"] == "FAIL"
    assert "CHECKS_INVALID" in canary_gate["failed_checks"]

    canary_non_bool = json.loads(
        Path(data["reports"]["canary"]).read_text(encoding="utf-8")
    )
    canary_non_bool["checks"]["baseline_readable"] = "true"
    canary_non_bool = _with_keyed_test_fingerprint(
        canary_non_bool, "report_fingerprint", data["key_file"]
    )
    canary_non_bool_path = _write_json(
        tmp_path / "canary-non-bool.json", canary_non_bool
    )
    report = evaluate_session_enablement_gates(
        data["config"],
        citation_record_path=data["citation"],
        preflight_report_path=data["reports"]["preflight"],
        projection_report_path=data["reports"]["projection"],
        rollback_report_path=data["reports"]["rollback"],
        canary_report_path=canary_non_bool_path,
        waiver_path=waiver_path,
        key_file=data["key_file"],
    )
    assert report["overall_status"] == "BLOCKED"
    assert "CHECKS_NOT_ALL_TRUE" in report["gates"]["tombstone_canary"][
        "failed_checks"
    ]

    rollback = json.loads(
        Path(data["reports"]["rollback"]).read_text(encoding="utf-8")
    )
    rollback.pop("verified_db_sha256", None)
    rollback = _with_keyed_test_fingerprint(
        rollback, "report_fingerprint", data["key_file"]
    )
    rollback_path = _write_json(tmp_path / "rollback-missing-hash.json", rollback)
    report = evaluate_session_enablement_gates(
        data["config"],
        citation_record_path=data["citation"],
        preflight_report_path=data["reports"]["preflight"],
        projection_report_path=data["reports"]["projection"],
        rollback_report_path=rollback_path,
        canary_report_path=data["reports"]["canary"],
        waiver_path=waiver_path,
        key_file=data["key_file"],
    )
    assert report["overall_status"] == "BLOCKED"
    rollback_gate = report["gates"]["archive_rollback"]
    assert rollback_gate["status"] == "FAIL"
    assert "GENERATION_HASH_NOT_VERIFIED" in rollback_gate["failed_checks"]
