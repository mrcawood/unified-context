"""Security tests for the opt-in shell-history snapshot adapters."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.integration.adapters.shell_history_fixtures import (
    history_session_id,
    snapshot_tree,
    synthetic_token,
    write_bash_history,
    write_history,
    write_zsh_history,
    zsh_extended,
)
from unified_context_adapters import (
    BashHistoryAdapter,
    ZshHistoryAdapter,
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

ADAPTERS = (
    ("bash", "firstparty.bash-history", "BASH_HISTORY_RECORD_INVALID", ".bash_history"),
    ("zsh", "firstparty.zsh-history", "ZSH_HISTORY_RECORD_INVALID", ".zsh_history"),
)


def _policy():
    return load_profile("generic-v1").policy


def _collect(
    root: Path,
    *,
    connector: str,
    options: dict[str, object] | None = None,
    tombstones: object = None,
):
    return collect_source(
        SourceConfig(
            id="history-main",
            kind="session",
            connector=connector,
            root=root,
            options=options or {},
        ),
        silo="silo-a",
        policy=_policy(),
        limits=LimitsConfig(),
        clock=FixedClock(),
        tombstones=tombstones,
    )


def test_history_descriptors_are_read_only_and_registered() -> None:
    for adapter, expected_id in (
        (BashHistoryAdapter(), "firstparty.bash-history"),
        (ZshHistoryAdapter(), "firstparty.zsh-history"),
    ):
        descriptor = adapter.describe()
        assert descriptor.id == expected_id
        assert descriptor.id.startswith("firstparty.")
        assert descriptor.source_kinds == ("session",)
        assert descriptor.network_access is False
        assert descriptor.mutates_sources is False
        assert expected_id in default_connector_registry().ids()


def test_first_party_registry_does_not_use_entry_points() -> None:
    with patch(
        "importlib.metadata.entry_points",
        side_effect=AssertionError("entry points must not be inspected"),
    ):
        ids = first_party_connector_registry().ids()
    assert "firstparty.bash-history" in ids
    assert "firstparty.zsh-history" in ids
    assert ids == tuple(sorted(ids))


@pytest.mark.parametrize(
    "shell,connector,reason,suffix",
    ADAPTERS,
)
def test_history_errors_warnings_and_stats_are_content_safe(
    tmp_path: Path,
    shell: str,
    connector: str,
    reason: str,
    suffix: str,
) -> None:
    token = synthetic_token()
    marker = "SYNTHETIC_PRIVATE_MARKER_91"
    root = tmp_path / f"{shell}-bad"
    malformed = (
        "#not-a-timestamp\n"
        if shell == "bash"
        else ": 1767600000:not-elapsed;cmd\n"
    )
    write_history(
        root / f"snapshot{suffix}",
        f"{malformed}echo {marker} {token}\n",
    )
    with pytest.raises(CoreError) as excinfo:
        _collect(root, connector=connector)
    assert excinfo.value.reason == reason
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert marker not in rendered
    assert token not in rendered
    assert str(tmp_path) not in rendered

    ok_root = tmp_path / f"{shell}-ok"
    if shell == "bash":
        write_bash_history(
            ok_root / f"snapshot{suffix}",
            [f"echo {token}", "echo second"],
        )
    else:
        write_zsh_history(
            ok_root / f"snapshot{suffix}",
            [zsh_extended(1767600000, 0, f"echo {token}"), "echo second"],
        )
    batch = _collect(ok_root, connector=connector)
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


@pytest.mark.parametrize("shell,connector,reason,suffix", ADAPTERS)
def test_history_duplicate_content_filenames_are_distinct_sessions(
    tmp_path: Path,
    shell: str,
    connector: str,
    reason: str,
    suffix: str,
) -> None:
    root = tmp_path / f"{shell}-identity"
    write_history(root / f"one{suffix}", "echo same\n")
    write_history(root / f"two{suffix}", "echo same\n")
    batch = _collect(root, connector=connector)
    assert [state.session_id for state in batch.session_states] == [
        history_session_id(f"one{suffix}"),
        history_session_id(f"two{suffix}"),
    ]
    assert batch.stats["sessions"] == 2
    assert batch.stats["turns"] == 2
    first, second = batch.session_states
    assert first.source_revision == second.source_revision
    assert first.content_sha256 == second.content_sha256
    assert batch.turns[0].session_id != batch.turns[1].session_id
    assert batch.turns[0].uri != batch.turns[1].uri


@pytest.mark.parametrize("shell,connector,reason,suffix", ADAPTERS)
def test_history_screening_redaction_and_exclusion_never_leak_secrets(
    tmp_path: Path,
    shell: str,
    connector: str,
    reason: str,
    suffix: str,
) -> None:
    token = synthetic_token()
    root = tmp_path / f"{shell}-secrets"
    if shell == "bash":
        write_bash_history(root / "secret.bash_history", [f"echo {token}"])
        write_bash_history(root / "clean.bash_history", ["echo clean"])
    else:
        write_zsh_history(
            root / "secret.zsh_history",
            [zsh_extended(1767600000, 0, f"echo {token}")],
        )
        write_zsh_history(root / "clean.zsh_history", ["echo clean"])

    balanced = _collect(root, connector=connector)
    rendered = json.dumps(balanced.to_dict(), sort_keys=True)
    assert token not in rendered
    assert "[REDACTED_TOKEN]" in rendered
    assert balanced.stats["screening_excluded_sessions"] == 0

    strict = _collect(
        root, connector=connector, options={"screening_preset": "strict"}
    )
    assert strict.stats["screening_excluded_sessions"] == 1
    assert [state.session_id for state in strict.session_states] == [
        history_session_id(f"clean{suffix}")
    ]
    assert token not in json.dumps(strict.to_dict(), sort_keys=True)
    assert {turn.session_id for turn in strict.turns} == {
        history_session_id(f"clean{suffix}")
    }

    with pytest.raises(CoreError):
        _collect(
            root, connector=connector, options={"screening_preset": "permissive"}
        )


@pytest.mark.parametrize("shell,connector,reason,suffix", ADAPTERS)
def test_history_tombstone_skips_before_validation_and_leaks_nothing(
    tmp_path: Path,
    shell: str,
    connector: str,
    reason: str,
    suffix: str,
) -> None:
    marker = "SYNTHETIC_TOMBSTONE_PAYLOAD_MARKER"
    root = tmp_path / f"{shell}-tombstone"
    malformed = (
        f"#bad\n{marker}\n"
        if shell == "bash"
        else f": bad-header;{marker}\n"
    )
    write_history(root / f"tombstoned{suffix}", malformed)
    write_history(root / f"clean{suffix}", "echo clean\n")
    tombstones = TombstoneStore(tmp_path / "tombstones.json")
    tombstones.add(
        "silo-a",
        history_session_id(f"tombstoned{suffix}"),
        reason="synthetic-tombstone",
    )
    batch = _collect(root, connector=connector, tombstones=tombstones)
    assert [state.session_id for state in batch.session_states] == [
        history_session_id(f"clean{suffix}")
    ]
    assert batch.stats["tombstoned_sessions"] == 1
    assert batch.warnings == ("TOMBSTONED_SESSION_SKIPPED",)
    rendered = json.dumps(batch.to_dict(), sort_keys=True)
    assert marker not in rendered
    assert str(tmp_path) not in rendered


@pytest.mark.parametrize("shell,connector,reason,suffix", ADAPTERS)
def test_history_symlinks_and_path_containment_are_rejected(
    tmp_path: Path,
    shell: str,
    connector: str,
    reason: str,
    suffix: str,
) -> None:
    outside = tmp_path / f"outside{suffix}"
    write_history(outside, "echo SYNTHETIC_OUTSIDE_MARKER\n")
    linked_root = tmp_path / f"{shell}-linked-root"
    linked_root.mkdir()
    os.symlink(outside, linked_root / f"snapshot{suffix}")
    with pytest.raises(CoreError) as excinfo:
        _collect(linked_root, connector=connector)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered
    assert "SYNTHETIC_OUTSIDE_MARKER" not in rendered

    real_root = tmp_path / f"{shell}-real-root"
    write_history(real_root / f"snapshot{suffix}", "echo synthetic\n")
    symlinked_root = tmp_path / f"{shell}-symlinked-root"
    os.symlink(real_root, symlinked_root)
    with pytest.raises(CoreError) as excinfo:
        _collect(symlinked_root, connector=connector)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"

    dot_link_root = tmp_path / f"{shell}-dot-link-root"
    write_history(dot_link_root / f"snapshot{suffix}", "echo synthetic\n")
    os.symlink(outside, dot_link_root / f".hidden{suffix}")
    with pytest.raises(CoreError) as excinfo:
        _collect(dot_link_root, connector=connector)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered
    assert "SYNTHETIC_OUTSIDE_MARKER" not in rendered

    real_parent = tmp_path / f"{shell}-real-parent"
    write_history(
        real_parent / "snapshots" / f"snapshot{suffix}", "echo synthetic\n"
    )
    linked_parent = tmp_path / f"{shell}-linked-parent"
    os.symlink(real_parent, linked_parent)
    with pytest.raises(CoreError) as excinfo:
        _collect(linked_parent / "snapshots", connector=connector)
    assert excinfo.value.reason == "SOURCE_CONTAINMENT"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered


@pytest.mark.parametrize("shell,connector,reason,suffix", ADAPTERS)
def test_history_token_filename_is_not_leaked_without_opaque_ids(
    tmp_path: Path,
    shell: str,
    connector: str,
    reason: str,
    suffix: str,
) -> None:
    token = synthetic_token()
    filename = f"{token}{suffix}"
    root = tmp_path / f"{shell}-token-filename"
    write_history(root / filename, "echo synthetic command\n")
    batch = _collect(root, connector=connector)
    assert batch.stats["sessions"] == 1
    assert batch.stats["turns"] == 1
    expected_id = history_session_id(filename)
    assert batch.session_states[0].session_id == expected_id
    assert batch.turns[0].session_id == expected_id
    rendered = json.dumps(batch.to_dict(), sort_keys=True)
    assert token not in rendered
    assert filename not in rendered
    assert expected_id in rendered
    assert "[REDACTED_TOKEN]" in rendered
    assert batch.turns[0].title.startswith(f"{shell} / ")
    assert token not in batch.turns[0].title
    for state in batch.session_states:
        assert token not in state.session_id
        assert filename not in state.session_id
    for turn in batch.turns:
        assert token not in turn.uri
        assert filename not in turn.uri
        for identifier in turn.identifiers:
            assert token not in identifier.value
            assert filename not in identifier.value


@pytest.mark.parametrize("shell,connector,reason,suffix", ADAPTERS)
def test_history_collection_does_not_mutate_source_and_does_not_use_network(
    tmp_path: Path,
    shell: str,
    connector: str,
    reason: str,
    suffix: str,
) -> None:
    token = synthetic_token()
    root = tmp_path / f"{shell}-immutable"
    write_history(
        root / f"snapshot{suffix}",
        f"echo {token}\necho second\n",
    )
    (root / "notes.txt").write_text("synthetic note\n", encoding="utf-8")
    before = snapshot_tree(root)
    batch = _collect(root, connector=connector)
    _collect(root, connector=connector, options={"screening_preset": "strict"})
    assert snapshot_tree(root) == before
    assert batch.stats["network_attempts"] == 0
    assert not (root / ".cache").exists()

    adapter = (
        BashHistoryAdapter() if shell == "bash" else ZshHistoryAdapter()
    )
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


@pytest.mark.parametrize("shell,connector,reason,suffix", ADAPTERS)
def test_history_unreadable_root_fails_closed_content_safe(
    tmp_path: Path,
    shell: str,
    connector: str,
    reason: str,
    suffix: str,
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root bypasses mode-based unreadable checks")
    root = tmp_path / f"{shell}-unreadable"
    write_history(root / f"snapshot{suffix}", "echo synthetic\n")
    with _unreadable_directory(root):
        with pytest.raises(CoreError) as excinfo:
            _collect(root, connector=connector)
    assert excinfo.value.reason == "SOURCE_UNAVAILABLE"
    assert excinfo.value.code == "SOURCE_UNAVAILABLE"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered
    assert str(root) not in str(excinfo.value)
    assert "Permission denied" not in rendered
    assert "Errno" not in rendered
