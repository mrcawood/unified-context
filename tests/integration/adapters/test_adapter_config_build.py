"""First-party adapter config, CLI, and index-build integration tests."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from tests.integration.adapters.cursor_fixtures import (
    record,
    synthetic_token,
    text_block,
    tool_block,
    write_session,
)
from tests.session_support import write_config
from unified_context_core.cli import main as cli_main
from unified_context_core.config import load_config
from unified_context_core.errors import ConfigError
from unified_context_core.ops.index_cycle import run_index_cycle
from unified_context_core.storage.sqlite import SQLiteIndexReader


def _make_sources(tmp_path: Path) -> tuple[Path, Path, str]:
    token = synthetic_token()
    kb_root = tmp_path / "kb"
    kb_root.mkdir(parents=True, exist_ok=True)
    (kb_root / "clean.md").write_text(
        "# Synthetic Clean KB\n\nOrdinary synthetic knowledge.\n",
        encoding="utf-8",
    )
    (kb_root / "secret.md").write_text(
        "# Synthetic Secret KB\n\n"
        f"Synthetic note with {token} inside.\n",
        encoding="utf-8",
    )
    cursor_root = tmp_path / "cursor"
    write_session(
        cursor_root,
        "project-alpha",
        "session-clean",
        [
            record("user", [text_block("Synthetic clean question.")]),
            record("assistant", [text_block("Synthetic clean answer.")]),
        ],
    )
    write_session(
        cursor_root,
        "project-alpha",
        "session-secret",
        [
            record("user", [text_block(f"Prompt carrying {token} inside.")]),
            record("assistant", [tool_block()]),
            record("assistant", [text_block(f"Answer carrying {token} inside.")]),
        ],
        subagents={
            "sub-001.jsonl": [
                record("user", [text_block("Synthetic subagent question.")])
            ]
        },
    )
    return kb_root, cursor_root, token


def test_first_party_adapters_flow_through_config_cli_and_index_build(
    tmp_path: Path,
) -> None:
    kb_root, cursor_root, token = _make_sources(tmp_path)
    config = write_config(
        tmp_path,
        sources=[
            {
                "id": "kb-adapter",
                "kind": "kb",
                "connector": "firstparty.kb",
                "root": str(kb_root),
                "options": {"screening_preset": "strict"},
            },
            {
                "id": "cursor-adapter",
                "kind": "session",
                "connector": "firstparty.cursor",
                "root": str(cursor_root),
                "options": {},
            },
        ],
        sessions={
            "enabled": False,
            "tombstones_path": str(tmp_path / "session" / "tombstones.json"),
        },
    )
    loaded = load_config(config)
    assert [source.connector for source in loaded.config.sources] == [
        "firstparty.kb",
        "firstparty.cursor",
    ]

    output = io.StringIO()
    with redirect_stdout(output):
        code = cli_main(["validate-config", "--config", str(config), "--json"])
    assert code == 0
    payload = json.loads(output.getvalue())
    assert [source["connector"] for source in payload["sources"]] == [
        "firstparty.kb",
        "firstparty.cursor",
    ]
    assert token not in output.getvalue()

    plan_output = io.StringIO()
    with redirect_stdout(plan_output):
        plan_code = cli_main(
            [
                "index",
                "plan",
                "--config",
                str(config),
                "--work-dir",
                str(tmp_path / "plan-work"),
                "--json",
            ]
        )
    assert plan_code == 0
    plan = json.loads(plan_output.getvalue())
    connectors = {
        entry["source_instance"]: entry["connector"]
        for entry in plan["sources"]
    }
    assert connectors == {
        "kb-adapter": "firstparty.kb",
        "cursor-adapter": "firstparty.cursor",
    }
    assert token not in plan_output.getvalue()

    work = tmp_path / "index-work"
    report = run_index_cycle(config_path=config, work_dir=work, activate=False)
    assert report["status"] == "BUILD_ONLY", report
    reader = SQLiteIndexReader(
        work / "generations" / report["build_id"] / "context_index.db",
        policy=None,
    )
    try:
        documents = list(reader.all_documents())
        turns = list(reader.all_turns())
        source_states = list(reader.source_states())
        session_states = list(reader.session_source_states())
    finally:
        reader.close()
    assert [document.native_id for document in documents] == ["clean.md"]
    assert token not in json.dumps(
        [document.to_dict() for document in documents], sort_keys=True
    )
    assert {state.connector for state in source_states} == {
        "firstparty.kb",
        "firstparty.cursor",
    }
    assert {state.session_id for state in session_states} == {
        "session-clean",
        "session-secret",
    }
    rendered_turns = json.dumps(
        [turn.to_dict() for turn in turns], sort_keys=True
    )
    assert token not in rendered_turns
    assert "[REDACTED_TOKEN]" in rendered_turns
    assert "Synthetic subagent question." not in rendered_turns


def test_first_party_source_screening_guardrails_fail_config_validation(
    tmp_path: Path,
) -> None:
    kb_root, cursor_root, _token = _make_sources(tmp_path)
    config = write_config(
        tmp_path,
        sources=[
            {
                "id": "cursor-adapter",
                "kind": "session",
                "connector": "firstparty.cursor",
                "root": str(cursor_root),
                "options": {"screening_preset": "permissive"},
            }
        ],
    )
    with pytest.raises(ConfigError) as excinfo:
        load_config(config)
    assert excinfo.value.reason == "SCREENING_PERMISSIVE_ACK_REQUIRED"
    assert kb_root.is_dir()


def test_first_party_cursor_reduction_policy_fails_config_validation(
    tmp_path: Path,
) -> None:
    _kb_root, cursor_root, _token = _make_sources(tmp_path)
    marker = "SYNTHETIC_POLICY_PATH_MARKER"
    policy = tmp_path / f"{marker}.json"
    policy.write_text("{}", encoding="utf-8")
    config = write_config(
        tmp_path,
        sources=[
            {
                "id": "cursor-adapter",
                "kind": "session",
                "connector": "firstparty.cursor",
                "root": str(cursor_root),
                "options": {"reduction_policy": str(policy)},
            }
        ],
    )
    with pytest.raises(ConfigError) as excinfo:
        load_config(config)
    assert excinfo.value.reason == "SOURCE_OPTION_UNSUPPORTED"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered
    assert marker not in rendered


@pytest.mark.parametrize(
    "connector",
    [
        "firstparty.hermes",
        "firstparty.codex",
        "firstparty.omp",
        "firstparty.hx",
        "firstparty.bash-history",
        "firstparty.zsh-history",
    ],
)
def test_all_first_party_session_adapters_reject_reduction_policy_at_config(
    tmp_path: Path, connector: str
) -> None:
    root = tmp_path / connector.rsplit(".", 1)[-1]
    root.mkdir()
    marker = "SYNTHETIC_POLICY_PATH_MARKER"
    policy = tmp_path / f"{marker}.json"
    policy.write_text("{}", encoding="utf-8")
    config = write_config(
        tmp_path,
        sources=[
            {
                "id": "adapter-main",
                "kind": "session",
                "connector": connector,
                "root": str(root),
                "options": {"reduction_policy": str(policy)},
            }
        ],
    )
    with pytest.raises(ConfigError) as excinfo:
        load_config(config)
    assert excinfo.value.reason == "SOURCE_OPTION_UNSUPPORTED"
    rendered = json.dumps(excinfo.value.to_dict(), sort_keys=True)
    assert str(tmp_path) not in rendered
    assert marker not in rendered


def test_history_adapters_are_opt_in_and_not_default_sources(
    tmp_path: Path,
) -> None:
    kb_root = tmp_path / "kb"
    kb_root.mkdir()
    (kb_root / "note.md").write_text("# Synthetic\n", encoding="utf-8")
    bash_root = tmp_path / "bash"
    zsh_root = tmp_path / "zsh"
    bash_root.mkdir()
    zsh_root.mkdir()
    (bash_root / "snapshot.bash_history").write_text(
        "echo bash\n", encoding="utf-8"
    )
    (zsh_root / "snapshot.zsh_history").write_text(
        "echo zsh\n", encoding="utf-8"
    )

    default_config = write_config(
        tmp_path / "without-history",
        sources=[
            {
                "id": "kb-main",
                "kind": "kb",
                "connector": "firstparty.kb",
                "root": str(kb_root),
                "options": {},
            }
        ],
    )
    loaded_default = load_config(default_config)
    assert [source.connector for source in loaded_default.config.sources] == [
        "firstparty.kb"
    ]
    assert {
        source["connector"] for source in loaded_default.effective["sources"]
    } == {"firstparty.kb"}

    explicit_config = write_config(
        tmp_path / "with-history",
        sources=[
            {
                "id": "bash-history",
                "kind": "session",
                "connector": "firstparty.bash-history",
                "root": str(bash_root),
                "options": {},
            },
            {
                "id": "zsh-history",
                "kind": "session",
                "connector": "firstparty.zsh-history",
                "root": str(zsh_root),
                "enabled": False,
                "options": {},
            },
        ],
    )
    loaded_explicit = load_config(explicit_config)
    assert [
        (source.connector, source.enabled)
        for source in loaded_explicit.config.sources
    ] == [
        ("firstparty.bash-history", True),
        ("firstparty.zsh-history", False),
    ]
