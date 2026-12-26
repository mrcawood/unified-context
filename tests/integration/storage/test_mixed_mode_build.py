"""Mixed FULL_SNAPSHOT plus DELTA generation tests."""

from __future__ import annotations

from pathlib import Path

from unified_context_core.connectors.base import (
    DELTA,
    FULL_SNAPSHOT,
    plan_build,
)
from unified_context_core.conformance.runner import _make_batch
from unified_context_core.storage.conformance import _build_generation
from unified_context_core.storage.registry import builtin_registry
from unified_context_core.storage.sqlite import MANIFEST_FILENAME
import json


def test_mixed_mode_build_kb_full_snapshot_plus_git_delta(
    profile, documents, tmp_path: Path
) -> None:
    kb_docs = [doc for doc in documents if doc.source_kind == "kb"]
    git_docs = [doc for doc in documents if doc.source_kind == "git"]
    assert len(kb_docs) >= 2 and git_docs
    active = (kb_docs[0], git_docs[0])
    kb_batch = _make_batch("kb-main", FULL_SNAPSHOT, (kb_docs[1],))
    git_batch = _make_batch("git-main", DELTA, ())
    work = tmp_path / "work"
    work.mkdir()
    index_path, plan, metadata, _receipt = _build_generation(
        profile=profile,
        work=work,
        documents=kb_docs + git_docs[:1],
        batches=(kb_batch, git_batch),
        build_id="mixed-mode",
        active=active,
        backend_factory=builtin_registry().resolve("sqlite"),
    )
    assert dict(plan.source_modes) == {
        "git-main": DELTA,
        "kb-main": FULL_SNAPSHOT,
    }
    assert dict(metadata.build_modes) == dict(plan.source_modes)
    manifest = json.loads((index_path.parent / MANIFEST_FILENAME).read_text())
    assert manifest["build_modes"] == dict(plan.source_modes)
    assert kb_docs[0].uri not in {doc.uri for doc in plan.documents}
    assert git_docs[0].uri in {doc.uri for doc in plan.documents}
