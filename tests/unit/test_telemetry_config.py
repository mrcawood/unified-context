"""Validated telemetry config, fingerprint exclusion, and CLI tests."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from unified_context_core.config import config_json_schema, load_config
from unified_context_core.errors import ConfigError
from unified_context_core.mcp.tools import _config_fingerprint
from unified_context_core.telemetry.schema import make_event, utc_now
from unified_context_core.telemetry.store import TelemetryStore


def _config_payload(tmp_path: Path, telemetry: dict | None = None) -> dict:
    corpus = tmp_path / "kb"
    corpus.mkdir(exist_ok=True)
    payload = {
        "config_version": "1.0.0",
        "silo": "silo-a",
        "index": {"path": "index/context_index.db"},
        "sources": [{"id": "kb-main", "kind": "kb", "root": "kb"}],
        "policy_scopes": {"default": {"builtin": "generic-v1"}},
        "default_policy_ref": "default",
    }
    if telemetry is not None:
        payload["telemetry"] = telemetry
    return payload


def _write_config(tmp_path: Path, telemetry: dict | None = None) -> Path:
    path = tmp_path / "config.json"
    path.write_text(json.dumps(_config_payload(tmp_path, telemetry)))
    return path


def _key_file(tmp_path: Path) -> Path:
    path = tmp_path / "telemetry-key"
    path.write_bytes(b"k" * 32)
    os.chmod(path, 0o600)
    return path


def test_telemetry_defaults_and_validated_block(tmp_path: Path) -> None:
    loaded = load_config(_write_config(tmp_path))
    telemetry = loaded.config.telemetry
    assert telemetry.enabled is False
    assert telemetry.path is None
    assert telemetry.queue_size == 2048
    assert telemetry.batch_size == 100
    assert telemetry.flush_seconds == 2.0
    assert telemetry.detail_retention_days == 30
    assert telemetry.evaluation_retention_days == 730
    assert telemetry.rollup_retention_days == 365
    assert telemetry.max_detail_bytes == 512 * 1024 * 1024
    assert telemetry.probe_min_chunks is None
    assert loaded.effective["telemetry"]["enabled"] is False
    assert loaded.config.to_dict()["telemetry"]["enabled"] is False
    assert "telemetry" not in loaded.config.to_fingerprint_dict()

    key_path = _key_file(tmp_path)
    config_path = _write_config(
        tmp_path,
        {
            "enabled": True,
            "path": "state/telemetry.db",
            "queue_size": 16,
            "batch_size": 4,
            "flush_seconds": 0.5,
            "detail_retention_days": 7,
            "evaluation_retention_days": 900,
            "rollup_retention_days": 90,
            "max_detail_bytes": 4096,
            "probe_min_chunks": 123,
            "key_file": "telemetry-key",
        },
    )
    loaded = load_config(config_path)
    telemetry = loaded.config.telemetry
    assert telemetry.enabled is True
    assert telemetry.path == tmp_path / "state" / "telemetry.db"
    assert telemetry.queue_size == 16
    assert telemetry.batch_size == 4
    assert telemetry.flush_seconds == 0.5
    assert telemetry.detail_retention_days == 7
    assert telemetry.evaluation_retention_days == 900
    assert telemetry.rollup_retention_days == 90
    assert telemetry.max_detail_bytes == 4096
    assert telemetry.probe_min_chunks == 123
    assert telemetry.key_file == key_path
    assert loaded.effective["telemetry"]["path"] == str(
        tmp_path / "state" / "telemetry.db"
    )

    env_path = _write_config(
        tmp_path,
        {
            "enabled": True,
            "path": "state/telemetry.db",
            "key_file": "env:UC_TELEMETRY_KEY",
        },
    )
    env_loaded = load_config(env_path)
    assert env_loaded.config.telemetry.key_file == "env:UC_TELEMETRY_KEY"
    assert env_loaded.effective["telemetry"]["key_file"] == "env:UC_TELEMETRY_KEY"


def test_telemetry_config_rejects_invalid_values(tmp_path: Path) -> None:
    cases = [
        {"enabled": True},
        {"enabled": "yes"},
        {"enabled": False, "queue_size": 0},
        {"enabled": False, "batch_size": 0},
        {"enabled": False, "flush_seconds": 0},
        {"enabled": False, "flush_seconds": "fast"},
        {"enabled": False, "detail_retention_days": 0},
        {"enabled": False, "evaluation_retention_days": -1},
        {"enabled": False, "rollup_retention_days": 0},
        {"enabled": False, "max_detail_bytes": 0},
        {"enabled": False, "probe_min_chunks": 0},
        {"enabled": False, "key_file": "env:BAD-NAME"},
        {"enabled": False, "unknown_field": True},
    ]
    for telemetry in cases:
        path = _write_config(tmp_path, telemetry)
        with pytest.raises(ConfigError):
            load_config(path)
    # A configured key file need not exist at load time so retrieval can stay
    # available while the sink reports a visible disabled health code.
    path = _write_config(
        tmp_path,
        {
            "enabled": True,
            "path": "state/telemetry.db",
            "key_file": "missing-key",
        },
    )
    loaded = load_config(path)
    assert loaded.config.telemetry.enabled is True
    assert loaded.config.telemetry.key_file == tmp_path / "missing-key"


def test_config_schema_and_contract_include_telemetry() -> None:
    schema = config_json_schema()
    assert "telemetry" in schema["properties"]
    telemetry = schema["properties"]["telemetry"]
    assert telemetry["additionalProperties"] is False
    assert "queue_size" in telemetry["properties"]
    contract = json.loads(
        (
            Path(__file__).resolve().parents[2]
            / "src"
            / "unified_context_core"
            / "contracts"
            / "config.schema.json"
        ).read_text()
    )
    assert "telemetry" in contract["properties"]
    assert contract["properties"]["telemetry"]["additionalProperties"] is False


def test_telemetry_changes_do_not_alter_config_fingerprint_or_index_plan(
    tmp_path: Path, capsys
) -> None:
    from unified_context_core.cli import main

    (tmp_path / "kb").mkdir(exist_ok=True)
    (tmp_path / "kb" / "alpha.md").write_text(
        "# Alpha\n\nSynthetic corpus document for fingerprint testing.\n"
    )
    off_path = _write_config(tmp_path, {"enabled": False})
    on_path = tmp_path / "config-on.json"
    on_payload = _config_payload(tmp_path, {"enabled": True, "path": "state/telemetry.db"})
    on_path.write_text(json.dumps(on_payload))
    off = load_config(off_path).config
    on = load_config(on_path).config
    assert off.to_dict() != on.to_dict()
    assert off.to_fingerprint_dict() == on.to_fingerprint_dict()
    assert _config_fingerprint(off) == _config_fingerprint(on)

    code = main(["index", "plan", "--config", str(off_path), "--json"])
    assert code == 0
    off_plan = json.loads(capsys.readouterr().out)
    code = main(["index", "plan", "--config", str(on_path), "--json"])
    assert code == 0
    on_plan = json.loads(capsys.readouterr().out)
    assert off_plan["config_fingerprint"] == on_plan["config_fingerprint"]


def test_cli_telemetry_status_epochs_soak_rollup_prune(tmp_path: Path, capsys) -> None:
    from unified_context_core.cli import main

    key_path = _key_file(tmp_path)
    config_path = _write_config(
        tmp_path,
        {
            "enabled": True,
            "path": "state/telemetry.db",
            "key_file": "telemetry-key",
        },
    )
    db_path = tmp_path / "state" / "telemetry.db"
    code = main(["telemetry", "status", "--config", str(config_path), "--json"])
    assert code == 0
    status = json.loads(capsys.readouterr().out)
    assert status["ok"] is True
    assert status["enabled"] is True
    assert status["health_code"] == "OK"
    assert status["path"] == str(db_path)
    assert status["exists"] is False
    assert status["fingerprinting"] is True
    assert status["key_id"]

    code = main(
        [
            "telemetry",
            "epoch",
            "start",
            "--config",
            str(config_path),
            "--epoch-id",
            "epoch-cli",
            "--label",
            "steady",
            "--build-id",
            "build-a",
            "--golden-id",
            "golden-a",
            "--golden-status",
            "PROVISIONAL",
            "--mode",
            "hybrid",
            "--route-policy",
            "lexical_first_hybrid_conceptual",
            "--target-chunks",
            "100",
            "--required-comparable-count",
            "50",
            "--json",
        ]
    )
    assert code == 0
    started = json.loads(capsys.readouterr().out)
    assert started["ok"] is True
    assert started["epoch"]["epoch_id"] == "epoch-cli"
    assert started["epoch"]["state"] == "open"
    assert started["epoch"]["config_fingerprint"]

    today = utc_now()[:10]
    store = TelemetryStore(db_path, initialize=False)
    store.write_event(
        make_event(
            "evaluation",
            ts=f"{today}T04:00:00+00:00",
            epoch_id="epoch-cli",
            build_id="build-a",
            run_id="run-cli",
            golden_id="golden-a",
            golden_status="PROVISIONAL",
            mode="hybrid",
            route_policy="lexical_first_hybrid_conceptual",
            scale_label="production",
            production_claim=True,
            scale_satisfied=True,
            comparable_declared_count=50,
            comparable_executed=50,
            queries_executed=60,
            degraded_queries=0,
            gate_status="PASS",
            recall_at_10=0.9,
            ndcg_at_10=0.8,
        )
    )
    code = main(
        ["telemetry", "soak-status", "--config", str(config_path), "--json"]
    )
    assert code == 0
    soak = json.loads(capsys.readouterr().out)
    assert soak["ok"] is True
    assert soak["epoch_id"] == "epoch-cli"
    assert soak["eligible_days"] == 1
    assert soak["eligible_comparable_queries"] == 50

    code = main(
        [
            "telemetry",
            "rollup",
            "--config",
            str(config_path),
            "--day",
            today,
            "--json",
        ]
    )
    assert code == 0
    rollup = json.loads(capsys.readouterr().out)
    assert rollup["ok"] is True
    assert rollup["rollup_rows"] >= 1
    assert rollup["soak_day_rows"] == 1

    code = main(
        ["telemetry", "summary", "--config", str(config_path), "--json"]
    )
    assert code == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["ok"] is True
    assert summary["counts_by_type"] == {"evaluation": 1}

    code = main(
        ["telemetry", "prune", "--config", str(config_path), "--json"]
    )
    assert code == 0
    pruned = json.loads(capsys.readouterr().out)
    assert pruned["ok"] is True
    assert pruned["soak_days_preserved"] is True

    code = main(
        ["telemetry", "epoch", "close", "--config", str(config_path), "--json"]
    )
    assert code == 0
    closed = json.loads(capsys.readouterr().out)
    assert closed["epoch"]["state"] == "closed"

    code = main(
        ["telemetry", "epoch", "list", "--config", str(config_path), "--json"]
    )
    assert code == 0
    listed = json.loads(capsys.readouterr().out)
    assert [item["epoch_id"] for item in listed["epochs"]] == ["epoch-cli"]
    assert listed["epochs"][0]["state"] == "closed"

    code = main(
        [
            "telemetry",
            "soak-status",
            "--config",
            str(config_path),
            "--epoch",
            "epoch-cli",
            "--json",
        ]
    )
    assert code == 0
    historical = json.loads(capsys.readouterr().out)
    assert historical["historical"] is True
    assert historical["eligible_days"] == 1

    code = main(
        ["telemetry", "status", "--config", str(config_path), "--json"]
    )
    assert code == 0
    after = json.loads(capsys.readouterr().out)
    assert after["exists"] is True
    assert after["schema_version"] == "1.0.0"
    assert after["journal_mode"] == "wal"
    assert after["total_events"] == 1
    assert after["epochs"]["total"] == 1
    assert after["epochs"]["closed"] == 1
    assert after["open_epoch"] is None

    code = main(
        [
            "telemetry",
            "epoch",
            "close",
            "--config",
            str(config_path),
            "--epoch",
            "missing-epoch",
            "--json",
        ]
    )
    assert code == 2
    error = json.loads(capsys.readouterr().out)
    assert error["ok"] is False


def test_cli_status_reports_disabled_without_database(tmp_path: Path, capsys) -> None:
    from unified_context_core.cli import main

    config_path = _write_config(tmp_path, {"enabled": False})
    code = main(["telemetry", "status", "--config", str(config_path), "--json"])
    assert code == 0
    status = json.loads(capsys.readouterr().out)
    assert status["enabled"] is False
    assert status["health_code"] == "TELEMETRY_DISABLED"
    assert status["exists"] is False
