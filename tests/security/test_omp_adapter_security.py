"""Security tests for the first-party omp session adapter."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.integration.adapters.omp_fixtures import (
    message_record,
    session_record,
    snapshot_tree,
    synthetic_token,
    text_block,
    tool_call_block,
    write_records,
    write_session,
)
from unified_context_adapters import (
    OmpTranscriptAdapter,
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
    source_id: str = "omp-main",
):
    return collect_source(
        SourceConfig(
            id=source_id,
            kind="session",
            connector="firstparty.omp",
            root=root,
            options=options or {},
        ),
        silo="silo-a",
        policy=_policy(),
        limits=LimitsConfig(),
        clock=FixedClock(),
    )


def _valid_tree(root: Path) -> None:
    write_session(
        root,
        "project-alpha",
        "session-001",
        [
            session_record("session-001"),
            message_record("user", [text_block("Synthetic prompt.")]),
            message_record("assistant", [text_block("Synthetic answer.")]),
        ],
    )


def test_first_party_descriptor_and_registry_are_read_only() -> None:
    descriptor = OmpTranscriptAdapter().describe()
    assert descriptor.id == "firstparty.omp"
    assert descriptor.id.startswith("firstparty.")
    assert descriptor.network_access is False
    assert descriptor.mutates_sources is False
    assert "firstparty.omp" in default_connector_registry().ids()


def test_first_party_registry_does_not_use_entry_points() -> None:
    with patch(
        "importlib.metadata.entry_points",
        side_effect=AssertionError("entry points must not be inspected"),
    ):
        ids = first_party_connector_registry().ids()
    assert "firstparty.omp" in ids
    assert ids == tuple(sorted(ids))


def test_omp_symlinked_transcript_is_rejected(tmp_path: Path) -> None:
    outside = tmp_path / "outside.jsonl"
    outside.write_text(
        json.dumps(
            [
                session_record("session-link"),
                message_record("user", [text_block("Synthetic outside text")]),
            ]
        ),
        encoding="utf-8",
    )
    root = tmp_path / "omp"
    project_dir = root / "agent" / "sessions" / "project-alpha"
    project_dir.mkdir(parents=True)
    os.symlink(outside, project_dir / "session-link.jsonl")
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered


def test_omp_symlinked_project_and_dotfile_entries_are_rejected(
    tmp_path: Path,
) -> None:
    outside_dir = tmp_path / "outside-project"
    outside_dir.mkdir()
    write_records(
        outside_dir / "session-001.jsonl",
        [
            session_record("session-001"),
            message_record("user", [text_block("Synthetic outside")]),
        ],
    )
    root = tmp_path / "omp"
    sessions_dir = root / "agent" / "sessions"
    sessions_dir.mkdir(parents=True)
    os.symlink(outside_dir, sessions_dir / "project-link")
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"

    root2 = tmp_path / "omp-dotfile-link"
    write_session(
        root2,
        "project-alpha",
        "session-001",
        [
            session_record("session-001"),
            message_record("user", [text_block("Synthetic prompt")]),
        ],
    )
    project_dir = root2 / "agent" / "sessions" / "project-alpha"
    os.symlink(outside_dir / "session-001.jsonl", project_dir / ".hidden.jsonl")
    with pytest.raises(CoreError) as excinfo:
        _collect(root2)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"


def test_omp_symlinked_agent_and_sessions_directories_are_rejected(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    (outside / "sessions").mkdir(parents=True)
    write_records(
        outside / "sessions" / "session-001.jsonl",
        [
            session_record("session-001"),
            message_record("user", [text_block("Synthetic outside")]),
        ],
    )

    root = tmp_path / "omp-agent-link"
    root.mkdir()
    os.symlink(outside, root / "agent")
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"

    root2 = tmp_path / "omp-sessions-link"
    (root2 / "agent").mkdir(parents=True)
    os.symlink(outside / "sessions", root2 / "agent" / "sessions")
    with pytest.raises(CoreError) as excinfo:
        _collect(root2)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"


def test_omp_errors_and_warnings_are_content_safe(tmp_path: Path) -> None:
    marker = "SYNTHETIC_PRIVATE_MARKER_91"
    token = "ghp_" + "A1b2C3d4" * 4
    root = tmp_path / "omp"
    write_session(
        root,
        "project-alpha",
        "session-bad",
        [
            session_record("session-bad", timestamp="bad-timestamp"),
            message_record("user", [text_block(f"Synthetic {marker} {token}")]),
        ],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "OMP_RECORD_INVALID"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert marker not in rendered
    assert token not in rendered
    assert str(tmp_path) not in rendered

    root2 = tmp_path / "omp-ok"
    write_session(
        root2,
        "project-alpha",
        "session-ok",
        [
            session_record("session-ok"),
            message_record("user", [text_block(f"Prompt with {token}.")]),
            message_record("assistant", [tool_call_block()]),
        ],
    )
    batch = _collect(root2)
    stats_rendered = json.dumps(dict(batch.stats), sort_keys=True)
    assert token not in stats_rendered
    assert "SYNTHETIC" not in stats_rendered
    assert all(" " not in warning for warning in batch.warnings)
    assert token not in json.dumps(list(batch.warnings))


def test_omp_collection_does_not_mutate_source_tree(tmp_path: Path) -> None:
    token = synthetic_token()
    root = tmp_path / "omp"
    write_session(
        root,
        "project-alpha",
        "session-001",
        [
            session_record("session-001"),
            message_record("user", [text_block(f"Synthetic {token}.")]),
            message_record("assistant", [tool_call_block()]),
        ],
    )
    blob_dir = root / "agent" / "sessions" / "project-alpha" / "session-001.blobs"
    blob_dir.mkdir(parents=True)
    (blob_dir / "blob.bin").write_text("synthetic blob\n", encoding="utf-8")
    before = snapshot_tree(root)
    _collect(root)
    _collect(root, options={"screening_preset": "strict"})
    assert snapshot_tree(root) == before


def test_omp_network_guard_is_not_tripped(tmp_path: Path) -> None:
    root = tmp_path / "omp"
    _valid_tree(root)
    batch = _collect(root)
    assert batch.stats["network_attempts"] == 0
    adapter = OmpTranscriptAdapter()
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


@pytest.mark.parametrize(
    "target", ["root", "agent", "sessions", "project"]
)
def test_omp_unreadable_directories_fail_closed_content_safe(
    tmp_path: Path, target: str
) -> None:
    root = tmp_path / "omp"
    _valid_tree(root)
    paths = {
        "root": root,
        "agent": root / "agent",
        "sessions": root / "agent" / "sessions",
        "project": root / "agent" / "sessions" / "project-alpha",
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
