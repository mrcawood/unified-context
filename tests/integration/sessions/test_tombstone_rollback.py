"""Tombstone reconciliation and rollback selection tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from unified_context_core.conformance.runner import (
    _security_build_session_generation,
    _security_session_config,
    _security_session_turns,
    load_profile,
)
from unified_context_core.errors import CoreError
from unified_context_core.sessions.reconciliation import TombstoneReconciler
from unified_context_core.sessions.tombstones import TombstoneStore
from unified_context_core.storage.sqlite import SQLiteIndexReader, file_sha256


def test_rollback_to_tombstoned_generation_activates_filtered_replacement(
    tmp_path: Path,
) -> None:
    work = tmp_path
    config = _security_session_config(work)
    target = _security_session_turns("silo-a", "delete-me", 3, "target")
    keep = _security_session_turns("silo-a", "keep-me", 2, "keep")
    path = _security_build_session_generation(
        work, "pre-deletion", target + keep, config
    )
    original_hash = file_sha256(path)
    tombstones = TombstoneStore(config.sessions.tombstones_path)
    tombstones.add("silo-a", "delete-me", reason="privacy-delete")
    reconciler = TombstoneReconciler(
        config,
        tombstones,
        work,
        policy=load_profile("generic-v1").policy,
    )
    assert reconciler.inspect_generation(path) == (("silo-a", "delete-me"),)
    with pytest.raises(CoreError) as excinfo:
        reconciler.assert_direct_activation_allowed("pre-deletion")
    assert excinfo.value.reason == "TOMBSTONED_SESSION"
    result = reconciler.reconcile_generation("pre-deletion", target=path)
    assert result.status == "FILTERED_REPLACEMENT"
    assert result.replacement_validated
    assert result.original_unchanged
    reader = SQLiteIndexReader(result.replacement_path, policy=None)
    try:
        assert reader.get_session("silo-a", "delete-me") == ()
        assert len(reader.get_session("silo-a", "keep-me")) == 2
    finally:
        reader.close()
    assert file_sha256(path) == original_hash
