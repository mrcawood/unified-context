"""Checkpoint/publication completeness tests."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from unified_context_core.connectors.base import (
    FULL_SNAPSHOT,
    CheckpointLedger,
    SourceCheckpoint,
    plan_build,
    publication_gate,
)
from unified_context_core.conformance.runner import _make_batch
from unified_context_core.models import SourceConfig


def test_required_incomplete_aborts_optional_degrades(tmp_path: Path) -> None:
    required_batch = _make_batch(
        "kb-main", FULL_SNAPSHOT, (), complete=False
    )
    required_source = SourceConfig(
        id="kb-main", kind="kb", root=tmp_path, required=True
    )
    required_plan = plan_build(
        (),
        (required_batch,),
        build_id="required-incomplete",
        sources=(required_source,),
    )
    assert required_plan.publishable is False
    assert "REQUIRED_SOURCE_INCOMPLETE" in required_plan.warnings

    optional_batch = _make_batch(
        "kb-main", FULL_SNAPSHOT, (), complete=False
    )
    optional_source = SourceConfig(
        id="kb-main", kind="kb", root=tmp_path, required=False
    )
    optional_plan = plan_build(
        (),
        (optional_batch,),
        build_id="optional-incomplete",
        sources=(optional_source,),
    )
    assert optional_plan.publishable is True
    assert optional_plan.degraded is True
    assert "OPTIONAL_SOURCE_INCOMPLETE" in optional_plan.warnings

    ledger = CheckpointLedger()
    checkpoint = SourceCheckpoint(value="cursor-1", fingerprint="0" * 64)
    ledger.stage("source-a", checkpoint)
    assert not ledger.commit(False)
    assert "source-a" not in ledger.committed
    ledger.stage("source-a", checkpoint)
    assert ledger.commit(True)
    assert ledger.committed["source-a"] == checkpoint
    ok, warnings = publication_gate((required_batch,))
    assert ok is False
    assert warnings == ("REQUIRED_SOURCE_INCOMPLETE",)
