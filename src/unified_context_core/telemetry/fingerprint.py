"""Keyed HMAC-SHA256 query fingerprints and key loading.

Query fingerprints are keyed digests of normalized query text.  Raw query text
never enters telemetry, and unsalted SHA-256 is never used as an anonymity
claim.  Key files are private, non-symlink regular files with no group or
world permission bits.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
from typing import Any, Mapping

from .errors import TelemetryKeyError
from .schema import normalize_query_text

KEY_BYTES = 32
KEY_FILE_MAX_BYTES = 4096
KEY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ENV_PREFIX = "env:"


def _key_error(message: str, code: str) -> TelemetryKeyError:
    return TelemetryKeyError(message, code=code)


def _derive_key_id(key: bytes) -> str:
    return "key-" + hashlib.sha256(key).hexdigest()[:16]


def _validate_key_id(value: object, *, field_name: str = "key_id") -> str:
    if not isinstance(value, str) or KEY_ID_RE.fullmatch(value) is None:
        raise _key_error(f"{field_name} is not a bounded key identifier", "TELEMETRY_KEY_INVALID")
    return value


def _decode_key_material(value: object, *, field_name: str = "key") -> bytes:
    if isinstance(value, bytes):
        if len(value) != KEY_BYTES:
            raise _key_error(f"{field_name} must be {KEY_BYTES} bytes", "TELEMETRY_KEY_INVALID")
        return value
    if not isinstance(value, str) or not value:
        raise _key_error(f"{field_name} must be a key string", "TELEMETRY_KEY_INVALID")
    text = value.strip()
    lower = text.lower()
    try:
        if lower.startswith("hex:"):
            raw = bytes.fromhex(text[4:])
        elif lower.startswith("base64:"):
            raw = base64.b64decode(text[7:], validate=True)
        elif len(text) == KEY_BYTES * 2 and re.fullmatch(r"[0-9a-fA-F]+", text):
            raw = bytes.fromhex(text)
        else:
            try:
                raw = base64.b64decode(text, validate=True)
            except Exception:
                raw = text.encode("utf-8")
    except Exception as exc:  # noqa: BLE001 - normalized to key error
        raise _key_error(f"{field_name} cannot be decoded", "TELEMETRY_KEY_INVALID") from exc
    if len(raw) != KEY_BYTES:
        raise _key_error(f"{field_name} must decode to {KEY_BYTES} bytes", "TELEMETRY_KEY_INVALID")
    return raw


def _parse_key_payload(payload: Mapping[str, Any]) -> tuple[str, dict[str, bytes]]:
    if "keys" in payload:
        raw_keys = payload.get("keys")
        if not isinstance(raw_keys, Mapping) or not raw_keys:
            raise _key_error("keys must be a non-empty object", "TELEMETRY_KEY_INVALID")
        keys: dict[str, bytes] = {}
        for raw_id, material in raw_keys.items():
            key_id = _validate_key_id(raw_id)
            keys[key_id] = _decode_key_material(material, field_name=f"keys.{key_id}")
        active = payload.get("active") or payload.get("key_id")
        if active is None:
            active = next(iter(keys))
        active_id = _validate_key_id(active)
        if active_id not in keys:
            raise _key_error("active key id is not defined in keys", "TELEMETRY_KEY_INVALID")
        return active_id, keys
    if "key_id" not in payload or "key" not in payload:
        raise _key_error("key payload requires key_id and key", "TELEMETRY_KEY_INVALID")
    key_id = _validate_key_id(payload.get("key_id"))
    material = payload.get("key")
    return key_id, {key_id: _decode_key_material(material)}


def _parse_material(data: bytes, *, source_name: str) -> tuple[str, dict[str, bytes]]:
    if not data:
        raise _key_error(f"{source_name} is empty", "TELEMETRY_KEY_INVALID")
    stripped = data.strip()
    if stripped.startswith(b"{"):
        try:
            payload = json.loads(stripped.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _key_error(f"{source_name} is not valid JSON", "TELEMETRY_KEY_INVALID") from exc
        if not isinstance(payload, Mapping):
            raise _key_error(f"{source_name} must contain a JSON object", "TELEMETRY_KEY_INVALID")
        return _parse_key_payload(payload)
    key = _decode_key_material(data, field_name=source_name)
    key_id = _derive_key_id(key)
    return key_id, {key_id: key}


@dataclass(frozen=True)
class TelemetryKeyRing:
    """Active key plus historical key ids for fingerprint interpretation."""

    active_key_id: str
    keys: Mapping[str, bytes]

    def __post_init__(self) -> None:
        if not self.keys or self.active_key_id not in self.keys:
            raise _key_error("active key id is not present in the key ring", "TELEMETRY_KEY_INVALID")
        for key_id, key in self.keys.items():
            _validate_key_id(key_id)
            if not isinstance(key, bytes) or len(key) != KEY_BYTES:
                raise _key_error("key material must be 32 bytes", "TELEMETRY_KEY_INVALID")

    @property
    def active(self) -> tuple[str, bytes]:
        return self.active_key_id, self.keys[self.active_key_id]

    def key_for(self, key_id: str) -> bytes | None:
        return self.keys.get(key_id)

    def fingerprint(self, query: str, *, key_id: str | None = None) -> tuple[str, str]:
        chosen_id = key_id or self.active_key_id
        key = self.keys.get(chosen_id)
        if key is None:
            raise _key_error("requested key id is not loaded", "TELEMETRY_KEY_INVALID")
        normalized = normalize_query_text(query)
        digest = hmac.new(key, normalized.encode("utf-8"), hashlib.sha256).hexdigest()
        return digest, chosen_id


def _load_key_file(path: Path) -> TelemetryKeyRing:
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        raise _key_error("telemetry key file is missing", "TELEMETRY_KEY_MISSING") from exc
    except OSError as exc:
        raise _key_error("telemetry key file is unreadable", "TELEMETRY_KEY_MISSING") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise _key_error("telemetry key file must be a regular non-symlink file", "TELEMETRY_KEY_UNSAFE")
    if os.name == "posix":
        if info.st_uid not in {os.getuid(), 0}:
            raise _key_error("telemetry key file has an untrusted owner", "TELEMETRY_KEY_UNSAFE")
        if info.st_mode & 0o077:
            raise _key_error("telemetry key file permissions must be 0600 or 0400", "TELEMETRY_KEY_UNSAFE")
    if info.st_size > KEY_FILE_MAX_BYTES:
        raise _key_error("telemetry key file is overlong", "TELEMETRY_KEY_INVALID")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise _key_error("telemetry key file is unreadable", "TELEMETRY_KEY_MISSING") from exc
    active_id, keys = _parse_material(data, source_name="telemetry key file")
    return TelemetryKeyRing(active_key_id=active_id, keys=keys)


def load_key_ring(source: str | os.PathLike[str]) -> TelemetryKeyRing:
    """Load an HMAC key ring from a private key file or ``env:NAME`` reference."""

    text = os.fspath(source)
    if isinstance(text, str) and text.startswith(_ENV_PREFIX):
        name = text[len(_ENV_PREFIX):]
        if not name or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) is None:
            raise _key_error("telemetry key env reference is invalid", "TELEMETRY_KEY_INVALID")
        value = os.environ.get(name)
        if value is None or not value:
            raise _key_error("telemetry key environment reference is missing", "TELEMETRY_KEY_MISSING")
        key = _decode_key_material(value, field_name="telemetry key environment reference")
        key_id = _derive_key_id(key)
        return TelemetryKeyRing(active_key_id=key_id, keys={key_id: key})
    return _load_key_file(Path(text))


def fingerprint_query(query: str, key: bytes) -> str:
    """Return the keyed HMAC-SHA256 fingerprint of normalized query text."""

    if not isinstance(key, bytes) or len(key) != KEY_BYTES:
        raise _key_error("key material must be 32 bytes", "TELEMETRY_KEY_INVALID")
    normalized = normalize_query_text(query)
    return hmac.new(key, normalized.encode("utf-8"), hashlib.sha256).hexdigest()


__all__ = [
    "KEY_BYTES",
    "KEY_ID_RE",
    "TelemetryKeyRing",
    "fingerprint_query",
    "load_key_ring",
]
