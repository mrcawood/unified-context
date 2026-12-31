"""Opt-in reduced conversation-archive source tests.

Covers the ``reduction_policy`` source option for ``kind: session`` archive
sources: exact parity with archive projection filtering, unchanged
default behavior when the option is absent, fail-closed policy loading, and
normal ``ops index`` build output through a config-relative option path.
All fixtures are synthetic and temporary.
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil

import pytest

from unified_context_core.connectors.registry import collect_source
from unified_context_core.conformance.runner import load_profile
from unified_context_core.errors import CoreError
from unified_context_core.models import LimitsConfig, SourceConfig
from unified_context_core.ops.archive_projection import build_archive_projection
from unified_context_core.ops.index_cycle import run_index_cycle
from unified_context_core.storage.sqlite import SQLiteIndexReader

from tests.session_support import (
    synthetic_conversations,
    write_archive,
    write_config,
    write_citation_record,
    write_signing_key,
)

REDUCTION = "examples/reduction/chatgpt-default-v1.json"
ELIGIBLE = {"conv-eligible-001", "conv-eligible-002"}
EXCLUDED = "conv-excluded-003"


def _archive(tmp_path: Path, *, shard_count: int = 2) -> Path:
    archive = tmp_path / "archive"
    write_archive(
        archive,
        records=synthetic_conversations(include_excluded=True),
        shard_count=shard_count,
    )
    return archive


def _collect(
    archive: Path,
    *,
    options: dict[str, object] | None = None,
):
    source = SourceConfig(
        id="archive-main",
        kind="session",
        root=archive,
        options=options or {},
    )
    return collect_source(
        source,
        silo="silo-a",
        policy=load_profile("generic-v1").policy,
        limits=LimitsConfig(),
    )


def _turn_signature(turn) -> tuple:
    return (
        turn.uri,
        turn.session_uri,
        turn.session_id,
        turn.turn_id,
        turn.turn_index,
        turn.timestamp,
        turn.title,
        turn.prompt,
        turn.summary,
        tuple(turn.files),
        tuple(turn.artifacts),
        turn.content_sha256,
        tuple((item.kind, item.value) for item in turn.identifiers),
    )


def test_reduced_connector_matches_archive_projection_filtering(
    repo_root: Path, tmp_path: Path
) -> None:
    archive = _archive(tmp_path)
    reduction = repo_root / REDUCTION
    config = write_config(
        tmp_path,
        sources=[
            {"id": "archive-main", "kind": "session", "root": str(archive)}
        ],
        sessions={
            "enabled": False,
            "tombstones_path": str(tmp_path / "session" / "tombstones.json"),
        },
    )
    citation_record = write_citation_record(tmp_path / "citation_record.json")
    key = write_signing_key(tmp_path / "keys")
    work = tmp_path / "projection-work"
    report = build_archive_projection(
        config,
        archive_root=archive,
        reduction_policy_path=reduction,
        citation_record_path=citation_record,
        work_dir=work,
        build_id="projection-one",
        authorize_reduction=True,
        built_at="2026-01-02T00:00:00+00:00",
        synthetic_only=True,
        key_file=key,
    )
    assert report["projection"]["conversations_included"] == 2
    assert report["projection"]["conversations_excluded"] == 1
    assert report["projection"]["turns_indexed"] == 4

    reader = SQLiteIndexReader(
        work / "generations" / "projection-one" / "context_index.db",
        policy=None,
    )
    try:
        projected_turns = sorted(
            reader.all_turns(), key=lambda turn: (turn.session_id, turn.turn_index)
        )
        projected_sessions = {
            state.session_id for state in reader.session_source_states()
        }
    finally:
        reader.close()
    assert projected_sessions == ELIGIBLE
    assert len(projected_turns) == 4

    batch = _collect(archive, options={"reduction_policy": str(reduction)})
    assert {turn.session_id for turn in batch.turns} == ELIGIBLE
    assert EXCLUDED not in {state.session_id for state in batch.session_states}
    assert {state.session_id for state in batch.session_states} == projected_sessions
    assert len(batch.turns) == len(projected_turns) == 4
    assert batch.session_conflicts == ()
    assert [
        _turn_signature(turn)
        for turn in sorted(
            batch.turns, key=lambda turn: (turn.session_id, turn.turn_index)
        )
    ] == [_turn_signature(turn) for turn in projected_turns]
    assert batch.stats["conversations"] == 2
    assert batch.stats["turns"] == 4
    assert batch.stats["reduction_excluded_conversations"] == 1
    assert batch.stats["reduction_enforced"] == 1
    assert len(batch.stats["reduction_policy_fingerprint"]) == 64
    assert batch.state.record_count == 4
    assert batch.counters.scanned == 3
    assert batch.counters.indexed == 4
    assert batch.counters.skipped == 1
    assert batch.state.counters == batch.counters
    assert len(batch.state.checkpoint_fingerprint) == 64


def test_no_reduction_option_behavior_is_unchanged(tmp_path: Path) -> None:
    archive = _archive(tmp_path)
    plain = _collect(archive)
    assert {state.session_id for state in plain.session_states} == {
        "conv-eligible-001",
        "conv-eligible-002",
        EXCLUDED,
    }
    assert len(plain.turns) == 6
    assert plain.stats["conversations"] == 3
    assert plain.stats["turns"] == 6
    assert "reduction_excluded_conversations" not in plain.stats
    assert "reduction_enforced" not in plain.stats
    assert "reduction_policy_fingerprint" not in plain.stats
    assert plain.state.record_count == 6
    assert plain.counters.scanned == 3
    assert plain.counters.indexed == 6
    assert plain.counters.skipped == 0


def test_reduction_policy_option_fails_closed(tmp_path: Path) -> None:
    archive = _archive(tmp_path)
    missing = tmp_path / "missing-policy.json"
    with pytest.raises(CoreError) as excinfo:
        _collect(archive, options={"reduction_policy": str(missing)})
    assert excinfo.value.reason == "REDUCTION_POLICY_UNAVAILABLE"
    assert (
        excinfo.value.to_dict()["error"]["details"]["field"]
        == "source.options.reduction_policy"
    )

    invalid_json = tmp_path / "invalid.json"
    invalid_json.write_text("{not-json", encoding="utf-8")
    with pytest.raises(CoreError) as excinfo:
        _collect(archive, options={"reduction_policy": str(invalid_json)})
    assert excinfo.value.reason == "REDUCTION_POLICY_INVALID"

    wrong_kind = json.loads((Path(__file__).resolve().parents[2] / REDUCTION).read_text())
    wrong_kind["kind"] = "not-reduction-rules"
    wrong_kind_path = tmp_path / "wrong-kind.json"
    wrong_kind_path.write_text(json.dumps(wrong_kind), encoding="utf-8")
    with pytest.raises(CoreError) as excinfo:
        _collect(archive, options={"reduction_policy": str(wrong_kind_path)})
    assert excinfo.value.reason == "REDUCTION_POLICY_INVALID"

    for bad_value in ("", "   ", 123):
        with pytest.raises(CoreError) as excinfo:
            _collect(archive, options={"reduction_policy": bad_value})
        assert excinfo.value.reason == "REDUCTION_POLICY_INVALID"


def test_normal_index_build_applies_config_relative_reduction_option(
    repo_root: Path, tmp_path: Path
) -> None:
    _archive(tmp_path)
    reduction_dir = tmp_path / "reduction"
    reduction_dir.mkdir()
    shutil.copyfile(
        repo_root / REDUCTION, reduction_dir / "chatgpt-default-v1.json"
    )
    config = write_config(
        tmp_path,
        sources=[
            {
                "id": "archive-main",
                "kind": "session",
                "root": "../archive",
                "options": {
                    "reduction_policy": "../reduction/chatgpt-default-v1.json"
                },
            }
        ],
        sessions={
            "enabled": False,
            "tombstones_path": "../session/tombstones.json",
        },
    )
    report = run_index_cycle(
        config_path=config,
        work_dir=tmp_path / "work",
        activate=False,
    )
    assert report["status"] == "BUILD_ONLY", report
    build_id = report["build_id"]
    reader = SQLiteIndexReader(
        tmp_path / "work" / "generations" / build_id / "context_index.db",
        policy=None,
    )
    try:
        turns = reader.all_turns()
        sessions = {state.session_id for state in reader.session_source_states()}
    finally:
        reader.close()
    assert sessions == ELIGIBLE
    assert len(turns) == 4
    assert {turn.session_id for turn in turns} == ELIGIBLE
