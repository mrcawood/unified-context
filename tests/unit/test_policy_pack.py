"""WP-I policy pack loader and homelab-v1 data tests."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from unified_context_core.conformance.runner import load_profile
from unified_context_core.errors import CoreError
from unified_context_core.policy.base import RedactionContext
from unified_context_core.policy.authority import AuthorityContext
from unified_context_core.policy.pack import (
    DataPolicyPack,
    load_policy_pack,
)


def _pack_path(repo_root: Path) -> Path:
    return repo_root / "examples" / "homelab" / "policy" / "homelab-v1.json"


def test_homelab_policy_pack_loads_with_all_required_sections(repo_root: Path) -> None:
    pack = load_policy_pack(_pack_path(repo_root))
    assert isinstance(pack, DataPolicyPack)
    assert pack.policy_id == "homelab-v1"
    lexical = pack.lexical_profile()
    assert lexical.text_search_config == "english"
    assert lexical.scorer_id == "portable-bm25-v1"
    assert pack.chunking_profile().chunker_version == "chunker-v1"
    assert pack.presentation().dossier_max_tokens > 0
    assert pack.ranking().rrf_k == 60
    descriptor = pack.describe()
    assert len(descriptor.fingerprint) == 64
    assert descriptor.policy_id == "homelab-v1"
    assert len(pack.identifier_rules) >= 5
    assert len(pack.redaction_rules) >= 2
    assert len(pack.authority_tiers()) == 7


def test_policy_pack_identifier_patterns_are_data_driven(repo_root: Path) -> None:
    pack = load_policy_pack(_pack_path(repo_root))
    identifiers = pack.extract_identifiers(
        "See REDACTED and REDACTED for WP-I at "
        "ucdoc:v1:homelab:kb:kb-main:decisions.md and "
        "ucsession:v1:homelab:session-1 and "
        "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"
    )
    kinds = {item.kind for item in identifiers}
    assert {"decision", "open_question", "work_package", "document_uri", "session_uri", "commit"} <= kinds
    commit = next(item for item in identifiers if item.kind == "commit")
    assert commit.value == "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"
    assert pack.policy_id == "homelab-v1"


def test_policy_pack_redaction_extends_core_and_scans_residual(repo_root: Path) -> None:
    pack = load_policy_pack(_pack_path(repo_root))
    secret_shape = "sk-" + "A1b2C3d4" * 5
    record = {
        "title": "Decision",
        "body": f"Cookie: a=b; c=d\nAuthorization: Bearer {secret_shape}",
        "metadata": {"note": "plain"},
    }
    result = pack.redact(
        record,
        RedactionContext(silo="silo-a", source_instance="kb-main", source_kind="kb"),
    )
    rendered = json.dumps(dict(result.record), sort_keys=True)
    assert "A1b2C3d4" not in rendered
    assert "Cookie:" not in rendered
    assert result.replacement_count >= 2
    assert "cookie_header" in result.applied_rule_ids
    assert pack.scan(dict(result.record), None) == ()
    # The scan catches a residual pack-specific shape when redaction is skipped.
    assert pack.scan({"body": "Cookie: a=b"}, None)


def test_policy_pack_scan_ignores_serialized_artifacts_and_flags_residuals(
    repo_root: Path,
) -> None:
    pack = load_policy_pack(_pack_path(repo_root))
    record = {
        "turns": [{"content": "token:\nfoo\nthen\nmore\nlines"}],
        "token_count": 12345678,
    }
    assert pack.scan(record, None) == ()
    assert pack.scan({"body": "Cookie: ***"}, None)
    assert pack.scan({"body": "password = supersecretvalue"}, None)


def test_policy_pack_authority_tiers_demote_sessions_and_preserve_warnings(
    repo_root: Path,
) -> None:
    pack = load_policy_pack(_pack_path(repo_root))
    authority = pack.authority_policy()
    context = AuthorityContext(silo="homelab", source_instance="kb-main", source_kind="kb")
    decision = authority.annotate(
        {"source_kind": "kb", "display_path": "decisions.md"}, context
    )
    assert decision.authority_tier == "tier.normative"
    assert decision.ranking_weight > 1.0
    phase = authority.annotate(
        {"source_kind": "kb", "display_path": "phase-reports/p1.md"}, context
    )
    assert phase.authority_tier == "tier.phase_report"
    session = authority.annotate({"source_kind": "session"}, context)
    assert session.authority_tier == "tier.session"
    assert session.ranking_weight < 1.0
    assert session.warning_code == "warning.session_demoted"
    working = authority.annotate(
        {"source_kind": "kb", "display_path": "notes.md", "status": "working"}, context
    )
    assert working.warning_code == "warning.working_status"
    low = authority.annotate(
        {"source_kind": "kb", "display_path": "archive/old.md"}, context
    )
    assert low.authority_tier == "tier.low"
    assert low.warning_code == "warning.low_authority_tier"
    for tier in pack.authority_tiers():
        assert 0.0 <= tier.ranking_weight <= 10.0


def test_policy_pack_fails_closed_on_invalid_data(repo_root: Path, tmp_path: Path) -> None:
    raw = json.loads(_pack_path(repo_root).read_text())
    bad_regex = copy.deepcopy(raw)
    bad_regex["identifier_patterns"][0]["pattern"] = "("
    with pytest.raises(CoreError) as excinfo:
        load_policy_pack(bad_regex)
    assert excinfo.value.reason == "POLICY_PACK_INVALID"

    missing_tier = copy.deepcopy(raw)
    missing_tier["authority_tiers"] = missing_tier["authority_tiers"][:6]
    with pytest.raises(CoreError):
        load_policy_pack(missing_tier)

    bad_config = copy.deepcopy(raw)
    bad_config["lexical"]["text_search_config"] = "bad config!"
    with pytest.raises(CoreError):
        load_policy_pack(bad_config)

    unknown = copy.deepcopy(raw)
    unknown["unexpected"] = True
    with pytest.raises(CoreError) as excinfo:
        load_policy_pack(unknown)
    assert excinfo.value.reason == "POLICY_PACK_INVALID"

    not_pack = tmp_path / "pack.json"
    not_pack.write_text(json.dumps({"kind": "something-else"}))
    with pytest.raises(CoreError):
        load_policy_pack(not_pack)


def test_text_search_config_is_in_policy_fingerprint(repo_root: Path) -> None:
    raw = json.loads(_pack_path(repo_root).read_text())
    first = load_policy_pack(raw).describe().fingerprint
    changed = copy.deepcopy(raw)
    changed["lexical"]["text_search_config"] = "simple"
    second = load_policy_pack(changed).describe().fingerprint
    assert first != second


def test_conformance_profile_loader_accepts_policy_pack_path(repo_root: Path) -> None:
    profile = load_profile(_pack_path(repo_root))
    assert profile.profile_id == "homelab-v1"
    assert profile.policy.policy_id == "homelab-v1"
    assert profile.connector_options["kb"]["recursive"] is True


def test_config_scope_path_resolves_homelab_policy_pack(repo_root: Path) -> None:
    from unified_context_core.cli import _policy_for_scope
    from unified_context_core.config import load_config

    loaded = load_config(
        repo_root / "examples" / "homelab" / "config.homelab-v1.json"
    )
    scope = loaded.config.policy_scopes["default"]
    assert scope.path is not None
    policy = _policy_for_scope(scope)
    assert isinstance(policy, DataPolicyPack)
    assert policy.policy_id == "homelab-v1"
    assert policy.lexical_profile().text_search_config == "english"
    assert loaded.config.reduction.enabled is False
    assert loaded.config.sessions.enabled is False
    assert loaded.config.restore_receipt_selection == "latest_valid"
    assert loaded.config.restore_receipts_dir is not None
    assert loaded.config.restore_receipts_dir.name == "restore-receipts"
    assert loaded.config.policy_scopes["default"].authority_enabled is True


def test_homelab_example_receipt_dir_and_key_docs_are_consistent(
    repo_root: Path, tmp_path: Path
) -> None:
    from unified_context_core.config import load_config

    example_path = repo_root / "examples" / "homelab" / "config.homelab-v1.json"
    raw = json.loads(example_path.read_text())
    assert raw["restore_receipt_selection"] == "latest_valid"
    assert raw["restore_receipts_dir"]
    # A placeholder path need not exist, but once the operator creates the
    # private directory the shipped config loads and reaches the receipt gate.
    receipts = tmp_path / "restore-receipts"
    receipts.mkdir(mode=0o700)
    receipts.chmod(0o700)
    copied = copy.deepcopy(raw)
    copied["index"]["path"] = str(tmp_path / "index" / "context_index.db")
    copied["restore_receipts_dir"] = str(receipts)
    copied["policy_scopes"]["default"]["path"] = str(
        repo_root / "examples" / "homelab" / "policy" / "homelab-v1.json"
    )
    copied["sources"][0]["root"] = str(
        repo_root / "conformance" / "fixtures" / "kb"
    )
    config_path = tmp_path / "config.homelab-v1.json"
    config_path.write_text(json.dumps(copied))
    loaded = load_config(config_path)
    assert loaded.config.restore_receipt_selection == "latest_valid"
    assert loaded.config.restore_receipts_dir == receipts.resolve()
    docs = (repo_root / "docs" / "OPERATIONS.md").read_text()
    example_docs = (repo_root / "examples" / "homelab" / "README.md").read_text()
    for text in (docs, example_docs):
        assert "restore_receipts_dir" in text
        assert "restore_receipt_key_file" in text
        assert "0600" in text
    assert "HMAC" in docs
    assert "required for adversarial-write protection" in docs
    assert "ssh -N -L 127.0.0.1:8788:127.0.0.1:8788" in docs
    assert "ssh -N -R 127.0.0.1:8788:127.0.0.1:8788 REDACTED" in docs
    assert (
        "ssh -N -R 127.0.0.1:8788:127.0.0.1:8788 <index-host>" not in docs
    )


def test_policy_pack_schema_rejects_missing_required_and_invalid_nested(
    repo_root: Path,
) -> None:
    raw = json.loads(_pack_path(repo_root).read_text())
    mutations = []
    missing_text_config = copy.deepcopy(raw)
    del missing_text_config["lexical"]["text_search_config"]
    mutations.append(missing_text_config)
    missing_redaction_mode = copy.deepcopy(raw)
    del missing_redaction_mode["redaction"]["mode"]
    mutations.append(missing_redaction_mode)
    missing_presentation = copy.deepcopy(raw)
    del missing_presentation["presentation"]
    mutations.append(missing_presentation)
    missing_tier_session = copy.deepcopy(raw)
    del missing_tier_session["authority_tiers"][0]["session"]
    mutations.append(missing_tier_session)
    invalid_connector = copy.deepcopy(raw)
    invalid_connector["connector_options"]["kb"]["recursive"] = {"nested": True}
    mutations.append(invalid_connector)
    invalid_connector_key = copy.deepcopy(raw)
    invalid_connector_key["connector_options"]["bad key!"] = {"x": True}
    mutations.append(invalid_connector_key)
    invalid_sensitivity = copy.deepcopy(raw)
    invalid_sensitivity["sensitivity"] = 7
    mutations.append(invalid_sensitivity)
    invalid_description = copy.deepcopy(raw)
    invalid_description["description"] = 7
    mutations.append(invalid_description)
    for mutated in mutations:
        with pytest.raises(CoreError) as excinfo:
            load_policy_pack(mutated)
        assert excinfo.value.reason == "POLICY_PACK_INVALID"


def test_authority_policy_applies_pack_weights_and_session_demotion_in_search(
    repo_root: Path, tmp_path: Path
) -> None:
    from unified_context_core.api import ContextService
    from unified_context_core.models import Document
    from unified_context_core.identity import document_uri
    from unified_context_core.retrieval.pipeline import InMemoryRepository

    pack = load_policy_pack(_pack_path(repo_root))
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "decisions.md").write_text("# Decisions\n\nThe decision record.\n")
    (corpus / "notes.md").write_text("# Notes\n\nThe decision note.\n")
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "config_version": "1.0.0",
                "silo": "homelab",
                "index": {"path": str(tmp_path / "index" / "context_index.db")},
                "sources": [
                    {"id": "kb-main", "kind": "kb", "root": str(corpus)}
                ],
                "policy_scopes": {
                    "default": {
                        "builtin": None,
                        "path": str(_pack_path(repo_root)),
                        "fail_closed": True,
                        "authority_enabled": True,
                    }
                },
                "default_policy_ref": "default",
            }
        )
    )
    service = ContextService.from_config(config_path)

    def _doc(source_kind: str, source_instance: str, native_id: str, display_path: str, body: str) -> Document:
        return Document(
            schema_version="1.0.0",
            uri=document_uri("homelab", source_kind, source_instance, native_id),
            silo="homelab",
            source_kind=source_kind,
            source_instance=source_instance,
            native_id=native_id,
            title=native_id,
            body=body,
            temporal="living",
            status="active",
            updated_at=None,
            observed_at="2026-01-02T00:00:00+00:00",
            display_path=display_path,
            content_sha256=__import__("hashlib").sha256(body.encode()).hexdigest(),
        )

    decisions = _doc("kb", "kb-main", "decisions.md", "decisions.md", "decision record")
    notes = _doc("kb", "kb-main", "notes.md", "notes.md", "decision note")
    session = _doc("session", "session-main", "session-1", "sessions/session-1", "decision session history")
    repository = InMemoryRepository((decisions, notes, session), pack)
    response = service.search("decision", 10, reader=repository, policy=pack)
    by_uri = {result.uri: result for result in response.results}
    decision_hit = next(r for r in response.results if r.document.native_id == "decisions.md")
    notes_hit = next(r for r in response.results if r.document.native_id == "notes.md")
    session_hit = next(r for r in response.results if r.document.native_id == "session-1")
    assert decision_hit.authority_weight == pytest.approx(1.4)
    assert notes_hit.authority_weight == pytest.approx(1.05)
    assert session_hit.authority_weight == pytest.approx(0.5)
    assert decision_hit.score > notes_hit.score
