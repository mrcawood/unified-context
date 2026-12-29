"""Security tests for the first-party Codex rollout adapter."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.integration.adapters.codex_fixtures import (
    event_record,
    message_record,
    snapshot_tree,
    synthetic_token,
    write_session,
)
from unified_context_adapters import (
    CodexRolloutAdapter,
    first_party_connector_registry,
)
from unified_context_core.connectors.registry import (
    collect_source,
    default_connector_registry,
)
from unified_context_core.conformance.runner import FixedClock, load_profile
from unified_context_core.errors import CoreError
from unified_context_core.models import LimitsConfig, SourceConfig


def _policy():
    return load_profile("generic-v1").policy


def _collect(
    root: Path,
    *,
    options: dict[str, object] | None = None,
    source_id: str = "codex-main",
):
    return collect_source(
        SourceConfig(
            id=source_id,
            kind="session",
            connector="firstparty.codex",
            root=root,
            options=options or {},
        ),
        silo="silo-a",
        policy=_policy(),
        limits=LimitsConfig(),
        clock=FixedClock(),
    )


def test_first_party_codex_descriptor_is_read_only() -> None:
    adapter = CodexRolloutAdapter()
    descriptor = adapter.describe()
    assert descriptor.id == "firstparty.codex"
    assert descriptor.id.startswith("firstparty.")
    assert descriptor.network_access is False
    assert descriptor.mutates_sources is False
    assert "firstparty.codex" in default_connector_registry().ids()


def test_first_party_registry_does_not_use_entry_points_for_codex() -> None:
    with patch(
        "importlib.metadata.entry_points",
        side_effect=AssertionError("entry points must not be inspected"),
    ):
        ids = first_party_connector_registry().ids()
    assert "firstparty.codex" in ids
    assert ids == tuple(sorted(ids))


def test_codex_symlink_rollout_file_is_rejected(tmp_path: Path) -> None:
    outside = tmp_path / "outside.jsonl"
    outside.write_text(
        json.dumps(message_record("user", "Synthetic outside text")) + "\n",
        encoding="utf-8",
    )
    root = tmp_path / "codex"
    path = root / "sessions" / "2026" / "01" / "02" / "rollout-link.jsonl"
    path.parent.mkdir(parents=True)
    os.symlink(outside, path)
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered


def test_codex_symlinked_sessions_and_date_directories_are_rejected(
    tmp_path: Path,
) -> None:
    outside_dir = tmp_path / "outside-sessions"
    outside_day = outside_dir / "2026" / "01" / "02"
    outside_day.mkdir(parents=True)
    (outside_day / "rollout-outside.jsonl").write_text(
        json.dumps(message_record("user", "Synthetic outside")) + "\n",
        encoding="utf-8",
    )
    root = tmp_path / "codex-sessions-link"
    root.mkdir()
    os.symlink(outside_dir, root / "sessions")
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"

    root2 = tmp_path / "codex-date-link"
    write_session(
        root2,
        "session-001",
        [message_record("user", "Synthetic main prompt")],
    )
    os.symlink(outside_dir / "2026", root2 / "sessions" / "linked-year")
    with pytest.raises(CoreError) as excinfo:
        _collect(root2)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"


def test_codex_other_stores_and_non_jsonl_artifacts_are_never_read(
    tmp_path: Path,
) -> None:
    root = tmp_path / "codex"
    write_session(
        root,
        "session-001",
        [message_record("user", "Synthetic main prompt")],
    )
    ignored = [
        root / "auth.json",
        root / "config.toml",
        root / "history.jsonl",
        root / "sessions" / "notes.txt",
    ]
    (root / "sessions" / ".hidden.jsonl").write_text(
        json.dumps(message_record("user", "HIDDEN_MARKER")) + "\n",
        encoding="utf-8",
    )
    for path in ignored:
        path.write_text("IGNORED_STORE_MARKER\n", encoding="utf-8")
        os.chmod(path, 0o000)
    try:
        batch = _collect(root)
        assert batch.stats["rollouts_scanned"] == 1
        assert batch.stats["turns"] == 1
        rendered = json.dumps(
            [turn.to_dict() for turn in batch.turns], sort_keys=True
        )
        assert "Synthetic main prompt" in rendered
        assert "IGNORED_STORE_MARKER" not in rendered
        assert "HIDDEN_MARKER" not in rendered
    finally:
        for path in ignored:
            os.chmod(path, 0o600)


def test_codex_errors_and_warnings_are_content_safe(tmp_path: Path) -> None:
    marker = "SYNTHETIC_PRIVATE_MARKER_91"
    token = synthetic_token()
    root = tmp_path / "codex"
    write_session(
        root,
        "session-bad",
        [
            message_record(
                "user",
                [
                    {
                        "type": "input_text",
                        "text": f"{marker} {token}",
                    }
                ],
                timestamp="bad-timestamp",
            )
        ],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "CODEX_RECORD_INVALID"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert marker not in rendered
    assert token not in rendered
    assert str(tmp_path) not in rendered

    root2 = tmp_path / "codex-ok"
    write_session(
        root2,
        "session-ok",
        [
            message_record("user", f"Prompt with {token}."),
            event_record("event_msg"),
        ],
    )
    batch = _collect(root2)
    stats_rendered = json.dumps(dict(batch.stats), sort_keys=True)
    assert token not in stats_rendered
    assert marker not in stats_rendered
    assert "SYNTHETIC" not in stats_rendered
    assert all(" " not in warning for warning in batch.warnings)
    assert token not in json.dumps(list(batch.warnings))


def test_codex_collection_does_not_mutate_source_tree(tmp_path: Path) -> None:
    token = synthetic_token()
    root = tmp_path / "codex"
    write_session(
        root,
        "session-001",
        [
            message_record("user", f"Synthetic prompt with {token}."),
            event_record("event_msg"),
        ],
    )
    before = snapshot_tree(root)
    _collect(root)
    _collect(
        root,
        options={
            "screening_preset": "permissive",
            "screening_permissive_acknowledged": True,
        },
    )
    assert snapshot_tree(root) == before


def test_codex_network_guard_is_not_tripped(tmp_path: Path) -> None:
    root = tmp_path / "codex"
    write_session(
        root,
        "session-001",
        [message_record("user", "Synthetic prompt")],
    )
    batch = _collect(root)
    assert batch.stats["network_attempts"] == 0
    adapter = CodexRolloutAdapter()
    descriptor = adapter.describe()
    assert descriptor.network_access is False
    assert descriptor.mutates_sources is False


@contextmanager
def _unreadable_directory(path: Path):
    original_mode = path.stat().st_mode & 0o777
    os.chmod(path, 0o000)
    try:
        yield
    finally:
        os.chmod(path, original_mode)


@pytest.mark.parametrize("target", ["root", "sessions", "year", "month", "day"])
def test_codex_unreadable_directories_fail_closed_content_safe(
    tmp_path: Path, target: str
) -> None:
    root = tmp_path / "codex"
    write_session(
        root,
        "session-001",
        [message_record("user", "Synthetic main prompt")],
    )
    sessions = root / "sessions"
    paths = {
        "root": root,
        "sessions": sessions,
        "year": sessions / "2026",
        "month": sessions / "2026" / "01",
        "day": sessions / "2026" / "01" / "02",
    }
    target_path = paths[target]
    with _unreadable_directory(target_path):
        with pytest.raises(CoreError) as excinfo:
            _collect(root)
    assert excinfo.value.reason == "SOURCE_UNAVAILABLE"
    assert excinfo.value.code == "SOURCE_UNAVAILABLE"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered
    assert str(target_path) not in str(excinfo.value)
    assert "Permission denied" not in rendered
    assert "Errno" not in rendered
