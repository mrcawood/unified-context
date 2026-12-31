"""Read-only config loading and side-effect-free import tests."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from unified_context_core.api import ContextService
from unified_context_core.config import load_config


def _config_payload(tmp_path: Path) -> dict:
    for name in ("kb", "git", "workstreams"):
        (tmp_path / name).mkdir(exist_ok=True)
    return {
        "config_version": "1.0.0",
        "silo": "silo-a",
        "index": {"path": "index/context_index.db"},
        "sources": [
            {"id": "kb-main", "kind": "kb", "root": "kb"},
            {"id": "git-main", "kind": "git", "root": "git"},
            {"id": "workstreams-main", "kind": "workstream", "root": "workstreams"},
        ],
        "policy_scopes": {"default": {"builtin": "generic-v1"}},
        "default_policy_ref": "default",
    }


def _tree(root: Path) -> list[str]:
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*"))


def test_import_is_empty_environment_and_adapter_free(tmp_path: Path) -> None:
    assert "unified_context" not in sys.modules
    assert "example_context_adapter" not in sys.modules
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(_config_payload(tmp_path)))
    before = _tree(tmp_path)
    service = ContextService.from_config(config_path)
    report = service.validate_config()
    assert report.backend_id == "sqlite"
    assert report.effective["index"]["backend"] == "sqlite"
    assert _tree(tmp_path) == before
    assert "unified_context" not in sys.modules


def test_read_only_config_load_creates_nothing(tmp_path: Path) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(_config_payload(tmp_path)))
    before = _tree(tmp_path)
    loaded = load_config(config_path)
    assert loaded.backend_id == "sqlite"
    assert loaded.config.index.path == tmp_path / "index" / "context_index.db"
    assert not (tmp_path / "index").exists()
    assert _tree(tmp_path) == before
