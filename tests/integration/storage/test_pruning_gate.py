"""Restore-receipt pruning gate tests."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from unified_context_core.models import PruneOutcome, PrunePlan
from unified_context_core.storage.conformance import (
    _receipt_payload,
    _write_receipt,
)
from unified_context_core.storage.receipts import evaluate_prune_gate


def test_restore_gate_statuses_and_report(tmp_path: Path) -> None:
    plan = PrunePlan(
        build_id="gate-build",
        additions=0,
        updates=0,
        absence_candidates=1,
        absence_candidate_uris=("ucdoc:v1:silo-a:kb:kb-main:a",),
        explicit_deletions=0,
        explicit_deletion_uris=(),
        carry_forward=0,
        content_fingerprint="0" * 64,
        coverage_fingerprint="0" * 64,
        content_coverage_fingerprint="0" * 64,
        required_store_ids=("context-index",),
        required_realm_ids=("silo-a",),
        first_prune_required=True,
    )
    receipts = tmp_path / "receipts"
    now = "2026-01-02T00:00:00+00:00"
    statuses: dict[str, str] = {}
    statuses["partial_scan"] = evaluate_prune_gate(
        replace(plan, outcome=PruneOutcome("BLOCKED_INCOMPLETE_SCAN")),
        receipt_path=None,
        restore_receipts_dir=receipts,
        authorize_first_prune=True,
        now=now,
        source_complete=False,
    ).status
    statuses["missing_receipt"] = evaluate_prune_gate(
        plan,
        receipt_path=None,
        restore_receipts_dir=receipts,
        authorize_first_prune=True,
        now=now,
    ).status
    stale = _write_receipt(
        receipts,
        _receipt_payload(plan=plan, expires_at="2025-01-01T00:00:00+00:00"),
    )
    statuses["stale_receipt"] = evaluate_prune_gate(
        plan,
        receipt_path=stale,
        restore_receipts_dir=receipts,
        authorize_first_prune=True,
        now=now,
    ).status
    wrong = _write_receipt(receipts, _receipt_payload(plan=plan, realm="silo-b"))
    statuses["wrong_realm_receipt"] = evaluate_prune_gate(
        plan,
        receipt_path=wrong,
        restore_receipts_dir=receipts,
        authorize_first_prune=True,
        now=now,
    ).status
    failure = _write_receipt(
        receipts, _receipt_payload(plan=plan, integrity="FAIL")
    )
    statuses["restore_failure"] = evaluate_prune_gate(
        plan,
        receipt_path=failure,
        restore_receipts_dir=receipts,
        authorize_first_prune=True,
        now=now,
    ).status
    valid = _write_receipt(receipts, _receipt_payload(plan=plan))
    statuses["first_prune_unauthorized"] = evaluate_prune_gate(
        plan,
        receipt_path=valid,
        restore_receipts_dir=receipts,
        authorize_first_prune=False,
        now=now,
    ).status
    statuses["complete_fresh_authorized"] = evaluate_prune_gate(
        plan,
        receipt_path=valid,
        restore_receipts_dir=receipts,
        authorize_first_prune=True,
        now=now,
    ).status
    assert statuses == {
        "partial_scan": "BLOCKED_INCOMPLETE_SCAN",
        "missing_receipt": "BLOCKED_NO_RESTORE_RECEIPT",
        "stale_receipt": "BLOCKED_STALE_RECEIPT",
        "wrong_realm_receipt": "BLOCKED_COVERAGE",
        "restore_failure": "BLOCKED_RESTORE_FAILURE",
        "first_prune_unauthorized": "BLOCKED_FIRST_PRUNE_UNAUTHORIZED",
        "complete_fresh_authorized": "READY",
    }
