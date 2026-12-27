"""End-to-end MCP tool tests for strength-based verbosity (WP-1)."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path

from tests._helpers import build_index, config_for
from unified_context_core.api import ContextService
from unified_context_core.conformance.runner import load_profile
from unified_context_core.identity import document_uri
from unified_context_core.mcp import tools
from unified_context_core.models import Document


def _document(
    native_id: str,
    title: str,
    body: str,
    *,
    source_kind: str = "kb",
    source_instance: str = "kb-main",
) -> Document:
    return Document(
        schema_version="1.0.0",
        uri=document_uri("silo-a", source_kind, source_instance, native_id),
        silo="silo-a",
        source_kind=source_kind,
        source_instance=source_instance,
        native_id=native_id,
        title=title,
        body=body,
        temporal="living",
        status="active",
        updated_at=None,
        observed_at="2026-01-02T00:00:00+00:00",
        display_path=native_id,
        content_sha256=hashlib.sha256(body.encode()).hexdigest(),
    )


def _service(tmp_path: Path, profile, documents: list[Document]) -> ContextService:
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    index_path, _plan, _metadata, _reader, _receipt = build_index(
        profile, documents, work
    )
    config = config_for(work)
    config = dataclasses.replace(
        config,
        index=dataclasses.replace(config.index, path=index_path),
    )
    return ContextService(config)


def _retrieval_documents(count: int = 8) -> list[Document]:
    return [
        _document(
            f"doc-{index}.md",
            f"Retrieval Doc {index}",
            f"retrieval body number {index} " + "X" * 600 + f" FULLBODYTAIL{index}",
        )
        for index in range(count)
    ]


def test_default_anchor_window_and_verbosity_levels(
    tmp_path: Path, profile
) -> None:
    service = _service(tmp_path, profile, _retrieval_documents(8))

    # Backward-compatible call without verbosity expands past the nominal
    # five-hit default when strong anchors exist in the bounded caller window.
    dossier = tools.legacy_search_context(service, "retrieval", 10)
    assert isinstance(dossier, str) and not dossier.startswith("Error:")
    assert "Hits: 8" in dossier
    assert "URI: ucdoc:v1:silo-a:kb:kb-main:doc-0.md" in dossier
    assert "[tier 2, score" in dossier
    assert "observed 2026-01-02" in dossier
    assert "FULLBODYTAIL" not in dossier

    structured = tools.context_search_v1(service, "retrieval", 10)
    assert structured["ok"] is True
    data = structured["data"]
    assert "results" not in data
    assert len(data["hits"]) == 8
    assert data["presentation"]["verbosity"] == 2
    assert data["presentation"]["effective_limit"] == 8
    assert data["presentation"]["candidate_count"] == 8
    assert data["presentation"]["shown"] == 8
    assert data["presentation"]["omitted"] == 0
    assert data["presentation"]["escalation_hint"] == ""
    assert data["verbosity"] == 2
    assert data["effective_limit"] == 8
    assert data["omitted_count"] == 0
    for hit in data["hits"]:
        assert "body" not in hit
        assert hit["uri"] and hit["title"] and hit["display_path"]
        assert hit["score"] is not None
        assert hit["tier"] in (1, 2)
        assert hit["source"] == "kb"
        assert hit["updated_at"] is None
        assert hit["observed_at"] == "2026-01-02T00:00:00+00:00"
        assert hit["excerpt"] and len(hit["excerpt"]) <= 400
        assert hit["strength_band"] in ("very_strong", "strong", "moderate", "weak")
    serialized = json.dumps(data)
    assert "FULLBODYTAIL" not in serialized

    expected_shown = {0: 1, 1: 2, 2: 8, 3: 8, 4: 8, 5: 8}
    for level, shown in expected_shown.items():
        response = tools.context_search_v1(
            service, "retrieval", 10, verbosity=level
        )
        assert response["ok"] is True, response
        level_data = response["data"]
        assert level_data["presentation"]["verbosity"] == level
        assert len(level_data["hits"]) == shown
        if level == 2:
            assert level_data["presentation"]["effective_limit"] == 8
        else:
            assert (
                level_data["presentation"]["effective_limit"]
                == min(10, level_data["presentation"]["max_hits"])
            )
        assert "FULLBODYTAIL" not in json.dumps(level_data)

    # Caller limit remains a maximum even at high verbosity.
    limited = tools.context_search_v1(service, "retrieval", 3, verbosity=5)
    assert limited["ok"] is True
    assert len(limited["data"]["hits"]) == 3
    assert limited["data"]["presentation"]["effective_limit"] == 3

    # Invalid verbosity fails closed through both surfaces.
    invalid = tools.context_search_v1(service, "retrieval", 10, verbosity=6)
    assert invalid["ok"] is False
    assert invalid["error"]["code"] == "INVALID_ARGUMENT"
    assert "verbosity" in invalid["error"]["message"]
    invalid_legacy = tools.legacy_search_context(service, "retrieval", 10, verbosity=-1)
    assert invalid_legacy.startswith("Error: verbosity must be an integer")

    # Full bodies remain available only through fetch tools.
    first_hit = data["hits"][0]
    fetched = tools.context_get_document_v1(service, str(first_hit["uri"]))
    assert fetched["ok"] is True
    assert "FULLBODYTAIL" in fetched["data"]["document"]["body"]
    legacy_doc = tools.legacy_kb_get_page(service, str(first_hit["uri"]))
    assert "FULLBODYTAIL" in legacy_doc


def test_single_strong_suppression_and_high_verbosity_relaxation(
    tmp_path: Path, profile
) -> None:
    strong = _document(
        "strong.md",
        "Kappa Lambda Mu Nu",
        "kappa lambda mu nu " + "S" * 600 + " STRONGTAIL",
    )
    weak = [
        _document(
            f"weak-{index}.md",
            f"Weak Candidate {index}",
            "kappa only " + "W" * 600 + f" WEAKTAIL{index}",
        )
        for index in range(4)
    ]
    service = _service(tmp_path, profile, [strong, *weak])

    response = tools.context_search_v1(service, "kappa lambda mu nu", 10)
    assert response["ok"] is True
    data = response["data"]
    assert data["presentation"]["candidate_count"] == 5
    assert data["presentation"]["shown"] == 1
    assert data["presentation"]["omitted"] == 4
    assert data["presentation"]["suppressed_low_confidence"] == 4
    assert data["presentation"]["suppression_applied"] is True
    assert data["escalation_hint"] == (
        "shown 1 of 5; 4 low-confidence results omitted; use verbosity 5 for more"
    )
    assert [hit["title"] for hit in data["hits"]] == ["Kappa Lambda Mu Nu"]
    assert data["hits"][0]["strength_band"] in ("very_strong", "strong")
    dossier = tools.legacy_search_context(service, "kappa lambda mu nu", 10)
    assert "shown 1 of 5; 4 low-confidence results omitted" in dossier
    assert "STRONGTAIL" not in dossier
    assert "WEAKTAIL" not in dossier
    assert "Kappa Lambda Mu Nu" in dossier

    relaxed = tools.context_search_v1(
        service, "kappa lambda mu nu", 10, verbosity=4
    )
    assert relaxed["ok"] is True
    relaxed_data = relaxed["data"]
    assert relaxed_data["presentation"]["shown"] == 5
    assert relaxed_data["presentation"]["suppression_applied"] is False
    assert relaxed_data["presentation"]["omitted"] == 0
    assert relaxed_data["presentation"]["escalation_hint"] == ""
    weak_hits = [hit for hit in relaxed_data["hits"] if hit["title"].startswith("Weak")]
    assert len(weak_hits) == 4
    assert all(hit["excerpt"] is None for hit in weak_hits)
    assert all(hit["strength_band"] == "weak" for hit in weak_hits)
    assert "WEAKTAIL" not in json.dumps(relaxed_data)


def test_multiple_strong_hits_keep_strong_and_suppress_weak_tail(
    tmp_path: Path, profile
) -> None:
    documents = [
        _document("strong-a.md", "Kappa Lambda Mu Nu A", "kappa lambda mu nu alpha"),
        _document("strong-b.md", "Kappa Lambda Mu Nu B", "kappa lambda mu nu beta"),
        _document("weak-a.md", "Weak A", "kappa only"),
        _document("weak-b.md", "Weak B", "kappa only"),
    ]
    service = _service(tmp_path, profile, documents)
    response = tools.context_search_v1(service, "kappa lambda mu nu", 10)
    assert response["ok"] is True
    data = response["data"]
    titles = [hit["title"] for hit in data["hits"]]
    assert len(data["hits"]) == 2
    assert set(titles) == {"Kappa Lambda Mu Nu A", "Kappa Lambda Mu Nu B"}
    assert data["presentation"]["suppressed_low_confidence"] == 2
    assert data["presentation"]["suppression_applied"] is True
    assert data["presentation"]["candidate_count"] == 4
    assert data["presentation"]["shown"] == 2
    assert data["presentation"]["omitted"] == 2
    assert "2 low-confidence results omitted" in data["escalation_hint"]


def test_no_strong_hit_falls_back_to_bounded_candidate_set(
    tmp_path: Path, profile
) -> None:
    documents = [
        _document("moderate-a.md", "Kappa Lambda A", "kappa lambda alpha"),
        _document("moderate-b.md", "Kappa Mu B", "kappa mu beta"),
        _document("weak-a.md", "Weak A", "kappa only"),
        _document("weak-b.md", "Weak B", "kappa only"),
        _document("weak-c.md", "Weak C", "kappa only"),
        _document("weak-d.md", "Weak D", "kappa only"),
    ]
    service = _service(tmp_path, profile, documents)
    response = tools.context_search_v1(service, "kappa lambda mu nu", 10)
    assert response["ok"] is True
    data = response["data"]
    assert data["presentation"]["suppression_applied"] is False
    assert data["presentation"]["suppressed_low_confidence"] == 0
    assert data["presentation"]["shown"] == 5
    assert data["presentation"]["omitted"] == 1
    assert len(data["hits"]) == 5
    weak_hits = [hit for hit in data["hits"] if hit["strength_band"] == "weak"]
    assert weak_hits
    assert all(hit["excerpt"] is None for hit in weak_hits)
    moderate_hits = [
        hit for hit in data["hits"] if hit["strength_band"] == "moderate"
    ]
    assert moderate_hits
    assert all(hit["excerpt"] for hit in moderate_hits)
    assert all(len(str(hit["excerpt"])) <= 200 for hit in moderate_hits)
    assert "shown 5 of 6; 1 results omitted; use verbosity 5 for more" == (
        data["escalation_hint"]
    )


def test_cli_search_accepts_verbosity_option(
    tmp_path: Path, profile, capsys
) -> None:
    service = _service(tmp_path, profile, _retrieval_documents(8))
    source_root = tmp_path / "source"
    source_root.mkdir()
    # The CLI uses a config path; write the same core config next to the index.
    config_path = tmp_path / "work" / "cli-config.json"
    config_payload = {
        "config_version": "1.0.0",
        "silo": "silo-a",
        "index": {"path": str(service.config.index.path)},
        "sources": [
            {"id": "kb-main", "kind": "kb", "root": str(source_root)},
        ],
        "policy_scopes": {"default": {"builtin": "generic-v1"}},
        "default_policy_ref": "default",
    }
    config_path.write_text(json.dumps(config_payload))
    from unified_context_core.cli import main

    code = main(
        [
            "search",
            "--config",
            str(config_path),
            "--query",
            "retrieval",
            "--limit",
            "10",
            "--verbosity",
            "4",
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["data"]["presentation"]["verbosity"] == 4
    assert len(payload["data"]["hits"]) == 8
    assert "body" not in payload["data"]["hits"][0]
