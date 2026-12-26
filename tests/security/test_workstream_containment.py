"""Workstream path containment and leak-avoidance tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from unified_context_core.connectors.registry import collect_source
from unified_context_core.errors import CoreError
from unified_context_core.models import LimitsConfig, SourceConfig

CANARY = "WP-A-CONTAINMENT-CANARY-7b1f"


def _outside(base: Path) -> Path:
    outside = base / "outside"
    outside.mkdir()
    (outside / "workstream.json").write_text(
        json.dumps({"workstream_id": "outside", "title": CANARY})
    )
    (outside / "notes.md").write_text(CANARY)
    return outside


def _collect(root: Path, *, options: dict | None = None):
    source = SourceConfig(
        id="workstreams-main",
        kind="workstream",
        root=root,
        options=options or {},
    )
    return collect_source(
        source,
        silo="silo-a",
        policy=_policy(),
        limits=LimitsConfig(),
    )


def _policy():
    from unified_context_core.conformance.runner import load_profile

    return load_profile("generic-v1").policy


def _assert_escape_rejected(root: Path, options: dict | None = None) -> None:
    with pytest.raises(CoreError) as excinfo:
        _collect(root, options=options)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"
    assert CANARY not in str(excinfo.value)
    assert CANARY not in json.dumps(excinfo.value.to_dict())


def test_absolute_workstream_path_is_rejected_without_outside_canary(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workstreams"
    root.mkdir()
    (root / "safe").mkdir()
    (root / "safe" / "workstream.json").write_text('{"workstream_id": "safe"}')
    outside = _outside(tmp_path)
    _assert_escape_rejected(
        root, {"manifest_name": str(outside / "workstream.json")}
    )


def test_dotdot_workstream_path_is_rejected_without_outside_canary(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workstreams"
    root.mkdir()
    _outside(tmp_path)
    _assert_escape_rejected(
        root, {"manifest_name": "../outside/workstream.json"}
    )


def test_nested_symlink_escape_is_rejected_without_outside_canary(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workstreams"
    root.mkdir()
    outside = _outside(tmp_path)
    (root / "nested").symlink_to(outside, target_is_directory=True)
    _assert_escape_rejected(root)


def test_non_regular_workstream_target_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "workstreams"
    ws = root / "ws"
    ws.mkdir(parents=True)
    (ws / "workstream.json").write_text('{"workstream_id": "ws"}')
    outside = _outside(tmp_path)
    # A directory symlink is not a regular notes file; its contents must not
    # be read or indexed.
    (ws / "notes.md").symlink_to(outside, target_is_directory=True)
    batch = _collect(root)
    assert CANARY not in json.dumps(
        [document.to_dict() for document in batch.documents], sort_keys=True
    )
    # A FIFO is also not a regular file.
    fifo_root = tmp_path / "fifo-workstreams"
    fifo_root.mkdir()
    import os

    os.mkfifo(fifo_root / "notes.md")
    empty = _collect(fifo_root)
    assert empty.documents == ()


def test_outside_canary_is_never_read_for_any_escape(tmp_path: Path) -> None:
    cases = []
    for name in ("absolute", "dotdot", "symlink"):
        base = tmp_path / name
        root = base / "workstreams"
        root.mkdir(parents=True)
        outside = _outside(base)
        options = None
        if name == "absolute":
            options = {"manifest_name": str(outside / "workstream.json")}
        elif name == "dotdot":
            options = {"manifest_name": "../outside/workstream.json"}
        else:
            (root / "nested").symlink_to(outside, target_is_directory=True)
        cases.append((root, options))
    for root, options in cases:
        try:
            batch = _collect(root, options=options)
        except CoreError as exc:
            assert CANARY not in str(exc)
            assert CANARY not in json.dumps(exc.to_dict())
        else:
            payload = json.dumps(
                [document.to_dict() for document in batch.documents],
                sort_keys=True,
            )
            assert CANARY not in payload


def test_workstream_path_swap_race_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workstreams"
    race = root / "race"
    race.mkdir(parents=True)
    (race / "workstream.json").write_text('{"workstream_id": "race"}')
    outside = _outside(tmp_path)
    original_is_dir = Path.is_dir
    swapped = {"done": False}

    def racing_is_dir(self: Path, *, follow_symlinks: bool = True) -> bool:
        result = original_is_dir(self, follow_symlinks=follow_symlinks)
        if self == race and result and not swapped["done"]:
            swapped["done"] = True
            import shutil

            shutil.rmtree(race)
            race.symlink_to(outside, target_is_directory=True)
        return result

    monkeypatch.setattr(Path, "is_dir", racing_is_dir)
    with pytest.raises(CoreError) as excinfo:
        _collect(root)
    assert swapped["done"]
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"
    assert CANARY not in str(excinfo.value)
