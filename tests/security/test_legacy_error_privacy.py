"""Legacy error text must not reflect private roots."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from tests._helpers import abs_path, make_service
from unified_context_core.conformance.runner import load_profile
from unified_context_core.mcp import tools
from unified_context_core.models import CoreConfig, IndexConfig, PolicyConfig, SourceConfig


def test_legacy_errors_do_not_reflect_private_roots(tmp_path: Path) -> None:
    config = CoreConfig(
        config_version="1.0.0",
        silo="silo-a",
        index=IndexConfig(path=tmp_path / "context_index.db"),
        sources=(SourceConfig(id="kb-main", kind="kb", root=tmp_path),),
        policy_scopes={"default": PolicyConfig(builtin="generic-v1")},
        default_policy_ref="default",
    )
    service = SimpleNamespace(
        core=SimpleNamespace(config=config),
        policy=load_profile("generic-v1").policy,
    )
    passwd_path = abs_path("etc", "passwd")
    outputs = [
        tools.legacy_kb_get_page(service, abs_path("synthetic-private", "root", "page.md")),
        tools.legacy_kb_get_page(service, "../" + "synthetic-private/secret.md"),
        tools.legacy_kb_get_page(service, passwd_path),
        tools.legacy_workstream_get(service, abs_path("synthetic-private", "workstream")),
        tools.legacy_search_context(service, "x", 1),
        tools.legacy_session_get(service, "../synthetic-private"),
    ]
    serialized = "\n".join(outputs)
    assert "synthetic-private" not in serialized
    assert passwd_path not in serialized
    assert all(output.startswith("Error:") for output in outputs)
