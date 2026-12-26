"""MCP tool input boundary and error privacy tests."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from tests._helpers import make_service
from tests._helpers import abs_path
from unified_context_core.conformance.runner import load_profile
from unified_context_core.models import CoreConfig, IndexConfig, LimitsConfig, PolicyConfig, SourceConfig
from unified_context_core.mcp import tools
from unified_context_core.retrieval.query import validate_query


def _service(tmp_path: Path):
    config = CoreConfig(
        config_version="1.0.0",
        silo="silo-a",
        index=IndexConfig(path=tmp_path / "context_index.db"),
        sources=(SourceConfig(id="kb-main", kind="kb", root=tmp_path),),
        policy_scopes={"default": PolicyConfig(builtin="generic-v1")},
        default_policy_ref="default",
    )
    return SimpleNamespace(
        core=SimpleNamespace(config=config),
        policy=load_profile("generic-v1").policy,
    )


def test_limit_and_input_boundaries(tmp_path: Path) -> None:
    policy = load_profile("generic-v1").policy
    limits = LimitsConfig()
    assert validate_query("synthetic", 1, limits, policy).limit == 1
    invalid = (
        (1, 1),
        ("x" * (limits.max_query_chars + 1), 1),
        ("bad\x00query", 1),
        ("synthetic", 0),
        ("synthetic", -1),
        ("synthetic", limits.max_limit + 1),
        ("synthetic", True),
    )
    for query, limit in invalid:
        try:
            validate_query(query, limit, limits, policy)
        except Exception:
            continue
        raise AssertionError(f"accepted invalid query/limit pair: {query!r}, {limit!r}")
    service = _service(tmp_path)
    assert tools.legacy_search_context(service, "synthetic", 0).startswith(
        "Error: limit must be between"
    )
    assert tools.legacy_search_context(
        service, "x" * (limits.max_query_chars + 1), 1
    ).startswith("Error: query exceeds the configured maximum")


def test_legacy_and_structured_error_privacy_goldens(tmp_path: Path) -> None:
    service = _service(tmp_path)
    private = abs_path("home", "synthetic-private", "secret-doc.md")
    legacy = tools.legacy_kb_get_page(service, private)
    assert legacy.startswith("Error: Document not found")
    assert "synthetic-private" not in legacy
    structured = tools.context_get_document_v1(service, private)
    assert structured["ok"] is False
    assert structured["error"]["code"] == "INVALID_ARGUMENT"
    assert "synthetic-private" not in str(structured)
    missing = tools.context_get_document_v1(
        service, "ucdoc:v1:silo-a:kb:kb-main:missing"
    )
    assert missing["ok"] is False
    assert missing["error"]["code"] in {"NOT_FOUND", "INDEX_UNAVAILABLE"}
    # Every stable error message is content-free and bounded.
    from unified_context_core.mcp.schemas import stable_error_message

    assert stable_error_message("POLICY_VIOLATION") == "operation is not permitted"
    assert stable_error_message("UNKNOWN") == "operation failed"
