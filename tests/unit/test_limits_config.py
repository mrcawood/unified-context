"""Contract ceiling tests for limits.max_file_bytes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from unified_context_core.config import config_json_schema, load_config
from unified_context_core.models import LimitsConfig

DEFAULT_MAX_FILE_BYTES = 10 * 1024 * 1024
CONTRACT_MAX_FILE_BYTES = 64 * 1024 * 1024


def _write_config(tmp_path: Path, max_file_bytes: int) -> Path:
    corpus = tmp_path / "kb"
    corpus.mkdir(exist_ok=True)
    payload = {
        "config_version": "1.0.0",
        "silo": "silo-a",
        "index": {"path": "index/context_index.db"},
        "sources": [{"id": "kb-main", "kind": "kb", "root": "kb"}],
        "policy_scopes": {"default": {"builtin": "generic-v1"}},
        "default_policy_ref": "default",
        "limits": {"max_file_bytes": max_file_bytes},
    }
    path = tmp_path / "config.json"
    path.write_text(json.dumps(payload))
    return path


def test_max_file_bytes_default_remains_10_mib(tmp_path: Path) -> None:
    assert LimitsConfig().max_file_bytes == DEFAULT_MAX_FILE_BYTES
    payload = json.loads(_write_config(tmp_path, DEFAULT_MAX_FILE_BYTES).read_text())
    del payload["limits"]
    path = tmp_path / "config-default.json"
    path.write_text(json.dumps(payload))
    assert load_config(path).config.limits.max_file_bytes == DEFAULT_MAX_FILE_BYTES


def test_max_file_bytes_accepts_values_above_default_up_to_contract_maximum(
    tmp_path: Path,
) -> None:
    for value in (DEFAULT_MAX_FILE_BYTES + 1, 13 * 1024 * 1024, CONTRACT_MAX_FILE_BYTES):
        assert LimitsConfig(max_file_bytes=value).max_file_bytes == value
        loaded = load_config(_write_config(tmp_path, value))
        assert loaded.config.limits.max_file_bytes == value


def test_max_file_bytes_rejects_values_above_contract_maximum(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        LimitsConfig(max_file_bytes = CONTRACT_MAX_FILE_BYTES + 1)
    with pytest.raises(ValueError):
        load_config(_write_config(tmp_path, CONTRACT_MAX_FILE_BYTES + 1))


def test_max_file_bytes_schema_maximum_is_contract_maximum() -> None:
    generated = config_json_schema()
    assert (
        generated["properties"]["limits"]["properties"]["max_file_bytes"]["maximum"]
        == CONTRACT_MAX_FILE_BYTES
    )
    for relative in (
        Path("src") / "unified_context_core" / "contracts" / "config.schema.json",
        Path("contracts") / "config.schema.json",
    ):
        schema = json.loads((Path(__file__).resolve().parents[2] / relative).read_text())
        assert (
            schema["properties"]["limits"]["properties"]["max_file_bytes"]["maximum"]
            == CONTRACT_MAX_FILE_BYTES
        )
