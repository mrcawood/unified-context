"""Legacy snapshot preflight tests."""

from __future__ import annotations

import os
from pathlib import Path

from unified_context_core.sessions import snapshot


def test_legacy_preflight_reports_modes_without_chmod(tmp_path: Path) -> None:
    root = tmp_path / "snapshots"
    root.mkdir(mode=0o700)
    legacy = root / "silo-a.jsonl"
    legacy.write_text('{"schema_version": "1.0.0"}\n')
    os.chmod(legacy, 0o644)
    before = os.stat(legacy).st_mode & 0o777
    preflight = snapshot.preflight_snapshot(legacy)
    assert preflight.file_mode == "0644"
    assert not preflight.file_mode_0600
    assert not preflight.ok
    assert os.stat(legacy).st_mode & 0o777 == before == 0o644
    validation = snapshot.validate_snapshot(
        legacy,
        expected_silo="silo-a",
        legacy_v1_producers=(("silo-a", "producer-a"),),
    )
    assert not validation.valid
    assert os.stat(legacy).st_mode & 0o777 == 0o644
