"""Publishability gate tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests._helpers import config_for
from unified_context_core.connectors.base import FULL_SNAPSHOT
from unified_context_core.conformance.runner import _make_batch
from unified_context_core.errors import CoreError
from unified_context_core.storage.activation import SQLiteActivation
from unified_context_core.storage.conformance import _build_generation
from unified_context_core.storage.registry import builtin_registry


def test_required_incomplete_source_cannot_activate(
    profile, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    incomplete = _make_batch("kb-main", FULL_SNAPSHOT, (), complete=False)
    index_path, plan, metadata, _receipt = _build_generation(
        profile=profile,
        work=work,
        documents=(),
        batches=(incomplete,),
        build_id="incomplete-build",
        backend_factory=builtin_registry().resolve("sqlite"),
    )
    assert plan.publishable is False
    assert metadata.publishable is False
    activation = SQLiteActivation(config_for(work), work, policy=profile.policy)
    with pytest.raises(CoreError) as excinfo:
        activation.activate("incomplete-build")
    assert excinfo.value.reason == "REQUIRED_SOURCE_INCOMPLETE"
    assert not (work / "context_index.db").exists()
