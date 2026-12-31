"""Knowledge base reference adapter parity and resolution tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.session_support import write_config
from unified_context_adapters.kb import KnowledgeBaseReferenceAdapter
from unified_context_core.config import load_config
from unified_context_core.connectors.markdown_kb import MarkdownKBConnector
from unified_context_core.connectors.registry import (
    collect_source,
    default_connector_registry,
)
from unified_context_core.conformance.runner import FixedClock, load_profile
from unified_context_core.errors import CoreError
from unified_context_core.models import LimitsConfig, SourceConfig


def _make_kb(root: Path) -> Path:
    (root / "guides").mkdir(parents=True, exist_ok=True)
    (root / "guides" / "alpha.md").write_text(
        "---\n"
        "title: Synthetic Alpha\n"
        "description: Synthetic guide summary\n"
        "status: active\n"
        "updated: 2026-01-04\n"
        "---\n\n"
        "# Synthetic Alpha\n\n"
        "Synthetic body with identifier SYN-1234.\n",
        encoding="utf-8",
    )
    (root / "beta.md").write_text(
        "# Synthetic Beta\n\n"
        "Synthetic beta note without frontmatter.\n",
        encoding="utf-8",
    )
    return root


def _policy():
    return load_profile("generic-v1").policy


def test_kb_reference_adapter_descriptor_contract() -> None:
    adapter = KnowledgeBaseReferenceAdapter()
    descriptor = adapter.describe()
    assert descriptor.id == "firstparty.kb"
    assert descriptor.source_kinds == ("kb",)
    assert descriptor.network_access is False
    assert descriptor.mutates_sources is False
    assert descriptor.capabilities == MarkdownKBConnector().describe().capabilities
    assert adapter.connector_id == "firstparty.kb"


def test_kb_reference_adapter_matches_builtin_behavior(tmp_path: Path) -> None:
    root = _make_kb(tmp_path / "kb")
    policy = _policy()
    limits = LimitsConfig()
    builtin_batch = collect_source(
        SourceConfig(id="kb-main", kind="kb", root=root),
        silo="silo-a",
        policy=policy,
        limits=limits,
        clock=FixedClock(),
    )
    adapter_batch = collect_source(
        SourceConfig(
            id="kb-main",
            kind="kb",
            connector="firstparty.kb",
            root=root,
        ),
        silo="silo-a",
        policy=policy,
        limits=limits,
        clock=FixedClock(),
    )
    assert [doc.to_dict() for doc in adapter_batch.documents] == [
        doc.to_dict() for doc in builtin_batch.documents
    ]
    assert adapter_batch.stats == builtin_batch.stats
    assert adapter_batch.counters == builtin_batch.counters
    assert adapter_batch.completeness == builtin_batch.completeness
    assert adapter_batch.warnings == builtin_batch.warnings
    assert adapter_batch.state.connector == "firstparty.kb"
    assert builtin_batch.state.connector == "builtin.markdown-kb"
    assert adapter_batch.state.record_count == builtin_batch.state.record_count
    assert (
        adapter_batch.state.completed_at == builtin_batch.state.completed_at
    )
    assert adapter_batch.state.counters == builtin_batch.state.counters


@pytest.mark.parametrize(
    "options",
    [
        {"screening_preset": "strict"},
        {
            "screening_preset": "permissive",
            "screening_permissive_acknowledged": True,
        },
        {"source_kind": "kb", "recursive": False},
    ],
)
def test_kb_reference_adapter_matches_builtin_across_options(
    tmp_path: Path, options: dict[str, object]
) -> None:
    root = _make_kb(tmp_path / "kb")
    policy = _policy()
    limits = LimitsConfig()
    builtin_batch = collect_source(
        SourceConfig(id="kb-main", kind="kb", root=root, options=options),
        silo="silo-a",
        policy=policy,
        limits=limits,
        clock=FixedClock(),
    )
    adapter_batch = collect_source(
        SourceConfig(
            id="kb-main",
            kind="kb",
            connector="firstparty.kb",
            root=root,
            options=options,
        ),
        silo="silo-a",
        policy=policy,
        limits=limits,
        clock=FixedClock(),
    )
    assert [doc.to_dict() for doc in adapter_batch.documents] == [
        doc.to_dict() for doc in builtin_batch.documents
    ]
    assert adapter_batch.stats == builtin_batch.stats


def test_kb_reference_adapter_rejects_screening_errors_like_builtin(
    tmp_path: Path,
) -> None:
    root = _make_kb(tmp_path / "kb")
    for options in (
        {"screening_preset": "permissive"},
        {"screening_preset": "relaxed"},
    ):
        with pytest.raises(CoreError) as builtin_exc:
            collect_source(
                SourceConfig(id="kb-main", kind="kb", root=root, options=options),
                silo="silo-a",
                policy=_policy(),
                limits=LimitsConfig(),
            )
        with pytest.raises(CoreError) as adapter_exc:
            collect_source(
                SourceConfig(
                    id="kb-main",
                    kind="kb",
                    connector="firstparty.kb",
                    root=root,
                    options=options,
                ),
                silo="silo-a",
                policy=_policy(),
                limits=LimitsConfig(),
            )
        assert adapter_exc.value.reason == builtin_exc.value.reason


def test_kb_reference_adapter_config_and_collect_resolution(tmp_path: Path) -> None:
    root = _make_kb(tmp_path / "kb")
    config = write_config(
        tmp_path,
        sources=[
            {
                "id": "kb-adapter",
                "kind": "kb",
                "connector": "firstparty.kb",
                "root": str(root),
            }
        ],
    )
    loaded = load_config(config)
    source = loaded.config.sources[0]
    assert source.connector == "firstparty.kb"
    registry = default_connector_registry()
    assert isinstance(
        registry.for_source(source), KnowledgeBaseReferenceAdapter
    )
    batch = collect_source(
        source,
        silo=loaded.config.silo,
        policy=_policy(),
        limits=loaded.config.limits,
        clock=FixedClock(),
    )
    assert batch.state.connector == "firstparty.kb"
    assert {doc.native_id for doc in batch.documents} == {
        "guides/alpha.md",
        "beta.md",
    }


def test_kb_reference_adapter_screening_presets_and_guardrails(
    tmp_path: Path,
) -> None:
    token = "ghp_" + "A1b2C3d4" * 4
    root = tmp_path / "kb"
    root.mkdir(parents=True)
    (root / "clean.md").write_text(
        "# Synthetic Clean KB\n\nOrdinary synthetic knowledge.\n",
        encoding="utf-8",
    )
    (root / "secret.md").write_text(
        "# Synthetic Secret KB\n\n"
        f"Synthetic note with {token} inside.\n",
        encoding="utf-8",
    )

    def _adapter_collect(options: dict[str, object]):
        return collect_source(
            SourceConfig(
                id="kb-adapter",
                kind="kb",
                connector="firstparty.kb",
                root=root,
                options=options,
            ),
            silo="silo-a",
            policy=_policy(),
            limits=LimitsConfig(),
            clock=FixedClock(),
        )

    balanced = _adapter_collect({})
    assert balanced.stats["screening_preset"] == "balanced"
    assert {doc.native_id for doc in balanced.documents} == {
        "clean.md",
        "secret.md",
    }
    rendered = repr([doc.to_dict() for doc in balanced.documents])
    assert token not in rendered
    assert "[REDACTED_TOKEN]" in rendered

    strict = _adapter_collect({"screening_preset": "strict"})
    assert strict.stats["screening_preset"] == "strict"
    assert strict.stats["screening_excluded"] == 1
    assert [doc.native_id for doc in strict.documents] == ["clean.md"]
    assert token not in repr([doc.to_dict() for doc in strict.documents])

    permissive = _adapter_collect(
        {
            "screening_preset": "permissive",
            "screening_permissive_acknowledged": True,
        }
    )
    assert permissive.stats["screening_preset"] == "permissive"
    assert {doc.native_id for doc in permissive.documents} == {
        "clean.md",
        "secret.md",
    }
    assert token in repr([doc.to_dict() for doc in permissive.documents])

    from unified_context_core.screening import (
        SCREENING_REASON_ACK_INVALID,
        SCREENING_REASON_ACK_REQUIRED,
        SCREENING_REASON_PRESET_INVALID,
    )

    with pytest.raises(CoreError) as excinfo:
        _adapter_collect({"screening_preset": "permissive"})
    assert excinfo.value.reason == SCREENING_REASON_ACK_REQUIRED
    with pytest.raises(CoreError) as excinfo:
        _adapter_collect({"screening_preset": "relaxed"})
    assert excinfo.value.reason == SCREENING_REASON_PRESET_INVALID
    with pytest.raises(CoreError) as excinfo:
        _adapter_collect(
            {
                "screening_preset": "balanced",
                "screening_permissive_acknowledged": True,
            }
        )
    assert excinfo.value.reason == SCREENING_REASON_ACK_INVALID
