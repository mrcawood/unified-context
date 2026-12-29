"""Security tests for the first-party hx session-export adapter."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.integration.adapters.hx_fixtures import (
    artifact,
    event,
    session,
    snapshot_tree,
    synthetic_token,
    write_export,
    write_export_lines,
)
from unified_context_adapters import (
    HxTranscriptAdapter,
    first_party_connector_registry,
)
from unified_context_core.connectors.registry import (
    collect_source,
    default_connector_registry,
)
from unified_context_core.conformance.runner import FixedClock, load_profile
from unified_context_core.errors import CoreError
from unified_context_core.models import LimitsConfig, SourceConfig
from unified_context_core.sessions.tombstones import TombstoneStore


def _policy():
    return load_profile("generic-v1").policy


def _collect(
    root: Path,
    *,
    options: dict[str, object] | None = None,
    tombstones: object = None,
):
    return collect_source(
        SourceConfig(
            id="hx-main",
            kind="session",
            connector="firstparty.hx",
            root=root,
            options=options or {},
        ),
        silo="silo-a",
        policy=_policy(),
        limits=LimitsConfig(),
        clock=FixedClock(),
        tombstones=tombstones,
    )


def test_hx_descriptor_is_read_only_and_registered() -> None:
    adapter = HxTranscriptAdapter()
    descriptor = adapter.describe()
    assert descriptor.id == "firstparty.hx"
    assert descriptor.id.startswith("firstparty.")
    assert descriptor.network_access is False
    assert descriptor.mutates_sources is False
    assert "firstparty.hx" in default_connector_registry().ids()


def test_first_party_registry_does_not_use_entry_points() -> None:
    with patch(
        "importlib.metadata.entry_points",
        side_effect=AssertionError("entry points must not be inspected"),
    ):
        ids = first_party_connector_registry().ids()
    assert "firstparty.hx" in ids
    assert ids == tuple(sorted(ids))


def test_hx_errors_warnings_and_stats_are_content_safe(
    tmp_path: Path,
) -> None:
    token = synthetic_token()
    marker = "SYNTHETIC_PRIVATE_MARKER_91"
    root = tmp_path / "hx"
    write_export(
        root / "export.jsonl",
        [
            session(
                "session-bad",
                [
                    event(
                        f"Command with {token}",
                        cwd=f"path/to/{marker}",
                        duration_ms=-1,
                    )
                ],
                host=marker,
            )
        ],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "HX_RECORD_INVALID"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert marker not in rendered
    assert token not in rendered
    assert str(tmp_path) not in rendered

    ok_root = tmp_path / "hx-ok"
    write_export(
        ok_root / "export.jsonl",
        [
            session(
                "session-ok",
                [
                    event(f"Command with {token}."),
                    event("Second command", event_id=2, seq=2, exit_code=None),
                ],
                host=marker,
                artifacts=[artifact(blob_path=f"path/to/{marker}.zst")],
            )
        ],
    )
    batch = _collect(ok_root)
    stats_rendered = json.dumps(dict(batch.stats), sort_keys=True)
    assert token not in stats_rendered
    assert marker not in stats_rendered
    assert "SYNTHETIC" not in stats_rendered
    assert str(ok_root) not in stats_rendered
    assert all(" " not in warning for warning in batch.warnings)
    assert token not in json.dumps(list(batch.warnings))
    assert batch.stats["network_attempts"] == 0
    rendered_batch = json.dumps(batch.to_dict(), sort_keys=True)
    assert token not in rendered_batch
    assert marker not in rendered_batch
    assert str(ok_root) not in rendered_batch
    assert "path/to/" not in rendered_batch


def test_hx_malformed_input_fails_closed_content_safe(tmp_path: Path) -> None:
    marker = "SYNTHETIC_MALFORMED_MARKER_7"
    root = tmp_path / "hx"
    write_export_lines(root / "export.jsonl", [f'{{"session_id": "{marker}"'])
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "HX_RECORD_INVALID"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert marker not in rendered
    assert str(tmp_path) not in rendered


@pytest.mark.parametrize("version", ["2.0.0", "0.9.0", "1.1.0"])
def test_hx_unsupported_schema_fails_closed_content_safe(
    tmp_path: Path, version: str
) -> None:
    marker = "SYNTHETIC_SCHEMA_MARKER"
    root = tmp_path / "hx"
    write_export(
        root / "export.jsonl",
        [
            session(
                "session-bad",
                [event(f"Command {marker}")],
                schema_version=version,
            )
        ],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "HX_VERSION_UNSUPPORTED"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert marker not in rendered
    assert str(tmp_path) not in rendered


def test_hx_duplicate_sessions_fail_closed(tmp_path: Path) -> None:
    root = tmp_path / "hx"
    write_export(
        root / "first.jsonl",
        [session("session-dup", [event("First command")])],
    )
    write_export(
        root / "second.jsonl",
        [session("session-dup", [event("Second command")])],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "HX_SESSION_DUPLICATE"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert "First command" not in rendered
    assert "Second command" not in rendered
    assert str(tmp_path) not in rendered


def test_hx_symlinks_and_path_containment_are_rejected(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside.jsonl"
    write_export(
        outside,
        [session("session-outside", [event("SYNTHETIC_OUTSIDE_MARKER")])],
    )
    linked_root = tmp_path / "linked-root"
    linked_root.mkdir()
    os.symlink(outside, linked_root / "hx-export.jsonl")
    with pytest.raises(CoreError) as excinfo:
        _collect(linked_root)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered
    assert "SYNTHETIC_OUTSIDE_MARKER" not in rendered

    real_root = tmp_path / "real-root"
    write_export(
        real_root / "hx-export.jsonl",
        [session("session-001", [event("Synthetic command")])],
    )
    symlinked_root = tmp_path / "symlinked-root"
    os.symlink(real_root, symlinked_root)
    with pytest.raises(CoreError) as excinfo:
        _collect(symlinked_root)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"


def test_hx_screening_redaction_and_exclusion_never_leak_secrets(
    tmp_path: Path,
) -> None:
    token = synthetic_token()
    root = tmp_path / "hx"
    write_export(
        root / "export.jsonl",
        [
            session(
                "session-secret",
                [event(f"Command carrying {token} inside.")],
            ),
            session(
                "session-clean",
                [event("Synthetic clean command.")],
            ),
        ],
    )
    balanced = _collect(root)
    rendered = json.dumps(balanced.to_dict(), sort_keys=True)
    assert token not in rendered
    assert "[REDACTED_TOKEN]" in rendered
    assert balanced.stats["screening_excluded_sessions"] == 0

    strict = _collect(root, options={"screening_preset": "strict"})
    assert strict.stats["screening_excluded_sessions"] == 1
    assert [state.session_id for state in strict.session_states] == [
        "session-clean"
    ]
    assert token not in json.dumps(strict.to_dict(), sort_keys=True)
    assert {turn.session_id for turn in strict.turns} == {"session-clean"}

    with pytest.raises(CoreError):
        _collect(root, options={"screening_preset": "permissive"})


def test_hx_tombstone_skips_before_validation_and_leaks_nothing(
    tmp_path: Path,
) -> None:
    marker = "SYNTHETIC_TOMBSTONE_PAYLOAD_MARKER"
    root = tmp_path / "hx"
    write_export_lines(
        root / "export.jsonl",
        [
            json.dumps(
                {
                    "schema_version": "9.9.9",
                    "session_id": "session-tombstoned",
                    "events": marker,
                },
                sort_keys=True,
            ),
            json.dumps(
                session("session-clean", [event("Synthetic clean command")]),
                sort_keys=True,
            ),
        ],
    )
    tombstones = TombstoneStore(tmp_path / "tombstones.json")
    tombstones.add("silo-a", "session-tombstoned", reason="synthetic-tombstone")
    batch = _collect(root, tombstones=tombstones)
    assert [state.session_id for state in batch.session_states] == [
        "session-clean"
    ]
    assert batch.stats["tombstoned_sessions"] == 1
    assert batch.warnings == ("TOMBSTONED_SESSION_SKIPPED",)
    rendered = json.dumps(batch.to_dict(), sort_keys=True)
    assert marker not in rendered
    assert str(tmp_path) not in rendered


def test_hx_artifacts_are_not_ingested_and_blob_paths_never_leak(
    tmp_path: Path,
) -> None:
    marker = "SYNTHETIC_BLOB_PATH_MARKER"
    root = tmp_path / "hx"
    write_export(
        root / "export.jsonl",
        [
            session(
                "session-001",
                [event("Synthetic command")],
                artifacts=[
                    artifact(42, "log", f"path/to/{marker}.zst"),
                    artifact(43, "stderr", f"path/to/{marker}-two.zst"),
                ],
            )
        ],
    )
    batch = _collect(root)
    assert batch.stats["artifacts_excluded"] == 2
    assert batch.warnings == ("HX_ARTIFACTS_EXCLUDED",)
    rendered = json.dumps(batch.to_dict(), sort_keys=True)
    assert marker not in rendered
    assert "path/to/" not in rendered


def test_hx_collection_does_not_mutate_source_and_does_not_use_network(
    tmp_path: Path,
) -> None:
    token = synthetic_token()
    root = tmp_path / "hx"
    write_export(
        root / "hx-export.jsonl",
        [
            session(
                "session-001",
                [
                    event(f"Synthetic command with {token}."),
                    event("Unknown exit", event_id=2, seq=2, exit_code=None),
                ],
                artifacts=[artifact()],
            )
        ],
    )
    (root / "notes.txt").write_text("synthetic note\n", encoding="utf-8")
    before = snapshot_tree(root)
    batch = _collect(root)
    _collect(root, options={"screening_preset": "strict"})
    assert snapshot_tree(root) == before
    assert batch.stats["network_attempts"] == 0
    assert not (root / ".cache").exists()

    descriptor = HxTranscriptAdapter().describe()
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


def test_hx_unreadable_root_fails_closed_content_safe(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root bypasses mode-based unreadable checks")
    root = tmp_path / "hx"
    write_export(
        root / "export.jsonl",
        [session("session-001", [event("Synthetic command")])],
    )
    with _unreadable_directory(root):
        with pytest.raises(CoreError) as excinfo:
            _collect(root)
    assert excinfo.value.reason == "SOURCE_UNAVAILABLE"
    assert excinfo.value.code == "SOURCE_UNAVAILABLE"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered
    assert str(root) not in str(excinfo.value)
    assert "Permission denied" not in rendered
    assert "Errno" not in rendered
