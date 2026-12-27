"""Markdown KB connector source_kind option tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from unified_context_core.connectors.registry import collect_source
from unified_context_core.errors import CoreError
from unified_context_core.models import LimitsConfig, SourceConfig


def _policy():
    from unified_context_core.conformance.runner import load_profile

    return load_profile("generic-v1").policy


def test_markdown_kb_source_kind_option(tmp_path: Path) -> None:
    root = tmp_path / "workstreams"
    root.mkdir()
    (root / "cloudflare.md").write_text("# Cloudflare\n\nTunnel audit notes.\n")
    source = SourceConfig(
        id="wiki-workstreams",
        kind="kb",
        root=root,
        options={"source_kind": "workstream"},
    )
    batch = collect_source(
        source,
        silo="homelab",
        policy=_policy(),
        limits=LimitsConfig(),
    )
    assert len(batch.documents) == 1
    assert batch.documents[0].source_kind == "workstream"


def test_markdown_kb_rejects_invalid_source_kind(tmp_path: Path) -> None:
    root = tmp_path / "kb"
    root.mkdir()
    (root / "doc.md").write_text("# Doc\n\nBody.\n")
    source = SourceConfig(
        id="wiki-kb",
        kind="kb",
        root=root,
        options={"source_kind": "not valid"},
    )
    with pytest.raises(CoreError) as excinfo:
        collect_source(
            source,
            silo="homelab",
            policy=_policy(),
            limits=LimitsConfig(),
        )
    assert excinfo.value.reason == "SOURCE_KIND_INVALID"


def test_markdown_kb_normalizes_date_only_updated_metadata(tmp_path: Path) -> None:
    root = tmp_path / "kb"
    root.mkdir()
    (root / "dated.md").write_text(
        "---\n"
        "title: Dated\n"
        "status: working\n"
        "updated: 2026-12-26\n"
        "---\n\n"
        "# Dated\n\nBody.\n"
    )
    (root / "timestamped.md").write_text(
        "---\n"
        "title: Timestamped\n"
        "updated: 2026-12-26T12:30:00+00:00\n"
        "---\n\n"
        "# Timestamped\n\nBody.\n"
    )
    (root / "naive.md").write_text(
        "---\n"
        "title: Naive\n"
        "updated: 2026-12-26T12:30:00\n"
        "---\n\n"
        "# Naive\n\nBody.\n"
    )
    source = SourceConfig(id="wiki-kb", kind="kb", root=root)
    batch = collect_source(
        source,
        silo="homelab",
        policy=_policy(),
        limits=LimitsConfig(),
    )
    by_path = {doc.display_path: doc for doc in batch.documents}
    assert by_path["dated.md"].updated_at == "2026-12-26T00:00:00+00:00"
    assert (
        by_path["timestamped.md"].updated_at
        == "2026-12-26T12:30:00+00:00"
    )
    assert by_path["naive.md"].updated_at is None
