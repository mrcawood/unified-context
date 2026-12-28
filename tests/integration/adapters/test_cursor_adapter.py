"""Synthetic tests for the first-party Cursor agent-transcript adapter."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.integration.adapters.cursor_fixtures import (
    record,
    snapshot_tree,
    synthetic_token,
    text_block,
    tool_block,
    write_lines,
    write_records,
    write_session,
)
from unified_context_core.connectors.registry import collect_source
from unified_context_core.conformance.runner import FixedClock, load_profile
from unified_context_core.errors import CoreError
from unified_context_core.models import LimitsConfig, SourceConfig
from unified_context_core.screening import (
    SCREENING_REASON_ACK_INVALID,
    SCREENING_REASON_ACK_REQUIRED,
    SCREENING_REASON_PRESET_INVALID,
)
from unified_context_core.sessions.tombstones import TombstoneStore


def _policy():
    return load_profile("generic-v1").policy


def _collect(
    root: Path,
    *,
    options: dict[str, object] | None = None,
    limits: LimitsConfig | None = None,
    tombstones: object = None,
    cancellation: object = None,
    source_id: str = "cursor-main",
):
    source = SourceConfig(
        id=source_id,
        kind="session",
        connector="firstparty.cursor",
        root=root,
        options=options or {},
    )
    return collect_source(
        source,
        silo="silo-a",
        policy=_policy(),
        limits=limits or LimitsConfig(),
        clock=FixedClock(),
        cancellation=cancellation,
        tombstones=tombstones,
    )


def _serialized(items: list[object]) -> str:
    return json.dumps(
        [item.to_dict() if hasattr(item, "to_dict") else item for item in items],
        sort_keys=True,
    )


def test_cursor_parses_main_transcript_with_ordering_identity_and_stats(
    tmp_path: Path,
) -> None:
    root = tmp_path / "cursor"
    write_session(
        root,
        "project-beta",
        "session-z",
        [
            record(
                "user",
                [text_block("Beta prompt")],
                timestamp="2026-01-06T09:00:00+00:00",
            ),
            record("assistant", [text_block("Beta answer")]),
        ],
    )
    write_session(
        root,
        "project-alpha",
        "session-b",
        [
            record("user", [text_block("B prompt")]),
            record("assistant", [tool_block()]),
            record("system", [text_block("System note")]),
            record(
                "assistant",
                [text_block("Part one"), text_block("Part two")],
            ),
        ],
    )
    write_session(
        root,
        "project-alpha",
        "session-a",
        [
            record("user", [text_block("A prompt")]),
            {
                "role": "assistant",
                "message": {"content": "String content variant"},
                "uuid": "synthetic-record-id",
                "extra": {"ignored": True},
            },
        ],
    )

    batch = _collect(root)
    assert batch.documents == ()
    assert [state.session_id for state in batch.session_states] == [
        "session-a",
        "session-b",
        "session-z",
    ]
    assert [(turn.session_id, turn.turn_index) for turn in batch.turns] == [
        ("session-a", 0),
        ("session-a", 1),
        ("session-b", 0),
        ("session-b", 2),
        ("session-b", 3),
        ("session-z", 0),
        ("session-z", 1),
    ]
    by_key = {(turn.session_id, turn.turn_index): turn for turn in batch.turns}
    assert by_key[("session-a", 0)].prompt == "A prompt"
    assert by_key[("session-a", 0)].summary == ""
    assert by_key[("session-a", 1)].prompt == ""
    assert by_key[("session-a", 1)].summary == "String content variant"
    assert by_key[("session-b", 2)].low_value is True
    assert by_key[("session-b", 2)].summary == "System note"
    assert by_key[("session-b", 3)].summary == "Part one\n\nPart two"
    assert by_key[("session-z", 0)].timestamp == "2026-01-06T09:00:00+00:00"
    assert by_key[("session-a", 0)].timestamp is None
    assert by_key[("session-a", 0)].uri == "ucturn:v1:silo-a:session-a:0"
    assert (
        by_key[("session-a", 0)].session_uri == "ucsession:v1:silo-a:session-a"
    )
    assert by_key[("session-a", 0)].title == "project-alpha / session-a"
    identifiers = {
        item.kind: item.value for item in by_key[("session-a", 0)].identifiers
    }
    assert identifiers == {
        "cursor_session": "session-a",
        "cursor_project": "project-alpha",
        "cursor_transcript": (
            "project-alpha/agent-transcripts/session-a/session-a.jsonl"
        ),
        "cursor_record_index": "0",
    }

    stats = batch.stats
    assert stats["transcripts_scanned"] == 3
    assert stats["sessions"] == 3
    assert stats["turns"] == 7
    assert stats["skipped_blocks"] == 1
    assert stats["skipped_records"] == 1
    assert stats["network_attempts"] == 0
    assert stats["screening_preset"] == "balanced"
    assert batch.counters.scanned == 3
    assert batch.counters.indexed == 7
    assert batch.counters.skipped == 1
    assert "CURSOR_NON_TEXT_BLOCKS_SKIPPED" in batch.warnings
    assert "CURSOR_EMPTY_TEXT_RECORDS_SKIPPED" in batch.warnings
    assert batch.state.connector == "firstparty.cursor"
    assert batch.state.connector_version == "1.0.0"
    assert batch.state.status == "OK"
    assert batch.state.record_count == 7
    assert batch.state.dirty is False
    assert batch.completeness.complete is True
    assert batch.completeness.coverage == "full"
    assert batch.state.completed_at == "2026-01-02T00:00:00+00:00"

    for state in batch.session_states:
        session_turns = [
            turn for turn in batch.turns if turn.session_id == state.session_id
        ]
        assert state.turn_count == len(session_turns)
        assert state.content_sha256 == session_turns[0].content_sha256
        assert all(
            turn.content_sha256 == state.content_sha256
            for turn in session_turns
        )
        assert state.source_instance == "cursor-main"
        assert state.producer_id == "cursor-main"
        assert state.complete is True
        assert len(state.source_revision) == 64
        assert state.observed_at == "2026-01-02T00:00:00+00:00"

    again = _collect(root)
    assert again.to_dict() == batch.to_dict()


def test_cursor_subagents_excluded_by_default_and_included_as_sessions(
    tmp_path: Path,
) -> None:
    root = tmp_path / "cursor"
    session_dir = write_session(
        root,
        "project-alpha",
        "session-001",
        [record("user", [text_block("Main prompt")])],
        subagents={
            "sub-001.jsonl": [
                record("user", [text_block("Sub prompt")]),
                record("assistant", [text_block("Sub answer")]),
            ],
            "nested/deep.jsonl": [
                record("user", [text_block("Deep prompt")]),
            ],
        },
        compaction={
            "compaction-001.md": "# Synthetic compaction\n\nMust not be read."
        },
    )
    (session_dir / "subagents" / "notes.txt").write_text(
        "Synthetic non-transcript note.\n", encoding="utf-8"
    )

    default_batch = _collect(root)
    assert default_batch.stats["transcripts_scanned"] == 1
    assert default_batch.stats["subagents_included"] == 0
    assert default_batch.stats["subagents_excluded"] == 2
    assert default_batch.stats["compaction_artifacts_excluded"] == 1
    assert [state.session_id for state in default_batch.session_states] == [
        "session-001"
    ]
    assert "CURSOR_SUBAGENT_TRACES_EXCLUDED" in default_batch.warnings
    assert "CURSOR_COMPACTION_ARTIFACTS_EXCLUDED" in default_batch.warnings
    rendered = _serialized(list(default_batch.turns))
    assert "Sub prompt" not in rendered
    assert "Deep prompt" not in rendered

    included = _collect(root, options={"include_subagents": True})
    assert included.stats["transcripts_scanned"] == 3
    assert included.stats["subagents_included"] == 2
    assert included.stats["subagents_excluded"] == 0
    assert included.stats["compaction_artifacts_excluded"] == 1
    assert included.stats["turns"] == 4
    assert [state.session_id for state in included.session_states] == [
        "session-001",
        "session-001/subagents/nested/deep",
        "session-001/subagents/sub-001",
    ]
    assert "CURSOR_SUBAGENT_TRACES_EXCLUDED" not in included.warnings
    assert "CURSOR_COMPACTION_ARTIFACTS_EXCLUDED" in included.warnings
    rendered = _serialized(list(included.turns))
    assert "Sub prompt" in rendered
    assert "Deep prompt" in rendered
    assert "Must not be read" not in rendered


def test_cursor_tombstoned_session_is_skipped_before_payload_validation(
    tmp_path: Path,
) -> None:
    root = tmp_path / "cursor"
    write_session(
        root,
        "project-alpha",
        "session-tombstoned",
        main_lines=["{not valid json SYNTHETIC_TOMBSTONE_MARKER"],
    )
    write_session(
        root,
        "project-alpha",
        "session-clean",
        [record("user", [text_block("Synthetic clean prompt")])],
    )
    tombstones = TombstoneStore(tmp_path / "tombstones.json")
    tombstones.add("silo-a", "session-tombstoned", reason="synthetic-tombstone")
    batch = _collect(root, tombstones=tombstones)
    assert [state.session_id for state in batch.session_states] == [
        "session-clean"
    ]
    assert batch.stats["tombstoned_sessions"] == 1
    assert batch.stats["transcripts_scanned"] == 2
    assert batch.counters.skipped == 1
    assert "TOMBSTONED_SESSION_SKIPPED" in batch.warnings
    assert "SYNTHETIC_TOMBSTONE_MARKER" not in _serialized(
        list(batch.turns)
    )


@pytest.mark.parametrize(
    "main_lines",
    [
        ['{"role": "user", "message": {"content": [{"type": "text", "text": "SYNTHETIC_MARKER"]}}'],
        ["[1, 2, 3]"],
        ['"SYNTHETIC_MARKER"'],
    ],
)
def test_cursor_malformed_lines_fail_closed_content_safe(
    tmp_path: Path, main_lines: list[str]
) -> None:
    root = tmp_path / "cursor"
    write_session(
        root, "project-alpha", "session-bad", main_lines=main_lines
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "CURSOR_RECORD_INVALID"
    payload = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert "SYNTHETIC_MARKER" not in str(excinfo.value)
    assert "SYNTHETIC_MARKER" not in payload
    assert excinfo.value.to_dict()["error"]["code"] == "POLICY_VIOLATION"


@pytest.mark.parametrize(
    "bad_record",
    [
        {"message": {"content": [text_block("SYNTHETIC_MARKER")]}},
        {"role": 7, "message": {"content": [text_block("SYNTHETIC_MARKER")]}},
        {"role": "", "message": {"content": [text_block("SYNTHETIC_MARKER")]}},
        {"role": "user"},
        {"role": "user", "message": "SYNTHETIC_MARKER"},
        {"role": "user", "message": {"content": 5}},
        {"role": "user", "message": {"content": None}},
        {"role": "user", "message": {"content": ["SYNTHETIC_MARKER"]}},
        {
            "role": "user",
            "message": {"content": [{"text": "SYNTHETIC_MARKER"}]},
        },
        {
            "role": "user",
            "message": {"content": [{"type": 5, "text": "SYNTHETIC_MARKER"}]},
        },
        {
            "role": "user",
            "message": {"content": [{"type": "", "text": "SYNTHETIC_MARKER"}]},
        },
        {
            "role": "user",
            "message": {"content": [{"type": "text", "text": 123}]},
        },
        {
            "role": "user",
            "message": {"content": [{"type": "text", "text": "SYNTHETIC_MARKER"}]},
            "timestamp": "not-a-timestamp",
        },
        {
            "role": "user",
            "message": {"content": [{"type": "text", "text": "SYNTHETIC_MARKER"}]},
            "timestamp": "2026-01-05T10:00:00",
        },
    ],
)
def test_cursor_unsupported_record_shapes_fail_closed_content_safe(
    tmp_path: Path, bad_record: dict[str, object]
) -> None:
    root = tmp_path / "cursor"
    write_session(root, "project-alpha", "session-bad", [bad_record])
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "CURSOR_RECORD_INVALID"
    payload = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert "SYNTHETIC_MARKER" not in str(excinfo.value)
    assert "SYNTHETIC_MARKER" not in payload
    assert excinfo.value.to_dict()["error"]["message"] == (
        excinfo.value.payload.message
    )


def test_cursor_invalid_utf8_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "cursor"
    session_dir = root / "project-alpha" / "agent-transcripts" / "session-bin"
    session_dir.mkdir(parents=True)
    (session_dir / "session-bin.jsonl").write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "CURSOR_RECORD_INVALID"


def test_cursor_layout_and_option_errors_fail_closed(tmp_path: Path) -> None:
    missing_main = tmp_path / "missing-main"
    (
        missing_main / "project-alpha" / "agent-transcripts" / "session-x"
    ).mkdir(parents=True)
    with pytest.raises(CoreError) as excinfo:
        _collect(missing_main)
    assert excinfo.value.reason == "CURSOR_LAYOUT_INVALID"

    loose_file = tmp_path / "loose-file"
    transcripts = loose_file / "project-alpha" / "agent-transcripts"
    transcripts.mkdir(parents=True)
    (transcripts / "session.yaml").write_text(
        "synthetic: true\n", encoding="utf-8"
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(loose_file)
    assert excinfo.value.reason == "CURSOR_LAYOUT_INVALID"

    duplicate = tmp_path / "duplicate"
    write_session(
        duplicate,
        "project-alpha",
        "session-001",
        [record("user", [text_block("First prompt")])],
    )
    write_session(
        duplicate,
        "project-beta",
        "session-001",
        [record("user", [text_block("Second prompt")])],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(duplicate)
    assert excinfo.value.reason == "CURSOR_SESSION_DUPLICATE"

    valid = tmp_path / "valid"
    write_session(
        valid,
        "project-alpha",
        "session-001",
        [record("user", [text_block("Synthetic prompt")])],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(valid, options={"mode": "DELTA"})
    assert excinfo.value.reason == "SOURCE_MODE_UNSUPPORTED"
    with pytest.raises(CoreError) as excinfo:
        _collect(valid, options={"mode": "sideways"})
    assert excinfo.value.reason == "SOURCE_MODE_INVALID"
    with pytest.raises(CoreError) as excinfo:
        _collect(valid, options={"include_subagents": "yes"})
    assert excinfo.value.reason == "SOURCE_OPTION_INVALID"
    with pytest.raises(CoreError) as excinfo:
        _collect(tmp_path / "missing-root")
    assert excinfo.value.reason == "SOURCE_UNAVAILABLE"
    assert excinfo.value.code == "SOURCE_UNAVAILABLE"

    root_file = tmp_path / "root-file"
    root_file.write_text("synthetic\n", encoding="utf-8")
    with pytest.raises(CoreError) as excinfo:
        _collect(root_file)
    assert excinfo.value.reason == "SOURCE_UNAVAILABLE"


def test_cursor_limits_fail_closed(tmp_path: Path) -> None:
    root = tmp_path / "cursor"
    write_session(
        root,
        "project-alpha",
        "session-001",
        [
            record("user", [text_block("Prompt one")]),
            record("assistant", [text_block("Answer one")]),
            record("user", [text_block("Prompt two")]),
        ],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(root, limits=LimitsConfig(max_snapshot_records=2))
    assert excinfo.value.reason == "DOCUMENT_LIMIT"

    second = tmp_path / "cursor-two"
    write_session(
        second,
        "project-alpha",
        "session-001",
        [record("user", [text_block("Prompt one")])],
    )
    write_session(
        second,
        "project-alpha",
        "session-002",
        [record("user", [text_block("Prompt two")])],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(second, limits=LimitsConfig(max_documents_per_source=1))
    assert excinfo.value.reason == "DOCUMENT_LIMIT"

    with pytest.raises(CoreError) as excinfo:
        _collect(root, limits=LimitsConfig(max_file_bytes=16))
    assert excinfo.value.reason == "FILE_TOO_LARGE"


def test_cursor_screening_presets_use_shared_engine(tmp_path: Path) -> None:
    token = synthetic_token()
    root = tmp_path / "cursor"
    write_session(
        root,
        "project-alpha",
        "session-clean",
        [
            record("user", [text_block("Synthetic clean prompt.")]),
            record("assistant", [text_block("Synthetic clean answer.")]),
        ],
    )
    write_session(
        root,
        "project-alpha",
        "session-secret",
        [
            record("user", [text_block(f"Prompt exposing {token} value.")]),
            record("assistant", [text_block(f"Answer exposing {token} value.")]),
        ],
    )

    balanced = _collect(root)
    assert balanced.stats["screening_preset"] == "balanced"
    assert balanced.stats["screening_excluded_sessions"] == 0
    assert len(balanced.session_states) == 2
    rendered = _serialized(list(balanced.turns))
    assert token not in rendered
    assert "[REDACTED_TOKEN]" in rendered

    strict = _collect(root, options={"screening_preset": "strict"})
    assert strict.stats["screening_preset"] == "strict"
    assert strict.stats["screening_excluded_sessions"] == 1
    assert [state.session_id for state in strict.session_states] == [
        "session-clean"
    ]
    assert {turn.session_id for turn in strict.turns} == {"session-clean"}
    assert token not in _serialized(list(strict.turns))
    assert strict.counters.skipped == 1

    permissive = _collect(
        root,
        options={
            "screening_preset": "permissive",
            "screening_permissive_acknowledged": True,
        },
    )
    assert permissive.stats["screening_preset"] == "permissive"
    assert permissive.stats["screening_excluded_sessions"] == 0
    assert len(permissive.session_states) == 2
    permissive_rendered = _serialized(list(permissive.turns))
    assert token in permissive_rendered
    assert "[REDACTED_TOKEN]" not in permissive_rendered


def test_cursor_screening_selection_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "cursor"
    write_session(
        root,
        "project-alpha",
        "session-001",
        [record("user", [text_block("Synthetic prompt")])],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(root, options={"screening_preset": "permissive"})
    assert excinfo.value.reason == SCREENING_REASON_ACK_REQUIRED
    with pytest.raises(CoreError) as excinfo:
        _collect(root, options={"screening_preset": "relaxed"})
    assert excinfo.value.reason == SCREENING_REASON_PRESET_INVALID
    with pytest.raises(CoreError) as excinfo:
        _collect(
            root,
            options={
                "screening_preset": "balanced",
                "screening_permissive_acknowledged": True,
            },
        )
    assert excinfo.value.reason == SCREENING_REASON_ACK_INVALID


def test_cursor_source_tree_is_not_mutated(tmp_path: Path) -> None:
    token = synthetic_token()
    root = tmp_path / "cursor"
    write_session(
        root,
        "project-alpha",
        "session-001",
        [
            record("user", [text_block(f"Synthetic prompt with {token}.")]),
            record("assistant", [tool_block()]),
        ],
        subagents={
            "sub-001.jsonl": [
                record("user", [text_block("Synthetic subagent prompt.")])
            ],
        },
        compaction={"compaction-001.md": "# Synthetic compaction\n"},
    )
    before = snapshot_tree(root)
    _collect(root)
    _collect(root, options={"include_subagents": True})
    _collect(root, options={"screening_preset": "strict"})
    _collect(
        root,
        options={
            "screening_preset": "permissive",
            "screening_permissive_acknowledged": True,
        },
    )
    after = snapshot_tree(root)
    assert after == before
    assert not (root / ".cache").exists()


def test_committed_synthetic_cursor_fixture_parses(repo_root: Path) -> None:
    root = repo_root / "conformance" / "fixtures" / "cursor"
    batch = _collect(root)
    assert batch.stats["transcripts_scanned"] == 1
    assert batch.stats["sessions"] == 1
    assert batch.stats["turns"] == 2
    assert batch.stats["skipped_blocks"] == 1
    assert batch.stats["subagents_excluded"] == 1
    assert batch.stats["compaction_artifacts_excluded"] == 1
    assert [state.session_id for state in batch.session_states] == ["session-001"]
    included = _collect(root, options={"include_subagents": True})
    assert included.stats["sessions"] == 2
    assert included.stats["turns"] == 4


def test_cursor_parent_tombstone_cascades_to_subagent_sessions(
    tmp_path: Path,
) -> None:
    marker = "SYNTHETIC_SUBAGENT_SECRET_MARKER"
    root = tmp_path / "cursor"
    write_session(
        root,
        "project-alpha",
        "session-001",
        [record("user", [text_block("Synthetic main prompt")])],
        subagents={
            "sub-001.jsonl": [
                record("user", [text_block(f"Synthetic {marker} prompt")])
            ]
        },
    )
    parent_tombstones = TombstoneStore(tmp_path / "parent-tombstones.json")
    parent_tombstones.add("silo-a", "session-001", reason="synthetic-tombstone")
    batch = _collect(
        root,
        options={"include_subagents": True},
        tombstones=parent_tombstones,
    )
    assert batch.session_states == ()
    assert batch.turns == ()
    assert batch.stats["transcripts_scanned"] == 2
    assert batch.stats["tombstoned_sessions"] == 2
    assert batch.counters.skipped == 2
    assert "TOMBSTONED_SESSION_SKIPPED" in batch.warnings
    assert marker not in _serialized(list(batch.turns))

    subagent_tombstones = TombstoneStore(tmp_path / "subagent-tombstones.json")
    subagent_tombstones.add(
        "silo-a",
        "session-001/subagents/sub-001",
        reason="synthetic-tombstone",
    )
    explicit = _collect(
        root,
        options={"include_subagents": True},
        tombstones=subagent_tombstones,
    )
    assert [state.session_id for state in explicit.session_states] == [
        "session-001"
    ]
    assert explicit.stats["tombstoned_sessions"] == 1
    assert "TOMBSTONED_SESSION_SKIPPED" in explicit.warnings
    assert marker not in _serialized(list(explicit.turns))


def test_cursor_unknown_block_types_are_ignored_and_counted(
    tmp_path: Path,
) -> None:
    root = tmp_path / "cursor"
    write_session(
        root,
        "project-alpha",
        "session-001",
        [
            {
                "role": "assistant",
                "message": {
                    "content": [
                        text_block("Visible text"),
                        {"type": "future_block", "text": "IGNORED_MARKER"},
                        {"type": "TEXT", "text": "UPPER_MARKER"},
                    ]
                },
            }
        ],
    )
    batch = _collect(root)
    assert batch.stats["skipped_blocks"] == 2
    assert batch.stats["turns"] == 1
    assert batch.turns[0].summary == "Visible text"
    rendered = _serialized(list(batch.turns))
    assert "IGNORED_MARKER" not in rendered
    assert "UPPER_MARKER" not in rendered
    assert "CURSOR_NON_TEXT_BLOCKS_SKIPPED" in batch.warnings


def test_cursor_non_directory_agent_transcripts_fails_closed(
    tmp_path: Path,
) -> None:
    root = tmp_path / "cursor"
    transcripts = root / "project-alpha" / "agent-transcripts"
    transcripts.parent.mkdir(parents=True)
    transcripts.write_text("synthetic non-directory\n", encoding="utf-8")
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "CURSOR_LAYOUT_INVALID"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered


def test_cursor_hidden_subagent_entries_and_unexpected_session_entries(
    tmp_path: Path,
) -> None:
    root = tmp_path / "cursor"
    session_dir = write_session(
        root,
        "project-alpha",
        "session-001",
        [record("user", [text_block("Main prompt")])],
        subagents={
            ".hidden.jsonl": [
                record("user", [text_block("HIDDEN_SUBAGENT_MARKER")])
            ],
            "visible.jsonl": [
                record("user", [text_block("Visible subagent prompt")])
            ],
        },
    )
    hidden_dir = session_dir / "subagents" / ".hidden-dir"
    hidden_dir.mkdir(parents=True)
    write_records(
        hidden_dir / "nested.jsonl",
        [record("user", [text_block("HIDDEN_SUBAGENT_MARKER")])],
    )
    (session_dir / "extra.txt").write_text("SYNTHETIC_EXTRA_MARKER\n", encoding="utf-8")
    extra_dir = session_dir / "extra-dir"
    extra_dir.mkdir()
    write_records(
        extra_dir / "extra.jsonl",
        [record("user", [text_block("SYNTHETIC_EXTRA_MARKER")])],
    )

    default_batch = _collect(root)
    assert default_batch.stats["subagents_excluded"] == 1
    assert [state.session_id for state in default_batch.session_states] == [
        "session-001"
    ]

    included = _collect(root, options={"include_subagents": True})
    assert included.stats["subagents_included"] == 1
    assert included.stats["subagents_excluded"] == 0
    assert [state.session_id for state in included.session_states] == [
        "session-001",
        "session-001/subagents/visible",
    ]
    rendered = _serialized(list(included.turns))
    assert "Visible subagent prompt" in rendered
    assert "HIDDEN_SUBAGENT_MARKER" not in rendered
    assert "SYNTHETIC_EXTRA_MARKER" not in rendered


def test_cursor_jsonl_splits_on_lf_only_preserving_unicode_separators(
    tmp_path: Path,
) -> None:
    root = tmp_path / "cursor"
    text = "Before\u2028Middle\u2029Next\u0085End"
    line = json.dumps(
        record("user", [text_block(text)]), ensure_ascii=False
    )
    session_dir = root / "project-alpha" / "agent-transcripts" / "session-001"
    session_dir.mkdir(parents=True)
    (session_dir / "session-001.jsonl").write_text(
        line + "\r\n", encoding="utf-8"
    )
    batch = _collect(root)
    assert batch.stats["turns"] == 1
    assert batch.turns[0].prompt == text


def test_cursor_rejects_reduction_policy_option_content_safely(
    tmp_path: Path,
) -> None:
    root = tmp_path / "cursor"
    write_session(
        root,
        "project-alpha",
        "session-001",
        [record("user", [text_block("Synthetic prompt")])],
    )
    marker = "SYNTHETIC_POLICY_PATH_MARKER"
    policy = tmp_path / f"{marker}.json"
    policy.write_text("{}", encoding="utf-8")
    with pytest.raises(CoreError) as excinfo:
        _collect(root, options={"reduction_policy": str(policy)})
    assert excinfo.value.reason == "SOURCE_OPTION_UNSUPPORTED"
    assert excinfo.value.payload.details.field == "source.options.reduction_policy"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered
    assert marker not in rendered


class _Cancelled(RuntimeError):
    """Sentinel raised by the test cancellation token."""


class _RaisingCancellation:
    def __init__(self, fail_at: int) -> None:
        self.fail_at = fail_at
        self.calls = 0

    def check(self) -> None:
        self.calls += 1
        if self.calls >= self.fail_at:
            raise _Cancelled("synthetic cancellation")


def test_cursor_cancellation_is_checked_during_scan_and_parse(
    tmp_path: Path,
) -> None:
    root = tmp_path / "cursor"
    write_session(
        root,
        "project-alpha",
        "session-001",
        [
            record("user", [text_block("Prompt one")]),
            record("assistant", [text_block("Answer one")]),
            record("user", [text_block("Prompt two")]),
        ],
    )
    scan_token = _RaisingCancellation(fail_at=1)
    with pytest.raises(_Cancelled):
        _collect(root, cancellation=scan_token)
    assert scan_token.calls == 1

    parse_token = _RaisingCancellation(fail_at=6)
    with pytest.raises(_Cancelled):
        _collect(root, cancellation=parse_token)
    assert parse_token.calls == 6

    record_token = _RaisingCancellation(fail_at=10)
    with pytest.raises(_Cancelled):
        _collect(root, cancellation=record_token)
    assert record_token.calls == 10
