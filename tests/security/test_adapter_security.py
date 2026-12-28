"""Security tests for first-party adapters and the Cursor transcript reader."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.integration.adapters.cursor_fixtures import (
    record,
    snapshot_tree,
    text_block,
    tool_block,
    write_session,
)
from unified_context_adapters import (
    CursorTranscriptAdapter,
    KnowledgeBaseReferenceAdapter,
    first_party_connector_registry,
    read_contained_bytes,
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


def _collect(root: Path, *, options: dict[str, object] | None = None, source_id: str = "cursor-main"):
    return collect_source(
        SourceConfig(
            id=source_id,
            kind="session",
            connector="firstparty.cursor",
            root=root,
            options=options or {},
        ),
        silo="silo-a",
        policy=_policy(),
        limits=LimitsConfig(),
        clock=FixedClock(),
    )


def test_first_party_descriptors_are_read_only() -> None:
    for adapter in (
        KnowledgeBaseReferenceAdapter(),
        CursorTranscriptAdapter(),
    ):
        descriptor = adapter.describe()
        assert descriptor.id.startswith("firstparty.")
        assert descriptor.network_access is False
        assert descriptor.mutates_sources is False
    assert "firstparty.cursor" in default_connector_registry().ids()


def test_first_party_registry_does_not_use_entry_points() -> None:
    with patch(
        "importlib.metadata.entry_points",
        side_effect=AssertionError("entry points must not be inspected"),
    ):
        ids = first_party_connector_registry().ids()
    assert "firstparty.cursor" in ids
    assert "firstparty.kb" in ids
    assert ids == tuple(sorted(ids))


def test_cursor_symlink_main_transcript_is_rejected(tmp_path: Path) -> None:
    outside = tmp_path / "outside.jsonl"
    outside.write_text(
        json.dumps(record("user", [text_block("Synthetic outside text")])) + "\n",
        encoding="utf-8",
    )
    root = tmp_path / "cursor"
    session_dir = root / "project-alpha" / "agent-transcripts" / "session-link"
    session_dir.mkdir(parents=True)
    os.symlink(outside, session_dir / "session-link.jsonl")
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"


def test_cursor_symlinked_project_and_subagent_entries_are_rejected(
    tmp_path: Path,
) -> None:
    outside_dir = tmp_path / "outside-project"
    outside_session = outside_dir / "agent-transcripts" / "session-001"
    outside_session.mkdir(parents=True)
    (outside_session / "session-001.jsonl").write_text(
        json.dumps(record("user", [text_block("Synthetic outside")])) + "\n",
        encoding="utf-8",
    )
    root = tmp_path / "cursor"
    root.mkdir()
    os.symlink(outside_dir, root / "project-link")
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"

    root2 = tmp_path / "cursor-subagent-link"
    session_dir = write_session(
        root2,
        "project-alpha",
        "session-001",
        [record("user", [text_block("Synthetic main prompt")])],
    )
    os.symlink(outside_session, session_dir / "subagents")
    with pytest.raises(CoreError) as excinfo:
        _collect(root2, options={"include_subagents": True})
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"


def test_cursor_compaction_and_non_jsonl_artifacts_are_never_read(
    tmp_path: Path,
) -> None:
    root = tmp_path / "cursor"
    session_dir = write_session(
        root,
        "project-alpha",
        "session-001",
        [record("user", [text_block("Synthetic main prompt")])],
        compaction={"compaction-001.md": "# Synthetic compaction\n"},
    )
    subagents = session_dir / "subagents"
    subagents.mkdir(parents=True, exist_ok=True)
    non_jsonl = subagents / "notes.txt"
    non_jsonl.write_text("Synthetic note.\n", encoding="utf-8")
    compaction_file = session_dir / "compaction" / "compaction-001.md"
    os.chmod(compaction_file, 0o000)
    os.chmod(non_jsonl, 0o000)
    try:
        batch = _collect(root, options={"include_subagents": True})
        assert batch.stats["turns"] == 1
        assert batch.stats["compaction_artifacts_excluded"] == 1
        assert batch.stats["subagents_included"] == 0
    finally:
        os.chmod(compaction_file, 0o600)
        os.chmod(non_jsonl, 0o600)


def test_cursor_errors_and_warnings_are_content_safe(tmp_path: Path) -> None:
    marker = "SYNTHETIC_PRIVATE_MARKER_91"
    token = "ghp_" + "A1b2C3d4" * 4
    root = tmp_path / "cursor"
    write_session(
        root,
        "project-alpha",
        "session-bad",
        [
            {
                "role": "user",
                "message": {
                    "content": [
                        {"type": "tool_use", "input": {"secret": marker}}
                    ]
                },
                "timestamp": "bad-timestamp",
            }
        ],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "CURSOR_RECORD_INVALID"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert marker not in rendered
    assert token not in rendered

    root2 = tmp_path / "cursor-ok"
    write_session(
        root2,
        "project-alpha",
        "session-ok",
        [
            record("user", [text_block(f"Prompt with {token}.")]),
            record("assistant", [tool_block()]),
        ],
    )
    batch = _collect(root2)
    stats_rendered = json.dumps(dict(batch.stats), sort_keys=True)
    assert token not in stats_rendered
    assert "SYNTHETIC" not in stats_rendered
    assert all(" " not in warning for warning in batch.warnings)
    assert token not in json.dumps(list(batch.warnings))


def test_cursor_collection_does_not_mutate_source_tree(tmp_path: Path) -> None:
    root = tmp_path / "cursor"
    write_session(
        root,
        "project-alpha",
        "session-001",
        [
            record("user", [text_block("Synthetic prompt.")]),
            record("assistant", [tool_block()]),
        ],
        subagents={
            "sub-001.jsonl": [
                record("user", [text_block("Synthetic subagent.")])
            ],
        },
        compaction={"compaction-001.md": "# Synthetic compaction\n"},
    )
    before = snapshot_tree(root)
    _collect(root)
    _collect(root, options={"include_subagents": True})
    assert snapshot_tree(root) == before


def test_cursor_network_guard_is_not_tripped(tmp_path: Path) -> None:
    root = tmp_path / "cursor"
    write_session(
        root,
        "project-alpha",
        "session-001",
        [record("user", [text_block("Synthetic prompt.")])],
    )
    batch = _collect(root)
    assert batch.stats["network_attempts"] == 0
    adapter = CursorTranscriptAdapter()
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
    "target",
    ["root", "project", "agent-transcripts", "session", "subagents", "compaction"],
)
def test_cursor_unreadable_directories_fail_closed_content_safe(
    tmp_path: Path, target: str
) -> None:
    root = tmp_path / "cursor"
    session_dir = write_session(
        root,
        "project-alpha",
        "session-001",
        [record("user", [text_block("Synthetic main prompt")])],
        subagents={
            "sub-001.jsonl": [
                record("user", [text_block("Synthetic subagent prompt")])
            ]
        },
        compaction={"compaction-001.md": "# Synthetic compaction\n"},
    )
    paths = {
        "root": root,
        "project": root / "project-alpha",
        "agent-transcripts": root / "project-alpha" / "agent-transcripts",
        "session": session_dir,
        "subagents": session_dir / "subagents",
        "compaction": session_dir / "compaction",
    }
    target_path = paths[target]
    with _unreadable_directory(target_path):
        with pytest.raises(CoreError) as excinfo:
            _collect(root, options={"include_subagents": True})
    assert excinfo.value.reason == "SOURCE_UNAVAILABLE"
    assert excinfo.value.code == "SOURCE_UNAVAILABLE"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered
    assert str(target_path) not in str(excinfo.value)
    assert "Permission denied" not in rendered
    assert "Errno" not in rendered


def test_read_contained_bytes_rejects_symlinked_parent_component(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    real = root / "real"
    real.mkdir(parents=True)
    (real / "transcript.jsonl").write_text("synthetic\n", encoding="utf-8")
    os.symlink(real, root / "linked")
    with pytest.raises(CoreError) as excinfo:
        read_contained_bytes(
            root / "linked" / "transcript.jsonl",
            root=root,
            max_bytes=1024,
            field_name="transcript",
            source_instance="cursor-main",
        )
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered

    assert (
        read_contained_bytes(
            real / "transcript.jsonl",
            root=root,
            max_bytes=1024,
            field_name="transcript",
            source_instance="cursor-main",
        )
        == b"synthetic\n"
    )
