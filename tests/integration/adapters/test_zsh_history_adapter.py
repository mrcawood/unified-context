"""Synthetic tests for the first-party zsh-history snapshot adapter."""

from __future__ import annotations

from contextlib import contextmanager, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path

import pytest

from tests.integration.adapters.shell_history_fixtures import (
    history_session_id,
    metafy_bytes,
    snapshot_tree,
    synthetic_token,
    write_history,
    write_zsh_history,
    zsh_extended,
    zsh_metafied_line,
)
from tests.session_support import write_config
from unified_context_adapters import ZshHistoryAdapter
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
    source_id: str = "zsh-history-main",
):
    source = SourceConfig(
        id=source_id,
        kind="session",
        connector="firstparty.zsh-history",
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


def test_zsh_history_parses_extended_and_plain_records(
    tmp_path: Path,
) -> None:
    root = tmp_path / "zsh"
    first = write_zsh_history(
        root / "b-snapshot.zsh_history",
        [
            zsh_extended(1767600100, 5, "git status"),
            "plain command",
            zsh_extended(1767600200, 0, "make test"),
        ],
    )
    second = write_zsh_history(
        root / "a-snapshot.zsh_history",
        [
            "pwd",
            "",
            zsh_extended(1767600000, 123, "echo one"),
            "   ",
        ],
    )
    write_history(root / ".hidden.zsh_history", b"\xffSYNTHETIC_HIDDEN\n")
    (root / ".hidden-dir").mkdir()
    (root / "notes.txt").write_text("SYNTHETIC_NOTES_MARKER\n", encoding="utf-8")

    batch = _collect(root)
    sid_a = history_session_id("a-snapshot.zsh_history")
    sid_b = history_session_id("b-snapshot.zsh_history")
    titles = {
        sid_a: "zsh / a-snapshot.zsh_history",
        sid_b: "zsh / b-snapshot.zsh_history",
    }
    assert batch.documents == ()
    assert [state.session_id for state in batch.session_states] == [
        sid_a,
        sid_b,
    ]
    assert [(turn.session_id, turn.turn_index) for turn in batch.turns] == [
        (sid_a, 0),
        (sid_a, 1),
        (sid_b, 0),
        (sid_b, 1),
        (sid_b, 2),
    ]
    by_key = {(turn.session_id, turn.turn_index): turn for turn in batch.turns}
    assert by_key[(sid_a, 0)].prompt == "pwd"
    assert by_key[(sid_a, 0)].timestamp is None
    assert by_key[(sid_a, 1)].prompt == "echo one"
    assert (
        by_key[(sid_a, 1)].timestamp
        == "2026-01-05T08:00:00+00:00"
    )
    assert by_key[(sid_b, 0)].prompt == "git status"
    assert (
        by_key[(sid_b, 0)].timestamp
        == "2026-01-05T08:01:40+00:00"
    )
    assert by_key[(sid_b, 1)].prompt == "plain command"
    assert by_key[(sid_b, 1)].timestamp is None
    assert by_key[(sid_b, 2)].prompt == "make test"
    assert (
        by_key[(sid_b, 2)].timestamp
        == "2026-01-05T08:03:20+00:00"
    )
    for turn in batch.turns:
        assert turn.summary == ""
        assert turn.title == titles[turn.session_id]
        assert turn.files == ()
        assert turn.artifacts == ()
        assert turn.low_value is False
        assert len(turn.content_sha256) == 64
    assert (
        by_key[(sid_a, 0)].uri
        == f"ucturn:v1:silo-a:{sid_a}:0"
    )
    assert (
        by_key[(sid_a, 0)].session_uri
        == f"ucsession:v1:silo-a:{sid_a}"
    )
    identifiers = {
        item.kind: item.value
        for item in by_key[(sid_b, 0)].identifiers
    }
    assert identifiers == {
        "zsh_history_session": sid_b,
        "zsh_history_file": sid_b,
        "zsh_history_line": "1",
    }

    stats = batch.stats
    assert stats["files_scanned"] == 2
    assert stats["sessions"] == 2
    assert stats["turns"] == 5
    assert stats["tombstoned_sessions"] == 0
    assert stats["screening_excluded_sessions"] == 0
    assert stats["network_attempts"] == 0
    assert stats["required"] == 1
    assert stats["screening_preset"] == "balanced"
    assert batch.counters.scanned == 2
    assert batch.counters.indexed == 5
    assert batch.counters.skipped == 0
    assert batch.warnings == ()
    assert batch.state.connector == "firstparty.zsh-history"
    assert batch.state.connector_version == "1.0.0"
    assert batch.state.status == "OK"
    assert batch.state.record_count == 5
    assert batch.mode == "FULL_SNAPSHOT"
    assert batch.completeness.complete is True
    assert batch.completeness.coverage == "full"
    assert batch.prune.status == "NOT_REQUESTED"

    revisions = {
        state.session_id: state.source_revision for state in batch.session_states
    }
    assert revisions[sid_a] == hashlib.sha256(
        second.read_bytes()
    ).hexdigest()
    assert revisions[sid_b] == hashlib.sha256(
        first.read_bytes()
    ).hexdigest()
    for state in batch.session_states:
        session_turns = [
            turn for turn in batch.turns if turn.session_id == state.session_id
        ]
        assert state.turn_count == len(session_turns)
        assert state.content_sha256 == session_turns[0].content_sha256
        assert all(
            turn.content_sha256 == state.content_sha256 for turn in session_turns
        )
        assert state.complete is True
        assert state.observed_at == "2026-01-02T00:00:00+00:00"

    rendered = json.dumps(batch.to_dict(), sort_keys=True)
    for marker in (
        "SYNTHETIC_NOTES_MARKER",
        "SYNTHETIC_HIDDEN",
        str(root),
    ):
        assert marker not in rendered

    again = _collect(root)
    assert again.to_dict() == batch.to_dict()
    strict = _collect(root, options={"screening_preset": "strict"})
    assert strict.state.checkpoint_fingerprint != batch.state.checkpoint_fingerprint


def test_zsh_history_multiline_escaped_newline_and_crlf(
    tmp_path: Path,
) -> None:
    root = tmp_path / "zsh"
    bs = b"\x5c"
    bs_text = chr(0x5C)
    content = (
        b': 1767600000:5;echo "line1' + bs + b'\n'
        b'line2"\n'
        b'echo "back' + bs * 3 + b'\n'
        b'slash"\n'
        b'plain line ' + bs + b'\r\n'
        b'continued\r\n'
        b'echo done\n'
    )
    write_history(root / "multiline.zsh_history", content)
    batch = _collect(root)
    assert [turn.prompt for turn in batch.turns] == [
        'echo "line1\nline2"',
        'echo "back' + bs_text * 2 + '\nslash"',
        "plain line \ncontinued",
        "echo done",
    ]
    assert batch.turns[0].timestamp == "2026-01-05T08:00:00+00:00"
    assert [turn.timestamp for turn in batch.turns[1:]] == [None, None, None]
    assert [turn.turn_index for turn in batch.turns] == [0, 1, 2, 3]
    identifiers = [
        {
            item.kind: item.value for item in turn.identifiers
        }["zsh_history_line"]
        for turn in batch.turns
    ]
    assert identifiers == ["1", "3", "5", "7"]


def test_zsh_history_metafied_and_raw_utf8_bytes_decode_safely(
    tmp_path: Path,
) -> None:
    root = tmp_path / "zsh"
    raw = bytearray()
    raw.extend(zsh_metafied_line("echo café", epoch=1767600000))
    # Raw UTF-8 containing 0x83 as a continuation byte must not be unmetafied.
    raw.extend("echo ă\n".encode("utf-8"))
    raw.extend(b"echo \xe2\x80\xa8still-one-line\n")
    # A single logical record mixing raw UTF-8 (0xC4 0x83) and metafied bytes
    # must preserve both representations.
    raw.extend(
        b": 1767600100:0;echo "
        + "ă".encode("utf-8")
        + b" "
        + metafy_bytes("café".encode("utf-8"))
        + b"\n"
    )
    write_history(root / "encoding.zsh_history", bytes(raw))
    batch = _collect(root)
    assert [turn.prompt for turn in batch.turns] == [
        "echo café",
        "echo ă",
        "echo \u2028still-one-line",
        "echo ă café",
    ]
    assert batch.turns[0].timestamp == "2026-01-05T08:00:00+00:00"
    assert batch.turns[1].timestamp is None
    assert batch.turns[3].timestamp == "2026-01-05T08:01:40+00:00"

    assert metafy_bytes("café".encode("utf-8")) == b"caf\x83\xe3\x83\x89"


def test_zsh_history_empty_root_and_zero_command_files(
    tmp_path: Path,
) -> None:
    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    batch = _collect(empty_root)
    assert batch.turns == ()
    assert batch.session_states == ()
    assert batch.warnings == ()
    assert batch.stats["files_scanned"] == 0
    assert batch.stats["sessions"] == 0
    assert batch.stats["turns"] == 0
    assert batch.completeness.complete is True

    zero_root = tmp_path / "zero"
    write_zsh_history(zero_root / "blank.zsh_history", ["", "   ", ""])
    write_history(
        zero_root / "empty-extended.zsh_history",
        b": 1767600000:0;\n: 1767600001:1;   \n",
    )
    zero_batch = _collect(zero_root)
    assert zero_batch.turns == ()
    assert [state.session_id for state in zero_batch.session_states] == [
        history_session_id("blank.zsh_history"),
        history_session_id("empty-extended.zsh_history"),
    ]
    assert all(state.turn_count == 0 for state in zero_batch.session_states)
    assert all(state.complete is True for state in zero_batch.session_states)
    assert all(len(state.content_sha256) == 64 for state in zero_batch.session_states)
    assert (
        zero_batch.session_states[0].content_sha256
        == zero_batch.session_states[1].content_sha256
    )
    assert zero_batch.completeness.complete is True


_BS = b"\x5c"


@pytest.mark.parametrize(
    "content",
    [
        b": abc:0;echo SYNTHETIC_MARKER\n",
        b": 1767600000;echo SYNTHETIC_MARKER\n",
        b": 1767600000:abc;echo SYNTHETIC_MARKER\n",
        b": 1767600000:0echo SYNTHETIC_MARKER\n",
        b": 999999999999999999999999999999:0;echo SYNTHETIC_MARKER\n",
        b": 1767600000:999999999999999999999999999999;echo SYNTHETIC_MARKER\n",
        b"echo SYNTHETIC_MARKER" + _BS,
        b"echo \x83",
        b"echo \xff SYNTHETIC_MARKER\n",
        b": 1767600000:0;echo " + _BS + b"\nSYNTHETIC_MARKER\x83",
    ],
)
def test_zsh_history_malformed_inputs_fail_closed_content_safe(
    tmp_path: Path, content: bytes
) -> None:
    root = tmp_path / "zsh"
    write_history(root / "broken.zsh_history", content)
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "ZSH_HISTORY_RECORD_INVALID"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert "SYNTHETIC_MARKER" not in rendered
    assert str(tmp_path) not in rendered
    assert excinfo.value.to_dict()["error"]["code"] == "POLICY_VIOLATION"


def test_zsh_history_layout_and_option_errors_fail_closed(tmp_path: Path) -> None:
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
    write_zsh_history(
        nested / "nested-dir" / "export.zsh_history", ["echo synthetic"]
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(nested)
    assert excinfo.value.reason == "ZSH_HISTORY_LAYOUT_INVALID"

    dir_suffix = tmp_path / "dir-suffix"
    (dir_suffix / "folder.zsh_history").mkdir(parents=True)
    with pytest.raises(CoreError) as excinfo:
        _collect(dir_suffix)
    assert excinfo.value.reason == "ZSH_HISTORY_LAYOUT_INVALID"

    ignored = tmp_path / "ignored"
    ignored.mkdir()
    (ignored / "notes.txt").write_text(
        "SYNTHETIC_LAYOUT_MARKER\n", encoding="utf-8"
    )
    ignored_batch = _collect(ignored)
    assert ignored_batch.stats["files_scanned"] == 0
    assert ignored_batch.turns == ()
    assert ignored_batch.completeness.complete is True

    valid = tmp_path / "valid"
    write_zsh_history(valid / "snapshot.zsh_history", ["echo synthetic"])
    with pytest.raises(CoreError) as excinfo:
        _collect(valid, options={"mode": "DELTA"})
    assert excinfo.value.reason == "SOURCE_MODE_UNSUPPORTED"
    with pytest.raises(CoreError) as excinfo:
        _collect(valid, options={"mode": "sideways"})
    assert excinfo.value.reason == "SOURCE_MODE_INVALID"
    with pytest.raises(CoreError) as excinfo:
        _collect(valid, options={"unknown_option": "SYNTHETIC_OPTION_MARKER"})
    assert excinfo.value.reason == "SOURCE_OPTION_UNSUPPORTED"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert "SYNTHETIC_OPTION_MARKER" not in rendered
    assert str(tmp_path) not in rendered

    marker = "SYNTHETIC_POLICY_PATH_MARKER"
    policy = tmp_path / f"{marker}.json"
    policy.write_text("{}", encoding="utf-8")
    with pytest.raises(CoreError) as excinfo:
        _collect(valid, options={"reduction_policy": str(policy)})
    assert excinfo.value.reason == "SOURCE_OPTION_UNSUPPORTED"
    assert (
        excinfo.value.payload.details.field == "source.options.reduction_policy"
    )
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert marker not in rendered
    assert str(tmp_path) not in rendered

    explicit_mode = _collect(valid, options={"mode": "FULL_SNAPSHOT"})
    assert explicit_mode.mode == "FULL_SNAPSHOT"
    assert explicit_mode.stats["turns"] == 1


def test_zsh_history_tombstone_skips_before_payload_validation(
    tmp_path: Path,
) -> None:
    root = tmp_path / "zsh"
    write_history(
        root / "bad.zsh_history",
        b": not-valid-header;SYNTHETIC_TOMBSTONE_MARKER\n",
    )
    write_zsh_history(root / "clean.zsh_history", ["echo clean"])
    tombstones = TombstoneStore(tmp_path / "tombstones.json")
    tombstones.add(
        "silo-a",
        history_session_id("bad.zsh_history"),
        reason="synthetic-tombstone",
    )
    batch = _collect(root, tombstones=tombstones)
    clean_id = history_session_id("clean.zsh_history")
    assert [state.session_id for state in batch.session_states] == [
        clean_id
    ]
    assert [turn.session_id for turn in batch.turns] == [clean_id]
    assert batch.stats["files_scanned"] == 2
    assert batch.stats["sessions"] == 1
    assert batch.stats["tombstoned_sessions"] == 1
    assert batch.counters.skipped == 1
    assert batch.warnings == ("TOMBSTONED_SESSION_SKIPPED",)
    rendered = json.dumps(batch.to_dict(), sort_keys=True)
    assert "SYNTHETIC_TOMBSTONE_MARKER" not in rendered


def test_zsh_history_symlinks_are_rejected_content_safely(tmp_path: Path) -> None:
    outside = tmp_path / "outside.zsh_history"
    write_zsh_history(outside, ["echo SYNTHETIC_OUTSIDE_MARKER"])

    linked_file = tmp_path / "linked-file"
    linked_file.mkdir()
    os.symlink(outside, linked_file / "link.zsh_history")
    with pytest.raises(CoreError) as excinfo:
        _collect(linked_file)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered
    assert "SYNTHETIC_OUTSIDE_MARKER" not in rendered

    root_link = tmp_path / "root-link"
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    os.symlink(outside_dir, root_link)
    with pytest.raises(CoreError) as excinfo:
        _collect(root_link)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"

    hidden_link = tmp_path / "hidden-link"
    write_zsh_history(hidden_link / "snapshot.zsh_history", ["echo synthetic"])
    os.symlink(outside, hidden_link / ".hidden.zsh_history")
    with pytest.raises(CoreError) as excinfo:
        _collect(hidden_link)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered
    assert "SYNTHETIC_OUTSIDE_MARKER" not in rendered

    real_parent = tmp_path / "real-parent"
    write_zsh_history(
        real_parent / "snapshots" / "snapshot.zsh_history", ["echo synthetic"]
    )
    linked_parent = tmp_path / "linked-parent"
    os.symlink(real_parent, linked_parent)
    with pytest.raises(CoreError) as excinfo:
        _collect(linked_parent / "snapshots")
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered


@contextmanager
def _unreadable(path: Path):
    original_mode = path.stat().st_mode & 0o777
    os.chmod(path, 0o000)
    try:
        yield
    finally:
        os.chmod(path, original_mode)


def test_zsh_history_unreadable_root_and_snapshot_fail_closed_content_safe(
    tmp_path: Path,
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root bypasses mode-based unreadable checks")
    root = tmp_path / "zsh"
    write_zsh_history(root / "snapshot.zsh_history", ["echo synthetic"])
    with _unreadable(root):
        with pytest.raises(CoreError) as excinfo:
            _collect(root)
    assert excinfo.value.reason == "SOURCE_UNAVAILABLE"
    assert excinfo.value.code == "SOURCE_UNAVAILABLE"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered
    assert "Permission denied" not in rendered

    snapshot = root / "snapshot.zsh_history"
    with _unreadable(snapshot):
        with pytest.raises(CoreError) as excinfo:
            _collect(root)
    assert excinfo.value.reason == "SOURCE_UNAVAILABLE"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered
    assert "Permission denied" not in rendered


def test_zsh_history_limits_fail_closed(tmp_path: Path) -> None:
    root = tmp_path / "zsh"
    write_zsh_history(root / "snapshot.zsh_history", ["echo one", "echo two"])
    with pytest.raises(CoreError) as excinfo:
        _collect(root, limits=LimitsConfig(max_snapshot_records=1))
    assert excinfo.value.reason == "DOCUMENT_LIMIT"

    two = tmp_path / "zsh-two"
    write_zsh_history(two / "first.zsh_history", ["echo one"])
    write_zsh_history(two / "second.zsh_history", ["echo two"])
    with pytest.raises(CoreError) as excinfo:
        _collect(two, limits=LimitsConfig(max_documents_per_source=1))
    assert excinfo.value.reason == "DOCUMENT_LIMIT"

    with pytest.raises(CoreError) as excinfo:
        _collect(root, limits=LimitsConfig(max_file_bytes=16))
    assert excinfo.value.reason == "FILE_TOO_LARGE"


def test_zsh_history_screening_presets_use_shared_engine(
    tmp_path: Path,
) -> None:
    token = synthetic_token()
    root = tmp_path / "zsh"
    write_zsh_history(
        root / "clean.zsh_history",
        [zsh_extended(1767600000, 0, "echo clean one"), "echo clean two"],
    )
    write_zsh_history(
        root / "secret.zsh_history",
        [zsh_extended(1767600100, 1, f"echo {token}"), f"printf {token}"],
    )

    balanced = _collect(root)
    assert balanced.stats["screening_preset"] == "balanced"
    assert balanced.stats["screening_excluded_sessions"] == 0
    assert len(balanced.session_states) == 2
    assert token not in json.dumps(balanced.to_dict(), sort_keys=True)
    assert "[REDACTED_TOKEN]" in _serialized(list(balanced.turns))

    strict = _collect(root, options={"screening_preset": "strict"})
    assert strict.stats["screening_preset"] == "strict"
    assert strict.stats["screening_excluded_sessions"] == 1
    assert [state.session_id for state in strict.session_states] == [
        history_session_id("clean.zsh_history")
    ]
    assert {turn.session_id for turn in strict.turns} == {
        history_session_id("clean.zsh_history")
    }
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


def test_zsh_history_screening_selection_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "zsh"
    write_zsh_history(root / "snapshot.zsh_history", ["echo synthetic"])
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


def test_zsh_history_source_tree_is_not_mutated(tmp_path: Path) -> None:
    token = synthetic_token()
    root = tmp_path / "zsh"
    write_zsh_history(
        root / "snapshot.zsh_history",
        [zsh_extended(1767600000, 0, f"echo {token}"), "echo clean"],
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
    assert snapshot_tree(root) == before
    assert not (root / ".cache").exists()


def test_zsh_history_descriptor_and_registry_resolution() -> None:
    adapter = ZshHistoryAdapter()
    descriptor = adapter.describe()
    assert descriptor.id == "firstparty.zsh-history"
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
    assert "firstparty.zsh-history" in registry.ids()
    assert isinstance(registry.resolve("firstparty.zsh-history"), ZshHistoryAdapter)
    wrong_kind = SourceConfig(
        id="zsh-as-kb", kind="kb", connector="firstparty.zsh-history"
    )
    with pytest.raises(CoreError) as excinfo:
        registry.for_source(wrong_kind)
    assert excinfo.value.reason == "CONNECTOR_KIND_MISMATCH"


def test_zsh_history_flows_through_config_cli_and_index_build(
    tmp_path: Path,
) -> None:
    token = synthetic_token()
    root = tmp_path / "zsh"
    write_zsh_history(
        root / "clean.zsh_history",
        [zsh_extended(1767600000, 0, "echo clean one"), "echo clean two"],
    )
    write_zsh_history(
        root / "secret.zsh_history",
        [f"echo {token}", f"printf {token}"],
    )
    config = write_config(
        tmp_path,
        sources=[
            {
                "id": "zsh-history-adapter",
                "kind": "session",
                "connector": "firstparty.zsh-history",
                "root": str(root),
                "enabled": True,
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
        "firstparty.zsh-history"
    ]

    output = io.StringIO()
    with redirect_stdout(output):
        code = cli_main(["validate-config", "--config", str(config), "--json"])
    assert code == 0
    payload = json.loads(output.getvalue())
    assert [source["connector"] for source in payload["sources"]] == [
        "firstparty.zsh-history"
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
    assert connectors == {"zsh-history-adapter": "firstparty.zsh-history"}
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
        "firstparty.zsh-history"
    }
    assert {state.session_id for state in session_states} == {
        history_session_id("clean.zsh_history"),
        history_session_id("secret.zsh_history"),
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
                "id": "zsh-history-adapter",
                "kind": "session",
                "connector": "firstparty.zsh-history",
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


def test_zsh_history_cancellation_is_checked_during_scan_parse_and_emit(
    tmp_path: Path,
) -> None:
    root = tmp_path / "zsh"
    write_zsh_history(
        root / "a.zsh_history",
        ["echo one", "echo two", "echo three"],
    )
    write_zsh_history(root / "b.zsh_history", ["echo four", "echo five"])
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
