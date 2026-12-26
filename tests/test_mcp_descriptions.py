"""MCP tool names and re-authoring docstring contract tests."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from unified_context_core.mcp import tools as tool_impl
from unified_context_core.mcp import tools  # noqa: F401 - protocol docstring constants
from unified_context_core.mcp.schemas import (
    LEGACY_TOOL_NAMES,
    STRUCTURED_TOOL_NAMES,
    schema_catalog,
)
from unified_context_core.mcp.server import build_server


def test_mcp_tool_names_and_reauthor_docstrings() -> None:
    catalog = schema_catalog()
    assert tuple(catalog["legacy_tools"]) == LEGACY_TOOL_NAMES
    assert tuple(catalog["structured_tools"]) == STRUCTURED_TOOL_NAMES
    assert catalog["contract_version"] == "1.0.0"
    assert LEGACY_TOOL_NAMES == (
        "search_context",
        "kb_get_page",
        "workstream_get",
        "session_get",
    )
    assert STRUCTURED_TOOL_NAMES == (
        "context_capabilities_v1",
        "context_health_v1",
        "context_search_v1",
        "context_get_document_v1",
        "context_get_session_v1",
    )
    for doc in (
        tools.SEARCH_CONTEXT_DOC,
        tools.KB_GET_PAGE_DOC,
        tools.WORKSTREAM_GET_DOC,
        tools.SESSION_GET_DOC,
        tools.CAPABILITIES_DOC,
        tools.SEARCH_V1_DOC,
        tools.GET_DOCUMENT_V1_DOC,
        tools.GET_SESSION_V1_DOC,
        tools.HEALTH_V1_DOC,
    ):
        assert len(doc) > 40
        assert "unified_context_core" not in doc
    assert "provenance" in tools.SEARCH_CONTEXT_DOC
    assert "read-only" in tools.CAPABILITIES_DOC.lower()


def test_wp09_docstring_protocol_snapshot() -> None:
    server = build_server(lambda: None)
    listed = asyncio.run(server.list_tools())
    names = tuple(tool.name for tool in listed)
    assert names == LEGACY_TOOL_NAMES + STRUCTURED_TOOL_NAMES
    by_name = {tool.name: tool for tool in listed}
    assert "provenance" in by_name["search_context"].description
    assert "structured" in by_name["context_search_v1"].description.lower()
    assert "excludes roots" in by_name["context_capabilities_v1"].description.lower()
    for name in names:
        assert by_name[name].description
        assert len(by_name[name].description) <= 1200


def test_build_server_callable_factory_memoizes_service_and_closes(
    monkeypatch,
) -> None:
    created: list[SimpleNamespace] = []

    def factory() -> SimpleNamespace:
        service = SimpleNamespace(marker=f"service-{len(created)}")
        created.append(service)
        return service

    seen: list[object] = []
    monkeypatch.setattr(
        tool_impl,
        "context_capabilities_v1",
        lambda service: seen.append(service) or {},
    )
    server = build_server(factory)
    fn = server._tool_manager._tools["context_capabilities_v1"].fn
    fn()
    fn()
    assert len(created) == 1
    assert seen == [created[0], created[0]]

    closed: list[object] = []
    monkeypatch.setattr(
        tool_impl, "close_reader", lambda service: closed.append(service)
    )

    async def fail_run() -> None:
        raise RuntimeError("run failed")

    monkeypatch.setattr(server, "run_stdio_async", fail_run)
    with pytest.raises(RuntimeError, match="run failed"):
        server.run(transport="stdio")
    assert closed == [created[0]]


def test_build_server_instance_service_closes_on_run_exit(monkeypatch) -> None:
    service = SimpleNamespace(marker="instance")
    server = build_server(service)  # type: ignore[arg-type]
    closed: list[object] = []
    monkeypatch.setattr(
        tool_impl, "close_reader", lambda value: closed.append(value)
    )

    async def ok_run() -> None:
        return None

    monkeypatch.setattr(server, "run_stdio_async", ok_run)
    server.run(transport="stdio")
    assert closed == [service]
