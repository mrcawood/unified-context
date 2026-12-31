"""Synthetic tests for the first-party omp session adapter."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from tests.integration.adapters.omp_fixtures import (
    DEFAULT_SESSION_TIMESTAMP,
    message_blocks,
    message_record,
    non_message_record,
    session_path,
    session_record,
    snapshot_tree,
    synthetic_token,
    text_block,
    thinking_block,
    tool_call_block,
    write_records,
    write_session,
)
from tests.session_support import write_config
from unified_context_adapters import OmpTranscriptAdapter
from unified_context_core.cli import main as cli_main
from unified_context_core.config import load_config
from unified_context_core.connectors.registry import (
    collect_source,
    default_connector_registry,
)
from unified_context_core.conformance.runner import FixedClock, load_profile
from unified_context_core.errors import CoreError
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
    source_id: str = "omp-main",
):
    source = SourceConfig(
        id=source_id,
        kind="session",
        connector="firstparty.omp",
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


def _write_full_tree(root: Path) -> None:
    write_session(
        root,
        "project-beta",
        "session-z",
        [
            session_record("session-z"),
            message_record(
                "user",
                [text_block("Beta prompt")],
                timestamp="2026-01-06T09:00:00+00:00",
            ),
            message_record("assistant", [text_block("Beta answer")]),
        ],
    )
    write_session(
        root,
        "project-alpha",
        "session-b",
        [
            session_record("session-b"),
            message_record("user", [text_block("B prompt")]),
            message_blocks("assistant", [thinking_block(), tool_call_block()]),
            message_record(
                "toolResult",
                [text_block("SYNTHETIC_TOOL_RESULT_MARKER")],
            ),
            message_blocks(
                "assistant",
                [text_block("Part one"), text_block("Part two")],
            ),
            message_blocks("assistant", [thinking_block("SYNTHETIC_EMPTY_THINKING")]),
            non_message_record("title_change", title="SYNTHETIC_TITLE_MARKER"),
            non_message_record("model_change", modelId="SYNTHETIC_MODEL_MARKER"),
            non_message_record("future_event", payload="SYNTHETIC_FUTURE_MARKER"),
            message_record("user", [text_block("B follow-up")]),
        ],
    )
    write_session(
        root,
        "project-alpha",
        "session-a",
        [
            session_record("session-a"),
            message_record("user", [text_block("A prompt")]),
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "content": "String content variant",
                    "extra": {"ignored": True},
                },
                "runtime": {"synthetic": True},
            },
        ],
    )


def test_omp_parses_sessions_ordering_identity_and_stats(tmp_path: Path) -> None:
    root = tmp_path / "omp"
    _write_full_tree(root)

    batch = _collect(root)
    assert batch.documents == ()
    assert [state.session_id for state in batch.session_states] == [
        "session-a",
        "session-b",
        "session-z",
    ]
    assert [(turn.session_id, turn.turn_index) for turn in batch.turns] == [
        ("session-a", 1),
        ("session-a", 2),
        ("session-b", 1),
        ("session-b", 4),
        ("session-b", 9),
        ("session-z", 1),
        ("session-z", 2),
    ]
    by_key = {(turn.session_id, turn.turn_index): turn for turn in batch.turns}
    assert by_key[("session-a", 1)].prompt == "A prompt"
    assert by_key[("session-a", 1)].summary == ""
    assert by_key[("session-a", 2)].prompt == ""
    assert by_key[("session-a", 2)].summary == "String content variant"
    assert by_key[("session-a", 2)].low_value is False
    assert by_key[("session-b", 4)].summary == "Part one\n\nPart two"
    assert by_key[("session-b", 9)].prompt == "B follow-up"
    assert by_key[("session-z", 1)].timestamp == "2026-01-06T09:00:00+00:00"
    assert by_key[("session-a", 1)].timestamp is None
    assert by_key[("session-a", 1)].uri == "ucturn:v1:silo-a:session-a:1"
    assert (
        by_key[("session-a", 1)].session_uri == "ucsession:v1:silo-a:session-a"
    )
    assert by_key[("session-a", 1)].title == "omp / project-alpha / session-a"
    identifiers = {
        item.kind: item.value for item in by_key[("session-a", 1)].identifiers
    }
    assert identifiers == {
        "omp_session": "session-a",
        "omp_project": "project-alpha",
        "omp_transcript": "agent/sessions/project-alpha/session-a.jsonl",
        "omp_record_index": "1",
        "omp_version": "3",
    }

    stats = batch.stats
    assert stats["transcripts_scanned"] == 3
    assert stats["sessions"] == 3
    assert stats["turns"] == 7
    assert stats["skipped_blocks"] == 3
    assert stats["skipped_records"] == 3
    assert stats["non_message_records_skipped"] == 3
    assert stats["tombstoned_sessions"] == 0
    assert stats["screening_excluded_sessions"] == 0
    assert stats["network_attempts"] == 0
    assert stats["screening_preset"] == "balanced"
    assert stats["required"] == 1
    assert batch.counters.scanned == 3
    assert batch.counters.indexed == 7
    assert batch.counters.skipped == 6
    assert "OMP_NON_TEXT_BLOCKS_SKIPPED" in batch.warnings
    assert "OMP_EMPTY_RECORDS_SKIPPED" in batch.warnings
    assert "OMP_NON_MESSAGE_RECORDS_SKIPPED" in batch.warnings
    assert "TOMBSTONED_SESSION_SKIPPED" not in batch.warnings
    assert batch.state.connector == "firstparty.omp"
    assert batch.state.connector_version == "1.0.0"
    assert batch.state.status == "OK"
    assert batch.state.record_count == 7
    assert batch.state.dirty is False
    assert batch.state.prune_outcome.status == "NOT_REQUESTED"
    assert batch.state.checkpoint_fingerprint
    assert batch.state.policy_fingerprint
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
            turn.content_sha256 == state.content_sha256 for turn in session_turns
        )
        assert state.source_instance == "omp-main"
        assert state.producer_id == "omp-main"
        assert state.complete is True
        assert len(state.source_revision) == 64
        assert state.observed_at == "2026-01-02T00:00:00+00:00"

    rendered = _serialized(list(batch.turns))
    for ignored in (
        "SYNTHETIC_TOOL_RESULT_MARKER",
        "SYNTHETIC_TITLE_MARKER",
        "SYNTHETIC_MODEL_MARKER",
        "SYNTHETIC_FUTURE_MARKER",
        "SYNTHETIC_EMPTY_THINKING",
        "SYNTHETIC_THINKING_PAYLOAD",
        "synthetic-workspace-marker",
        str(root),
    ):
        assert ignored not in rendered

    again = _collect(root)
    assert again.to_dict() == batch.to_dict()
    assert _collect(root).to_dict() == batch.to_dict()


def test_omp_ignores_non_transcript_entries_and_dotfiles(tmp_path: Path) -> None:
    root = tmp_path / "omp"
    write_session(
        root,
        "project-alpha",
        "session-001",
        [
            session_record("session-001"),
            message_record("user", [text_block("Visible prompt")]),
        ],
    )
    project_dir = root / "agent" / "sessions" / "project-alpha"
    blob_dir = project_dir / "session-001.blobs"
    blob_dir.mkdir(parents=True)
    write_records(
        blob_dir / "blob.jsonl",
        [message_record("user", [text_block("NESTED_BLOB_MARKER")])],
    )
    nested_dir = project_dir / "nested"
    nested_dir.mkdir()
    write_records(
        nested_dir / "deep.jsonl",
        [message_record("user", [text_block("NESTED_DIR_MARKER")])],
    )
    (project_dir / "notes.txt").write_text("NON_JSONL_MARKER\n", encoding="utf-8")
    write_records(
        project_dir / ".hidden.jsonl",
        [
            session_record("hidden-session"),
            message_record("user", [text_block("HIDDEN_FILE_MARKER")]),
        ],
    )
    hidden_project = root / "agent" / "sessions" / ".hidden-project"
    hidden_project.mkdir()
    write_records(
        hidden_project / "session-hidden.jsonl",
        [
            session_record("hidden-project-session"),
            message_record("user", [text_block("HIDDEN_PROJECT_MARKER")]),
        ],
    )
    (root / "agent" / "sessions" / "state.json").write_text(
        "{\"marker\": \"STATE_FILE_MARKER\"}\n", encoding="utf-8"
    )

    batch = _collect(root)
    assert batch.stats["transcripts_scanned"] == 1
    assert [state.session_id for state in batch.session_states] == ["session-001"]
    assert batch.stats["turns"] == 1
    rendered = _serialized(list(batch.turns))
    for marker in (
        "NESTED_BLOB_MARKER",
        "NESTED_DIR_MARKER",
        "NON_JSONL_MARKER",
        "HIDDEN_FILE_MARKER",
        "HIDDEN_PROJECT_MARKER",
        "STATE_FILE_MARKER",
    ):
        assert marker not in rendered


def test_omp_jsonl_splits_on_lf_only_preserving_unicode_separators(
    tmp_path: Path,
) -> None:
    root = tmp_path / "omp"
    text = "Before\u2028Middle\u2029Next\u0085End"
    header = json.dumps(session_record("session-001"), sort_keys=True)
    line = json.dumps(
        message_record("user", [text_block(text)]), ensure_ascii=False
    )
    write_session(
        root,
        "project-alpha",
        "session-001",
        raw=(header + "\n" + line + "\r\n").encode("utf-8"),
    )
    batch = _collect(root)
    assert batch.stats["turns"] == 1
    assert batch.turns[0].prompt == text


def test_omp_tombstoned_sessions_skip_before_payload_validation(
    tmp_path: Path,
) -> None:
    root = tmp_path / "omp"
    write_session(
        root,
        "project-alpha",
        "session-header-tomb",
        lines=[
            json.dumps(session_record("session-header-tomb"), sort_keys=True),
            "{not valid json SYNTHETIC_TOMBSTONE_MARKER",
        ],
    )
    write_session(
        root,
        "project-alpha",
        "session-file-tomb",
        lines=["{not valid json SYNTHETIC_FILE_TOMBSTONE_MARKER"],
    )
    write_session(
        root,
        "project-alpha",
        "session-clean",
        [
            session_record("session-clean"),
            message_record("user", [text_block("Synthetic clean prompt")]),
        ],
    )
    tombstones = TombstoneStore(tmp_path / "tombstones.json")
    tombstones.add("silo-a", "session-header-tomb", reason="synthetic-tombstone")
    tombstones.add("silo-a", "session-file-tomb", reason="synthetic-tombstone")
    batch = _collect(root, tombstones=tombstones)
    assert [state.session_id for state in batch.session_states] == [
        "session-clean"
    ]
    assert batch.stats["tombstoned_sessions"] == 2
    assert batch.stats["transcripts_scanned"] == 3
    assert batch.counters.skipped == 2
    assert "TOMBSTONED_SESSION_SKIPPED" in batch.warnings
    rendered = _serialized(list(batch.turns))
    assert "SYNTHETIC_TOMBSTONE_MARKER" not in rendered
    assert "SYNTHETIC_FILE_TOMBSTONE_MARKER" not in rendered


@pytest.mark.parametrize(
    "lines",
    [
        [
            json.dumps(session_record("session-bad"), sort_keys=True),
            '{"type": "message", "message": {"role": "user", "content": '
            '[{"type": "text", "text": "SYNTHETIC_MARKER"}]}',
        ],
        [
            json.dumps(session_record("session-bad"), sort_keys=True),
            "[1, 2, 3]",
        ],
        [
            json.dumps(session_record("session-bad"), sort_keys=True),
            '"SYNTHETIC_MARKER"',
        ],
    ],
)
def test_omp_malformed_lines_fail_closed_content_safe(
    tmp_path: Path, lines: list[str]
) -> None:
    root = tmp_path / "omp"
    write_session(root, "project-alpha", "session-bad", lines=lines)
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "OMP_RECORD_INVALID"
    payload = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert "SYNTHETIC_MARKER" not in str(excinfo.value)
    assert "SYNTHETIC_MARKER" not in payload
    assert str(tmp_path) not in payload
    assert excinfo.value.to_dict()["error"]["code"] == "POLICY_VIOLATION"


@pytest.mark.parametrize(
    "bad_record",
    [
        {"message": {"role": "user", "content": "SYNTHETIC_MARKER"}},
        {"type": 7, "message": {"role": "user", "content": "SYNTHETIC_MARKER"}},
        {"type": "", "message": {"role": "user", "content": "SYNTHETIC_MARKER"}},
        {"type": "message"},
        {"type": "message", "message": "SYNTHETIC_MARKER"},
        {"type": "message", "message": {"content": "SYNTHETIC_MARKER"}},
        {
            "type": "message",
            "message": {"role": 7, "content": "SYNTHETIC_MARKER"},
        },
        {
            "type": "message",
            "message": {"role": "", "content": "SYNTHETIC_MARKER"},
        },
        {
            "type": "message",
            "message": {"role": "user", "content": 5},
        },
        {
            "type": "message",
            "message": {"role": "user", "content": None},
        },
        {
            "type": "message",
            "message": {"role": "user", "content": ["SYNTHETIC_MARKER"]},
        },
        {
            "type": "message",
            "message": {
                "role": "user",
                "content": [{"text": "SYNTHETIC_MARKER"}],
            },
        },
        {
            "type": "message",
            "message": {
                "role": "user",
                "content": [{"type": 5, "text": "SYNTHETIC_MARKER"}],
            },
        },
        {
            "type": "message",
            "message": {
                "role": "user",
                "content": [{"type": "", "text": "SYNTHETIC_MARKER"}],
            },
        },
        {
            "type": "message",
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": 123}],
            },
        },
        {
            "type": "message",
            "message": {"role": "user", "content": "SYNTHETIC_MARKER"},
            "timestamp": "not-a-timestamp",
        },
        {
            "type": "message",
            "message": {"role": "user", "content": "SYNTHETIC_MARKER"},
            "timestamp": "2026-01-05T10:00:00",
        },
        {
            "type": "message",
            "message": {"role": "user", "content": "SYNTHETIC_MARKER"},
            "timestamp": 5,
        },
    ],
)
def test_omp_unsupported_record_shapes_fail_closed_content_safe(
    tmp_path: Path, bad_record: dict[str, object]
) -> None:
    root = tmp_path / "omp"
    write_session(
        root,
        "project-alpha",
        "session-bad",
        [session_record("session-bad"), bad_record],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "OMP_RECORD_INVALID"
    payload = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert "SYNTHETIC_MARKER" not in str(excinfo.value)
    assert "SYNTHETIC_MARKER" not in payload
    assert str(tmp_path) not in payload


def test_omp_invalid_utf8_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "omp"
    write_session(root, "project-alpha", "session-bin", raw=b"\xff\xfe\x00bad")
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "OMP_RECORD_INVALID"
    assert excinfo.value.code == "POLICY_VIOLATION"


@pytest.mark.parametrize(
    "header",
    [
        {"type": "session", "version": 2, "id": "session-bad"},
        {"type": "session", "version": 4, "id": "session-bad"},
        {"type": "session", "version": "3", "id": "session-bad"},
        {"type": "session", "version": True, "id": "session-bad"},
        {"type": "session", "id": "session-bad"},
    ],
)
def test_omp_unsupported_session_version_fails_closed(
    tmp_path: Path, header: dict[str, object]
) -> None:
    root = tmp_path / "omp"
    write_session(root, "project-alpha", "session-bad", [header])
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "OMP_VERSION_UNSUPPORTED"


@pytest.mark.parametrize(
    "records",
    [
        [message_record("user", [text_block("SYNTHETIC_MARKER")])],
        [session_record("")],
        [session_record(7)],
        [session_record("session-bad"), session_record("session-bad")],
        [
            session_record("session-bad"),
            {"type": "session", "version": 2, "id": "session-other"},
        ],
    ],
)
def test_omp_session_header_layout_failures(
    tmp_path: Path, records: list[dict[str, object]]
) -> None:
    root = tmp_path / "omp"
    write_session(root, "project-alpha", "session-bad", records)
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    expected = (
        "OMP_LAYOUT_INVALID"
        if len(records) > 1 and records[1].get("type") == "session"
        else "OMP_RECORD_INVALID"
    )
    assert excinfo.value.reason == expected
    payload = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert "SYNTHETIC_MARKER" not in payload


def test_omp_duplicate_session_ids_fail_closed(tmp_path: Path) -> None:
    root = tmp_path / "omp"
    for project in ("project-alpha", "project-beta"):
        write_session(
            root,
            project,
            f"file-{project}",
            [
                session_record("session-001"),
                message_record("user", [text_block("Synthetic prompt")]),
            ],
        )
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "OMP_SESSION_DUPLICATE"


def test_omp_layout_and_option_errors_fail_closed(tmp_path: Path) -> None:
    missing_agent = tmp_path / "missing-agent"
    missing_agent.mkdir()
    with pytest.raises(CoreError) as excinfo:
        _collect(missing_agent)
    assert excinfo.value.reason == "OMP_LAYOUT_INVALID"

    missing_sessions = tmp_path / "missing-sessions"
    (missing_sessions / "agent").mkdir(parents=True)
    with pytest.raises(CoreError) as excinfo:
        _collect(missing_sessions)
    assert excinfo.value.reason == "OMP_LAYOUT_INVALID"

    agent_file = tmp_path / "agent-file"
    agent_file.mkdir()
    (agent_file / "agent").write_text("synthetic\n", encoding="utf-8")
    with pytest.raises(CoreError) as excinfo:
        _collect(agent_file)
    assert excinfo.value.reason == "OMP_LAYOUT_INVALID"

    sessions_file = tmp_path / "sessions-file"
    (sessions_file / "agent").mkdir(parents=True)
    (sessions_file / "agent" / "sessions").write_text(
        "synthetic\n", encoding="utf-8"
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(sessions_file)
    assert excinfo.value.reason == "OMP_LAYOUT_INVALID"

    valid = tmp_path / "valid"
    write_session(
        valid,
        "project-alpha",
        "session-001",
        [
            session_record("session-001"),
            message_record("user", [text_block("Synthetic prompt")]),
        ],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(valid, options={"mode": "DELTA"})
    assert excinfo.value.reason == "SOURCE_MODE_UNSUPPORTED"
    with pytest.raises(CoreError) as excinfo:
        _collect(valid, options={"mode": "sideways"})
    assert excinfo.value.reason == "SOURCE_MODE_INVALID"
    with pytest.raises(CoreError) as excinfo:
        _collect(valid, options={"include_blobs": True})
    assert excinfo.value.reason == "SOURCE_OPTION_UNSUPPORTED"
    with pytest.raises(CoreError) as excinfo:
        _collect(tmp_path / "missing-root")
    assert excinfo.value.reason == "SOURCE_UNAVAILABLE"
    assert excinfo.value.code == "SOURCE_UNAVAILABLE"

    root_file = tmp_path / "root-file"
    root_file.write_text("synthetic\n", encoding="utf-8")
    with pytest.raises(CoreError) as excinfo:
        _collect(root_file)
    assert excinfo.value.reason == "SOURCE_UNAVAILABLE"
    assert excinfo.value.code == "SOURCE_UNAVAILABLE"

    empty = tmp_path / "empty"
    (empty / "agent" / "sessions").mkdir(parents=True)
    empty_batch = _collect(empty)
    assert empty_batch.stats["sessions"] == 0
    assert empty_batch.stats["transcripts_scanned"] == 0
    assert empty_batch.turns == ()
    assert empty_batch.completeness.complete is True


def test_omp_limits_fail_closed(tmp_path: Path) -> None:
    root = tmp_path / "omp"
    write_session(
        root,
        "project-alpha",
        "session-001",
        [
            session_record("session-001"),
            message_record("user", [text_block("Prompt one")]),
            message_record("assistant", [text_block("Answer one")]),
            message_record("user", [text_block("Prompt two")]),
        ],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(root, limits=LimitsConfig(max_snapshot_records=2))
    assert excinfo.value.reason == "DOCUMENT_LIMIT"

    second = tmp_path / "omp-two"
    for name in ("session-001", "session-002"):
        write_session(
            second,
            "project-alpha",
            name,
            [
                session_record(name),
                message_record("user", [text_block("Prompt")]),
            ],
        )
    with pytest.raises(CoreError) as excinfo:
        _collect(second, limits=LimitsConfig(max_documents_per_source=1))
    assert excinfo.value.reason == "DOCUMENT_LIMIT"

    with pytest.raises(CoreError) as excinfo:
        _collect(root, limits=LimitsConfig(max_file_bytes=16))
    assert excinfo.value.reason == "FILE_TOO_LARGE"


def test_omp_screening_presets_use_shared_engine(tmp_path: Path) -> None:
    token = synthetic_token()
    root = tmp_path / "omp"
    write_session(
        root,
        "project-alpha",
        "session-clean",
        [
            session_record("session-clean"),
            message_record("user", [text_block("Synthetic clean prompt.")]),
            message_record("assistant", [text_block("Synthetic clean answer.")]),
        ],
    )
    write_session(
        root,
        "project-alpha",
        "session-secret",
        [
            session_record("session-secret"),
            message_record(
                "user", [text_block(f"Prompt exposing {token} value.")]
            ),
            message_record(
                "assistant", [text_block(f"Answer exposing {token} value.")]
            ),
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


def test_omp_screening_selection_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "omp"
    write_session(
        root,
        "project-alpha",
        "session-001",
        [
            session_record("session-001"),
            message_record("user", [text_block("Synthetic prompt")]),
        ],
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


def test_omp_rejects_reduction_policy_option_content_safely(
    tmp_path: Path,
) -> None:
    root = tmp_path / "omp"
    write_session(
        root,
        "project-alpha",
        "session-001",
        [
            session_record("session-001"),
            message_record("user", [text_block("Synthetic prompt")]),
        ],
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


def test_omp_source_tree_is_not_mutated(tmp_path: Path) -> None:
    token = synthetic_token()
    root = tmp_path / "omp"
    write_session(
        root,
        "project-alpha",
        "session-001",
        [
            session_record("session-001"),
            message_record("user", [text_block(f"Synthetic prompt with {token}.")]),
            message_blocks("assistant", [thinking_block(), tool_call_block()]),
        ],
    )
    blob_dir = root / "agent" / "sessions" / "project-alpha" / "session-001.blobs"
    blob_dir.mkdir(parents=True)
    (blob_dir / "blob.bin").write_text("synthetic blob\n", encoding="utf-8")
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


def test_omp_registry_config_and_index_build_path(tmp_path: Path) -> None:
    registry = default_connector_registry()
    assert "firstparty.omp" in registry.ids()
    adapter = registry.resolve("firstparty.omp")
    assert isinstance(adapter, OmpTranscriptAdapter)
    descriptor = adapter.describe()
    assert descriptor.id == "firstparty.omp"
    assert descriptor.source_kinds == ("session",)
    assert descriptor.network_access is False
    assert descriptor.mutates_sources is False
    assert descriptor.capabilities == frozenset(
        {
            "full_snapshot",
            "agent_transcript",
            "containment_safe_transcripts",
            "tombstone_filtered",
            "screening_presets",
        }
    )
    wrong_kind = SourceConfig(
        id="omp-as-kb", kind="kb", connector="firstparty.omp"
    )
    with pytest.raises(CoreError) as excinfo:
        registry.for_source(wrong_kind)
    assert excinfo.value.reason == "CONNECTOR_KIND_MISMATCH"

    token = synthetic_token()
    root = tmp_path / "omp"
    write_session(
        root,
        "project-alpha",
        "session-clean",
        [
            session_record("session-clean"),
            message_record("user", [text_block("Synthetic clean question.")]),
            message_record("assistant", [text_block("Synthetic clean answer.")]),
        ],
    )
    write_session(
        root,
        "project-alpha",
        "session-secret",
        [
            session_record("session-secret"),
            message_record(
                "user", [text_block(f"Prompt carrying {token} inside.")]
            ),
            message_blocks("assistant", [tool_call_block()]),
            message_record(
                "assistant", [text_block(f"Answer carrying {token} inside.")]
            ),
        ],
    )
    config = write_config(
        tmp_path,
        sources=[
            {
                "id": "omp-adapter",
                "kind": "session",
                "connector": "firstparty.omp",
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
        "firstparty.omp"
    ]

    output = io.StringIO()
    with redirect_stdout(output):
        code = cli_main(["validate-config", "--config", str(config), "--json"])
    assert code == 0
    payload = json.loads(output.getvalue())
    assert [source["connector"] for source in payload["sources"]] == [
        "firstparty.omp"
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
    assert connectors == {"omp-adapter": "firstparty.omp"}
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
    assert {state.connector for state in source_states} == {"firstparty.omp"}
    assert {state.session_id for state in session_states} == {
        "session-clean",
        "session-secret",
    }
    rendered_turns = json.dumps(
        [turn.to_dict() for turn in turns], sort_keys=True
    )
    assert token not in rendered_turns
    assert "[REDACTED_TOKEN]" in rendered_turns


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


def test_omp_cancellation_is_checked_during_scan_parse_and_emit(
    tmp_path: Path,
) -> None:
    root = tmp_path / "omp"
    write_session(
        root,
        "project-alpha",
        "session-001",
        [
            session_record("session-001"),
            message_record("user", [text_block("Prompt one")]),
            message_record("assistant", [text_block("Answer one")]),
            message_record("user", [text_block("Prompt two")]),
        ],
    )
    scan_token = _RaisingCancellation(fail_at=1)
    with pytest.raises(_Cancelled):
        _collect(root, cancellation=scan_token)
    assert scan_token.calls == 1

    parse_token = _RaisingCancellation(fail_at=5)
    with pytest.raises(_Cancelled):
        _collect(root, cancellation=parse_token)
    assert parse_token.calls == 5

    emit_token = _RaisingCancellation(fail_at=9)
    with pytest.raises(_Cancelled):
        _collect(root, cancellation=emit_token)
    assert emit_token.calls == 9


def test_omp_default_session_timestamp_constant_is_valid() -> None:
    # Guard the fixture helper against a naive timestamp regression.
    from datetime import datetime

    assert datetime.fromisoformat(DEFAULT_SESSION_TIMESTAMP).tzinfo is not None
    assert session_path(Path("root"), "proj", "sess").as_posix() == (
        "root/agent/sessions/proj/sess.jsonl"
    )
