"""Security tests for the first-party Hermes session-export adapter."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path

import pytest

from tests.integration.adapters.hermes_fixtures import (
    message,
    non_text_block,
    session,
    synthetic_token,
    write_export,
)
from unified_context_adapters import HermesTranscriptAdapter
from unified_context_core.connectors.registry import (
    collect_source,
    default_connector_registry,
)
from unified_context_core.conformance.runner import FixedClock, load_profile
from unified_context_core.errors import CoreError
from unified_context_core.models import LimitsConfig, SourceConfig


def _policy():
    return load_profile("generic-v1").policy


def _collect(root: Path, *, options: dict[str, object] | None = None):
    return collect_source(
        SourceConfig(
            id="hermes-main",
            kind="session",
            connector="firstparty.hermes",
            root=root,
            options=options or {},
        ),
        silo="silo-a",
        policy=_policy(),
        limits=LimitsConfig(),
        clock=FixedClock(),
    )


def test_hermes_descriptor_is_read_only_and_registered() -> None:
    adapter = HermesTranscriptAdapter()
    descriptor = adapter.describe()
    assert descriptor.id == "firstparty.hermes"
    assert descriptor.id.startswith("firstparty.")
    assert descriptor.network_access is False
    assert descriptor.mutates_sources is False
    assert "firstparty.hermes" in default_connector_registry().ids()


def test_hermes_errors_warnings_and_stats_are_content_safe(
    tmp_path: Path,
) -> None:
    token = synthetic_token()
    marker = "SYNTHETIC_PRIVATE_MARKER_91"
    root = tmp_path / "hermes"
    write_export(
        root / "export.jsonl",
        [
            session(
                "session-bad",
                [
                    message(
                        "user",
                        [{"type": "tool_use", "data": {"secret": marker}}],
                        timestamp="bad-timestamp",
                    )
                ],
            )
        ],
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert excinfo.value.reason == "HERMES_RECORD_INVALID"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert marker not in rendered
    assert token not in rendered
    assert str(tmp_path) not in rendered

    ok_root = tmp_path / "hermes-ok"
    write_export(
        ok_root / "export.jsonl",
        [
            session(
                "session-ok",
                [
                    message("user", f"Prompt with {token}."),
                    message("assistant", [non_text_block()]),
                    message("user", "Inactive row", active=False),
                ],
            )
        ],
    )
    batch = _collect(ok_root)
    stats_rendered = json.dumps(dict(batch.stats), sort_keys=True)
    assert token not in stats_rendered
    assert "SYNTHETIC" not in stats_rendered
    assert str(ok_root) not in stats_rendered
    assert all(" " not in warning for warning in batch.warnings)
    assert token not in json.dumps(list(batch.warnings))
    assert batch.stats["network_attempts"] == 0
    assert token not in json.dumps(batch.to_dict(), sort_keys=True)


@contextmanager
def _unreadable_directory(path: Path):
    original_mode = path.stat().st_mode & 0o777
    os.chmod(path, 0o000)
    try:
        yield
    finally:
        os.chmod(path, original_mode)


def test_hermes_unreadable_root_fails_closed_content_safe(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root bypasses mode-based unreadable checks")
    root = tmp_path / "hermes"
    write_export(
        root / "export.jsonl",
        [session("session-001", [message("user", "Synthetic prompt")])],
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
