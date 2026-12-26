"""Session snapshot validation tests."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from tests._helpers import make_turn
from unified_context_core.sessions import snapshot


def _turns(silo: str, session_id: str, count: int = 2):
    return tuple(make_turn(silo, session_id, index, "snap") for index in range(count))


def test_current_and_last_good_adversarial_matrix(tmp_path: Path) -> None:
    root = tmp_path / "snapshots"
    store = snapshot.SnapshotStore(root, silo="silo-a", producer_id="producer-a")
    store.export(_turns("silo-a", "session-a"))
    authorized = (("silo-a", "producer-a"),)
    valid = snapshot.validate_snapshot(
        store.current_path,
        expected_silo="silo-a",
        expected_producer_id="producer-a",
        authorized_producers=authorized,
    )
    assert valid.valid
    # A misnamed copy is rejected even though the header is valid.
    misnamed = root / "silo-a~producer-b.jsonl"
    shutil.copy2(store.current_path, misnamed)
    assert not snapshot.validate_snapshot(
        misnamed,
        expected_silo="silo-a",
        expected_producer_id="producer-a",
        authorized_producers=authorized,
    ).valid
    # A wrong expected producer is rejected.
    assert not snapshot.validate_snapshot(
        store.current_path,
        expected_silo="silo-a",
        expected_producer_id="producer-b",
        authorized_producers=authorized,
    ).valid
    # Current and last-good go through the same leak gate.
    store.last_good_dir.mkdir()
    os.chmod(store.last_good_dir, 0o700)
    shutil.copy2(store.current_path, store.last_good_path)
    store.leak_scanner = lambda turn: "snap" in turn.prompt
    current = store.validate_current()
    last_good = store.validate_last_good()
    active = store.load_active()
    assert not current.valid
    assert not last_good.valid
    assert last_good.reason == "SNAPSHOT_LEAK_DETECTED"
    assert not active.valid


def test_hyphenated_pairs_are_injective_and_coexist(tmp_path: Path) -> None:
    assert snapshot.v2_filename("a--b", "c") == "a--b~c.jsonl"
    assert snapshot.v2_filename("a", "b--c") == "a~b--c.jsonl"
    root = tmp_path / "snapshots"
    root.mkdir(mode=0o700)
    first = snapshot.write_v2_snapshot((), root, silo="a--b", producer_id="c")
    second = snapshot.write_v2_snapshot((), root, silo="a", producer_id="b--c")
    assert first.path != second.path
    assert sorted(path.name for path in root.glob("*.jsonl")) == [
        "a--b~c.jsonl",
        "a~b--c.jsonl",
    ]
    for path, silo, producer in (
        (first.path, "a--b", "c"),
        (second.path, "a", "b--c"),
    ):
        validation = snapshot.validate_snapshot(
            path,
            expected_silo=silo,
            expected_producer_id=producer,
            authorized_producers=((silo, producer),),
        )
        assert validation.valid


def test_mode_parent_owner_and_symlink_preflight_is_read_only(
    tmp_path: Path,
) -> None:
    root = tmp_path / "snapshots"
    root.mkdir(mode=0o700)
    exported = snapshot.write_v2_snapshot(
        (), root, silo="silo-a", producer_id="producer-a"
    )
    os.chmod(exported.path, 0o640)
    before = os.stat(exported.path).st_mode & 0o777
    preflight = snapshot.preflight_snapshot(exported.path)
    assert not preflight.ok
    assert not preflight.file_mode_0600
    assert os.stat(exported.path).st_mode & 0o777 == before == 0o640
    validation = snapshot.validate_snapshot(
        exported.path,
        expected_silo="silo-a",
        expected_producer_id="producer-a",
        authorized_producers=(("silo-a", "producer-a"),),
    )
    assert not validation.valid
    link = root / "link.jsonl"
    link.symlink_to(exported.path)
    linked = snapshot.preflight_snapshot(link)
    assert linked.symlink
    assert not linked.ok
