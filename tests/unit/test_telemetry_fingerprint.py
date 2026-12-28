"""HMAC query fingerprint and key loading tests."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path

import pytest

from unified_context_core.telemetry.errors import TelemetryKeyError
from unified_context_core.telemetry.fingerprint import (
    KEY_BYTES,
    TelemetryKeyRing,
    fingerprint_query,
    load_key_ring,
)


def _write_key(path: Path, data: bytes, mode: int = 0o600) -> Path:
    path.write_bytes(data)
    os.chmod(path, mode)
    return path


def test_raw_key_file_is_stable_and_keyed(tmp_path: Path) -> None:
    key_a = bytes(range(32))
    key_b = bytes(range(1, 33))
    ring_a = load_key_ring(_write_key(tmp_path / "key-a", key_a))
    ring_b = load_key_ring(_write_key(tmp_path / "key-b", key_b))
    first, key_id = ring_a.fingerprint("Alpha beta")
    second, key_id_again = ring_a.fingerprint("  alpha   BETA  ")
    assert key_id == key_id_again == ring_a.active_key_id
    assert first == second
    assert len(first) == 64
    assert first != ring_b.fingerprint("Alpha beta")[0]
    assert key_id != ring_b.active_key_id
    # Keyed HMAC is not an unkeyed digest and never embeds the query text.
    raw_digest = hashlib.sha256(b"alpha beta").hexdigest()
    assert first != raw_digest
    assert "alpha" not in first
    assert fingerprint_query("Alpha beta", key_a) == first


def test_key_ring_rotation_preserves_old_key_ids(tmp_path: Path) -> None:
    key_old = b"o" * KEY_BYTES
    key_new = b"n" * KEY_BYTES
    payload = {
        "active": "key-new",
        "keys": {
            "key-new": key_new.hex(),
            "key-old": base64.b64encode(key_old).decode("ascii"),
        },
    }
    path = _write_key(tmp_path / "ring.json", json.dumps(payload).encode("utf-8"))
    ring = load_key_ring(path)
    assert ring.active_key_id == "key-new"
    new_fp, new_id = ring.fingerprint("query one")
    old_fp, old_id = ring.fingerprint("query one", key_id="key-old")
    assert new_id == "key-new"
    assert old_id == "key-old"
    assert new_fp != old_fp
    assert old_fp == fingerprint_query("query one", key_old)
    with pytest.raises(TelemetryKeyError):
        ring.fingerprint("query one", key_id="key-missing")


def test_key_file_requires_private_mode_and_regular_file(tmp_path: Path) -> None:
    with pytest.raises(TelemetryKeyError) as missing:
        load_key_ring(tmp_path / "missing-key")
    assert missing.value.code == "TELEMETRY_KEY_MISSING"
    unsafe = _write_key(tmp_path / "unsafe-key", b"k" * KEY_BYTES, 0o644)
    with pytest.raises(TelemetryKeyError) as bad_mode:
        load_key_ring(unsafe)
    assert bad_mode.value.code == "TELEMETRY_KEY_UNSAFE"
    target = _write_key(tmp_path / "target-key", b"k" * KEY_BYTES)
    link = tmp_path / "link-key"
    link.symlink_to(target)
    with pytest.raises(TelemetryKeyError) as symlink:
        load_key_ring(link)
    assert symlink.value.code == "TELEMETRY_KEY_UNSAFE"


def test_key_file_rejects_invalid_material(tmp_path: Path) -> None:
    short = _write_key(tmp_path / "short", b"short")
    with pytest.raises(TelemetryKeyError) as exc:
        load_key_ring(short)
    assert exc.value.code == "TELEMETRY_KEY_INVALID"
    bad_json = _write_key(tmp_path / "bad.json", b'{"key_id": "k1"}')
    with pytest.raises(TelemetryKeyError):
        load_key_ring(bad_json)
    bad_id = _write_key(
        tmp_path / "bad-id.json",
        json.dumps({"key_id": "bad id!", "key": "a" * 64}).encode(),
    )
    with pytest.raises(TelemetryKeyError):
        load_key_ring(bad_id)
    bad_active = _write_key(
        tmp_path / "bad-active.json",
        json.dumps({"active": "missing", "keys": {"k1": "a" * 64}}).encode(),
    )
    with pytest.raises(TelemetryKeyError):
        load_key_ring(bad_active)


def test_environment_key_reference(tmp_path: Path, monkeypatch) -> None:
    key = b"e" * KEY_BYTES
    monkeypatch.setenv("UC_TELEMETRY_TEST_KEY", key.hex())
    ring = load_key_ring("env:UC_TELEMETRY_TEST_KEY")
    assert ring.active[1] == key
    assert ring.fingerprint("q")[0] == fingerprint_query("q", key)
    monkeypatch.delenv("UC_TELEMETRY_TEST_KEY")
    with pytest.raises(TelemetryKeyError) as exc:
        load_key_ring("env:UC_TELEMETRY_TEST_KEY")
    assert exc.value.code == "TELEMETRY_KEY_MISSING"
    with pytest.raises(TelemetryKeyError):
        load_key_ring("env:BAD-NAME")


def test_key_ring_validates_constructor_inputs() -> None:
    with pytest.raises(TelemetryKeyError):
        TelemetryKeyRing(active_key_id="missing", keys={"other": b"k" * 32})
    with pytest.raises(TelemetryKeyError):
        TelemetryKeyRing(active_key_id="short", keys={"short": b"short"})
