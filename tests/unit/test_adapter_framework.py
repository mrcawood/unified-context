"""Explicit first-party adapter framework contract tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.session_support import write_config
from unified_context_adapters import (
    FIRST_PARTY_ADAPTERS,
    BashHistoryAdapter,
    CodexRolloutAdapter,
    CursorTranscriptAdapter,
    FirstPartyAdapter,
    HermesTranscriptAdapter,
    HxTranscriptAdapter,
    KnowledgeBaseReferenceAdapter,
    OmpTranscriptAdapter,
    ZshHistoryAdapter,
    first_party_adapter_factories,
    first_party_connector_registry,
    register_first_party_adapters,
    validate_adapter_descriptor,
)
from unified_context_core.config import load_config
from unified_context_core.connectors.registry import (
    ConnectorRegistry,
    builtin_connector_registry,
    collect_source,
    default_connector_registry,
)
from unified_context_core.errors import ConfigError, CoreError
from unified_context_core.models import (
    ConnectorDescriptor,
    LimitsConfig,
    SourceConfig,
)


def _policy():
    from unified_context_core.conformance.runner import load_profile

    return load_profile("generic-v1").policy


def test_builtin_registry_ids_are_unchanged() -> None:
    registry = builtin_connector_registry()
    assert registry.ids() == (
        "builtin.conversation-archive",
        "builtin.git",
        "builtin.markdown-kb",
        "builtin.workstream",
    )


def test_default_registry_registers_builtins_and_explicit_first_party_adapters() -> None:
    registry = default_connector_registry()
    assert registry.ids() == (
        "builtin.conversation-archive",
        "builtin.git",
        "builtin.markdown-kb",
        "builtin.workstream",
        "firstparty.bash-history",
        "firstparty.codex",
        "firstparty.cursor",
        "firstparty.hermes",
        "firstparty.hx",
        "firstparty.kb",
        "firstparty.omp",
        "firstparty.zsh-history",
    )
    assert [connector_id for connector_id, _ in FIRST_PARTY_ADAPTERS] == [
        "firstparty.kb",
        "firstparty.cursor",
        "firstparty.hermes",
        "firstparty.codex",
        "firstparty.omp",
        "firstparty.hx",
        "firstparty.bash-history",
        "firstparty.zsh-history",
    ]
    assert set(first_party_adapter_factories()) == {
        "firstparty.kb",
        "firstparty.cursor",
        "firstparty.hermes",
        "firstparty.codex",
        "firstparty.omp",
        "firstparty.hx",
        "firstparty.bash-history",
        "firstparty.zsh-history",
    }
    descriptors = {item.id: item for item in registry.descriptors()}
    for connector_id in (
        "firstparty.kb",
        "firstparty.cursor",
        "firstparty.hermes",
        "firstparty.codex",
        "firstparty.omp",
        "firstparty.hx",
        "firstparty.bash-history",
        "firstparty.zsh-history",
    ):
        descriptor = descriptors[connector_id]
        assert descriptor.network_access is False
        assert descriptor.mutates_sources is False
        assert isinstance(registry.resolve(connector_id), FirstPartyAdapter)
    assert isinstance(
        registry.resolve("firstparty.kb"), KnowledgeBaseReferenceAdapter
    )
    assert isinstance(
        registry.resolve("firstparty.cursor"), CursorTranscriptAdapter
    )
    assert isinstance(
        registry.resolve("firstparty.hermes"), HermesTranscriptAdapter
    )
    assert isinstance(
        registry.resolve("firstparty.codex"), CodexRolloutAdapter
    )
    assert isinstance(
        registry.resolve("firstparty.omp"), OmpTranscriptAdapter
    )
    assert isinstance(registry.resolve("firstparty.hx"), HxTranscriptAdapter)
    assert isinstance(
        registry.resolve("firstparty.bash-history"), BashHistoryAdapter
    )
    assert isinstance(
        registry.resolve("firstparty.zsh-history"), ZshHistoryAdapter
    )


def test_first_party_registry_is_explicit_and_rejects_duplicates() -> None:
    registry = ConnectorRegistry()
    assert register_first_party_adapters(registry) is registry
    assert registry.ids() == (
        "firstparty.bash-history",
        "firstparty.codex",
        "firstparty.cursor",
        "firstparty.hermes",
        "firstparty.hx",
        "firstparty.kb",
        "firstparty.omp",
        "firstparty.zsh-history",
    )
    with pytest.raises(ValueError):
        registry.register("firstparty.kb", KnowledgeBaseReferenceAdapter)
    with pytest.raises(ValueError):
        register_first_party_adapters(registry)
    assert first_party_connector_registry().ids() == default_connector_registry().ids()


def test_unknown_connector_fails_closed_at_registry_and_collect(tmp_path: Path) -> None:
    registry = default_connector_registry()
    with pytest.raises(CoreError) as resolve_exc:
        registry.resolve("firstparty.unknown")
    assert resolve_exc.value.reason == "CONNECTOR_NOT_REGISTERED"

    root = tmp_path / "root"
    root.mkdir()
    source = SourceConfig(
        id="unknown-main",
        kind="kb",
        connector="firstparty.unknown",
        root=root,
    )
    with pytest.raises(CoreError) as collect_exc:
        collect_source(
            source,
            silo="silo-a",
            policy=_policy(),
            limits=LimitsConfig(),
        )
    assert collect_exc.value.reason == "CONNECTOR_NOT_REGISTERED"


def test_unknown_connector_fails_config_validation(tmp_path: Path) -> None:
    config = write_config(
        tmp_path,
        sources=[
            {
                "id": "unknown-main",
                "kind": "kb",
                "connector": "firstparty.unknown",
                "root": str(tmp_path / "kb"),
            }
        ],
    )
    with pytest.raises(ConfigError) as excinfo:
        load_config(config)
    assert excinfo.value.reason == "CONNECTOR_NOT_REGISTERED"
    assert "firstparty.unknown" not in str(excinfo.value)


def test_config_accepts_registered_first_party_connector(tmp_path: Path) -> None:
    config = write_config(
        tmp_path,
        sources=[
            {
                "id": "kb-adapter",
                "kind": "kb",
                "connector": "firstparty.kb",
                "root": str(tmp_path / "kb"),
            }
        ],
    )
    loaded = load_config(config)
    source = loaded.config.sources[0]
    assert source.connector == "firstparty.kb"
    report_source = loaded.effective["sources"][0]
    assert report_source["connector"] == "firstparty.kb"


def test_builtin_kind_resolution_is_not_made_ambiguous_by_adapters() -> None:
    registry = default_connector_registry()
    kb_source = SourceConfig(id="kb-main", kind="kb")
    session_source = SourceConfig(id="session-main", kind="session")
    assert isinstance(
        registry.for_source(kb_source), type(builtin_connector_registry().resolve("builtin.markdown-kb"))
    )
    assert isinstance(
        registry.for_source(session_source),
        type(builtin_connector_registry().resolve("builtin.conversation-archive")),
    )
    explicit_kb = SourceConfig(
        id="kb-adapter", kind="kb", connector="firstparty.kb"
    )
    explicit_cursor = SourceConfig(
        id="cursor-main", kind="session", connector="firstparty.cursor"
    )
    explicit_hermes = SourceConfig(
        id="hermes-main", kind="session", connector="firstparty.hermes"
    )
    explicit_codex = SourceConfig(
        id="codex-main", kind="session", connector="firstparty.codex"
    )
    explicit_omp = SourceConfig(
        id="omp-main", kind="session", connector="firstparty.omp"
    )
    explicit_hx = SourceConfig(
        id="hx-main", kind="session", connector="firstparty.hx"
    )
    explicit_bash = SourceConfig(
        id="bash-main", kind="session", connector="firstparty.bash-history"
    )
    explicit_zsh = SourceConfig(
        id="zsh-main", kind="session", connector="firstparty.zsh-history"
    )
    assert isinstance(registry.for_source(explicit_kb), KnowledgeBaseReferenceAdapter)
    assert isinstance(registry.for_source(explicit_cursor), CursorTranscriptAdapter)
    assert isinstance(registry.for_source(explicit_hermes), HermesTranscriptAdapter)
    assert isinstance(registry.for_source(explicit_codex), CodexRolloutAdapter)
    assert isinstance(registry.for_source(explicit_omp), OmpTranscriptAdapter)
    assert isinstance(registry.for_source(explicit_hx), HxTranscriptAdapter)
    assert isinstance(registry.for_source(explicit_bash), BashHistoryAdapter)
    assert isinstance(registry.for_source(explicit_zsh), ZshHistoryAdapter)


def test_connector_kind_mismatch_fails_closed() -> None:
    registry = default_connector_registry()
    wrong_kb = SourceConfig(
        id="cursor-as-kb", kind="kb", connector="firstparty.cursor"
    )
    with pytest.raises(CoreError) as excinfo:
        registry.for_source(wrong_kb)
    assert excinfo.value.reason == "CONNECTOR_KIND_MISMATCH"
    wrong_hermes = SourceConfig(
        id="hermes-as-kb", kind="kb", connector="firstparty.hermes"
    )
    with pytest.raises(CoreError) as excinfo:
        registry.for_source(wrong_hermes)
    assert excinfo.value.reason == "CONNECTOR_KIND_MISMATCH"
    wrong_codex = SourceConfig(
        id="codex-as-kb", kind="kb", connector="firstparty.codex"
    )
    with pytest.raises(CoreError) as excinfo:
        registry.for_source(wrong_codex)
    assert excinfo.value.reason == "CONNECTOR_KIND_MISMATCH"
    wrong_hx = SourceConfig(
        id="hx-as-kb", kind="kb", connector="firstparty.hx"
    )
    with pytest.raises(CoreError) as excinfo:
        registry.for_source(wrong_hx)
    assert excinfo.value.reason == "CONNECTOR_KIND_MISMATCH"
    wrong_bash = SourceConfig(
        id="bash-as-kb", kind="kb", connector="firstparty.bash-history"
    )
    with pytest.raises(CoreError) as excinfo:
        registry.for_source(wrong_bash)
    assert excinfo.value.reason == "CONNECTOR_KIND_MISMATCH"
    wrong_zsh = SourceConfig(
        id="zsh-as-kb", kind="kb", connector="firstparty.zsh-history"
    )
    with pytest.raises(CoreError) as excinfo:
        registry.for_source(wrong_zsh)
    assert excinfo.value.reason == "CONNECTOR_KIND_MISMATCH"


def test_adapter_base_requires_firstparty_identifier() -> None:
    with pytest.raises(ValueError):
        FirstPartyAdapter()
    with pytest.raises(ValueError):
        FirstPartyAdapter("custom.adapter")

    class BadIdAdapter(FirstPartyAdapter):
        connector_id = "custom.adapter"

    with pytest.raises(ValueError):
        BadIdAdapter()


def test_descriptor_contract_rejects_network_and_mutation_declarations() -> None:
    base = dict(
        version="1.0.0",
        source_kinds=("kb",),
        document_schema_versions=("1.0.0",),
        turn_schema_versions=(),
        capabilities=frozenset(),
    )
    valid = ConnectorDescriptor(
        id="firstparty.example",
        network_access=False,
        mutates_sources=False,
        **base,
    )
    assert validate_adapter_descriptor(valid) is valid

    network = ConnectorDescriptor(
        id="firstparty.example",
        network_access=True,
        mutates_sources=False,
        **base,
    )
    with pytest.raises(CoreError) as network_exc:
        validate_adapter_descriptor(network)
    assert network_exc.value.reason == "ADAPTER_CONTRACT_VIOLATION"

    mutation = ConnectorDescriptor(
        id="firstparty.example",
        network_access=False,
        mutates_sources=True,
        **base,
    )
    with pytest.raises(CoreError) as mutation_exc:
        validate_adapter_descriptor(mutation)
    assert mutation_exc.value.reason == "ADAPTER_CONTRACT_VIOLATION"

    wrong_prefix = ConnectorDescriptor(
        id="builtin.example",
        network_access=False,
        mutates_sources=False,
        **base,
    )
    with pytest.raises(CoreError) as prefix_exc:
        validate_adapter_descriptor(wrong_prefix)
    assert prefix_exc.value.reason == "ADAPTER_CONTRACT_VIOLATION"


def test_adapter_collect_rejects_declared_network_before_collection() -> None:
    class BadAdapter(FirstPartyAdapter):
        connector_id = "firstparty.bad"
        source_kinds = ("kb",)

        def describe(self) -> ConnectorDescriptor:
            return ConnectorDescriptor(
                id=self.connector_id,
                version=self.version,
                source_kinds=("kb",),
                document_schema_versions=("1.0.0",),
                turn_schema_versions=(),
                capabilities=frozenset(),
                network_access=True,
                mutates_sources=False,
            )

    with pytest.raises(CoreError) as excinfo:
        BadAdapter().collect(None)  # type: ignore[arg-type]
    assert excinfo.value.reason == "ADAPTER_CONTRACT_VIOLATION"
