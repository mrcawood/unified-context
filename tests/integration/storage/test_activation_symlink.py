"""Generation activation pointer and recovery tests."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from tests._helpers import build_index, config_for
from unified_context_core.errors import CoreError
from unified_context_core.storage.activation import SQLiteActivation


def test_failed_validation_leaves_pointer_unchanged(
    profile, documents, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    path_one, _plan, _metadata, reader, _receipt = build_index(
        profile, documents, work, build_id="gen-one"
    )
    reader.close()
    activation = SQLiteActivation(config_for(work), work, policy=profile.policy)
    result = activation.activate("gen-one")
    assert result.status == "ACTIVATED"
    context_db = work / "context_index.db"
    assert context_db.is_symlink()
    assert context_db.resolve() == path_one
    broken = work / "generations" / "broken" / "context_index.db"
    broken.parent.mkdir(parents=True)
    broken.write_bytes(b"not a sqlite generation")
    with pytest.raises(CoreError):
        activation.activate("broken")
    assert context_db.resolve() == path_one


def test_crash_recovery_restores_moved_legacy_file(
    profile, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    activation = SQLiteActivation(config_for(work), work, policy=profile.policy)
    original = work / "context_index.db"
    original.write_bytes(b"synthetic legacy bytes")
    legacy = work / "legacy" / "legacy-id" / "context_index.db"
    legacy.parent.mkdir(parents=True)
    shutil.move(str(original), str(legacy))
    activation.journal_path.write_text(
        json.dumps(
            {
                "phase": "legacy-moved",
                "original_context": str(original),
                "legacy_path": str(legacy),
                "previous_target": None,
            }
        )
    )
    assert activation.recover() is True
    assert original.read_bytes() == b"synthetic legacy bytes"
    assert not original.is_symlink()
    assert not activation.journal_path.exists()
