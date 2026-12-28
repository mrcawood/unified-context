"""Config validation tests for per-source screening presets."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from unified_context_core.config import load_config
from unified_context_core.errors import CoreError
from unified_context_core.screening import (
    SCREENING_REASON_ACK_INVALID,
    SCREENING_REASON_ACK_REQUIRED,
    SCREENING_REASON_PRESET_INVALID,
)


def _write_config(tmp_path: Path, options: object) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    kb = tmp_path / "kb"
    kb.mkdir(exist_ok=True)
    (kb / "doc.md").write_text("# Doc\n\nSafe synthetic body.\n", encoding="utf-8")
    payload = {
        "config_version": "1.0.0",
        "silo": "silo-a",
        "index": {"path": str(tmp_path / "index" / "context_index.db")},
        "sources": [
            {
                "id": "kb-main",
                "kind": "kb",
                "root": str(kb),
                "options": options,
            }
        ],
        "policy_scopes": {"default": {"builtin": "generic-v1"}},
        "default_policy_ref": "default",
    }
    path = tmp_path / "config.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_config_accepts_valid_presets_and_preserves_options(tmp_path: Path) -> None:
    cases = (
        ({}, "balanced"),
        ({"screening_preset": "strict"}, "strict"),
        ({"screening_preset": "balanced"}, "balanced"),
        (
            {
                "screening_preset": "permissive",
                "screening_permissive_acknowledged": True,
            },
            "permissive",
        ),
        (
            {
                "screening_preset": "strict",
                "screening_permissive_acknowledged": False,
            },
            "strict",
        ),
    )
    for index, (options, expected) in enumerate(cases):
        path = _write_config(tmp_path / f"case-{index}", options)
        loaded = load_config(path)
        source = loaded.config.sources[0]
        if "screening_preset" in options:
            assert source.options["screening_preset"] == expected
        else:
            assert "screening_preset" not in source.options
        report_source = loaded.effective["sources"][0]
        assert report_source["options"] == dict(source.options)


def test_config_rejects_invalid_preset_values(tmp_path: Path) -> None:
    for index, value in enumerate(("relaxed", "", None, 3, ["strict"], {"x": 1})):
        path = _write_config(
            tmp_path / f"invalid-{index}", {"screening_preset": value}
        )
        with pytest.raises(CoreError) as excinfo:
            load_config(path)
        assert excinfo.value.reason == SCREENING_REASON_PRESET_INVALID


def test_config_requires_permissive_acknowledgement(tmp_path: Path) -> None:
    for index, options in enumerate(
        (
            {"screening_preset": "permissive"},
            {
                "screening_preset": "permissive",
                "screening_permissive_acknowledged": False,
            },
        )
    ):
        path = _write_config(tmp_path / f"missing-ack-{index}", options)
        with pytest.raises(CoreError) as excinfo:
            load_config(path)
        assert excinfo.value.reason == SCREENING_REASON_ACK_REQUIRED


def test_config_rejects_invalid_acknowledgement_types_and_nonpermissive_use(
    tmp_path: Path,
) -> None:
    cases = (
        {
            "screening_preset": "permissive",
            "screening_permissive_acknowledged": "true",
        },
        {
            "screening_preset": "permissive",
            "screening_permissive_acknowledged": 1,
        },
        {
            "screening_preset": "balanced",
            "screening_permissive_acknowledged": True,
        },
    )
    for index, options in enumerate(cases):
        path = _write_config(tmp_path / f"bad-ack-{index}", options)
        with pytest.raises(CoreError) as excinfo:
            load_config(path)
        assert excinfo.value.reason == SCREENING_REASON_ACK_INVALID


def test_config_invalid_screening_does_not_mutate_existing_config_shape(
    tmp_path: Path,
) -> None:
    path = _write_config(tmp_path / "stable", {"screening_preset": "strict"})
    raw = json.loads(path.read_text(encoding="utf-8"))
    copied = copy.deepcopy(raw)
    copied["sources"][0]["options"]["screening_preset"] = "unknown"
    bad = tmp_path / "stable-bad.json"
    bad.write_text(json.dumps(copied), encoding="utf-8")
    with pytest.raises(CoreError):
        load_config(bad)
    assert load_config(path).config.sources[0].options["screening_preset"] == "strict"
