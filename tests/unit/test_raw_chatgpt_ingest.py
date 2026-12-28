"""WP-F reduced raw ChatGPT export ingest tooling tests.

All tests use committed synthetic fixtures or temporary copies.  No test reads
a real raw export, live endpoint, or private host path.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import zipfile

import pytest

from unified_context_core.cli import main
from unified_context_core.connectors.conversation_archive import ArchiveCitation
from unified_context_core.connectors.registry import collect_source
from unified_context_core.conformance.runner import load_profile
from unified_context_core.errors import CoreError
from unified_context_core.models import LimitsConfig, SourceConfig
from unified_context_core.ops import raw_chatgpt as raw
from unified_context_core.policy.reduction import assert_content_safe_plan

FIXED_REVIEWED_AT = "2026-01-02T00:00:00+00:00"
FIXED_AFTER = "2026-01-02T00:01:00+00:00"
FAKE_KEY = b"synthetic-test-key-material-32bytes"
EXCLUDED_MARKERS = (
    "SYNTHETIC_RAW_ZIP_MARKER",
    "SYNTHETIC_RAW_ZIP_ONLINE_MARKER",
    "SYNTHETIC_USER_ONLINE_ACTIVITY_MARKER",
    "SYNTHETIC_FINANCIAL_MARKER",
    "SYNTHETIC_USER_PROFILE_MARKER",
    "SYNTHETIC_UNLISTED_MARKER",
)
CONTENT_MARKERS = (
    "Synthetic raw code conversation",
    "Synthetic raw planning conversation",
    "Synthetic short exchange",
    "Synthetic restricted fixture",
    "synthetic_widget_contract",
    "api_key=synthetic-placeholder",
    "Synthetic authored planning message",
)


def _fixture_root(repo_root: Path) -> Path:
    return repo_root / "conformance" / "fixtures" / "raw_chatgpt"


def _policy(repo_root: Path) -> Path:
    return repo_root / "examples" / "homelab" / "reduction" / "chatgpt-default-v1.json"


def _copy_fixture(repo_root: Path, tmp_path: Path) -> Path:
    target = tmp_path / "raw-export"
    shutil.copytree(_fixture_root(repo_root), target)
    return target


def _key(tmp_path: Path) -> Path:
    path = tmp_path / "pii-review.key"
    path.write_bytes(FAKE_KEY)
    os.chmod(path, 0o600)
    return path


def _approved_artifact(
    repo_root: Path,
    root: Path,
    tmp_path: Path,
    *,
    approval: str = "APPROVED",
    synthetic_only: bool = False,
    live_dry_run: str = "RUN",
    now: str = FIXED_REVIEWED_AT,
    ttl_seconds: int = 86400,
) -> tuple[Path, dict[str, object]]:
    policy = _policy(repo_root)
    report = raw.plan_raw_chatgpt_ingest(
        root,
        policy,
        max_reason_samples=16,
        synthetic_only=synthetic_only,
        live_dry_run=live_dry_run,
    )
    output = tmp_path / "pii-review.json"
    key = _key(tmp_path)
    artifact = raw.record_raw_chatgpt_pii_review(
        report,
        output,
        operator="synthetic-operator",
        approval=approval,
        key_file=key,
        now=now,
        ttl_seconds=ttl_seconds,
    )
    return output, artifact


def test_preflight_classifies_excluded_paths_and_raw_zip(
    repo_root: Path, tmp_path: Path
) -> None:
    root = _copy_fixture(repo_root, tmp_path)
    report = raw.preflight_raw_chatgpt_export(
        root, policy_path=_policy(repo_root)
    )
    assert report["status"] == "OK"
    assert report["conversation_files"] == ["conversations.json"]
    assert report["excluded_counts"] == {
        "financial": 1,
        "raw_zip": 1,
        "unlisted": 1,
        "user_online_activity": 1,
        "user_profile": 1,
    }
    assert report["excluded_categories"] == list(raw.EXCLUDED_CATEGORIES)
    assert report["excluded_never_opened"] is True
    assert report["raw_zip_present"] is True
    assert report["raw_zip_indexed"] is False
    assert report["content_safe"] is True
    assert len(str(report["policy_fingerprint"])) == 64


def test_raw_zip_root_and_zip_bytes_are_rejected(
    repo_root: Path, tmp_path: Path
) -> None:
    policy = _policy(repo_root)
    zip_path = _fixture_root(repo_root) / "export.zip"
    with pytest.raises(CoreError) as excinfo:
        raw.preflight_raw_chatgpt_export(zip_path, policy_path=policy)
    assert excinfo.value.reason == "RAW_ZIP_REFUSED"

    root = tmp_path / "raw-zip-bytes"
    root.mkdir()
    (root / "conversations.json").write_bytes(zip_path.read_bytes())
    with pytest.raises(CoreError) as excinfo:
        raw.preflight_raw_chatgpt_export(root, policy_path=policy)
    assert excinfo.value.reason == "RAW_ZIP_REFUSED"
    with pytest.raises(CoreError) as excinfo:
        raw.plan_raw_chatgpt_ingest(root, policy, synthetic_only=True)
    assert excinfo.value.reason == "RAW_ZIP_REFUSED"
    with pytest.raises(CoreError) as excinfo:
        raw.ingest_raw_chatgpt_export(
            root, policy, tmp_path / "out", apply=False, synthetic_only=True
        )
    assert excinfo.value.reason == "RAW_ZIP_REFUSED"

    # A zip file is a normal excluded entry when conversations.json is valid.
    fixture = _copy_fixture(repo_root, tmp_path / "fixture")
    assert (fixture / "export.zip").is_file()
    plan = raw.plan_raw_chatgpt_ingest(fixture, policy, synthetic_only=True)
    assert plan["preflight"]["excluded_counts"]["raw_zip"] == 1
    assert plan["raw_zip_indexed"] is False


def test_dry_run_plan_content_safe_and_reduction_policy_applied(
    repo_root: Path, tmp_path: Path
) -> None:
    root = _copy_fixture(repo_root, tmp_path)
    plan = raw.plan_raw_chatgpt_ingest(
        root,
        _policy(repo_root),
        max_reason_samples=16,
        synthetic_only=True,
    )
    assert plan["kind"] == raw.PLAN_KIND
    assert plan["status"] == "OK"
    assert plan["content_safe"] is True
    assert plan["configured_enabled"] is False
    assert plan["plan_enabled"] is True
    assert plan["dry_run"] is True
    assert plan["enforced"] is False
    assert plan["operator_gate_required"] is True
    assert plan["pii_review_required"] is True
    assert plan["raw_zip_indexed"] is False
    assert plan["excluded_categories"] == list(raw.EXCLUDED_CATEGORIES)
    assert plan["synthetic_only"] is True
    assert plan["live_dry_run"] == "NOT_RUN"
    assert plan["citation_scheme"]["manifest_path"] == "manifest.json"
    assert plan["citation_scheme"]["record_identifier"] == "source_id"
    reducer = plan["reduction_plan"]
    assert reducer["total_records"] == 4
    assert reducer["eligible_records"] == 2
    assert reducer["excluded_records"] == 2
    assert reducer["class_counts"]["content_class"] == {
        "content.code": 1,
        "content.planning": 1,
        "content.short_exchange": 1,
        "content.stub": 1,
    }
    assert reducer["reason_counts"] == {
        "reason.authored_conversation": 1,
        "reason.code_conversation": 1,
        "reason.short_exchange": 1,
        "reason.single_turn_or_empty": 1,
    }
    assert plan["screening"]["preset"] == "strict"
    assert plan["screening"]["records_scanned"] == 5
    assert plan["screening"]["records_kept"] == 4
    assert plan["screening"]["records_excluded"] == 1
    assert plan["screening"]["excluded_by_rule"]
    assert reducer["configured_enabled"] is False
    assert reducer["plan_enabled"] is True
    assert_content_safe_plan(plan)
    rendered = json.dumps(plan, sort_keys=True)
    for marker in (*EXCLUDED_MARKERS, *CONTENT_MARKERS):
        assert marker not in rendered
    assert "raw-conv-" not in rendered


def test_dry_run_ingest_writes_nothing_and_is_content_safe(
    repo_root: Path, tmp_path: Path
) -> None:
    root = _copy_fixture(repo_root, tmp_path)
    output = tmp_path / "reduced"
    report = raw.ingest_raw_chatgpt_export(
        root,
        _policy(repo_root),
        output,
        apply=False,
        synthetic_only=True,
    )
    assert report["status"] == "DRY_RUN"
    assert report["kind"] == raw.PLAN_KIND
    assert report["ingest_dry_run"] is True
    assert report["pii_review_required"] is True
    assert report["pii_review_supplied"] is False
    assert report["pii_review_status"] == "NOT_PROVIDED"
    assert report["content_safe"] is True
    assert report["reduction_plan"]["eligible_records"] == 2
    assert not output.exists()
    rendered = json.dumps(report, sort_keys=True)
    for marker in (*EXCLUDED_MARKERS, *CONTENT_MARKERS):
        assert marker not in rendered
    assert str(tmp_path) not in rendered


def test_apply_with_signed_approval_writes_only_eligible_records(
    repo_root: Path, tmp_path: Path
) -> None:
    root = _copy_fixture(repo_root, tmp_path)
    policy = _policy(repo_root)
    key = _key(tmp_path)
    report = raw.plan_raw_chatgpt_ingest(
        root,
        policy,
        synthetic_only=False,
        live_dry_run="RUN",
    )
    artifact_path = tmp_path / "pii-review.json"
    artifact = raw.record_raw_chatgpt_pii_review(
        report,
        artifact_path,
        operator="synthetic-operator",
        approval="APPROVED",
        key_file=key,
        now=FIXED_REVIEWED_AT,
        ttl_seconds=86400,
    )
    assert artifact["status"] == "APPROVED"
    assert artifact["synthetic_only"] is False
    assert artifact["live_dry_run"] == "RUN"
    assert artifact["raw_zip_indexed"] is False
    assert artifact["signature"].startswith("hmac-sha256:")
    assert artifact_path.stat().st_mode & 0o077 == 0
    assert artifact_path.parent.stat().st_mode & 0o077 == 0
    rendered_artifact = json.dumps(artifact, sort_keys=True)
    for marker in (*EXCLUDED_MARKERS, *CONTENT_MARKERS):
        assert marker not in rendered_artifact

    output = tmp_path / "reduced-archive"
    result = raw.ingest_raw_chatgpt_export(
        root,
        policy,
        output,
        apply=True,
        pii_review_path=artifact_path,
        key_file=key,
        now=FIXED_AFTER,
        synthetic_only=False,
    )
    assert result["kind"] == raw.RESULT_KIND
    assert result["status"] == "WRITTEN"
    assert result["dry_run"] is False
    assert result["pii_review_verified"] is True
    assert result["pii_review"]["status"] == "APPROVED"
    assert result["pii_review"]["signature_verified"] is True
    assert result["raw_zip_indexed"] is False
    assert result["excluded_categories"] == list(raw.EXCLUDED_CATEGORIES)
    assert result["excluded_counts"]["raw_zip"] == 1
    assert result["reduction_plan"]["enforced"] is True
    assert result["reduction_plan"]["operator_authorized"] is True
    assert result["reduction_plan"]["eligible_records"] == 2
    assert result["reduction_plan"]["excluded_records"] == 2
    assert result["screening"]["records_excluded"] == 1
    assert result["archive"]["conversations"] == 2
    assert result["archive"]["turns"] == 5
    assert result["citations"]["status"] == "PASS"
    assert result["citations"]["citations_verified"] == 5
    assert result["content_safe"] is True
    rendered_result = json.dumps(result, sort_keys=True)
    for marker in (*EXCLUDED_MARKERS, *CONTENT_MARKERS):
        assert marker not in rendered_result
    assert str(tmp_path) not in rendered_result

    files = sorted(
        path.relative_to(output).as_posix()
        for path in output.rglob("*")
        if path.is_file()
    )
    assert files == ["canonical/conversations-000.jsonl", "manifest.json"]
    records = [
        json.loads(line)
        for line in (output / "canonical" / "conversations-000.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    assert [record["source_id"] for record in records] == [
        "raw-conv-authored-001",
        "raw-conv-code-001",
    ]
    output_text = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in output.rglob("*")
        if path.is_file()
    )
    for marker in (*EXCLUDED_MARKERS, "api_key=synthetic-placeholder", "Synthetic short exchange"):
        assert marker not in output_text
    assert (output / "manifest.json").stat().st_mode & 0o077 == 0
    assert (output / "canonical" / "conversations-000.jsonl").stat().st_mode & 0o077 == 0
    # Re-running against an existing output path fails closed.
    with pytest.raises(CoreError) as excinfo:
        raw.ingest_raw_chatgpt_export(
            root,
            policy,
            output,
            apply=True,
            pii_review_path=artifact_path,
            key_file=key,
            now=FIXED_AFTER,
        )
    assert excinfo.value.reason == "RAW_OUTPUT_EXISTS"
    # Output inside the raw export root is refused.
    with pytest.raises(CoreError) as excinfo:
        raw.ingest_raw_chatgpt_export(
            root,
            policy,
            root / "reduced-inside-root",
            apply=True,
            pii_review_path=artifact_path,
            key_file=key,
            now=FIXED_AFTER,
        )
    assert excinfo.value.reason == "RAW_OUTPUT_CONTAINMENT"
    assert not (root / "reduced-inside-root").exists()


def test_d7_citations_are_fielded_and_resolvable(
    repo_root: Path, tmp_path: Path
) -> None:
    root = _copy_fixture(repo_root, tmp_path)
    policy = _policy(repo_root)
    artifact_path, _artifact = _approved_artifact(repo_root, root, tmp_path)
    key = tmp_path / "pii-review.key"
    output = tmp_path / "reduced-archive"
    result = raw.ingest_raw_chatgpt_export(
        root,
        policy,
        output,
        apply=True,
        pii_review_path=artifact_path,
        key_file=key,
        now=FIXED_AFTER,
    )
    verification = raw.verify_archive_citations(output)
    assert verification["status"] == "PASS"
    assert verification["records"] == 2
    assert verification["turns"] == 5
    assert verification["citations_verified"] == 5
    manifest_bytes = (output / "manifest.json").read_bytes()
    manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
    assert result["archive"]["manifest_sha256"] == manifest_sha256
    manifest = json.loads(manifest_bytes)
    shard = manifest["shards"][0]
    assert shard["file"].startswith("canonical/")
    assert len(shard["sha256"]) == 64

    profile = load_profile("generic-v1")
    batch = collect_source(
        SourceConfig(id="raw-reduced", kind="session", root=output),
        silo="silo-a",
        policy=profile.policy,
        limits=LimitsConfig(),
    )
    assert len(batch.session_states) == 2
    assert len(batch.turns) == 5
    citations: list[str] = []
    for turn in batch.turns:
        citations.extend(
            identifier.value
            for identifier in turn.identifiers
            if identifier.kind == "archive_citation"
        )
    assert len(citations) == 5
    for citation in citations:
        parts = citation.split(";")
        assert len(parts) == 4
        assert parts[0] == f"manifest.json#sha256={manifest_sha256}"
        assert parts[1] == f"canonical/conversations-000.jsonl#sha256={shard['sha256']}"
        assert parts[2].startswith("record=")
        assert parts[3].startswith("turn=")
        parsed = raw.parse_archive_citation(citation)
        resolved = raw.resolve_archive_citation(output, citation)
        assert resolved["resolved"] is True
        assert resolved["manifest_path"] == "manifest.json"
        assert resolved["manifest_sha256"] == manifest_sha256
        assert resolved["shard_path"] == "canonical/conversations-000.jsonl"
        assert resolved["shard_sha256"] == shard["sha256"]
        assert resolved["record_id"] == parsed.record_id
        assert resolved["turn_id"] == parsed.turn_id

    # Tampered shard bytes fail the citation check.
    tampered = tmp_path / "tampered-archive"
    shutil.copytree(output, tampered)
    shard_path = tampered / "canonical" / "conversations-000.jsonl"
    shard_path.write_bytes(shard_path.read_bytes() + b"\n")
    with pytest.raises(CoreError) as excinfo:
        raw.resolve_archive_citation(tampered, citations[0])
    assert excinfo.value.reason == "CITATION_SHARD_MISMATCH"
    with pytest.raises(CoreError) as excinfo:
        raw.verify_archive_citations(tampered)
    assert excinfo.value.reason == "CITATION_SHARD_MISMATCH"

    # Missing record and missing turn fail closed on the intact archive.
    base = raw.parse_archive_citation(citations[0])
    missing_record = ArchiveCitation(
        manifest_path=base.manifest_path,
        manifest_sha256=base.manifest_sha256,
        shard_path=base.shard_path,
        shard_sha256=base.shard_sha256,
        record_id="missing-record",
        turn_id=base.turn_id,
    )
    with pytest.raises(CoreError) as excinfo:
        raw.resolve_archive_citation(output, missing_record)
    assert excinfo.value.reason == "CITATION_RECORD_MISSING"
    missing_turn = ArchiveCitation(
        manifest_path=base.manifest_path,
        manifest_sha256=base.manifest_sha256,
        shard_path=base.shard_path,
        shard_sha256=base.shard_sha256,
        record_id=base.record_id,
        turn_id="missing-turn",
    )
    with pytest.raises(CoreError) as excinfo:
        raw.resolve_archive_citation(output, missing_turn)
    assert excinfo.value.reason == "CITATION_TURN_MISSING"
    with pytest.raises(CoreError) as excinfo:
        raw.parse_archive_citation("not-a-citation")
    assert excinfo.value.reason == "CITATION_INVALID"

    # Manifest byte tampering fails the manifest digest check.
    manifest_tampered = tmp_path / "manifest-tampered"
    shutil.copytree(output, manifest_tampered)
    manifest_path = manifest_tampered / "manifest.json"
    manifest_path.write_bytes(manifest_path.read_bytes() + b"\n")
    with pytest.raises(CoreError) as excinfo:
        raw.resolve_archive_citation(manifest_tampered, citations[0])
    assert excinfo.value.reason == "CITATION_MANIFEST_MISMATCH"


def test_cli_preflight_plan_review_ingest_and_verify(
    repo_root: Path, tmp_path: Path, capsys
) -> None:
    root = _copy_fixture(repo_root, tmp_path)
    policy = _policy(repo_root)
    key = _key(tmp_path)

    code = main(
        [
            "ops",
            "raw-chatgpt",
            "preflight",
            "--root",
            str(root),
            "--policy",
            str(policy),
            "--json",
        ]
    )
    assert code == 0
    preflight = json.loads(capsys.readouterr().out)
    assert preflight["status"] == "OK"
    assert preflight["excluded_counts"]["raw_zip"] == 1

    code = main(
        [
            "ops",
            "raw-chatgpt",
            "plan",
            "--root",
            str(root),
            "--policy",
            str(policy),
            "--max-reason-samples",
            "16",
            "--synthetic-only",
            "--json",
        ]
    )
    assert code == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["synthetic_only"] is True
    assert plan["reduction_plan"]["eligible_records"] == 2
    report_path = tmp_path / "plan.json"
    report_path.write_text(json.dumps(plan), encoding="utf-8")

    artifact_path = tmp_path / "pii-review.json"
    code = main(
        [
            "ops",
            "raw-chatgpt",
            "review-record",
            "--report",
            str(report_path),
            "--output",
            str(artifact_path),
            "--operator",
            "synthetic-operator",
            "--approval",
            "APPROVED",
            "--key-file",
            str(key),
            "--input-provenance",
            "live",
            "--live-dry-run",
            "RUN",
            "--ttl-seconds",
            "86400",
            "--json",
        ]
    )
    assert code == 0
    artifact = json.loads(capsys.readouterr().out)
    assert artifact["status"] == "APPROVED"
    assert artifact["synthetic_only"] is False
    assert artifact["live_dry_run"] == "RUN"

    dry_output = tmp_path / "reduced-dry"
    code = main(
        [
            "ops",
            "raw-chatgpt",
            "ingest",
            "--root",
            str(root),
            "--policy",
            str(policy),
            "--output",
            str(dry_output),
            "--synthetic-only",
            "--json",
        ]
    )
    assert code == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["status"] == "DRY_RUN"
    assert not dry_output.exists()

    output = tmp_path / "reduced-archive"
    code = main(
        [
            "ops",
            "raw-chatgpt",
            "ingest",
            "--root",
            str(root),
            "--policy",
            str(policy),
            "--output",
            str(output),
            "--pii-review",
            str(artifact_path),
            "--key-file",
            str(key),
            "--apply",
            "--json",
        ]
    )
    assert code == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "WRITTEN"
    assert result["citations"]["citations_verified"] == 5

    code = main(
        [
            "ops",
            "raw-chatgpt",
            "verify-citations",
            "--archive",
            str(output),
            "--json",
        ]
    )
    assert code == 0
    verify = json.loads(capsys.readouterr().out)
    assert verify["status"] == "PASS"
    assert verify["citations_verified"] == 5

    blocked_output = tmp_path / "reduced-blocked"
    code = main(
        [
            "ops",
            "raw-chatgpt",
            "ingest",
            "--root",
            str(root),
            "--policy",
            str(policy),
            "--output",
            str(blocked_output),
            "--apply",
            "--json",
        ]
    )
    assert code == 2
    error = json.loads(capsys.readouterr().out)
    assert error["error"] == "PII_REVIEW_REQUIRED"
    assert not blocked_output.exists()


def test_explicit_validation_for_fixture_lengths(repo_root: Path) -> None:
    payload = json.loads(
        (_fixture_root(repo_root) / "conversations.json").read_text(encoding="utf-8")
    )
    assert len(payload) == 5
    assert {item["conversation_id"] for item in payload} == {
        "raw-conv-code-001",
        "raw-conv-authored-001",
        "raw-conv-short-001",
        "raw-conv-single-001",
        "raw-conv-restricted-001",
    }
    assert zipfile.is_zipfile(_fixture_root(repo_root) / "export.zip")


def test_plan_digest_binds_raw_content_and_record_order(
    repo_root: Path, tmp_path: Path
) -> None:
    root = _copy_fixture(repo_root, tmp_path)
    policy = _policy(repo_root)
    plan1 = raw.plan_raw_chatgpt_ingest(root, policy, synthetic_only=True)
    digest1 = raw._plan_digest(plan1)
    conversations_path = root / "conversations.json"
    original = conversations_path.read_text(encoding="utf-8")

    # Same record count and class shape, changed eligible title/text.
    payload = json.loads(original)
    eligible = next(
        item for item in payload if item["conversation_id"] == "raw-conv-authored-001"
    )
    eligible["title"] = "Synthetic altered title marker"
    eligible["mapping"]["raw-plan-u1"]["message"]["content"]["parts"][0] += (
        " UNREVIEWED_ALTERED_TEXT_MARKER"
    )
    conversations_path.write_text(json.dumps(payload), encoding="utf-8")
    plan2 = raw.plan_raw_chatgpt_ingest(root, policy, synthetic_only=True)
    digest2 = raw._plan_digest(plan2)
    assert digest2 != digest1
    assert plan2["input_commitment"]["record_count"] == 5
    assert (
        plan2["input_commitment"]["files"][0]["sha256"]
        != plan1["input_commitment"]["files"][0]["sha256"]
    )

    # Dropping and reordering records also changes the bound plan digest.
    conversations_path.write_text(json.dumps(list(reversed(payload))), encoding="utf-8")
    plan3 = raw.plan_raw_chatgpt_ingest(root, policy, synthetic_only=True)
    assert raw._plan_digest(plan3) != digest2
    conversations_path.write_text(original, encoding="utf-8")
    plan4 = raw.plan_raw_chatgpt_ingest(root, policy, synthetic_only=True)
    assert raw._plan_digest(plan4) == digest1


def test_apply_rejects_review_for_different_export_input(
    repo_root: Path, tmp_path: Path
) -> None:
    root = _copy_fixture(repo_root, tmp_path / "base")
    policy = _policy(repo_root)
    artifact_path, _artifact = _approved_artifact(repo_root, root, tmp_path / "base")
    key = tmp_path / "base" / "pii-review.key"

    # Extra unreviewed eligible record: count + content mismatch.
    extra_root = _copy_fixture(repo_root, tmp_path / "extra")
    conv_path = extra_root / "conversations.json"
    payload = json.loads(conv_path.read_text(encoding="utf-8"))
    extra = json.loads(json.dumps(payload[0]))
    extra["id"] = "raw-conv-extra-999"
    extra["conversation_id"] = "raw-conv-extra-999"
    extra["title"] = "UNREVIEWED_EXTRA_CONVERSATION"
    extra["mapping"]["raw-code-u1"]["message"]["content"]["parts"][0] += (
        " UNREVIEWED_EXTRA_CONTENT"
    )
    payload.append(extra)
    conv_path.write_text(json.dumps(payload), encoding="utf-8")
    out_extra = tmp_path / "out-extra"
    with pytest.raises(CoreError) as excinfo:
        raw.ingest_raw_chatgpt_export(
            extra_root,
            policy,
            out_extra,
            apply=True,
            pii_review_path=artifact_path,
            key_file=key,
            now=FIXED_AFTER,
        )
    assert excinfo.value.reason == "PII_REVIEW_INPUT_MISMATCH"
    assert not out_extra.exists()

    # Same-shaped content change on an eligible record.
    content_root = _copy_fixture(repo_root, tmp_path / "content")
    conv_path = content_root / "conversations.json"
    payload = json.loads(conv_path.read_text(encoding="utf-8"))
    eligible = next(
        item for item in payload if item["conversation_id"] == "raw-conv-code-001"
    )
    eligible["title"] = "UNREVIEWED_CHANGED_TITLE"
    eligible["mapping"]["raw-code-u1"]["message"]["content"]["parts"][0] += (
        " UNREVIEWED_EXTRA_MARKER"
    )
    conv_path.write_text(json.dumps(payload), encoding="utf-8")
    out_content = tmp_path / "out-content"
    with pytest.raises(CoreError) as excinfo:
        raw.ingest_raw_chatgpt_export(
            content_root,
            policy,
            out_content,
            apply=True,
            pii_review_path=artifact_path,
            key_file=key,
            now=FIXED_AFTER,
        )
    assert excinfo.value.reason == "PII_REVIEW_INPUT_MISMATCH"
    assert not out_content.exists()

    # Excluded-entry drift with identical conversation files.
    excluded_root = _copy_fixture(repo_root, tmp_path / "excluded")
    (excluded_root / "second.zip").write_bytes(b"PK\x03\x04synthetic")
    out_excluded = tmp_path / "out-excluded"
    with pytest.raises(CoreError) as excinfo:
        raw.ingest_raw_chatgpt_export(
            excluded_root,
            policy,
            out_excluded,
            apply=True,
            pii_review_path=artifact_path,
            key_file=key,
            now=FIXED_AFTER,
        )
    assert excinfo.value.reason == "PII_REVIEW_EXCLUSIONS_MISMATCH"
    assert not out_excluded.exists()

    # Signed count and plan-digest mutations fail binding with typed reasons.
    artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
    mutated_counts = json.loads(json.dumps(artifact))
    mutated_counts["counts"]["eligible_records"] = 1
    mutated_counts["counts"]["excluded_records"] = 3
    mutated_counts["signature"] = raw._sign_pii_artifact(mutated_counts, FAKE_KEY)
    counts_path = tmp_path / "mutated-counts.json"
    _write_private_test_file(counts_path, mutated_counts)
    out_counts = tmp_path / "out-counts"
    with pytest.raises(CoreError) as excinfo:
        raw.ingest_raw_chatgpt_export(
            root,
            policy,
            out_counts,
            apply=True,
            pii_review_path=counts_path,
            key_file=key,
            now=FIXED_AFTER,
        )
    assert excinfo.value.reason == "PII_REVIEW_COUNTS_MISMATCH"
    assert not out_counts.exists()

    mutated_plan = json.loads(json.dumps(artifact))
    mutated_plan["plan_sha256"] = "a" * 64
    mutated_plan["signature"] = raw._sign_pii_artifact(mutated_plan, FAKE_KEY)
    plan_path = tmp_path / "mutated-plan.json"
    _write_private_test_file(plan_path, mutated_plan)
    out_plan = tmp_path / "out-plan"
    with pytest.raises(CoreError) as excinfo:
        raw.ingest_raw_chatgpt_export(
            root,
            policy,
            out_plan,
            apply=True,
            pii_review_path=plan_path,
            key_file=key,
            now=FIXED_AFTER,
        )
    assert excinfo.value.reason == "PII_REVIEW_PLAN_MISMATCH"
    assert not out_plan.exists()


def _write_private_test_file(path: Path, payload: dict[str, object]) -> None:
    path.write_text(json.dumps(payload, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def test_tar_magic_and_zip_named_directory_root_are_rejected(
    repo_root: Path, tmp_path: Path
) -> None:
    policy = _policy(repo_root)
    tar_root = tmp_path / "tar-magic-root"
    tar_root.mkdir()
    blob = bytearray(b"x" * 1024)
    blob[257:262] = b"ustar"
    (tar_root / "conversations.json").write_bytes(bytes(blob))
    with pytest.raises(CoreError) as excinfo:
        raw.preflight_raw_chatgpt_export(tar_root, policy_path=policy)
    assert excinfo.value.reason == "RAW_ARCHIVE_REFUSED"
    with pytest.raises(CoreError) as excinfo:
        raw.plan_raw_chatgpt_ingest(tar_root, policy, synthetic_only=True)
    assert excinfo.value.reason == "RAW_ARCHIVE_REFUSED"
    with pytest.raises(CoreError) as excinfo:
        raw.ingest_raw_chatgpt_export(
            tar_root, policy, tmp_path / "tar-out", apply=False, synthetic_only=True
        )
    assert excinfo.value.reason == "RAW_ARCHIVE_REFUSED"

    zdir = tmp_path / "folder.zip"
    shutil.copytree(_fixture_root(repo_root), zdir)
    with pytest.raises(CoreError) as excinfo:
        raw.preflight_raw_chatgpt_export(zdir, policy_path=policy)
    assert excinfo.value.reason == "RAW_ZIP_REFUSED"
    with pytest.raises(CoreError) as excinfo:
        raw.plan_raw_chatgpt_ingest(zdir, policy, synthetic_only=True)
    assert excinfo.value.reason == "RAW_ZIP_REFUSED"


def test_cli_ingest_has_no_clock_override_and_expired_review_fails(
    repo_root: Path, tmp_path: Path, capsys
) -> None:
    root = _copy_fixture(repo_root, tmp_path)
    policy = _policy(repo_root)
    key = _key(tmp_path)
    plan = raw.plan_raw_chatgpt_ingest(
        root, policy, synthetic_only=False, live_dry_run="RUN"
    )
    expired_path = tmp_path / "expired-review.json"
    raw.record_raw_chatgpt_pii_review(
        plan,
        expired_path,
        operator="synthetic-operator",
        approval="APPROVED",
        key_file=key,
        now=FIXED_REVIEWED_AT,
        ttl_seconds=60,
    )
    output = tmp_path / "expired-output"
    base_cmd = [
        "ops",
        "raw-chatgpt",
        "ingest",
        "--root",
        str(root),
        "--policy",
        str(policy),
        "--output",
        str(output),
        "--pii-review",
        str(expired_path),
        "--key-file",
        str(key),
        "--apply",
        "--json",
    ]
    code = main(base_cmd)
    assert code == 2
    error = json.loads(capsys.readouterr().out)
    assert error["error"] == "PII_REVIEW_EXPIRED"
    assert not output.exists()

    # The production CLI must not accept a forged clock override.
    with pytest.raises(SystemExit) as excinfo:
        main(base_cmd + ["--now", FIXED_AFTER])
    assert excinfo.value.code == 2
    assert not output.exists()
    report_path = tmp_path / "plan.json"
    report_path.write_text(json.dumps(plan), encoding="utf-8")
    with pytest.raises(SystemExit) as excinfo:
        main(
            [
                "ops",
                "raw-chatgpt",
                "review-record",
                "--report",
                str(report_path),
                "--output",
                str(tmp_path / "review-now.json"),
                "--operator",
                "synthetic-operator",
                "--approval",
                "APPROVED",
                "--key-file",
                str(key),
                "--now",
                FIXED_REVIEWED_AT,
                "--json",
            ]
        )
    assert excinfo.value.code == 2
    assert not (tmp_path / "review-now.json").exists()
