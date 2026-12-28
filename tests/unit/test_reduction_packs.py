"""WP-I reduction rule-pack port and dry-run review tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from unified_context_core.errors import CoreError
from unified_context_core.ops.reduction_review import (
    PENDING_OPERATOR_REVIEW,
    REVIEWED,
    load_reduction_rule_pack,
    rule_pack_metadata,
    run_reduction_dry_run,
)
from unified_context_core.policy.reduction import (
    apply_reduction,
    assert_content_safe_plan,
)
from unified_context_core.screening import (
    contains_record_sensitivity,
    redact_record_value,
)


def _gmail(repo_root: Path) -> Path:
    return repo_root / "examples" / "homelab" / "reduction" / "gmail-default-v1.json"


def _chatgpt(repo_root: Path) -> Path:
    return repo_root / "examples" / "homelab" / "reduction" / "chatgpt-default-v1.json"


def test_gmail_rule_pack_ported_as_data_and_classifies_records(repo_root: Path) -> None:
    policy = load_reduction_rule_pack(_gmail(repo_root))
    assert policy.describe().policy_id == "gmail-default-v1"
    records = [
        {"source_kind": "gmail", "authored_chars": 200, "content_class": "system"},
        {"source_kind": "gmail", "authored_chars": 10, "content_class": "receipt"},
        {"source_kind": "gmail", "authored_chars": 10, "content_class": "newsletter"},
        {"source_kind": "gmail", "authored_chars": 10, "content_class": "system"},
    ]
    kept, plan = apply_reduction(
        records, policy, enabled=True, dry_run=True, max_reason_samples=16
    )
    assert len(kept) == len(records)
    assert plan.dry_run is True
    assert plan.enforced is False
    assert plan.total_records == 4
    assert plan.eligible_records == 2
    assert plan.excluded_records == 2
    assert plan.reason_counts["reason.authored_content"] == 1
    assert plan.reason_counts["reason.high_value_inbound"] == 1
    assert plan.reason_counts["reason.bulk_marketing"] == 1
    assert plan.reason_counts["reason.standard_fallback"] == 1
    assert_content_safe_plan(plan.to_dict())


def test_chatgpt_rule_pack_ported_as_data_handles_relevance_tiers(
    repo_root: Path,
) -> None:
    policy = load_reduction_rule_pack(_chatgpt(repo_root))
    assert policy.describe().policy_id == "chatgpt-default-v1"
    records = [
        {"conversation": "def run(): pass", "has_code": 1, "turn_count": 3, "user_chars": 10},
        {"conversation": "planning roadmap", "has_code": 0, "turn_count": 3, "user_chars": 500},
        {"conversation": "short q", "has_code": 0, "turn_count": 2, "user_chars": 60},
        {"conversation": "single", "has_code": 0, "turn_count": 1, "user_chars": 10},
    ]
    decisions = [policy.decide(record, None) for record in records]  # type: ignore[arg-type]
    assert decisions[0].content_class == "content.code"
    assert decisions[0].index_eligible is True
    assert decisions[1].content_class == "content.planning"
    assert decisions[1].index_eligible is True
    assert decisions[2].content_class == "content.short_exchange"
    assert decisions[2].index_eligible is False
    assert decisions[3].content_class == "content.stub"
    assert decisions[3].index_eligible is False
    # Sensitivity/risk exclusion migrated to the shared screening engine.
    raw = json.loads(_chatgpt(repo_root).read_text())
    assert "risk_patterns" not in raw
    assert "secret_patterns" not in json.dumps(raw)
    assert "chatgpt_restricted" not in {rule["id"] for rule in raw["rules"]}
    restricted = {
        "conversation": "key AKIA" + "Z" * 16,
        "has_code": 0,
        "turn_count": 3,
        "user_chars": 500,
    }
    assert contains_record_sensitivity(restricted)
    redacted, count, applied = redact_record_value(restricted)
    rendered = json.dumps(redacted, sort_keys=True)
    assert "AKIA" not in rendered
    assert "[REDACTED_AWS_KEY]" in rendered
    assert count == 1 and applied == ("aws_access_key",)


def test_dry_run_review_is_content_safe_and_gated(repo_root: Path) -> None:
    records = [
        {"source_kind": "gmail", "authored_chars": 10, "content_class": "newsletter"},
        {"source_kind": "gmail", "authored_chars": 200, "content_class": "system"},
    ]
    report = run_reduction_dry_run(
        _gmail(repo_root), records, max_reason_samples=16
    )
    assert report["operator_review"] == PENDING_OPERATOR_REVIEW
    assert report["enable_allowed"] is False
    assert report["configured_enabled"] is False
    assert report["plan_enabled"] is True
    assert report["enforced"] is False
    assert report["dry_run"] is True
    assert report["operator_gate_required"] is True
    assert report["content_safe"] is True
    assert "enabled" not in report
    assert report["plan"]["configured_enabled"] is False
    assert report["plan"]["plan_enabled"] is True
    assert report["plan"]["operator_gate_required"] is True
    assert report["plan"]["excluded_records"] == 1
    assert report["plan"]["class_counts"]["content_class"]["content.bulk"] == 1
    rendered = json.dumps(report, sort_keys=True)
    assert "authored_chars" not in rendered
    assert "input_record" not in rendered
    assert "record" not in report["plan"]
    reviewed = run_reduction_dry_run(
        _gmail(repo_root), records, operator_review=REVIEWED
    )
    assert reviewed["enable_allowed"] is True
    with pytest.raises(ValueError):
        run_reduction_dry_run(_gmail(repo_root), records, operator_review="NOT_REAL")


def test_committed_synthetic_review_is_not_a_live_review(repo_root: Path) -> None:
    reviewed = json.loads(
        (
            repo_root
            / "examples"
            / "homelab"
            / "reduction"
            / "dry-run-review.synthetic.json"
        ).read_text()
    )
    assert reviewed["synthetic_only"] is True
    assert reviewed["live_dry_run"] == "NOT_RUN"
    assert reviewed["operator_review"] == PENDING_OPERATOR_REVIEW
    enable_text = (
        repo_root / "examples" / "homelab" / "config.reduction-enable.txt"
    ).read_text()
    assert "TEXT ONLY" in enable_text
    assert '"enabled": true' in enable_text
    assert '"dry_run": false' in enable_text
    sample_config = json.loads(
        (repo_root / "examples" / "homelab" / "config.example.json").read_text()
    )
    assert sample_config["reduction"]["enabled"] is False
    assert sample_config["reduction"]["dry_run"] is True


def test_invalid_reduction_pack_fails_closed(repo_root: Path, tmp_path: Path) -> None:
    raw = json.loads(_gmail(repo_root).read_text())
    raw["kind"] = "not-reduction"
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(raw))
    with pytest.raises(CoreError):
        load_reduction_rule_pack(bad)
    raw["kind"] = "reduction-rules"
    raw["rules"][0]["conditions"][0]["op"] = "made_up"
    bad.write_text(json.dumps(raw))
    with pytest.raises(CoreError):
        load_reduction_rule_pack(bad)
    metadata = rule_pack_metadata(_gmail(repo_root))
    assert metadata["rule_count"] == 4
    assert len(metadata["fingerprint"]) == 64


def test_record_reduction_review_persists_content_safe_decision(
    repo_root: Path, tmp_path: Path
) -> None:
    from unified_context_core.ops.reduction_review import record_reduction_review

    records = [
        {"source_kind": "gmail", "authored_chars": 10, "content_class": "newsletter"}
    ]
    report = run_reduction_dry_run(
        _gmail(repo_root),
        records,
        max_reason_samples=16,
        synthetic_only=True,
    )
    assert report["synthetic_only"] is True
    assert report["live_dry_run"] == "NOT_RUN"
    output = tmp_path / "review" / "gmail-review.json"
    artifact = record_reduction_review(
        report,
        output,
        operator="synthetic-operator",
        operator_review=REVIEWED,
        note="synthetic dry-run review record",
        timestamp="2026-01-02T00:00:00+00:00",
    )
    persisted = json.loads(output.read_text())
    assert persisted == artifact
    assert artifact["kind"] == "reduction-review-record"
    assert artifact["policy_fingerprint"] == report["policy_fingerprint"]
    assert artifact["operator_review"] == REVIEWED
    assert artifact["counts"]["total_records"] == 1
    assert artifact["synthetic_only"] is True
    assert artifact["live_dry_run"] == "NOT_RUN"
    assert "newsletter" not in json.dumps(artifact)
    assert output.stat().st_mode & 0o077 == 0
    with pytest.raises(ValueError):
        record_reduction_review(
            report, output, operator="", operator_review=REVIEWED
        )
    with pytest.raises(ValueError):
        record_reduction_review(
            report, output, operator="op", operator_review="NOT_REAL"
        )


def test_record_reduction_review_records_non_synthetic_provenance(
    repo_root: Path, tmp_path: Path, capsys
) -> None:
    from unified_context_core.cli import main
    from unified_context_core.ops.reduction_review import record_reduction_review

    records = [
        {"source_kind": "gmail", "authored_chars": 10, "content_class": "newsletter"}
    ]
    report = run_reduction_dry_run(
        _gmail(repo_root),
        records,
        max_reason_samples=16,
        synthetic_only=False,
        live_dry_run="RUN",
    )
    assert report["synthetic_only"] is False
    assert report["live_dry_run"] == "RUN"
    output = tmp_path / "review" / "live-review.json"
    artifact = record_reduction_review(
        report,
        output,
        operator="operator",
        operator_review=REVIEWED,
        note="approved-sample review",
        timestamp="2026-01-02T00:00:00+00:00",
    )
    assert artifact["synthetic_only"] is False
    assert artifact["live_dry_run"] == "RUN"
    persisted = json.loads(output.read_text())
    assert persisted["synthetic_only"] is False
    assert persisted["live_dry_run"] == "RUN"
    # Explicit flags override report provenance.
    override_output = tmp_path / "review" / "override-review.json"
    override = record_reduction_review(
        report,
        override_output,
        operator="operator",
        operator_review=REVIEWED,
        synthetic_only=True,
        live_dry_run="NOT_RUN",
    )
    assert override["synthetic_only"] is True
    assert override["live_dry_run"] == "NOT_RUN"
    # CLI path carries report provenance and supports explicit overrides.
    report_path = tmp_path / "dry-run-report.json"
    report_path.write_text(json.dumps(report))
    cli_output = tmp_path / "review" / "cli-review.json"
    code = main(
        [
            "ops",
            "reduction-review-record",
            "--report",
            str(report_path),
            "--output",
            str(cli_output),
            "--operator",
            "cli-operator",
            "--operator-review",
            "REVIEWED",
            "--input-provenance",
            "live",
            "--live-dry-run",
            "COMPLETED",
            "--json",
        ]
    )
    assert code == 0
    cli_artifact = json.loads(capsys.readouterr().out)
    assert cli_artifact["synthetic_only"] is False
    assert cli_artifact["live_dry_run"] == "COMPLETED"
    assert json.loads(cli_output.read_text())["live_dry_run"] == "COMPLETED"
