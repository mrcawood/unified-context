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
