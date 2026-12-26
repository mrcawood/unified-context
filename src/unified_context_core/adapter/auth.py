"""Loopback bearer-token verification with constant-time comparison.

Tokens are loaded from an operator-owned file; no token value is ever
embedded in code, returned in errors/audit, or logged. The core only enforces
authn for non-loopback transports, so the adapter verifies loopback bearers
itself as required by NFR-4.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import errno
import hashlib
import hmac
import json
import os
from pathlib import Path
import stat
from typing import Callable, Mapping, Sequence

from ..errors import ConfigError, ErrorCode
from ..mcp.transport_security import CallerIdentity

TOKEN_FILE_MAX_BYTES = 256 * 1024
TOKEN_MAX_CHARS = 4096
AUTHORIZATION_HEADER_MAX_CHARS = 8192
AUTH_REASON_OK = "OK"
AUTH_REASON_MISSING = "MISSING_TOKEN"
AUTH_REASON_INVALID = "INVALID_TOKEN"
AUTH_REASON_EXPIRED = "EXPIRED_TOKEN"


def _token_error(
    message: str, *, reason: str = "TOKEN_FILE_INVALID"
) -> ConfigError:
    return ConfigError(
        message,
        field_name="auth.token_file",
        reason=reason,
        code=ErrorCode.POLICY_VIOLATION,
    )


def _duplicate_key_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _token_error(
                "token file contains a duplicate key",
                reason="TOKEN_FILE_DUPLICATE_KEY",
            )
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise _token_error(
        "token file contains a non-finite number",
        reason="TOKEN_FILE_INVALID",
    )


def _parse_timestamp(value: object) -> datetime:
    if not isinstance(value, str) or not value:
        raise _token_error(
            "token expiry must be an RFC3339 timestamp",
            reason="TOKEN_FILE_INVALID",
        )
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise _token_error(
            "token expiry must be an RFC3339 timestamp",
            reason="TOKEN_FILE_INVALID",
        ) from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise _token_error(
            "token expiry must include a timezone",
            reason="TOKEN_FILE_INVALID",
        )
    return parsed


def _validate_token_value(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise _token_error(
            "token entry is missing a token value",
            reason="TOKEN_FILE_INVALID",
        )
    if len(value) > TOKEN_MAX_CHARS:
        raise _token_error(
            "token value exceeds its size limit",
            reason="TOKEN_FILE_INVALID",
        )
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        raise _token_error(
            "token value contains whitespace or a control character",
            reason="TOKEN_FILE_INVALID",
        )
    return value


def _read_secure_token_file(path: Path) -> bytes:
    if os.name != "posix":
        raise _token_error(
            "secure token file modes are unsupported on this platform",
            reason="UNSUPPORTED_PLATFORM",
        )
    # Open with O_NOFOLLOW so a symlink swap cannot race the validation, then
    # validate and read the verified descriptor itself (never re-open by path).
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        raise _token_error(
            "token file is not accessible",
            reason="TOKEN_FILE_UNAVAILABLE",
        ) from None
    except OSError as exc:
        if getattr(exc, "errno", None) in {errno.ELOOP, errno.EMLINK}:
            raise _token_error(
                "token file must be a regular non-symlink file",
                reason="TOKEN_FILE_UNSAFE",
            ) from None
        raise _token_error(
            "token file is not accessible",
            reason="TOKEN_FILE_UNAVAILABLE",
        ) from None
    try:
        try:
            info = os.fstat(descriptor)
        except OSError:
            raise _token_error(
                "token file is not accessible",
                reason="TOKEN_FILE_UNAVAILABLE",
            ) from None
        if not stat.S_ISREG(info.st_mode):
            raise _token_error(
                "token file must be a regular non-symlink file",
                reason="TOKEN_FILE_UNSAFE",
            )
        allowed_uids = {os.getuid(), 0}
        if info.st_uid not in allowed_uids:
            raise _token_error(
                "token file has an untrusted owner",
                reason="TOKEN_FILE_UNSAFE",
            )
        if stat.S_IMODE(info.st_mode) != 0o600:
            raise _token_error(
                "token file must have mode 0600",
                reason="TOKEN_FILE_UNSAFE",
            )
        if info.st_size > TOKEN_FILE_MAX_BYTES:
            raise _token_error(
                "token file exceeds its size limit",
                reason="TOKEN_FILE_TOO_LARGE",
            )
        chunks: list[bytes] = []
        total = 0
        try:
            while total <= TOKEN_FILE_MAX_BYTES:
                chunk = os.read(
                    descriptor,
                    min(65536, TOKEN_FILE_MAX_BYTES + 1 - total),
                )
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
        except OSError:
            raise _token_error(
                "token file could not be read",
                reason="TOKEN_FILE_UNAVAILABLE",
            ) from None
        if total > TOKEN_FILE_MAX_BYTES:
            raise _token_error(
                "token file exceeds its size limit",
                reason="TOKEN_FILE_TOO_LARGE",
            )
        return b"".join(chunks)
    finally:
        try:
            os.close(descriptor)
        except OSError:
            pass


@dataclass(frozen=True)
class _TokenEntry:
    client_id: str
    token_hash: bytes = field(repr=False)
    expires_at: datetime | None = None


@dataclass(frozen=True)
class AuthDecision:
    authenticated: bool
    client_id: str | None
    reason: str

    def public_error(self) -> dict[str, object]:
        # One stable denial shape for missing, wrong, malformed, and expired
        # credentials; callers cannot probe token validity from the response.
        return {
            "error": {
                "code": "POLICY_VIOLATION",
                "message": "authentication required",
                "retryable": False,
            }
        }


def _token_digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


class FileTokenAuthenticator:
    """Per-client bearer token authenticator backed by one token file."""

    def __init__(
        self,
        entries: Sequence[_TokenEntry],
        *,
        realm: str = "unified-context",
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not entries:
            raise _token_error(
                "token file contains no tokens",
                reason="TOKEN_FILE_INVALID",
            )
        self._entries = tuple(entries)
        self.realm = realm
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    @property
    def client_ids(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(entry.client_id for entry in self._entries))

    @classmethod
    def from_file(
        cls,
        path: str | Path,
        *,
        realm: str = "unified-context",
        clock: Callable[[], datetime] | None = None,
    ) -> "FileTokenAuthenticator":
        data = _read_secure_token_file(Path(path))
        try:
            raw = json.loads(
                data.decode("utf-8"),
                object_pairs_hook=_duplicate_key_pairs,
                parse_constant=_reject_constant,
            )
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise _token_error(
                "token file is not valid JSON",
                reason="TOKEN_FILE_JSON_INVALID",
            ) from None
        if isinstance(raw, Mapping):
            unknown = set(raw) - {"schema_version", "tokens"}
            if unknown:
                raise _token_error(
                    "token file contains an unknown field",
                    reason="TOKEN_FILE_UNKNOWN_FIELD",
                )
            version = raw.get("schema_version")
            if version is not None and version != "1.0.0":
                raise _token_error(
                    "token file schema_version is unsupported",
                    reason="TOKEN_FILE_VERSION",
                )
            entries_raw = raw.get("tokens")
        else:
            entries_raw = raw
        if not isinstance(entries_raw, list) or not entries_raw:
            raise _token_error(
                "token file must contain a non-empty tokens array",
                reason="TOKEN_FILE_INVALID",
            )
        entries: list[_TokenEntry] = []
        seen_hashes: set[bytes] = set()
        for entry in entries_raw:
            if not isinstance(entry, Mapping):
                raise _token_error(
                    "token entries must be objects",
                    reason="TOKEN_FILE_INVALID",
                )
            if set(entry) - {"client_id", "token", "expires_at"}:
                raise _token_error(
                    "token entry contains an unknown field",
                    reason="TOKEN_FILE_UNKNOWN_FIELD",
                )
            client_id = entry.get("client_id")
            if not isinstance(client_id, str):
                raise _token_error(
                    "token entry client_id must be a string",
                    reason="TOKEN_FILE_INVALID",
                )
            try:
                CallerIdentity(client_id)
            except ValueError:
                raise _token_error(
                    "token entry client_id is invalid",
                    reason="TOKEN_FILE_INVALID",
                ) from None
            token = _validate_token_value(entry.get("token"))
            digest = _token_digest(token)
            if digest in seen_hashes:
                raise _token_error(
                    "token file contains a duplicate token",
                    reason="TOKEN_FILE_DUPLICATE_TOKEN",
                )
            seen_hashes.add(digest)
            expires_at = (
                _parse_timestamp(entry.get("expires_at"))
                if entry.get("expires_at") is not None
                else None
            )
            entries.append(
                _TokenEntry(
                    client_id=client_id,
                    token_hash=digest,
                    expires_at=expires_at,
                )
            )
        return cls(entries, realm=realm, clock=clock)

    def _now(self) -> datetime:
        current = self._clock()
        if current.tzinfo is None:
            return current.replace(tzinfo=timezone.utc)
        return current

    def verify_token(
        self, token: object, *, now: datetime | None = None
    ) -> AuthDecision:
        if (
            not isinstance(token, str)
            or not token
            or len(token) > TOKEN_MAX_CHARS
            or any(
                char.isspace() or ord(char) < 32 or ord(char) == 127
                for char in token
            )
        ):
            return AuthDecision(False, None, AUTH_REASON_INVALID)
        candidate = _token_digest(token)
        matched: _TokenEntry | None = None
        # Compare against every entry with a fixed-length digest and
        # ``hmac.compare_digest``; do not short-circuit on a match so timing
        # does not reveal token position or count.
        for entry in self._entries:
            equal = hmac.compare_digest(candidate, entry.token_hash)
            if equal:
                matched = entry
        if matched is None:
            return AuthDecision(False, None, AUTH_REASON_INVALID)
        current = now or self._now()
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        if matched.expires_at is not None and current >= matched.expires_at:
            return AuthDecision(False, None, AUTH_REASON_EXPIRED)
        return AuthDecision(True, matched.client_id, AUTH_REASON_OK)

    def authenticate_header(
        self, header: object, *, now: datetime | None = None
    ) -> AuthDecision:
        if header is None:
            return AuthDecision(False, None, AUTH_REASON_MISSING)
        if not isinstance(header, str) or not header:
            return AuthDecision(False, None, AUTH_REASON_INVALID)
        if (
            len(header) > AUTHORIZATION_HEADER_MAX_CHARS
            or any(ord(char) < 32 or ord(char) == 127 for char in header)
        ):
            return AuthDecision(False, None, AUTH_REASON_INVALID)
        parts = header.split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return AuthDecision(False, None, AUTH_REASON_INVALID)
        return self.verify_token(parts[1], now=now)

    def authenticate(self, credentials: object) -> CallerIdentity | None:
        """Core ``CallerAuthenticator`` protocol method."""

        if isinstance(credentials, str):
            decision = self.verify_token(credentials)
        elif isinstance(credentials, Mapping):
            decision = self.verify_token(credentials.get("token"))
        else:
            return None
        if not decision.authenticated or decision.client_id is None:
            return None
        try:
            return CallerIdentity(decision.client_id)
        except ValueError:
            return None


__all__ = [
    "AUTH_REASON_EXPIRED",
    "AUTH_REASON_INVALID",
    "AUTH_REASON_MISSING",
    "AUTH_REASON_OK",
    "AuthDecision",
    "FileTokenAuthenticator",
    "TOKEN_FILE_MAX_BYTES",
]
