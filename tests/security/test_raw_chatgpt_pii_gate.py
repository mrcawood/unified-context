"""WP-F raw ChatGPT ingest security gates and containment tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil

import pytest

from unified_context_core.errors import CoreError
from unified_context_core.ops import raw_chatgpt as raw
from unified_context_core.ops.reduction_review import load_reduction_rule_pack

FIXED_NOW = "2026-01-02T00:00:00+00:00"
AFTER_ONE_MINUTE = "2026-01-02T00:01:00+00:00"
AFTER_TWO_MINUTES = "2026-01-02T00:02:00+00:00"
FAKE_KEY = b"synthetic-test-key-material-32bytes"
EXCLUDED_NAMES = (
    "export.zip",
    "User Online Activity",
    "Financial",
    "User Profile",
)
EXCLUDED_MARKERS = (
    "SYNTHETIC_RAW_ZIP_MARKER",
    "SYNTHETIC_USER_ONLINE_ACTIVITY_MARKER",
    "SYNTHETIC_FINANCIAL_MARKER",
    "SYNTHETIC_USER_PROFILE_MARKER",
    "SYNTHETIC_UNLISTED_MARKER",
)


def _repo_fixture(repo_root: Path) -> Path:
    return repo_root / "conformance" / "fixtures" / "raw_chatgpt"


def _policy_path(repo_root: Path) -> Path:
    return repo_root / "examples" / "homelab" / "reduction" / "chatgpt-default-v1.json"


def _copy_fixture(repo_root: Path, tmp_path: Path) -> Path:
    target = tmp_path / "raw-export"
    shutil.copytree(_repo_fixture(repo_root), target)
    return target


def _write_key(path: Path, value: bytes = FAKE_KEY, mode: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value)
    os.chmod(path, mode)
    return path


def _report(
    repo_root: Path,
    root: Path,
    *,
    synthetic_only: bool = False,
    live_dry_run: str = "RUN",
) -> dict[str, object]:
    return raw.plan_raw_chatgpt_ingest(
        root,
        _policy_path(repo_root),
        max_reason_samples=16,
        synthetic_only=synthetic_only,
        live_dry_run=live_dry_run,
    )


def _artifact(
    repo_root: Path,
    root: Path,
    tmp_path: Path,
    *,
    approval: str = "APPROVED",
    synthetic_only: bool = False,
    live_dry_run: str = "RUN",
    now: str = FIXED_NOW,
    ttl_seconds: int = 86400,
    key_value: bytes = FAKE_KEY,
) -> tuple[Path, Path]:
    key = _write_key(tmp_path / "pii.key", key_value)
    report = _report(
        repo_root,
        root,
        synthetic_only=synthetic_only,
        live_dry_run=live_dry_run,
    )
    output = tmp_path / "pii-review.json"
    raw.record_raw_chatgpt_pii_review(
        report,
        output,
        operator="synthetic-operator",
        approval=approval,
        key_file=key,
        now=now,
        ttl_seconds=ttl_seconds,
    )
    return output, key


def _load(path: Path) -> dict[str, object]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, payload: dict[str, object]) -> None:
    path.write_text(json.dumps(payload, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def _resign(payload: dict[str, object], key: bytes = FAKE_KEY) -> None:
    payload["signature"] = raw._sign_pii_artifact(payload, key)


def _expect_reason(path: Path, key: Path, reason: str, *, now: str = AFTER_ONE_MINUTE, policy=None, kwargs=None):
    assert policy is not None
    with pytest.raises(CoreError) as excinfo:
        raw.verify_raw_chatgpt_pii_review(
            path,
            policy,
            key,
            now=now,
            **(kwargs or {}),
        )
    assert excinfo.value.reason == reason


def test_pii_review_signature_and_approval_fail_closed(
    repo_root: Path, tmp_path: Path
) -> None:
    root = _copy_fixture(repo_root, tmp_path)
    artifact_path, key = _artifact(repo_root, root, tmp_path)

    # Happy path verifies.
    summary = raw.verify_raw_chatgpt_pii_review(
        artifact_path,
        load_reduction_rule_pack(_policy_path(repo_root)),
        key,
        now=AFTER_ONE_MINUTE,
    )
    assert summary["status"] == "APPROVED"
    assert summary["signature_verified"] is True
    assert summary["synthetic_only"] is False

    # Missing artifact / missing argument.
    with pytest.raises(CoreError) as excinfo:
        raw.ingest_raw_chatgpt_export(
            root, _policy_path(repo_root), tmp_path / "missing-out", apply=True
        )
    assert excinfo.value.reason == "PII_REVIEW_REQUIRED"
    assert not (tmp_path / "missing-out").exists()
    with pytest.raises(CoreError) as excinfo:
        raw.verify_raw_chatgpt_pii_review(
            tmp_path / "absent.json",
            load_reduction_rule_pack(_policy_path(repo_root)),
            key,
            now=AFTER_ONE_MINUTE,
        )
    assert excinfo.value.reason == "PII_REVIEW_UNAVAILABLE"

    # Unsigned artifact.
    unsigned = _load(artifact_path)
    unsigned.pop("signature")
    unsigned_path = tmp_path / "unsigned.json"
    _write(unsigned_path, unsigned)
    _expect_reason(unsigned_path, key, "PII_REVIEW_UNSIGNED", policy=load_reduction_rule_pack(_policy_path(repo_root)))

    # Tampered field without re-signing.
    tampered = _load(artifact_path)
    tampered["operator"] = "different-operator"
    tampered_path = tmp_path / "tampered.json"
    _write(tampered_path, tampered)
    _expect_reason(tampered_path, key, "PII_REVIEW_SIGNATURE_INVALID", policy=load_reduction_rule_pack(_policy_path(repo_root)))

    # Wrong signing key.
    wrong_key = _write_key(tmp_path / "wrong.key", b"another-synthetic-key-material-32b")
    _expect_reason(artifact_path, wrong_key, "PII_REVIEW_SIGNATURE_INVALID", policy=load_reduction_rule_pack(_policy_path(repo_root)))

    # Unsafe key permissions and symlink key.
    unsafe_key = _write_key(tmp_path / "unsafe.key", FAKE_KEY, 0o644)
    _expect_reason(artifact_path, unsafe_key, "PII_REVIEW_KEY_PERMISSIONS_UNSAFE", policy=load_reduction_rule_pack(_policy_path(repo_root)))
    short_key = _write_key(tmp_path / "short.key", b"short")
    _expect_reason(artifact_path, short_key, "PII_REVIEW_KEY_INVALID", policy=load_reduction_rule_pack(_policy_path(repo_root)))
    link_key = tmp_path / "link.key"
    link_key.symlink_to(key)
    _expect_reason(artifact_path, link_key, "PII_REVIEW_KEY_UNAVAILABLE", policy=load_reduction_rule_pack(_policy_path(repo_root)))

    # Policy mismatch (artifact signed for the ChatGPT pack).
    gmail_policy = load_reduction_rule_pack(
        repo_root / "examples" / "homelab" / "reduction" / "gmail-default-v1.json"
    )
    _expect_reason(artifact_path, key, "PII_REVIEW_POLICY_MISMATCH", policy=gmail_policy)

    # Signed but semantically invalid variants fail closed.
    for field_name, value, expected_reason in (
        ("raw_zip_indexed", True, "PII_REVIEW_RAW_ZIP_CLAIM_INVALID"),
        ("excluded_categories", ["raw_zip"], "PII_REVIEW_EXCLUSIONS_MISMATCH"),
        ("excluded_never_opened", False, "PII_REVIEW_EXCLUSIONS_MISMATCH"),
        ("content_safe", False, "PII_REVIEW_CONTENT_UNSAFE"),
        ("policy_fingerprint", "0" * 64, "PII_REVIEW_POLICY_MISMATCH"),
    ):
        mutated = _load(artifact_path)
        mutated[field_name] = value
        _resign(mutated)
        mutated_path = tmp_path / f"mutated-{field_name}.json"
        _write(mutated_path, mutated)
        _expect_reason(
            mutated_path,
            key,
            expected_reason,
            policy=load_reduction_rule_pack(_policy_path(repo_root)),
        )

    # Pending approval is signed but not approved.
    pending_path, pending_key = _artifact(
        repo_root,
        root,
        tmp_path / "pending",
        approval="PENDING_OPERATOR_REVIEW",
    )
    _expect_reason(
        pending_path,
        pending_key,
        "PII_REVIEW_NOT_APPROVED",
        policy=load_reduction_rule_pack(_policy_path(repo_root)),
    )
    with pytest.raises(CoreError) as excinfo:
        raw.ingest_raw_chatgpt_export(
            root,
            _policy_path(repo_root),
            tmp_path / "pending-out",
            apply=True,
            pii_review_path=pending_path,
            key_file=pending_key,
            now=AFTER_ONE_MINUTE,
        )
    assert excinfo.value.reason == "PII_REVIEW_NOT_APPROVED"
    assert not (tmp_path / "pending-out").exists()

    # Expired artifact.
    expired_path, expired_key = _artifact(
        repo_root,
        root,
        tmp_path / "expired",
        ttl_seconds=60,
    )
    _expect_reason(
        expired_path,
        expired_key,
        "PII_REVIEW_EXPIRED",
        now=AFTER_TWO_MINUTES,
        policy=load_reduction_rule_pack(_policy_path(repo_root)),
    )

    # Synthetic-only review cannot authorize apply.
    synthetic_path, synthetic_key = _artifact(
        repo_root,
        root,
        tmp_path / "synthetic",
        synthetic_only=True,
        live_dry_run="NOT_RUN",
    )
    _expect_reason(
        synthetic_path,
        synthetic_key,
        "PII_REVIEW_SYNTHETIC_ONLY",
        policy=load_reduction_rule_pack(_policy_path(repo_root)),
    )
    with pytest.raises(CoreError) as excinfo:
        raw.ingest_raw_chatgpt_export(
            root,
            _policy_path(repo_root),
            tmp_path / "synthetic-out",
            apply=True,
            pii_review_path=synthetic_path,
            key_file=synthetic_key,
            now=AFTER_ONE_MINUTE,
        )
    assert excinfo.value.reason == "PII_REVIEW_SYNTHETIC_ONLY"
    assert not (tmp_path / "synthetic-out").exists()


def test_apply_verifies_gate_before_reading_raw_content(
    repo_root: Path, tmp_path: Path, monkeypatch
) -> None:
    calls: list[str] = []

    def guard_preflight(*args, **kwargs):
        calls.append("preflight")
        raise AssertionError("raw export preflight must not run before review verification")

    def guard_load(*args, **kwargs):
        calls.append("load")
        raise AssertionError("raw conversations must not be read before review verification")

    monkeypatch.setattr(raw, "_preflight", guard_preflight)
    monkeypatch.setattr(raw, "_load_raw_records", guard_load)
    root = tmp_path / "unreadable-raw-root"
    with pytest.raises(CoreError) as excinfo:
        raw.ingest_raw_chatgpt_export(
            root,
            _policy_path(repo_root),
            tmp_path / "out",
            apply=True,
        )
    assert excinfo.value.reason == "PII_REVIEW_REQUIRED"
    assert calls == []
    assert not root.exists()
    assert not (tmp_path / "out").exists()


def test_excluded_paths_never_opened_or_indexed(
    repo_root: Path, tmp_path: Path, monkeypatch
) -> None:
    root = _copy_fixture(repo_root, tmp_path)
    # A symlink inside an excluded directory must not be followed because the
    # excluded directory is never descended into.
    (root / "Financial" / "nested-link").symlink_to(root / "conversations.json")
    policy = _policy_path(repo_root)
    key = _write_key(tmp_path / "pii.key")
    plan = raw.plan_raw_chatgpt_ingest(
        root, policy, synthetic_only=False, live_dry_run="RUN"
    )
    artifact_path = tmp_path / "pii-review.json"
    raw.record_raw_chatgpt_pii_review(
        plan,
        artifact_path,
        operator="synthetic-operator",
        approval="APPROVED",
        key_file=key,
        now=FIXED_NOW,
    )

    real_open = os.open
    opened: list[str] = []

    def guarded_open(path, flags, *args, **kwargs):
        opened.append(str(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(raw.os, "open", guarded_open)
    output = tmp_path / "reduced-archive"
    result = raw.ingest_raw_chatgpt_export(
        root,
        policy,
        output,
        apply=True,
        pii_review_path=artifact_path,
        key_file=key,
        now=AFTER_ONE_MINUTE,
    )
    assert result["status"] == "WRITTEN"
    forbidden_components = set(EXCLUDED_NAMES) | {"nested-link", "unlisted"}
    for path_text in opened:
        parts = set(Path(path_text).parts)
        assert parts.isdisjoint(forbidden_components), path_text
        assert not path_text.endswith(".zip")
    assert any(path.endswith("conversations.json") for path in opened)
    assert result["preflight"]["excluded_counts"] == {
        "financial": 1,
        "raw_zip": 1,
        "unlisted": 1,
        "user_online_activity": 1,
        "user_profile": 1,
    }
    output_text = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in output.rglob("*")
        if path.is_file()
    )
    for marker in EXCLUDED_MARKERS:
        assert marker not in output_text
    records = [
        json.loads(line)
        for line in (output / "canonical" / "conversations-000.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    assert len(records) == 2
    assert {record["source_id"] for record in records} == {
        "raw-conv-authored-001",
        "raw-conv-code-001",
    }


def test_symlink_containment_fails_closed(repo_root: Path, tmp_path: Path) -> None:
    root = _copy_fixture(repo_root, tmp_path)
    (root / "linked.json").symlink_to(root / "conversations.json")
    with pytest.raises(CoreError) as excinfo:
        raw.preflight_raw_chatgpt_export(root, policy_path=_policy_path(repo_root))
    assert excinfo.value.reason == "RAW_EXPORT_CONTAINMENT"
    root_link = tmp_path / "raw-root-link"
    root_link.symlink_to(root)
    with pytest.raises(CoreError) as excinfo:
        raw.preflight_raw_chatgpt_export(root_link, policy_path=_policy_path(repo_root))
    assert excinfo.value.reason == "RAW_EXPORT_CONTAINMENT"


def test_signing_key_strict_mode_allowlist(
    repo_root: Path, tmp_path: Path
) -> None:
    for index, mode in enumerate((0o600, 0o400)):
        key = _write_key(tmp_path / f"allowed-{index}.key", FAKE_KEY, mode)
        assert raw._load_pii_signing_key(key) == FAKE_KEY
    for index, mode in enumerate((0o700, 0o500, 0o440, 0o640, 0o644)):
        key = _write_key(tmp_path / f"rejected-{index}.key", FAKE_KEY, mode)
        with pytest.raises(CoreError) as excinfo:
            raw._load_pii_signing_key(key)
        assert excinfo.value.reason == "PII_REVIEW_KEY_PERMISSIONS_UNSAFE"


def test_policy_fingerprint_commits_to_full_policy_document(
    repo_root: Path, tmp_path: Path
) -> None:
    policy_path = _policy_path(repo_root)
    base_policy = load_reduction_rule_pack(policy_path)
    base_fingerprint = base_policy.describe().fingerprint
    assert "risk_patterns" in base_policy.policy_document
    assert "thresholds" in base_policy.policy_document
    original = json.loads(policy_path.read_text(encoding="utf-8"))
    mutations = {
        "risk_patterns": lambda doc: doc["risk_patterns"]["pii"].append(
            {"name": "synthetic_extra", "pattern": "SYNTH"}
        ),
        "thresholds": lambda doc: doc["thresholds"].__setitem__("min_user_chars", 999),
        "content_class_rules": lambda doc: doc["content_class_rules"]["code"].__setitem__(
            "index_eligible", False
        ),
        "tier_mapping_rules": lambda doc: doc["tier_mapping_rules"][0].__setitem__(
            "tier", "T1_METADATA_STUB"
        ),
        "indexing_rules": lambda doc: doc["indexing_rules"].__setitem__(
            "exclude_quarantined", False
        ),
    }
    for name, mutate in mutations.items():
        mutated = json.loads(json.dumps(original))
        mutate(mutated)
        target = tmp_path / f"policy-{name}.json"
        target.write_text(json.dumps(mutated), encoding="utf-8")
        assert load_reduction_rule_pack(target).describe().fingerprint != base_fingerprint


def test_committed_pii_review_template_is_not_accepted(
    repo_root: Path, tmp_path: Path
) -> None:
    template = (
        repo_root
        / "examples"
        / "homelab"
        / "raw_chatgpt"
        / "pii-review.example.json"
    )
    payload = _load(template)
    assert payload["status"] == "PENDING_OPERATOR_REVIEW"
    assert payload["signature"] is None
    key = _write_key(tmp_path / "pii.key")
    _expect_reason(
        template,
        key,
        "PII_REVIEW_UNSIGNED",
        policy=load_reduction_rule_pack(_policy_path(repo_root)),
    )
    enable_text = (
        repo_root
        / "examples"
        / "homelab"
        / "raw_chatgpt"
        / "config.raw-chatgpt-enable.txt"
    ).read_text(encoding="utf-8")
    assert "TEXT ONLY" in enable_text
    assert "raw-chatgpt-reduced" in enable_text
    assert "verify-citations" in enable_text


def test_errors_and_reports_do_not_leak_content_or_paths(
    repo_root: Path, tmp_path: Path
) -> None:
    root = _copy_fixture(repo_root, tmp_path)
    policy = _policy_path(repo_root)
    plan = raw.plan_raw_chatgpt_ingest(root, policy, synthetic_only=True)
    rendered = json.dumps(plan, sort_keys=True)
    assert str(tmp_path) not in rendered
    for marker in EXCLUDED_MARKERS:
        assert marker not in rendered

    invalid_root = tmp_path / "invalid-raw"
    invalid_root.mkdir()
    (invalid_root / "conversations.json").write_text(
        "SENSITIVE_RAW_BODY_MARKER not-json", encoding="utf-8"
    )
    with pytest.raises(CoreError) as excinfo:
        raw.plan_raw_chatgpt_ingest(invalid_root, policy, synthetic_only=True)
    payload = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert excinfo.value.reason == "RAW_CONVERSATIONS_INVALID"
    assert "SENSITIVE_RAW_BODY_MARKER" not in payload
    assert str(invalid_root) not in payload

    malformed_root = tmp_path / "malformed-raw"
    malformed_root.mkdir()
    (malformed_root / "conversations.json").write_text(
        json.dumps(
            [
                {
                    "id": "SENSITIVE_ID_MARKER",
                    "title": "SENSITIVE_TITLE_MARKER",
                    "mapping": [],
                }
            ]
        ),
        encoding="utf-8",
    )
    with pytest.raises(CoreError) as excinfo:
        raw.plan_raw_chatgpt_ingest(malformed_root, policy, synthetic_only=True)
    payload = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert excinfo.value.reason == "RAW_RECORD_INVALID"
    assert "SENSITIVE_ID_MARKER" not in payload
    assert "SENSITIVE_TITLE_MARKER" not in payload
    assert str(malformed_root) not in payload
