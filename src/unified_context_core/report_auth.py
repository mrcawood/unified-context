"""Keyed authentication for archive evidence, gate, and approval artifacts.

Archive evidence reports, projection manifests, gate reports, approvals,
backup-adapter probes, and erasure waivers are authenticated with
HMAC-SHA256 using an operator-owned signing key file.  A plain self-hash
detects accidental edits only; it cannot reject coherent forgery by anyone
who can write the artifact.  Verification therefore fails closed when no key
is configured or when an artifact carries a legacy unkeyed digest.

The key file must be a regular, non-symlink file owned by the current
effective user with mode ``0600`` or ``0400``.  Key material is never logged
or included in reports or error messages.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import stat
from typing import Mapping

ALLOWED_KEY_MODES = frozenset({0o600, 0o400})
MAX_KEY_BYTES = 4096
KEY_FIELD_NAME = "signing_key_file"


class ReportAuthenticationError(ValueError):
    """Content-safe keyed-authentication failure with a stable reason token."""

    def __init__(self, reason: str, message: str, *, field_name: str = KEY_FIELD_NAME) -> None:
        super().__init__(message)
        self.reason = reason
        self.field_name = field_name


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def load_report_signing_key(
    path: str | Path | None,
    *,
    field_name: str = KEY_FIELD_NAME,
) -> bytes:
    """Load and validate an operator-owned signing key file.

    Returns the stripped key bytes.  Raises ``ReportAuthenticationError`` with
    a stable reason and never includes the path or key material in the
    message.
    """

    if path is None:
        raise ReportAuthenticationError(
            "REPORT_SIGNING_KEY_REQUIRED",
            "report signing key file is required",
            field_name=field_name,
        )
    target = Path(path)
    try:
        info = target.lstat()
    except OSError:
        raise ReportAuthenticationError(
            "REPORT_SIGNING_KEY_UNAVAILABLE",
            "report signing key file is unavailable",
            field_name=field_name,
        ) from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ReportAuthenticationError(
            "REPORT_SIGNING_KEY_INVALID",
            "report signing key file must be a regular non-symlink file",
            field_name=field_name,
        )
    if os.name == "posix":
        if info.st_uid != os.geteuid():
            raise ReportAuthenticationError(
                "REPORT_SIGNING_KEY_OWNER_INVALID",
                "report signing key file must be owned by the operator",
                field_name=field_name,
            )
        mode = stat.S_IMODE(info.st_mode)
        if mode not in ALLOWED_KEY_MODES:
            raise ReportAuthenticationError(
                "REPORT_SIGNING_KEY_PERMISSIONS_UNSAFE",
                "report signing key file permissions must be 0600 or 0400",
                field_name=field_name,
            )
    if info.st_size <= 0 or info.st_size > MAX_KEY_BYTES:
        raise ReportAuthenticationError(
            "REPORT_SIGNING_KEY_INVALID",
            "report signing key file size is invalid",
            field_name=field_name,
        )
    try:
        value = target.read_bytes().strip()
    except OSError:
        raise ReportAuthenticationError(
            "REPORT_SIGNING_KEY_UNAVAILABLE",
            "report signing key file is unavailable",
            field_name=field_name,
        ) from None
    if not value:
        raise ReportAuthenticationError(
            "REPORT_SIGNING_KEY_INVALID",
            "report signing key file is empty",
            field_name=field_name,
        )
    return value


def compute_keyed_fingerprint(
    payload: Mapping[str, object],
    field: str,
    *,
    signing_key: bytes,
) -> str:
    """Return HMAC-SHA256 over canonical payload without ``field``."""

    if not isinstance(signing_key, (bytes, bytearray)) or not bytes(signing_key):
        raise ReportAuthenticationError(
            "REPORT_SIGNING_KEY_INVALID",
            "report signing key is invalid",
        )
    body = {key: value for key, value in payload.items() if key != field}
    canonical = canonical_json(body).encode("utf-8")
    return hmac.new(bytes(signing_key), canonical, hashlib.sha256).hexdigest()


def with_keyed_fingerprint(
    payload: dict[str, object],
    field: str,
    *,
    signing_key: bytes,
) -> dict[str, object]:
    result = dict(payload)
    result[field] = compute_keyed_fingerprint(payload, field, signing_key=signing_key)
    return result


def verify_keyed_fingerprint(
    payload: Mapping[str, object],
    field: str,
    *,
    signing_key: bytes,
) -> bool:
    supplied = payload.get(field)
    if not isinstance(supplied, str) or len(supplied) != 64:
        return False
    if any(char not in "0123456789abcdef" for char in supplied):
        return False
    try:
        expected = compute_keyed_fingerprint(payload, field, signing_key=signing_key)
    except ReportAuthenticationError:
        return False
    return hmac.compare_digest(expected, supplied)


__all__ = [
    "ALLOWED_KEY_MODES",
    "KEY_FIELD_NAME",
    "ReportAuthenticationError",
    "canonical_json",
    "compute_keyed_fingerprint",
    "load_report_signing_key",
    "verify_keyed_fingerprint",
    "with_keyed_fingerprint",
]
