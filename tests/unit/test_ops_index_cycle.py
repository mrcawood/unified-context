"""WP-I index cycle and CLI ops surface tests."""

from __future__ import annotations

import json
from pathlib import Path

from unified_context_core.cli import build_parser, main
from unified_context_core.ops.index_cycle import run_index_cycle


def _write_config(tmp_path: Path, *, second_source: bool = False) -> Path:
    corpus = tmp_path / "corpus"
    for name in ("kb", "git", "workstreams"):
        (corpus / name).mkdir(parents=True, exist_ok=True)
    (corpus / "kb" / "alpha.md").write_text("# Alpha\n\nFirst synthetic document.\n")
    if second_source:
        (corpus / "kb" / "beta.md").write_text("# Beta\n\nSecond synthetic document.\n")
    config = {
        "config_version": "1.0.0",
        "silo": "silo-a",
        "index": {"path": str(tmp_path / "index" / "context_index.db")},
        "sources": [
            {"id": "kb-main", "kind": "kb", "root": str(corpus / "kb")},
        ],
        "policy_scopes": {"default": {"builtin": "generic-v1"}},
        "default_policy_ref": "default",
        "restore_receipts_dir": str(tmp_path / "receipts"),
    }
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    return path


def test_cli_parser_registers_ops_group_and_restore_receipt_subcommands() -> None:
    parser = build_parser()
    args = parser.parse_args(
        [
            "ops",
            "restore-receipt",
            "produce",
            "--dump",
            "x.dump",
            "--source-build-id",
            "build-1",
            "--restore-target",
            "target",
            "--owner",
            "owner",
            "--store-id",
            "context-index",
            "--realm-id",
            "silo-a",
            "--receipts-dir",
            "receipts",
        ]
    )
    assert args.command == "ops"
    assert args.ops_command == "restore-receipt"
    assert args.receipt_command == "produce"
    args = parser.parse_args(["ops", "metrics-export", "--state", "state.json"])
    assert args.ops_command == "metrics-export"
    args = parser.parse_args(
        [
            "ops",
            "index-cycle",
            "--config",
            "c.json",
            "--work-dir",
            "w",
            "--trigger",
            "main",
        ]
    )
    assert args.trigger == "main"
    args = parser.parse_args(["ops", "metrics-record", "--state", "state.json"])
    assert args.ops_command == "metrics-record"
    args = parser.parse_args(
        [
            "ops",
            "tag-snapshot",
            "--snapshot-id",
            "abcdef123456",
            "--add",
            "uc-postgres-REDACTED",
            "--remove",
            "rag-postgres-REDACTED",
        ]
    )
    assert args.ops_command == "tag-snapshot"
    assert args.add == ["uc-postgres-REDACTED"]
    assert args.remove == ["rag-postgres-REDACTED"]


def test_index_cycle_reports_typed_restore_receipt_selection_reason(
    tmp_path: Path,
) -> None:
    config = _write_config(tmp_path)
    payload = json.loads(config.read_text())
    payload["restore_receipt_selection"] = "latest_valid"
    config.write_text(json.dumps(payload))
    report = run_index_cycle(
        config_path=config,
        work_dir=tmp_path / "index",
        trigger="main",
    )
    assert report["status"] == "ACTIVATED", report
    assert report["restore_receipt_selection"] == {
        "status": "NOT_REQUIRED",
        "reason": "NO_SOURCE_REMOVALS",
    }
    del payload["restore_receipts_dir"]
    payload["index"]["path"] = str(tmp_path / "index-second" / "context_index.db")
    config.write_text(json.dumps(payload))
    second = run_index_cycle(
        config_path=config,
        work_dir=tmp_path / "index-second",
        trigger="main",
    )
    assert second["status"] == "ACTIVATED", second
    assert second["restore_receipt_selection"] == {
        "status": "CONFIG_INCOMPLETE",
        "reason": "RESTORE_RECEIPTS_DIR_UNSET",
    }


def test_index_cycle_builds_and_activates_generation(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    report = run_index_cycle(
        config_path=config,
        work_dir=tmp_path / "index",
        trigger="main",
    )
    assert report["status"] == "ACTIVATED", report
    assert report["build_exit_code"] == 0
    assert report["activation_exit_code"] == 0
    assert report["build_id"]
    assert report["activation"]["status"] == "ACTIVATED"
    assert (tmp_path / "index" / "context_index.db").is_symlink()


def test_index_cycle_can_build_without_activation_and_rejects_bad_trigger(
    tmp_path: Path,
) -> None:
    config = _write_config(tmp_path)
    report = run_index_cycle(
        config_path=config,
        work_dir=tmp_path / "index",
        activate=False,
    )
    assert report["status"] == "BUILD_ONLY"
    assert (tmp_path / "index" / "context_index.db").is_symlink() is False
    try:
        run_index_cycle(
            config_path=config,
            work_dir=tmp_path / "index",
            trigger="bad trigger;",
        )
    except ValueError as exc:
        assert "trigger" in str(exc)
    else:
        raise AssertionError("invalid trigger should be rejected")


def test_cli_ops_metrics_export_round_trip(tmp_path: Path, capsys) -> None:
    from unified_context_core.ops.metrics import MetricsStore

    store = MetricsStore(silo="silo-a")
    store.set_index_state("kb-main", lag_seconds=1.0, source_generation=1, documents=2, chunks=3)
    state = tmp_path / "metrics.json"
    store.save(state)
    output = tmp_path / "metrics.prom"
    code = main(
        [
            "ops",
            "metrics-export",
            "--state",
            str(state),
            "--output",
            str(output),
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "PASS"
    assert "uc_documents_total" in output.read_text()
