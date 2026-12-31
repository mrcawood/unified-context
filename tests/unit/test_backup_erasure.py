"""backup erasure adapter and explicit operator waiver tests."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path

import pytest

from unified_context_core.config import load_config
from unified_context_core.sessions.admin import SessionAdmin
from unified_context_core.sessions.backup import (
    ACKNOWLEDGED,
    FAILED,
    INVALID,
    LOCAL_ADAPTER,
    READY,
    UNSUPPORTED,
    LocalSessionBackupStore,
    UnsupportedBackupStore,
    backup_adapter_binding,
    erase_backup_sessions,
    load_backup_erasure_waiver,
    probe_backup_adapter,
    record_backup_erasure_waiver,
    resolve_backup_store,
    validate_backup_erasure_waiver,
)

from tests.session_support import write_config, write_signing_key


def _private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _store_with_two_sessions(tmp_path: Path) -> tuple[Path, Path, Path]:
    root = _private_dir(tmp_path / "backup-mirror")
    artifacts = _private_dir(root / "sessions")
    first = artifacts / "first.bin"
    second = artifacts / "second.bin"
    first.write_bytes(b"synthetic-session-backup-one")
    second.write_bytes(b"synthetic-session-backup-two")
    os.chmod(first, 0o600)
    os.chmod(second, 0o600)
    index = {
        "schema_version": "1.0.0",
        "kind": "session-backup-index",
        "store_id": "managed-backups",
        "entries": [
            {
                "silo": "silo-a",
                "session_id": "session-one",
                "artifact": "sessions/first.bin",
                "sha256": hashlib.sha256(first.read_bytes()).hexdigest(),
            },
            {
                "silo": "silo-a",
                "session_id": "session-two",
                "artifact": "sessions/second.bin",
                "sha256": hashlib.sha256(second.read_bytes()).hexdigest(),
            },
        ],
    }
    index_path = root / "backup-index.json"
    index_path.write_text(json.dumps(index, sort_keys=True, indent=2) + "\n")
    os.chmod(index_path, 0o600)
    return root, first, second


def test_local_backup_adapter_erases_and_verifies(tmp_path: Path) -> None:
    root, first, second = _store_with_two_sessions(tmp_path)
    store = LocalSessionBackupStore(root)
    inventory = store.inventory()
    assert inventory.status == "AVAILABLE"
    assert inventory.sessions == (
        ("silo-a", "session-one"),
        ("silo-a", "session-two"),
    )
    report = erase_backup_sessions(store, (("silo-a", "session-one"),))
    assert report.deletion.status == ACKNOWLEDGED
    assert report.deletion.verified is True
    assert report.deletion.residual_external_copies is False
    assert report.verification.status == ACKNOWLEDGED
    assert report.verification.verified is True
    assert report.delegated_to_local_acceptance is False
    assert not first.exists()
    assert second.exists()
    remaining = json.loads((root / "backup-index.json").read_text())
    assert [entry["session_id"] for entry in remaining["entries"]] == ["session-two"]
    # Repeating erasure is truthful about absence and still verified.
    again = store.delete_or_rewrite((("silo-a", "session-one"),))
    assert again.status == ACKNOWLEDGED
    assert again.detail == "NOT_PRESENT"
    assert store.verify((("silo-a", "session-one"),)).verified is True


def test_local_backup_adapter_fails_closed_on_tamper_and_permissions(
    tmp_path: Path,
) -> None:
    root, first, second = _store_with_two_sessions(tmp_path)
    first.write_bytes(b"tampered-content-different-bytes")
    store = LocalSessionBackupStore(root)
    result = store.delete_or_rewrite((("silo-a", "session-one"),))
    assert result.status == FAILED
    assert result.verified is False
    assert result.detail == "BACKUP_ARTIFACT_HASH_MISMATCH"
    assert first.exists() and second.exists()
    (root / "backup-index.json").chmod(0o644)
    key = write_signing_key(tmp_path / "keys")
    probe = probe_backup_adapter(
        LOCAL_ADAPTER, {"root": str(root)}, key_file=key
    )
    assert probe["status"] == INVALID
    assert probe["verified_capable"] is False
    assert probe["erasure_passed"] is False
    assert "BACKUP_INDEX_PERMISSIONS_UNSAFE" == probe["reason"]


def test_probe_and_resolution_are_truthful(tmp_path: Path) -> None:
    root, _first, _second = _store_with_two_sessions(tmp_path)
    key = write_signing_key(tmp_path / "keys")
    probe = probe_backup_adapter(
        LOCAL_ADAPTER, {"root": str(root)}, key_file=key
    )
    assert probe["kind"] == "backup-adapter-probe"
    assert probe["status"] == READY
    assert probe["verified_capable"] is True
    assert probe["delete_or_rewrite_supported"] is True
    assert probe["verify_supported"] is True
    assert probe["erasure_status"] == "ADAPTER_READY"
    assert probe["erasure_passed"] is False
    assert probe["input_fingerprint"] == backup_adapter_binding(
        LOCAL_ADAPTER, {"root": str(root)}
    )
    assert str(root) not in json.dumps(probe, sort_keys=True)
    assert resolve_backup_store(None) is None
    assert isinstance(resolve_backup_store(LOCAL_ADAPTER, {}), UnsupportedBackupStore)
    assert isinstance(
        resolve_backup_store("unknown.adapter", {}), UnsupportedBackupStore
    )
    missing = probe_backup_adapter(None, {}, key_file=key)
    assert missing["status"] == UNSUPPORTED
    assert missing["erasure_passed"] is False
    unknown = probe_backup_adapter("unknown.adapter", {}, key_file=key)
    assert unknown["status"] == UNSUPPORTED
    assert unknown["reason"] == "UNKNOWN_BACKUP_ADAPTER"
    unresolved = probe_backup_adapter(LOCAL_ADAPTER, {}, key_file=key)
    assert unresolved["status"] == INVALID
    assert unresolved["reason"] == "ADAPTER_ROOT_UNCONFIGURED"
    assert isinstance(resolve_backup_store(LOCAL_ADAPTER, {"root": str(root)}), LocalSessionBackupStore)


def test_session_admin_delete_uses_configured_local_adapter(tmp_path: Path) -> None:
    root, first, second = _store_with_two_sessions(tmp_path)
    config_path = write_config(
        tmp_path,
        sessions={
            "enabled": False,
            "tombstones_path": "../session/tombstones.json",
            "backup_adapter": LOCAL_ADAPTER,
            "backup_adapter_options": {"root": "../backup-mirror"},
        },
    )
    loaded = load_config(config_path).config
    assert loaded.sessions.backup_adapter == LOCAL_ADAPTER
    assert Path(loaded.sessions.backup_adapter_options["root"]) == root.resolve()
    admin = SessionAdmin(loaded, work_dir=tmp_path / "index")
    report = admin.delete("silo-a", "session-one")
    assert report["backup"]["deletion"]["status"] == ACKNOWLEDGED
    assert report["backup"]["deletion"]["verified"] is True
    assert report["backup"]["verification"]["verified"] is True
    assert report["residual_external_copies"] is True
    assert not first.exists()
    assert second.exists()
    assert report["content_free"] is True
    assert report["failures"] == []


def test_session_admin_delete_surfaces_backup_failures_top_level(
    tmp_path: Path,
) -> None:
    root, first, second = _store_with_two_sessions(tmp_path)
    first.write_bytes(b"synthetic-tampered-different-bytes")
    config_path = write_config(
        tmp_path,
        sessions={
            "enabled": False,
            "tombstones_path": "../session/tombstones.json",
            "backup_adapter": LOCAL_ADAPTER,
            "backup_adapter_options": {"root": "../backup-mirror"},
        },
    )
    loaded = load_config(config_path).config
    admin = SessionAdmin(loaded, work_dir=tmp_path / "index")
    report = admin.delete("silo-a", "session-one")
    assert report["backup"]["deletion"]["status"] == FAILED
    assert report["backup"]["deletion"]["verified"] is False
    assert report["backup"]["verification"]["verified"] is False
    assert report["residual_external_copies"] is True
    assert any(item.startswith("backup:") for item in report["failures"])
    assert any(
        item == "backup:deletion:FAILED:BACKUP_ARTIFACT_HASH_MISMATCH"
        for item in report["failures"]
    )
    assert "synthetic-tampered" not in json.dumps(report, sort_keys=True)

    # Default unsupported store is also surfaced in top-level failures.
    unsupported_tmp = tmp_path / "unsupported"
    unsupported_tmp.mkdir()
    config_path = write_config(
        unsupported_tmp,
        sessions={
            "enabled": False,
            "tombstones_path": "../session/tombstones.json",
        },
    )
    loaded = load_config(config_path).config
    admin = SessionAdmin(loaded, work_dir=unsupported_tmp / "index")
    unsupported = admin.delete("silo-a", "session-one")
    assert unsupported["backup"]["deletion"]["status"] == UNSUPPORTED
    assert unsupported["backup"]["verification"]["status"] == "UNVERIFIED"
    assert any(item.startswith("backup:") for item in unsupported["failures"])


def test_waiver_recording_requires_explicit_operator_decision(tmp_path: Path) -> None:
    output = tmp_path / "waiver.json"
    key = write_signing_key(tmp_path / "keys")
    with pytest.raises(ValueError):
        record_backup_erasure_waiver(
            output,
            operator="operator",
            decision="WAIVE_BACKUP_ERASURE",
            acknowledge_unsupported=False,
            key_file=key,
        )
    assert not output.exists()
    with pytest.raises(ValueError):
        record_backup_erasure_waiver(
            output,
            operator="operator",
            decision="DELETE_EVERYTHING",
            acknowledge_unsupported=True,
            key_file=key,
        )
    with pytest.raises(ValueError):
        record_backup_erasure_waiver(
            output,
            operator="",
            decision="WAIVE_BACKUP_ERASURE",
            acknowledge_unsupported=True,
            key_file=key,
        )
    artifact = record_backup_erasure_waiver(
        output,
        operator="operator",
        decision="WAIVE_BACKUP_ERASURE",
        note="synthetic explicit waiver",
        recorded_at=datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        acknowledge_unsupported=True,
        key_file=key,
    )
    assert artifact["kind"] == "backup-erasure-waiver"
    assert artifact["decision"] == "WAIVE_BACKUP_ERASURE"
    assert artifact["erasure_status"] == UNSUPPORTED
    assert artifact["erasure_passed"] is False
    assert artifact["erasure_verified"] is False
    assert artifact["waiver_recorded"] is True
    assert artifact["residual_external_copies"] is True
    assert artifact["content_safe"] is True
    assert len(artifact["waiver_fingerprint"]) == 64
    assert output.stat().st_mode & 0o077 == 0
    validated = validate_backup_erasure_waiver(artifact, key_file=key)
    assert validated["valid"] is True
    assert validated["erasure_passed"] is False
    assert validated["waiver_recorded"] is True
    loaded = load_backup_erasure_waiver(output, key_file=key)
    assert loaded["waiver_fingerprint"] == artifact["waiver_fingerprint"]
    # Tampering that claims erasure passed must fail validation.
    tampered = dict(artifact)
    tampered["erasure_passed"] = True
    with pytest.raises(ValueError):
        validate_backup_erasure_waiver(tampered, key_file=key)
    tampered = dict(artifact)
    tampered["erasure_status"] = "VERIFIED"
    with pytest.raises(ValueError):
        validate_backup_erasure_waiver(tampered, key_file=key)
    tampered = dict(artifact)
    tampered["note"] = "changed"
    with pytest.raises(ValueError):
        validate_backup_erasure_waiver(tampered, key_file=key)
    # Legacy unkeyed self-hash and wrong-key artifacts are rejected.
    legacy = dict(artifact)
    legacy_body = {
        key_name: value
        for key_name, value in legacy.items()
        if key_name != "waiver_fingerprint"
    }
    legacy["waiver_fingerprint"] = hashlib.sha256(
        json.dumps(legacy_body, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    with pytest.raises(ValueError):
        validate_backup_erasure_waiver(legacy, key_file=key)
    wrong_key = write_signing_key(tmp_path / "wrong-keys")
    with pytest.raises(ValueError):
        validate_backup_erasure_waiver(artifact, key_file=wrong_key)
