"""Synthetic tests for the first-party Hermes session-export adapter."""

from __future__ import annotations

from contextlib import contextmanager, redirect_stdout
import io
import json
import os
from pathlib import Path

import pytest

from tests.integration.adapters.hermes_fixtures import (
    message,
    non_text_block,
    session,
    snapshot_tree,
    synthetic_token,
    text_block,
    write_export,
    write_export_lines,
)
from tests.session_support import write_config
from unified_context_adapters import HermesTranscriptAdapter
from unified_context_core.cli import main as cli_main
from unified_context_core.config import load_config
from unified_context_core.connectors.registry import (
    collect_source,
    default_connector_registry,
)
from unified_context_core.conformance.runner import FixedClock, load_profile
from unified_context_core.errors import ConfigError, CoreError
from unified_context_core.models import LimitsConfig, SourceConfig
from unified_context_core.ops.index_cycle import run_index_cycle
from unified_context_core.screening import (
    SCREENING_REASON_ACK_INVALID,
    SCREENING_REASON_ACK_REQUIRED,
    SCREENING_REASON_PRESET_INVALID,
)
from unified_context_core.sessions.tombstones import TombstoneStore
from unified_context_core.storage.sqlite import SQLiteIndexReader


def _policy():
    return load_profile("generic-v1").policy


def _collect(
    root: Path,
    *,
    options: dict[str, object] | None = None,
    limits: LimitsConfig | None = None,
    tombstones: object = None,
    cancellation: object = None,
    source_id: str = "hermes-main",
):
    source = SourceConfig(
        id=source_id,
        kind="session",
        connector="firstparty.hermes",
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


def test_hermes_parses_exports_with_ordering_identity_and_stats(
    tmp_path: Path,
) -> None:
    root = tmp_path / "hermes"
    write_export(
        root / "b-export.jsonl",
        [
            session(
                "session-z",
                [
                    message(
                        "user",
                        "Beta prompt",
                        timestamp="2026-01-06T09:00:00+00:00",
                    ),
                    message("assistant", "Beta answer"),
                ],
            )
        ],
    )
    write_export(
        root / "a-export.jsonl",
        [
            session(
                "session-a",
                [
                    message("user", "A prompt"),
                    message(
                        "assistant",
                        "String content variant",
                        extra={"ignored": True},
                    ),
                ],
                title="Synthetic Alpha",
                source="cli",
            ),
            session(
                "session-b",
                [
                    message("user", "B prompt"),
                    message("assistant", [non_text_block()]),
                    message("system", "System note"),
                    message(
                        "assistant",
                        [text_block("Part one"), text_block("Part two")],
                    ),
                    message(
                        "user",
                        "Inactive row",
                        active=False,
                        compacted=False,
                    ),
                    message("assistant", "Rewound row", active=False),
                    message("user", "Epoch prompt", timestamp=1767600000),
                ],
                extra={
                    "timings": {"elapsed": 1},
                    "model": "synthetic-model",
                    "ignored": "SYNTHETIC_IGNORED_SESSION_FIELD",
                },
            ),
        ],
    )
    # Dotfile entries are ignored consistently, even with invalid content.
    write_export_lines(root / ".hidden.jsonl", ["{not valid json SYNTHETIC_HIDDEN"])
    (root / ".hidden-dir").mkdir()
    # Non-export files are never opened or read.
    (root / "state.db").write_text(
        "SYNTHETIC_STATE_DB_MARKER\n", encoding="utf-8"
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
        ("session-b", 3),
        ("session-b", 6),
        ("session-z", 0),
        ("session-z", 1),
    ]
    by_key = {(turn.session_id, turn.turn_index): turn for turn in batch.turns}
    assert by_key[("session-a", 0)].prompt == "A prompt"
    assert by_key[("session-a", 0)].summary == ""
    assert by_key[("session-a", 1)].prompt == ""
    assert by_key[("session-a", 1)].summary == "String content variant"
    assert by_key[("session-a", 0)].title == "Synthetic Alpha"
    assert by_key[("session-a", 0)].low_value is False
    assert by_key[("session-b", 3)].summary == "Part one\n\nPart two"
    assert by_key[("session-b", 0)].title == "hermes / session-b"
    assert by_key[("session-z", 0)].title == "hermes / session-z"
    assert by_key[("session-z", 0)].timestamp == "2026-01-06T09:00:00+00:00"
    assert by_key[("session-b", 6)].timestamp == "2026-01-05T08:00:00+00:00"
    assert by_key[("session-a", 0)].timestamp is None
    assert by_key[("session-a", 0)].uri == "ucturn:v1:silo-a:session-a:0"
    assert (
        by_key[("session-a", 0)].session_uri == "ucsession:v1:silo-a:session-a"
    )
    assert by_key[("session-b", 0)].uri == "ucturn:v1:silo-a:session-b:0"
    assert by_key[("session-b", 3)].uri == "ucturn:v1:silo-a:session-b:3"

    identifiers = {
        item.kind: item.value for item in by_key[("session-a", 0)].identifiers
    }
    assert identifiers == {
        "hermes_session": "session-a",
        "hermes_export": "a-export.jsonl",
        "hermes_message_index": "0",
        "hermes_source": "cli",
    }
    session_b_identifiers = {
        item.kind: item.value for item in by_key[("session-b", 0)].identifiers
    }
    assert session_b_identifiers == {
        "hermes_session": "session-b",
        "hermes_export": "a-export.jsonl",
        "hermes_message_index": "0",
    }

    stats = batch.stats
    assert stats["exports_scanned"] == 2
    assert stats["sessions"] == 3
    assert stats["turns"] == 7
    assert stats["skipped_blocks"] == 1
    assert stats["skipped_records"] == 2
    assert stats["inactive_records_skipped"] == 2
    assert stats["tombstoned_sessions"] == 0
    assert stats["screening_excluded_sessions"] == 0
    assert stats["network_attempts"] == 0
    assert stats["required"] == 1
    assert stats["screening_preset"] == "balanced"
    assert batch.counters.scanned == 3
    assert batch.counters.indexed == 7
    assert batch.counters.skipped == 4
    assert batch.warnings == (
        "HERMES_NON_TEXT_BLOCKS_SKIPPED",
        "HERMES_EMPTY_RECORDS_SKIPPED",
        "HERMES_INACTIVE_RECORDS_SKIPPED",
    )
    assert batch.state.connector == "firstparty.hermes"
    assert batch.state.connector_version == "1.0.0"
    assert batch.state.status == "OK"
    assert batch.state.record_count == 7
    assert batch.state.dirty is False
    assert batch.mode == "FULL_SNAPSHOT"
    assert batch.completeness.complete is True
    assert batch.completeness.coverage == "full"
    assert batch.state.completed_at == "2026-01-02T00:00:00+00:00"
    assert batch.prune.status == "NOT_REQUESTED"
    assert len(batch.state.checkpoint_fingerprint) == 64

    revisions = {
        state.session_id: state.source_revision for state in batch.session_states
    }
    assert revisions["session-a"] == revisions["session-b"]
    assert revisions["session-a"] != revisions["session-z"]
    for state in batch.session_states:
        session_turns = [
            turn for turn in batch.turns if turn.session_id == state.session_id
        ]
        assert state.turn_count == len(session_turns)
        assert state.content_sha256 == session_turns[0].content_sha256
        assert all(
            turn.content_sha256 == state.content_sha256 for turn in session_turns
        )
        assert state.source_instance == "hermes-main"
        assert state.producer_id == "hermes-main"
        assert state.complete is True
        assert len(state.source_revision) == 64
        assert state.observed_at == "2026-01-02T00:00:00+00:00"

    rendered = json.dumps(batch.to_dict(), sort_keys=True)
    assert "SYNTHETIC_IGNORED" not in rendered
    assert "SYNTHETIC_HIDDEN" not in rendered
    assert str(root) not in rendered

    again = _collect(root)
    assert again.to_dict() == batch.to_dict()

    strict = _collect(root, options={"screening_preset": "strict"})
    assert strict.state.checkpoint_fingerprint != batch.state.checkpoint_fingerprint


def test_hermes_empty_root_and_empty_export_yield_complete_empty_batch(
    tmp_path: Path,
) -> None:
    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    batch = _collect(empty_root)
    assert batch.turns == ()
    assert batch.session_states == ()
    assert batch.warnings == ()
    assert batch.stats["exports_scanned"] == 0
    assert batch.stats["sessions"] == 0
    assert batch.stats["turns"] == 0
    assert batch.state.status == "OK"
    assert batch.state.record_count == 0
    assert batch.counters.scanned == 0
    assert batch.counters.indexed == 0
    assert batch.counters.skipped == 0
    assert batch.completeness.complete is True
    assert batch.completeness.coverage == "full"

    line_root = tmp_path / "empty-lines"
    write_export_lines(line_root / "empty.jsonl", ["", "   ", ""])
    line_batch = _collect(line_root)
    assert line_batch.stats["exports_scanned"] == 1
    assert line_batch.stats["sessions"] == 0
    assert line_batch.state.record_count == 0
    assert line_batch.completeness.complete is True


def test_hermes_jsonl_splits_on_lf_only_preserving_unicode_separators(
    tmp_path: Path,
) -> None:
    root = tmp_path / "hermes"
    text = "Before\u2028Middle\u2029Next\u0085End"
    line = json.dumps(
        session("session-001", [message("user", text)]),
        ensure_ascii=False,
    )
    path = root / "export.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(line + "\r\n", encoding="utf-8")
    batch = _collect(root)
    assert batch.stats["turns"] == 1
    assert batch.turns[0].prompt == text


def test_hermes_empty_and_inactive_sessions_keep_complete_state(
    tmp_path: Path,
) -> None:
    root = tmp_path / "hermes"
    write_export(
        root / "export.jsonl",
        [
            session("session-empty", [], title=""),
            session(
                "session-inactive",
                [
                    message(
                        "user",
                        "SYNTHETIC_INACTIVE_ROW",
                        active=False,
                        compacted=False,
                    )
                ],
                title=None,
            ),
        ],
    )
    batch = _collect(root)
    assert batch.turns == ()
    assert [state.session_id for state in batch.session_states] == [
        "session-empty",
        "session-inactive",
    ]
    assert all(state.turn_count == 0 for state in batch.session_states)
    assert all(
        len(state.content_sha256) == 64 for state in batch.session_states
    )
    assert batch.stats["sessions"] == 2
    assert batch.stats["turns"] == 0
    assert batch.stats["inactive_records_skipped"] == 1
    assert batch.warnings == ("HERMES_INACTIVE_RECORDS_SKIPPED",)
    assert batch.state.record_count == 0
    assert batch.completeness.complete is True
    assert "SYNTHETIC_INACTIVE_ROW" not in json.dumps(
        batch.to_dict(), sort_keys=True
    )


def test_hermes_invalid_utf8_fails_closed_content_safe(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    root.mkdir()
    (root / "broken.jsonl").write_bytes(b"\xff\xfe\x00SYNTHETIC_BYTES_MARKER")
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "HERMES_RECORD_INVALID"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert "SYNTHETIC_BYTES_MARKER" not in rendered
    assert str(tmp_path) not in rendered


@pytest.mark.parametrize(
    "lines",
    [
        ['{"id": "session-bad", "messages": [SYNTHETIC_MARKER'],
        ["[1, 2, 3]"],
        ['"SYNTHETIC_MARKER"'],
        ["7"],
        ["null"],
    ],
)
def test_hermes_malformed_lines_fail_closed_content_safe(
    tmp_path: Path, lines: list[str]
) -> None:
    root = tmp_path / "hermes"
    write_export_lines(root / "export.jsonl", lines)
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "HERMES_RECORD_INVALID"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert "SYNTHETIC_MARKER" not in rendered
    assert str(excinfo.value) == excinfo.value.payload.message
    assert excinfo.value.to_dict()["error"]["code"] == "POLICY_VIOLATION"


_BAD_SESSIONS: list[object] = [
    {"messages": [message("user", "SYNTHETIC_MARKER")]},
    {"id": "", "messages": [message("user", "SYNTHETIC_MARKER")]},
    {"id": 7, "messages": [message("user", "SYNTHETIC_MARKER")]},
    {"id": ["session-bad"], "messages": [message("user", "SYNTHETIC_MARKER")]},
    {"id": "session-bad"},
    {"id": "session-bad", "messages": "SYNTHETIC_MARKER"},
    {"id": "session-bad", "messages": {"role": "user"}},
    {"id": "session-bad", "messages": ["SYNTHETIC_MARKER"]},
    {"id": "session-bad", "messages": [{"content": "SYNTHETIC_MARKER"}]},
    {
        "id": "session-bad",
        "messages": [{"role": "", "content": "SYNTHETIC_MARKER"}],
    },
    {
        "id": "session-bad",
        "messages": [{"role": 7, "content": "SYNTHETIC_MARKER"}],
    },
    {"id": "session-bad", "messages": [{"role": "user"}]},
    {"id": "session-bad", "messages": [message("user", None)]},
    {"id": "session-bad", "messages": [message("user", 5)]},
    {
        "id": "session-bad",
        "messages": [message("user", {"text": "SYNTHETIC_MARKER"})],
    },
    {"id": "session-bad", "messages": [message("user", ["SYNTHETIC_MARKER"])]},
    {
        "id": "session-bad",
        "messages": [message("user", [{"text": "SYNTHETIC_MARKER"}])],
    },
    {
        "id": "session-bad",
        "messages": [
            message("user", [{"type": 5, "text": "SYNTHETIC_MARKER"}])
        ],
    },
    {
        "id": "session-bad",
        "messages": [
            message("user", [{"type": "", "text": "SYNTHETIC_MARKER"}])
        ],
    },
    {
        "id": "session-bad",
        "messages": [message("user", [{"type": "text", "text": 123}])],
    },
    {
        "id": "session-bad",
        "messages": [message("user", [{"type": "text"}])],
    },
    {
        "id": "session-bad",
        "messages": [
            message(
                "user",
                "SYNTHETIC_MARKER",
                timestamp="not-a-timestamp",
            )
        ],
    },
    {
        "id": "session-bad",
        "messages": [
            message(
                "user",
                "SYNTHETIC_MARKER",
                timestamp="2026-01-05T10:00:00",
            )
        ],
    },
    {
        "id": "session-bad",
        "messages": [
            message("user", "SYNTHETIC_MARKER", timestamp="")
        ],
    },
    {
        "id": "session-bad",
        "messages": [
            message("user", "SYNTHETIC_MARKER", timestamp=True)
        ],
    },
    {
        "id": "session-bad",
        "messages": [
            message("user", "SYNTHETIC_MARKER", timestamp=[1])
        ],
    },
    {
        "id": "session-bad",
        "messages": [
            message("user", "SYNTHETIC_MARKER", timestamp=float("nan"))
        ],
    },
    {
        "id": "session-bad",
        "messages": [
            message("user", "SYNTHETIC_MARKER", timestamp=float("inf"))
        ],
    },
    session("session-bad", [message("user", "SYNTHETIC_MARKER")], title=5),
    session("session-bad", [message("user", "SYNTHETIC_MARKER")], source=5),
    session(
        "session-bad",
        [message("user", "SYNTHETIC_MARKER")],
        source="cli\nSYNTHETIC_MARKER",
    ),
    session(
        "session-bad",
        [message("user", "SYNTHETIC_MARKER")],
        started_at="2026-01-05",
    ),
    session(
        "session-bad",
        [message("user", "SYNTHETIC_MARKER")],
        started_at=float("nan"),
    ),
    session(
        "session-bad",
        [message("user", "SYNTHETIC_MARKER")],
        ended_at=True,
    ),
    {
        "id": "session-bad",
        "messages": [
            message("user", "SYNTHETIC_MARKER", active="yes")
        ],
    },
    {
        "id": "session-bad",
        "messages": [
            message("user", "SYNTHETIC_MARKER", compacted=1.5)
        ],
    },
]


@pytest.mark.parametrize(
    "bad_session", _BAD_SESSIONS, ids=[f"case-{i}" for i in range(len(_BAD_SESSIONS))]
)
def test_hermes_unsupported_session_shapes_fail_closed_content_safe(
    tmp_path: Path, bad_session: object
) -> None:
    root = tmp_path / "hermes"
    write_export(root / "export.jsonl", [bad_session])  # type: ignore[list-item]
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "HERMES_RECORD_INVALID"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert "SYNTHETIC_MARKER" not in rendered
    assert str(tmp_path) not in rendered
    assert excinfo.value.code == "POLICY_VIOLATION"


def test_hermes_layout_and_option_errors_fail_closed(tmp_path: Path) -> None:
    with pytest.raises(CoreError) as excinfo:
        _collect(tmp_path / "missing-root")
    assert excinfo.value.reason == "SOURCE_UNAVAILABLE"
    assert excinfo.value.code == "SOURCE_UNAVAILABLE"

    root_file = tmp_path / "root-file"
    root_file.write_text("synthetic\n", encoding="utf-8")
    with pytest.raises(CoreError) as excinfo:
        _collect(root_file)
    assert excinfo.value.reason == "SOURCE_UNAVAILABLE"

    nested = tmp_path / "nested"
    write_export(
        nested / "nested-dir" / "export.jsonl",
        [session("session-001", [message("user", "Synthetic prompt")])],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(nested)
    assert excinfo.value.reason == "HERMES_LAYOUT_INVALID"
    assert str(tmp_path) not in json.dumps(excinfo.value.to_dict(), sort_keys=True)

    non_jsonl = tmp_path / "non-jsonl"
    non_jsonl.mkdir()
    (non_jsonl / "notes.txt").write_text(
        "SYNTHETIC_LAYOUT_MARKER\n", encoding="utf-8"
    )
    (non_jsonl / "state.db").write_text(
        "SYNTHETIC_STATE_DB_MARKER\n", encoding="utf-8"
    )
    ignored_batch = _collect(non_jsonl)
    assert ignored_batch.stats["exports_scanned"] == 0
    assert ignored_batch.stats["sessions"] == 0
    assert ignored_batch.turns == ()
    assert ignored_batch.completeness.complete is True
    assert "SYNTHETIC_STATE_DB_MARKER" not in json.dumps(
        ignored_batch.to_dict(), sort_keys=True
    )

    dir_jsonl = tmp_path / "dir-jsonl"
    (dir_jsonl / "export.jsonl").mkdir(parents=True)
    with pytest.raises(CoreError) as excinfo:
        _collect(dir_jsonl)
    assert excinfo.value.reason == "HERMES_LAYOUT_INVALID"

    duplicate = tmp_path / "duplicate"
    write_export(
        duplicate / "first.jsonl",
        [
            session("session-001", [message("user", "First prompt")]),
            session("session-001", [message("user", "Second prompt")]),
        ],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(duplicate)
    assert excinfo.value.reason == "HERMES_SESSION_DUPLICATE"

    cross_file = tmp_path / "duplicate-cross-file"
    write_export(
        cross_file / "first.jsonl",
        [session("session-001", [message("user", "First prompt")])],
    )
    write_export(
        cross_file / "second.jsonl",
        [session("session-001", [message("user", "Second prompt")])],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(cross_file)
    assert excinfo.value.reason == "HERMES_SESSION_DUPLICATE"

    valid = tmp_path / "valid"
    write_export(
        valid / "export.jsonl",
        [session("session-001", [message("user", "Synthetic prompt")])],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(valid, options={"mode": "DELTA"})
    assert excinfo.value.reason == "SOURCE_MODE_UNSUPPORTED"
    with pytest.raises(CoreError) as excinfo:
        _collect(valid, options={"mode": "sideways"})
    assert excinfo.value.reason == "SOURCE_MODE_INVALID"
    with pytest.raises(CoreError) as excinfo:
        _collect(valid, options={"mode": 5})
    assert excinfo.value.reason == "SOURCE_MODE_INVALID"
    with pytest.raises(CoreError) as excinfo:
        _collect(valid, options={"unknown_option": "SYNTHETIC_OPTION_MARKER"})
    assert excinfo.value.reason == "SOURCE_OPTION_UNSUPPORTED"
    assert excinfo.value.payload.details.field == "source.options.unknown_option"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert "SYNTHETIC_OPTION_MARKER" not in rendered
    assert str(tmp_path) not in rendered

    marker = "SYNTHETIC_POLICY_PATH_MARKER"
    policy = tmp_path / f"{marker}.json"
    policy.write_text("{}", encoding="utf-8")
    with pytest.raises(CoreError) as excinfo:
        _collect(valid, options={"reduction_policy": str(policy)})
    assert excinfo.value.reason == "SOURCE_OPTION_UNSUPPORTED"
    assert excinfo.value.payload.details.field == "source.options.reduction_policy"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert "SYNTHETIC_POLICY_PATH_MARKER" not in rendered
    assert str(tmp_path) not in rendered

    explicit_mode = _collect(valid, options={"mode": "FULL_SNAPSHOT"})
    assert explicit_mode.mode == "FULL_SNAPSHOT"
    assert explicit_mode.stats["turns"] == 1


def test_hermes_tombstoned_session_is_skipped_before_payload_validation(
    tmp_path: Path,
) -> None:
    root = tmp_path / "hermes"
    write_export(
        root / "export.jsonl",
        [
            {
                "id": "session-tombstoned",
                "messages": "SYNTHETIC_TOMBSTONE_MARKER_NOT_A_LIST",
            },
            {
                "id": "session-tombstoned-2",
                "messages": [
                    message(
                        "user",
                        [{"type": "text", "text": 7}],
                        timestamp="not-a-timestamp",
                    )
                ],
            },
            session(
                "session-clean",
                [message("user", "Synthetic clean prompt")],
            ),
        ],
    )
    tombstones = TombstoneStore(tmp_path / "tombstones.json")
    tombstones.add("silo-a", "session-tombstoned", reason="synthetic-tombstone")
    tombstones.add("silo-a", "session-tombstoned-2", reason="synthetic-tombstone")
    batch = _collect(root, tombstones=tombstones)
    assert [state.session_id for state in batch.session_states] == [
        "session-clean"
    ]
    assert [turn.session_id for turn in batch.turns] == ["session-clean"]
    assert batch.stats["exports_scanned"] == 1
    assert batch.stats["sessions"] == 1
    assert batch.stats["tombstoned_sessions"] == 2
    assert batch.counters.scanned == 3
    assert batch.counters.skipped == 2
    assert batch.warnings == ("TOMBSTONED_SESSION_SKIPPED",)
    rendered = json.dumps(batch.to_dict(), sort_keys=True)
    assert "SYNTHETIC_TOMBSTONE_MARKER" not in rendered


def test_hermes_unknown_roles_blocks_and_fields_are_ignored_and_counted(
    tmp_path: Path,
) -> None:
    root = tmp_path / "hermes"
    write_export(
        root / "export.jsonl",
        [
            session(
                "session-001",
                [
                    message("user", "Visible text"),
                    message(
                        "assistant",
                        [
                            text_block("Visible answer"),
                            non_text_block("tool_use", "IGNORED_TOOL_MARKER"),
                            non_text_block(
                                "future_block", "IGNORED_FUTURE_MARKER"
                            ),
                            {"type": "TEXT", "text": "UPPER_MARKER"},
                        ],
                    ),
                    message("tool", "TOOL_ROLE_MARKER"),
                    message("system", "SYSTEM_ROLE_MARKER"),
                    message("session_meta", "META_ROLE_MARKER"),
                    message("assistant", ""),
                    message("user", "   "),
                ],
                extra={
                    "timings": {"elapsed": 2},
                    "model": "synthetic-model",
                    "cost": {"total": 0},
                    "extra_field": "SESSION_EXTRA_MARKER",
                },
            )
        ],
    )
    batch = _collect(root)
    assert [(turn.session_id, turn.turn_index) for turn in batch.turns] == [
        ("session-001", 0),
        ("session-001", 1),
    ]
    assert batch.turns[0].prompt == "Visible text"
    assert batch.turns[1].summary == "Visible answer"
    assert batch.stats["skipped_blocks"] == 3
    assert batch.stats["skipped_records"] == 5
    assert batch.stats["inactive_records_skipped"] == 0
    assert batch.warnings == (
        "HERMES_NON_TEXT_BLOCKS_SKIPPED",
        "HERMES_EMPTY_RECORDS_SKIPPED",
    )
    rendered = json.dumps(batch.to_dict(), sort_keys=True)
    for marker in (
        "IGNORED_TOOL_MARKER",
        "IGNORED_FUTURE_MARKER",
        "UPPER_MARKER",
        "TOOL_ROLE_MARKER",
        "SYSTEM_ROLE_MARKER",
        "META_ROLE_MARKER",
        "SESSION_EXTRA_MARKER",
    ):
        assert marker not in rendered


def test_hermes_non_projected_roles_count_without_empty_warning(
    tmp_path: Path,
) -> None:
    root = tmp_path / "hermes"
    write_export(
        root / "export.jsonl",
        [
            session(
                "session-001",
                [
                    message("user", "Synthetic visible prompt"),
                    message("tool", "TOOL_ROLE_MARKER"),
                    message("system", "SYSTEM_ROLE_MARKER"),
                ],
            )
        ],
    )
    batch = _collect(root)
    assert [turn.turn_index for turn in batch.turns] == [0]
    assert batch.stats["skipped_records"] == 2
    assert batch.stats["turns"] == 1
    assert batch.warnings == ()
    assert batch.counters.skipped == 2


def test_hermes_inactive_flags_are_never_emitted(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    write_export(
        root / "export.jsonl",
        [
            session(
                "session-001",
                [
                    message("user", "Active default row"),
                    message(
                        "user",
                        "INACTIVE_BOTH_MARKER",
                        active=False,
                        compacted=False,
                    ),
                    message(
                        "user",
                        "INACTIVE_COMPACTED_MARKER",
                        active=True,
                        compacted=False,
                    ),
                    message(
                        "assistant",
                        "Inactive active only",
                        active=0,
                    ),
                    message("user", "Integer truthy row", active=1),
                    message("user", "Null flag row", active=None),
                ],
            )
        ],
    )
    batch = _collect(root)
    assert [turn.turn_index for turn in batch.turns] == [0, 2, 4, 5]
    assert batch.turns[0].prompt == "Active default row"
    assert batch.turns[1].prompt == "INACTIVE_COMPACTED_MARKER"
    assert batch.turns[2].prompt == "Integer truthy row"
    assert batch.turns[3].prompt == "Null flag row"
    assert batch.stats["inactive_records_skipped"] == 2
    assert batch.stats["turns"] == 4
    assert "HERMES_INACTIVE_RECORDS_SKIPPED" in batch.warnings
    rendered = _serialized(list(batch.turns))
    assert "INACTIVE_BOTH_MARKER" not in rendered


def test_hermes_symlink_entries_are_rejected_content_safely(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside.jsonl"
    write_export(
        outside,
        [session("session-outside", [message("user", "SYNTHETIC_OUTSIDE_MARKER")])],
    )

    linked_file = tmp_path / "linked-file"
    linked_file.mkdir()
    os.symlink(outside, linked_file / "link.jsonl")
    with pytest.raises(CoreError) as excinfo:
        _collect(linked_file)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered
    assert "SYNTHETIC_OUTSIDE_MARKER" not in rendered

    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    linked_dir = tmp_path / "linked-dir"
    linked_dir.mkdir()
    os.symlink(outside_dir, linked_dir / "dir.jsonl")
    with pytest.raises(CoreError) as excinfo:
        _collect(linked_dir)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"

    hidden_link = tmp_path / "hidden-link"
    write_export(
        hidden_link / "export.jsonl",
        [session("session-001", [message("user", "Synthetic prompt")])],
    )
    os.symlink(outside, hidden_link / ".hidden.jsonl")
    hidden_link_batch = _collect(hidden_link)
    assert hidden_link_batch.stats["exports_scanned"] == 1
    assert [state.session_id for state in hidden_link_batch.session_states] == [
        "session-001"
    ]


@contextmanager
def _unreadable(path: Path):
    original_mode = path.stat().st_mode & 0o777
    os.chmod(path, 0o000)
    try:
        yield
    finally:
        os.chmod(path, original_mode)


def test_hermes_unreadable_root_and_export_fail_closed_content_safe(
    tmp_path: Path,
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root bypasses mode-based unreadable checks")

    root = tmp_path / "hermes"
    write_export(
        root / "export.jsonl",
        [session("session-001", [message("user", "Synthetic prompt")])],
    )
    with _unreadable(root):
        with pytest.raises(CoreError) as excinfo:
            _collect(root)
    assert excinfo.value.reason == "SOURCE_UNAVAILABLE"
    assert excinfo.value.code == "SOURCE_UNAVAILABLE"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered
    assert "Permission denied" not in rendered
    assert "Errno" not in rendered

    export = root / "export.jsonl"
    with _unreadable(export):
        with pytest.raises(CoreError) as excinfo:
            _collect(root)
    assert excinfo.value.reason == "SOURCE_UNAVAILABLE"
    assert excinfo.value.code == "SOURCE_UNAVAILABLE"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered
    assert "Permission denied" not in rendered


def test_hermes_limits_fail_closed(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    write_export(
        root / "export.jsonl",
        [
            session(
                "session-001",
                [
                    message("user", "Prompt one"),
                    message("assistant", "Answer one"),
                    message("user", "Prompt two"),
                ],
            )
        ],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(root, limits=LimitsConfig(max_snapshot_records=2))
    assert excinfo.value.reason == "DOCUMENT_LIMIT"

    two = tmp_path / "hermes-two"
    write_export(
        two / "export.jsonl",
        [
            session("session-001", [message("user", "Prompt one")]),
            session("session-002", [message("user", "Prompt two")]),
        ],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(two, limits=LimitsConfig(max_documents_per_source=1))
    assert excinfo.value.reason == "DOCUMENT_LIMIT"

    with pytest.raises(CoreError) as excinfo:
        _collect(root, limits=LimitsConfig(max_file_bytes=16))
    assert excinfo.value.reason == "FILE_TOO_LARGE"


def test_hermes_screening_presets_use_shared_engine(tmp_path: Path) -> None:
    token = synthetic_token()
    root = tmp_path / "hermes"
    write_export(
        root / "export.jsonl",
        [
            session(
                "session-clean",
                [
                    message("user", "Synthetic clean prompt."),
                    message("assistant", "Synthetic clean answer."),
                ],
                title="Synthetic Clean",
                source="cli",
            ),
            session(
                "session-secret",
                [
                    message("user", f"Prompt exposing {token} value."),
                    message("assistant", f"Answer exposing {token} value."),
                ],
                title=f"Synthetic secret {token}",
                source="telegram",
            ),
        ],
    )

    balanced = _collect(root)
    assert balanced.stats["screening_preset"] == "balanced"
    assert balanced.stats["screening_excluded_sessions"] == 0
    assert len(balanced.session_states) == 2
    balanced_rendered = json.dumps(balanced.to_dict(), sort_keys=True)
    assert token not in balanced_rendered
    assert "[REDACTED_TOKEN]" in _serialized(list(balanced.turns))

    strict = _collect(root, options={"screening_preset": "strict"})
    assert strict.stats["screening_preset"] == "strict"
    assert strict.stats["screening_excluded_sessions"] == 1
    assert [state.session_id for state in strict.session_states] == [
        "session-clean"
    ]
    assert {turn.session_id for turn in strict.turns} == {"session-clean"}
    assert token not in json.dumps(strict.to_dict(), sort_keys=True)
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


def test_hermes_screening_selection_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    write_export(
        root / "export.jsonl",
        [session("session-001", [message("user", "Synthetic prompt")])],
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
    with pytest.raises(CoreError) as excinfo:
        _collect(
            root,
            options={
                "screening_preset": "permissive",
                "screening_permissive_acknowledged": "true",
            },
        )
    assert excinfo.value.reason == SCREENING_REASON_ACK_INVALID


def test_hermes_source_tree_is_not_mutated(tmp_path: Path) -> None:
    token = synthetic_token()
    root = tmp_path / "hermes"
    write_export(
        root / "export.jsonl",
        [
            session(
                "session-001",
                [
                    message("user", f"Synthetic prompt with {token}."),
                    message("assistant", [non_text_block()]),
                    message("user", "Inactive row", active=False),
                ],
            )
        ],
    )
    before = snapshot_tree(root)
    _collect(root)
    _collect(root, options={"screening_preset": "strict"})
    _collect(root, options={"mode": "FULL_SNAPSHOT"})
    _collect(
        root,
        options={
            "screening_preset": "permissive",
            "screening_permissive_acknowledged": True,
        },
    )
    with pytest.raises(CoreError):
        _collect(root, options={"screening_preset": "permissive"})
    after = snapshot_tree(root)
    assert after == before
    assert not (root / ".cache").exists()


def test_hermes_descriptor_and_registry_resolution() -> None:
    adapter = HermesTranscriptAdapter()
    descriptor = adapter.describe()
    assert descriptor.id == "firstparty.hermes"
    assert descriptor.version == "1.0.0"
    assert descriptor.source_kinds == ("session",)
    assert descriptor.document_schema_versions == ("1.0.0",)
    assert descriptor.turn_schema_versions == ("1.0.0",)
    assert descriptor.capabilities == frozenset(
        {
            "full_snapshot",
            "agent_transcript",
            "containment_safe_transcripts",
            "tombstone_filtered",
            "screening_presets",
        }
    )
    assert descriptor.network_access is False
    assert descriptor.mutates_sources is False

    registry = default_connector_registry()
    assert "firstparty.hermes" in registry.ids()
    assert isinstance(
        registry.resolve("firstparty.hermes"), HermesTranscriptAdapter
    )
    wrong_kind = SourceConfig(
        id="hermes-as-kb", kind="kb", connector="firstparty.hermes"
    )
    with pytest.raises(CoreError) as excinfo:
        registry.for_source(wrong_kind)
    assert excinfo.value.reason == "CONNECTOR_KIND_MISMATCH"


def test_hermes_flows_through_config_cli_and_index_build(tmp_path: Path) -> None:
    token = synthetic_token()
    root = tmp_path / "hermes"
    write_export(
        root / "export.jsonl",
        [
            session(
                "session-clean",
                [
                    message("user", "Synthetic clean question."),
                    message("assistant", "Synthetic clean answer."),
                ],
                title="Synthetic Clean",
            ),
            session(
                "session-secret",
                [
                    message("user", f"Prompt carrying {token} inside."),
                    message("assistant", [non_text_block("tool_use")]),
                    message("assistant", f"Answer carrying {token} inside."),
                ],
                title="Synthetic Secret",
            ),
        ],
    )
    config = write_config(
        tmp_path,
        sources=[
            {
                "id": "hermes-adapter",
                "kind": "session",
                "connector": "firstparty.hermes",
                "root": str(root),
                "options": {},
            }
        ],
        sessions={
            "enabled": False,
            "tombstones_path": str(tmp_path / "session" / "tombstones.json"),
        },
    )
    loaded = load_config(config)
    assert [source.connector for source in loaded.config.sources] == [
        "firstparty.hermes"
    ]

    output = io.StringIO()
    with redirect_stdout(output):
        code = cli_main(["validate-config", "--config", str(config), "--json"])
    assert code == 0
    payload = json.loads(output.getvalue())
    assert [source["connector"] for source in payload["sources"]] == [
        "firstparty.hermes"
    ]
    assert token not in output.getvalue()

    plan_output = io.StringIO()
    with redirect_stdout(plan_output):
        plan_code = cli_main(
            [
                "index",
                "plan",
                "--config",
                str(config),
                "--work-dir",
                str(tmp_path / "plan-work"),
                "--json",
            ]
        )
    assert plan_code == 0
    plan = json.loads(plan_output.getvalue())
    connectors = {
        entry["source_instance"]: entry["connector"]
        for entry in plan["sources"]
    }
    assert connectors == {"hermes-adapter": "firstparty.hermes"}
    assert token not in plan_output.getvalue()

    work = tmp_path / "index-work"
    report = run_index_cycle(config_path=config, work_dir=work, activate=False)
    assert report["status"] == "BUILD_ONLY", report
    reader = SQLiteIndexReader(
        work / "generations" / report["build_id"] / "context_index.db",
        policy=None,
    )
    try:
        turns = list(reader.all_turns())
        source_states = list(reader.source_states())
        session_states = list(reader.session_source_states())
    finally:
        reader.close()
    assert {state.connector for state in source_states} == {
        "firstparty.hermes"
    }
    assert {state.session_id for state in session_states} == {
        "session-clean",
        "session-secret"
    }
    rendered_turns = json.dumps(
        [turn.to_dict() for turn in turns], sort_keys=True
    )
    assert token not in rendered_turns
    assert "[REDACTED_TOKEN]" in rendered_turns

    guardrail = write_config(
        tmp_path / "guardrail",
        sources=[
            {
                "id": "hermes-adapter",
                "kind": "session",
                "connector": "firstparty.hermes",
                "root": str(root),
                "options": {"screening_preset": "permissive"},
            }
        ],
    )
    with pytest.raises(ConfigError) as excinfo:
        load_config(guardrail)
    assert excinfo.value.reason == "SCREENING_PERMISSIVE_ACK_REQUIRED"


class _Cancelled(RuntimeError):
    """Sentinel raised by the test cancellation token."""


class _CountingCancellation:
    def __init__(self, fail_at: int | None = None) -> None:
        self.fail_at = fail_at
        self.calls = 0

    def check(self) -> None:
        self.calls += 1
        if self.fail_at is not None and self.calls >= self.fail_at:
            raise _Cancelled("synthetic cancellation")


def test_hermes_cancellation_is_checked_during_scan_parse_and_emit(
    tmp_path: Path,
) -> None:
    root = tmp_path / "hermes"
    write_export(
        root / "a-export.jsonl",
        [
            session(
                "session-001",
                [
                    message("user", "Prompt one"),
                    message("assistant", "Answer one"),
                    message("user", "Prompt two"),
                ],
            )
        ],
    )
    write_export(
        root / "b-export.jsonl",
        [
            session(
                "session-002",
                [
                    message("user", "Prompt three"),
                    message("assistant", "Answer three"),
                ],
            )
        ],
    )
    counting = _CountingCancellation()
    batch = _collect(root, cancellation=counting)
    assert batch.stats["turns"] == 5
    assert counting.calls > 10

    first = _CountingCancellation(fail_at=1)
    with pytest.raises(_Cancelled):
        _collect(root, cancellation=first)
    assert first.calls == 1

    middle = _CountingCancellation(fail_at=counting.calls // 2)
    with pytest.raises(_Cancelled):
        _collect(root, cancellation=middle)
    assert middle.calls == counting.calls // 2

    last = _CountingCancellation(fail_at=counting.calls)
    with pytest.raises(_Cancelled):
        _collect(root, cancellation=last)
    assert last.calls == counting.calls
