"""Synthetic tests for the first-party Codex rollout adapter."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from tests.integration.adapters.codex_fixtures import (
    event_record,
    message_record,
    response_item_record,
    session_meta_record,
    snapshot_tree,
    synthetic_token,
    text_block,
    thinking_block,
    tool_block,
    write_rollout,
    write_session,
)
from tests.session_support import write_config
from unified_context_adapters import CodexRolloutAdapter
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
    source_id: str = "codex-main",
):
    source = SourceConfig(
        id=source_id,
        kind="session",
        connector="firstparty.codex",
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


def test_codex_parses_rollouts_with_ordering_identity_and_stats(
    tmp_path: Path,
) -> None:
    root = tmp_path / "codex"
    write_session(
        root,
        "session-z",
        [
            message_record("user", "Beta prompt"),
            message_record("assistant", [text_block("Beta answer", "output_text")]),
        ],
        cli_version="0.179.5",
        date=("2026", "01", "06"),
        filename="rollout-session-z.jsonl",
        use_id_only=True,
    )
    write_session(
        root,
        "session-a",
        [
            message_record(
                "user",
                [text_block("A prompt", "input_text")],
                timestamp="2026-01-06T09:00:00+00:00",
                ordinal=3,
            ),
            response_item_record("reasoning"),
            message_record(
                "assistant",
                [
                    thinking_block(),
                    text_block("A answer", "output_text"),
                    text_block("part-two", "text"),
                ],
            ),
            event_record("event_msg"),
            event_record("future_record"),
            message_record("developer", [text_block("DEV_ROLE_MARKER", "input_text")]),
            message_record("assistant", []),
            message_record("assistant", "String content variant"),
        ],
        cli_version="0.177.2",
        date=("2026", "01", "02"),
        filename="rollout-session-a.jsonl",
    )

    batch = _collect(root)
    assert batch.documents == ()
    assert [state.session_id for state in batch.session_states] == [
        "session-a",
        "session-z",
    ]
    assert [(turn.session_id, turn.turn_index) for turn in batch.turns] == [
        ("session-a", 1),
        ("session-a", 3),
        ("session-a", 8),
        ("session-z", 1),
        ("session-z", 2),
    ]
    by_key = {(turn.session_id, turn.turn_index): turn for turn in batch.turns}
    assert by_key[("session-a", 1)].prompt == "A prompt"
    assert by_key[("session-a", 1)].summary == ""
    assert by_key[("session-a", 1)].timestamp == "2026-01-06T09:00:00+00:00"
    assert by_key[("session-a", 1)].title == "codex / session-a"
    assert by_key[("session-a", 1)].uri == "ucturn:v1:silo-a:session-a:1"
    assert (
        by_key[("session-a", 1)].session_uri
        == "ucsession:v1:silo-a:session-a"
    )
    assert by_key[("session-a", 1)].low_value is False
    identifiers = {
        item.kind: item.value
        for item in by_key[("session-a", 1)].identifiers
    }
    assert identifiers == {
        "codex_session": "session-a",
        "codex_rollout": (
            "sessions/2026/01/02/rollout-session-a.jsonl"
        ),
        "codex_record_index": "1",
        "codex_cli_version": "0.177.2",
    }
    assert by_key[("session-a", 3)].prompt == ""
    assert by_key[("session-a", 3)].summary == "A answer\n\npart-two"
    assert by_key[("session-a", 8)].summary == "String content variant"
    assert by_key[("session-z", 1)].prompt == "Beta prompt"
    assert by_key[("session-z", 1)].timestamp is None
    assert by_key[("session-z", 2)].summary == "Beta answer"
    assert {
        item.value
        for item in by_key[("session-z", 1)].identifiers
        if item.kind == "codex_cli_version"
    } == {"0.179.5"}

    rendered_turns = _serialized(list(batch.turns))
    for marker in (
        "SYNTHETIC_INSTRUCTIONS_MARKER",
        "SYNTHETIC_AUTH_MARKER",
        "SYNTHETIC_THINKING_MARKER",
        "SYNTHETIC_EVENT_MARKER",
        "SYNTHETIC_ENCRYPTED_MARKER",
        "DEV_ROLE_MARKER",
        "synthetic/project-alpha",
    ):
        assert marker not in rendered_turns

    stats = batch.stats
    assert stats["rollouts_scanned"] == 2
    assert stats["sessions"] == 2
    assert stats["turns"] == 5
    assert stats["skipped_blocks"] == 1
    assert stats["skipped_records"] == 2
    assert stats["non_message_records_skipped"] == 3
    assert stats["tombstoned_sessions"] == 0
    assert stats["screening_excluded_sessions"] == 0
    assert stats["network_attempts"] == 0
    assert stats["screening_preset"] == "balanced"
    assert stats["required"] == 1
    assert batch.counters.scanned == 2
    assert batch.counters.indexed == 5
    assert batch.counters.skipped == 2
    assert "CODEX_NON_TEXT_BLOCKS_SKIPPED" in batch.warnings
    assert "CODEX_EMPTY_RECORDS_SKIPPED" in batch.warnings
    assert "CODEX_NON_MESSAGE_RECORDS_SKIPPED" in batch.warnings
    assert batch.state.connector == "firstparty.codex"
    assert batch.state.connector_version == "1.0.0"
    assert batch.state.status == "OK"
    assert batch.state.record_count == 5
    assert batch.state.dirty is False
    assert batch.state.prune_outcome.status == "NOT_REQUESTED"
    assert batch.completeness.complete is True
    assert batch.completeness.coverage == "full"
    assert batch.state.completed_at == "2026-01-02T00:00:00+00:00"
    assert batch.mode == "FULL_SNAPSHOT"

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
        assert state.source_instance == "codex-main"
        assert state.producer_id == "codex-main"
        assert state.complete is True
        assert len(state.source_revision) == 64
        assert state.observed_at == "2026-01-02T00:00:00+00:00"

    again = _collect(root)
    assert again.to_dict() == batch.to_dict()


@pytest.mark.parametrize(
    "bad_line",
    [
        "{not valid json SYNTHETIC_MARKER",
        "[1, 2, 3]",
        '"SYNTHETIC_MARKER"',
    ],
)
def test_codex_malformed_lines_fail_closed_content_safe(
    tmp_path: Path, bad_line: str
) -> None:
    root = tmp_path / "codex"
    meta = json.dumps(session_meta_record("session-bad"))
    write_rollout(
        root,
        "sessions/2026/01/02/rollout-session-bad.jsonl",
        lines=[meta, bad_line],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "CODEX_RECORD_INVALID"
    payload = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert "SYNTHETIC_MARKER" not in str(excinfo.value)
    assert "SYNTHETIC_MARKER" not in payload
    assert str(tmp_path) not in payload
    assert excinfo.value.to_dict()["error"]["code"] == "POLICY_VIOLATION"


@pytest.mark.parametrize(
    "bad_record",
    [
        {"type": 5, "payload": {"marker": "SYNTHETIC_MARKER"}},
        {"payload": {"marker": "SYNTHETIC_MARKER"}},
        {"type": "", "payload": {"marker": "SYNTHETIC_MARKER"}},
        {"type": "response_item"},
        {"type": "response_item", "payload": "SYNTHETIC_MARKER"},
        {"type": "response_item", "payload": {}},
        {
            "type": "response_item",
            "payload": {"type": 5, "role": "user", "content": "SYNTHETIC_MARKER"},
        },
        {
            "type": "response_item",
            "payload": {"type": "message", "content": "SYNTHETIC_MARKER"},
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": 7,
                "content": "SYNTHETIC_MARKER",
            },
        },
        {
            "type": "response_item",
            "payload": {"type": "message", "role": "", "content": "SYNTHETIC_MARKER"},
        },
        {
            "type": "response_item",
            "payload": {"type": "message", "role": "user"},
        },
        {
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": 5},
        },
        {
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": None},
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": ["SYNTHETIC_MARKER"],
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"text": "SYNTHETIC_MARKER"}],
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": 5, "text": "SYNTHETIC_MARKER"}],
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "", "text": "SYNTHETIC_MARKER"}],
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": 123}],
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "text", "text": None}],
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": "SYNTHETIC_MARKER",
            },
            "timestamp": "not-a-timestamp",
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": "SYNTHETIC_MARKER",
            },
            "timestamp": "2026-01-05T10:00:00",
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": "SYNTHETIC_MARKER",
            },
            "timestamp": "",
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": "SYNTHETIC_MARKER",
            },
            "timestamp": 123,
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": "SYNTHETIC_MARKER",
            },
            "ordinal": "first",
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": "SYNTHETIC_MARKER",
            },
            "ordinal": True,
        },
        {
            "type": "event_msg",
            "payload": {"marker": "SYNTHETIC_MARKER"},
            "timestamp": "not-a-timestamp",
        },
    ],
)
def test_codex_unsupported_record_shapes_fail_closed_content_safe(
    tmp_path: Path, bad_record: dict[str, object]
) -> None:
    root = tmp_path / "codex"
    write_session(root, "session-bad", [bad_record])
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "CODEX_RECORD_INVALID"
    payload = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert "SYNTHETIC_MARKER" not in str(excinfo.value)
    assert "SYNTHETIC_MARKER" not in payload
    assert str(tmp_path) not in payload
    assert excinfo.value.to_dict()["error"]["message"] == (
        excinfo.value.payload.message
    )


@pytest.mark.parametrize(
    "meta_payload",
    [
        {"payload_marker": "SYNTHETIC_MARKER"},
        {"session_id": "", "cli_version": "0.178.0"},
        {"session_id": 5, "cli_version": "0.178.0"},
        {"session_id": "session-bad"},
        {"session_id": "session-bad", "cli_version": 178},
        {"session_id": "session-bad", "cli_version": ""},
    ],
)
def test_codex_malformed_session_meta_fails_closed_content_safe(
    tmp_path: Path, meta_payload: dict[str, object]
) -> None:
    root = tmp_path / "codex"
    record = {"type": "session_meta", "payload": meta_payload}
    write_session(root, "session-bad", [message_record("user", "Prompt")])
    write_rollout(
        root,
        "sessions/2026/01/02/rollout-session-bad.jsonl",
        [record],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "CODEX_RECORD_INVALID"
    payload = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert "SYNTHETIC_MARKER" not in payload
    assert str(tmp_path) not in payload


def test_codex_missing_or_conflicting_session_meta_fails_closed(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "missing-meta"
    write_rollout(
        missing,
        "sessions/2026/01/02/rollout-session-missing.jsonl",
        [message_record("user", "Prompt without meta")],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(missing)
    assert excinfo.value.reason == "CODEX_RECORD_INVALID"

    non_object = tmp_path / "non-object-meta"
    write_rollout(
        non_object,
        "sessions/2026/01/02/rollout-session-nonobject.jsonl",
        [{"type": "session_meta", "payload": "SYNTHETIC_MARKER"}],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(non_object)
    assert excinfo.value.reason == "CODEX_RECORD_INVALID"
    assert "SYNTHETIC_MARKER" not in json.dumps(
        excinfo.value.to_dict(), sort_keys=True
    )

    conflicting = tmp_path / "conflicting-meta"
    write_rollout(
        conflicting,
        "sessions/2026/01/02/rollout-session-conflict.jsonl",
        [
            session_meta_record("session-one"),
            session_meta_record("session-two"),
        ],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(conflicting)
    assert excinfo.value.reason == "CODEX_RECORD_INVALID"

    conflicting_version = tmp_path / "conflicting-version"
    write_rollout(
        conflicting_version,
        "sessions/2026/01/02/rollout-session-version.jsonl",
        [
            session_meta_record("session-one", cli_version="0.177.0"),
            session_meta_record("session-one", cli_version="0.178.0"),
        ],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(conflicting_version)
    assert excinfo.value.reason == "CODEX_RECORD_INVALID"


def test_codex_invalid_utf8_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "codex"
    path = root / "sessions" / "2026" / "01" / "02" / "rollout-session-bin.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "CODEX_RECORD_INVALID"


@pytest.mark.parametrize("cli_version", ["0.176.0", "1.0.0", "0.179"])
def test_codex_unsupported_cli_version_fails_closed_content_safe(
    tmp_path: Path, cli_version: str
) -> None:
    root = tmp_path / "codex"
    write_session(
        root,
        "session-version",
        [message_record("user", "Prompt")],
        cli_version=cli_version,
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "CODEX_VERSION_UNSUPPORTED"
    payload = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert cli_version not in payload
    assert str(tmp_path) not in payload


@pytest.mark.parametrize("cli_version", ["0.177.0", "0.178.9", "0.179.0"])
def test_codex_supported_cli_version_prefixes_parse(
    tmp_path: Path, cli_version: str
) -> None:
    root = tmp_path / "codex"
    write_session(
        root,
        "session-version",
        [message_record("user", "Prompt")],
        cli_version=cli_version,
    )
    batch = _collect(root)
    assert batch.stats["turns"] == 1


def test_codex_unknown_record_payload_and_block_types_are_ignored(
    tmp_path: Path,
) -> None:
    root = tmp_path / "codex"
    records: list[dict[str, object]] = [
        response_item_record("reasoning"),
        response_item_record("function_call"),
        response_item_record("custom_tool_call_output"),
        response_item_record("additional_tools"),
        response_item_record("configuration_update"),
        response_item_record("agent_message"),
        response_item_record("future_payload"),
        event_record("event_msg"),
        event_record("world_state"),
        event_record("turn_context"),
        event_record("token_usage_record"),
        event_record("interleaved"),
        event_record("compacted"),
        event_record("future_top_level"),
        message_record(
            "user",
            [
                text_block("Visible user text", "input_text"),
                {"type": "future_block", "text": "BLOCK_IGNORE_MARKER"},
                thinking_block("THINK_IGNORE_MARKER"),
                tool_block(),
            ],
        ),
        message_record(
            "assistant", [text_block("Visible answer", "output_text")]
        ),
    ]
    write_session(root, "session-001", records)
    batch = _collect(root)
    assert batch.stats["turns"] == 2
    assert batch.stats["skipped_blocks"] == 3
    assert batch.stats["skipped_records"] == 0
    assert batch.stats["non_message_records_skipped"] == 14
    assert batch.turns[0].prompt == "Visible user text"
    assert batch.turns[1].summary == "Visible answer"
    rendered = _serialized(list(batch.turns))
    for marker in (
        "BLOCK_IGNORE_MARKER",
        "THINK_IGNORE_MARKER",
        "SYNTHETIC_ENCRYPTED_MARKER",
        "SYNTHETIC_EVENT_MARKER",
        "synthetic_tool",
    ):
        assert marker not in rendered
    assert "CODEX_NON_TEXT_BLOCKS_SKIPPED" in batch.warnings
    assert "CODEX_NON_MESSAGE_RECORDS_SKIPPED" in batch.warnings


def test_codex_layout_option_and_registry_errors_fail_closed(
    tmp_path: Path,
) -> None:
    empty_root = tmp_path / "no-sessions"
    empty_root.mkdir()
    with pytest.raises(CoreError) as excinfo:
        _collect(empty_root)
    assert excinfo.value.reason == "CODEX_LAYOUT_INVALID"

    sessions_file = tmp_path / "sessions-file"
    sessions_file.mkdir()
    (sessions_file / "sessions").write_text("synthetic\n", encoding="utf-8")
    with pytest.raises(CoreError) as excinfo:
        _collect(sessions_file)
    assert excinfo.value.reason == "CODEX_LAYOUT_INVALID"

    root_file = tmp_path / "root-file"
    root_file.write_text("synthetic\n", encoding="utf-8")
    with pytest.raises(CoreError) as excinfo:
        _collect(root_file)
    assert excinfo.value.reason == "SOURCE_UNAVAILABLE"
    assert excinfo.value.code == "SOURCE_UNAVAILABLE"

    with pytest.raises(CoreError) as excinfo:
        _collect(tmp_path / "missing-root")
    assert excinfo.value.reason == "SOURCE_UNAVAILABLE"
    assert excinfo.value.code == "SOURCE_UNAVAILABLE"

    duplicate = tmp_path / "duplicate"
    write_session(
        duplicate,
        "session-001",
        [message_record("user", "First prompt")],
        date=("2026", "01", "02"),
    )
    write_session(
        duplicate,
        "session-001",
        [message_record("user", "Second prompt")],
        date=("2026", "01", "03"),
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(duplicate)
    assert excinfo.value.reason == "CODEX_SESSION_DUPLICATE"

    valid = tmp_path / "valid"
    write_session(
        valid,
        "session-001",
        [message_record("user", "Synthetic prompt")],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(valid, options={"mode": "DELTA"})
    assert excinfo.value.reason == "SOURCE_MODE_UNSUPPORTED"
    with pytest.raises(CoreError) as excinfo:
        _collect(valid, options={"mode": "sideways"})
    assert excinfo.value.reason == "SOURCE_MODE_INVALID"
    with pytest.raises(CoreError) as excinfo:
        _collect(valid, options={"unknown_option": True})
    assert excinfo.value.reason == "SOURCE_OPTION_UNSUPPORTED"

    marker = "SYNTHETIC_POLICY_PATH_MARKER"
    policy = tmp_path / f"{marker}.json"
    policy.write_text("{}", encoding="utf-8")
    with pytest.raises(CoreError) as excinfo:
        _collect(valid, options={"reduction_policy": str(policy)})
    assert excinfo.value.reason == "SOURCE_OPTION_UNSUPPORTED"
    assert (
        excinfo.value.payload.details.field
        == "source.options.reduction_policy"
    )
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered
    assert marker not in rendered

    registry = default_connector_registry()
    adapter = registry.resolve("firstparty.codex")
    assert isinstance(adapter, CodexRolloutAdapter)
    wrong_kind = SourceConfig(
        id="codex-as-kb", kind="kb", connector="firstparty.codex"
    )
    with pytest.raises(CoreError) as excinfo:
        registry.for_source(wrong_kind)
    assert excinfo.value.reason == "CONNECTOR_KIND_MISMATCH"


def test_codex_ignores_dotfiles_non_jsonl_and_other_codex_stores(
    tmp_path: Path,
) -> None:
    root = tmp_path / "codex"
    write_session(
        root,
        "session-001",
        [message_record("user", "Visible rollout prompt")],
    )
    (root / "auth.json").write_text(
        '{"marker": "AUTH_STORE_MARKER"}\n', encoding="utf-8"
    )
    (root / "config.toml").write_text(
        'marker = "CONFIG_STORE_MARKER"\n', encoding="utf-8"
    )
    (root / "history.jsonl").write_text(
        '{"marker": "HISTORY_STORE_MARKER"}\n', encoding="utf-8"
    )
    (root / "state.sqlite").write_bytes(b"SQLITE_STORE_MARKER")
    sessions = root / "sessions"
    (sessions / "notes.txt").write_text(
        "NON_JSONL_MARKER\n", encoding="utf-8"
    )
    write_rollout(
        sessions,
        ".hidden.jsonl",
        [message_record("user", "HIDDEN_FILE_MARKER")],
    )
    hidden_dir = sessions / "2026" / ".hidden"
    write_rollout(
        hidden_dir,
        "rollout-hidden.jsonl",
        [message_record("user", "HIDDEN_DIR_MARKER")],
    )
    batch = _collect(root)
    assert batch.stats["rollouts_scanned"] == 1
    assert batch.stats["turns"] == 1
    rendered = _serialized(list(batch.turns))
    assert "Visible rollout prompt" in rendered
    for marker in (
        "AUTH_STORE_MARKER",
        "CONFIG_STORE_MARKER",
        "HISTORY_STORE_MARKER",
        "SQLITE_STORE_MARKER",
        "NON_JSONL_MARKER",
        "HIDDEN_FILE_MARKER",
        "HIDDEN_DIR_MARKER",
    ):
        assert marker not in rendered


def test_codex_limits_fail_closed(tmp_path: Path) -> None:
    root = tmp_path / "codex"
    write_session(
        root,
        "session-001",
        [
            message_record("user", "Prompt one"),
            message_record("assistant", "Answer one"),
            message_record("user", "Prompt two"),
        ],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(root, limits=LimitsConfig(max_snapshot_records=2))
    assert excinfo.value.reason == "DOCUMENT_LIMIT"

    second = tmp_path / "codex-two"
    write_session(
        second,
        "session-001",
        [message_record("user", "Prompt one")],
    )
    write_session(
        second,
        "session-002",
        [message_record("user", "Prompt two")],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(second, limits=LimitsConfig(max_documents_per_source=1))
    assert excinfo.value.reason == "DOCUMENT_LIMIT"

    with pytest.raises(CoreError) as excinfo:
        _collect(root, limits=LimitsConfig(max_file_bytes=16))
    assert excinfo.value.reason == "FILE_TOO_LARGE"


def test_codex_screening_presets_use_shared_engine(tmp_path: Path) -> None:
    token = synthetic_token()
    root = tmp_path / "codex"
    write_session(
        root,
        "session-clean",
        [
            message_record("user", "Synthetic clean prompt."),
            message_record("assistant", "Synthetic clean answer."),
        ],
    )
    write_session(
        root,
        "session-secret",
        [
            message_record("user", f"Prompt exposing {token} value."),
            message_record("assistant", f"Answer exposing {token} value."),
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


def test_codex_screening_selection_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "codex"
    write_session(
        root,
        "session-001",
        [message_record("user", "Synthetic prompt")],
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


def test_codex_tombstoned_session_is_skipped_before_payload_validation(
    tmp_path: Path,
) -> None:
    marker = "SYNTHETIC_TOMBSTONE_MARKER"
    root = tmp_path / "codex"
    meta = json.dumps(session_meta_record("session-tombstoned"))
    write_rollout(
        root,
        "sessions/2026/01/02/rollout-session-tombstoned.jsonl",
        lines=[meta, "{not valid json " + marker],
    )
    write_rollout(
        root,
        "sessions/2026/01/02/rollout-session-tombstoned-old.jsonl",
        [
            session_meta_record(
                "session-tombstoned-old", cli_version="0.176.0"
            ),
            message_record("user", marker),
        ],
    )
    write_session(
        root,
        "session-clean",
        [message_record("user", "Synthetic clean prompt")],
    )
    tombstones = TombstoneStore(tmp_path / "tombstones.json")
    tombstones.add("silo-a", "session-tombstoned", reason="synthetic-tombstone")
    tombstones.add(
        "silo-a", "session-tombstoned-old", reason="synthetic-tombstone"
    )
    batch = _collect(root, tombstones=tombstones)
    assert [state.session_id for state in batch.session_states] == [
        "session-clean"
    ]
    assert batch.stats["tombstoned_sessions"] == 2
    assert batch.stats["rollouts_scanned"] == 3
    assert batch.counters.skipped == 2
    assert "TOMBSTONED_SESSION_SKIPPED" in batch.warnings
    assert marker not in _serialized(list(batch.turns))


def test_codex_source_tree_is_not_mutated(tmp_path: Path) -> None:
    token = synthetic_token()
    root = tmp_path / "codex"
    write_session(
        root,
        "session-001",
        [
            message_record("user", f"Synthetic prompt with {token}."),
            message_record("assistant", [tool_block()]),
        ],
    )
    before = snapshot_tree(root)
    _collect(root)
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


def test_codex_splits_on_lf_only_preserving_unicode_separators(
    tmp_path: Path,
) -> None:
    root = tmp_path / "codex"
    text = "Before\u2028Middle\u2029Next\u0085End"
    meta = json.dumps(session_meta_record("session-001"))
    line = json.dumps(
        message_record("user", [text_block(text, "input_text")]),
        ensure_ascii=False,
    )
    path = (
        root
        / "sessions"
        / "2026"
        / "01"
        / "02"
        / "rollout-session-001.jsonl"
    )
    path.parent.mkdir(parents=True)
    path.write_text(meta + "\n" + line + "\r\n", encoding="utf-8")
    batch = _collect(root)
    assert batch.stats["turns"] == 1
    assert batch.turns[0].prompt == text


def test_codex_flows_through_config_cli_and_index_build(tmp_path: Path) -> None:
    token = synthetic_token()
    root = tmp_path / "codex"
    write_session(
        root,
        "session-clean",
        [
            message_record("user", "Synthetic clean question."),
            message_record("assistant", "Synthetic clean answer."),
        ],
    )
    write_session(
        root,
        "session-secret",
        [
            message_record("user", f"Prompt carrying {token} inside."),
            message_record("assistant", f"Answer carrying {token} inside."),
        ],
    )
    config = write_config(
        tmp_path,
        sources=[
            {
                "id": "codex-adapter",
                "kind": "session",
                "connector": "firstparty.codex",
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
        "firstparty.codex"
    ]

    output = io.StringIO()
    with redirect_stdout(output):
        code = cli_main(["validate-config", "--config", str(config), "--json"])
    assert code == 0
    payload = json.loads(output.getvalue())
    assert [source["connector"] for source in payload["sources"]] == [
        "firstparty.codex"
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
    assert connectors == {"codex-adapter": "firstparty.codex"}
    assert token not in plan_output.getvalue()

    work = tmp_path / "index-work"
    report = run_index_cycle(config_path=config, work_dir=work, activate=False)
    assert report["status"] == "BUILD_ONLY", report
    reader = SQLiteIndexReader(
        work / "generations" / report["build_id"] / "context_index.db",
        policy=None,
    )
    try:
        documents = list(reader.all_documents())
        turns = list(reader.all_turns())
        source_states = list(reader.source_states())
        session_states = list(reader.session_source_states())
    finally:
        reader.close()
    assert documents == []
    assert {state.connector for state in source_states} == {
        "firstparty.codex"
    }
    assert {state.session_id for state in session_states} == {
        "session-clean",
        "session-secret",
    }
    rendered_turns = json.dumps(
        [turn.to_dict() for turn in turns], sort_keys=True
    )
    assert token not in rendered_turns
    assert "[REDACTED_TOKEN]" in rendered_turns


def test_codex_config_screening_guardrails_fail_config_validation(
    tmp_path: Path,
) -> None:
    root = tmp_path / "codex"
    write_session(
        root,
        "session-001",
        [message_record("user", "Synthetic prompt")],
    )
    config = write_config(
        tmp_path,
        sources=[
            {
                "id": "codex-adapter",
                "kind": "session",
                "connector": "firstparty.codex",
                "root": str(root),
                "options": {"screening_preset": "permissive"},
            }
        ],
    )
    with pytest.raises(ConfigError) as excinfo:
        load_config(config)
    assert excinfo.value.reason == "SCREENING_PERMISSIVE_ACK_REQUIRED"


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


def test_codex_cancellation_is_checked_during_scan_and_parse(
    tmp_path: Path,
) -> None:
    root = tmp_path / "codex"
    write_session(
        root,
        "session-001",
        [
            message_record("user", "Prompt one"),
            message_record("assistant", "Answer one"),
            message_record("user", "Prompt two"),
        ],
    )
    for fail_at in (1, 6):
        token = _RaisingCancellation(fail_at=fail_at)
        with pytest.raises(_Cancelled):
            _collect(root, cancellation=token)
        assert token.calls == fail_at

    probe_token = _RaisingCancellation(fail_at=10)
    with pytest.raises(_Cancelled):
        _collect(root, cancellation=probe_token)
    assert probe_token.calls == 10
