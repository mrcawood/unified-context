"""Result counts stay content-free and reach telemetry for adapter tools."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace

import pytest

from unified_context_core.adapter.audit import StructuredAuditLog
from unified_context_core.adapter.dispatch import AdapterToolRunner, _extract_result_count
from unified_context_core.mcp.transport_security import (
    assert_content_free_audit,
    build_audit_record,
)
from unified_context_core.telemetry.writers import audit_record_to_retrieval_fields


def _runner() -> tuple[AdapterToolRunner, StructuredAuditLog, io.StringIO]:
    stream = io.StringIO()
    audit = StructuredAuditLog(stream=stream)
    service = SimpleNamespace(config=None)
    return AdapterToolRunner(service, audit), audit, stream


def test_legacy_search_result_count_reaches_audit_and_telemetry() -> None:
    runner, _audit, stream = _runner()
    dossier = (
        "# Context Dossier\n"
        "> Freshness: Index Built 2026-12-29T00:00:00Z | Hits: 3\n\n"
        "## Tier 1: Exact Matches\n"
    )

    result = runner.invoke("search_homelab_kb", lambda: dossier, legacy=True)

    assert result == dossier
    record = json.loads(stream.getvalue().splitlines()[0])
    assert record["result_count"] == 3
    fields = audit_record_to_retrieval_fields(record)
    assert fields is not None
    assert fields["result_count"] == 3


def test_structured_search_and_document_counts() -> None:
    assert _extract_result_count(
        "context_search_v1",
        {"ok": True, "data": {"results": [{"uri": "a"}, {"uri": "b"}]}},
    ) == 2
    assert _extract_result_count(
        "context_get_document_v1",
        {"ok": True, "data": {"document": {"uri": "a"}}},
    ) == 1
    assert _extract_result_count("search_homelab_kb", "Error: Document not found") == 0
    assert _extract_result_count("get_homelab_doc", "document text") == 1


def test_audit_result_count_validation() -> None:
    record = build_audit_record(tool="search_homelab_kb", result_count=4)
    assert record["result_count"] == 4
    assert_content_free_audit(record)
    with pytest.raises(ValueError):
        assert_content_free_audit({"tool": "x", "result_count": -1})
    with pytest.raises(ValueError):
        assert_content_free_audit({"tool": "x", "result_count": True})
