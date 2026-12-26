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
