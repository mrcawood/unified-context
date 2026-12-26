"""Loopback bearer-auth ASGI middleware for the adapter HTTP surface."""

from __future__ import annotations

import json
from typing import Awaitable, Callable, MutableMapping

from .audit import reset_client_id, set_client_id
from .auth import FileTokenAuthenticator

Scope = MutableMapping[str, object]
Receive = Callable[[], Awaitable[dict[str, object]]]
Send = Callable[[dict[str, object]], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


def _authorization_header(scope: Scope) -> tuple[bool, str | None]:
    headers = scope.get("headers") or ()
    found: list[str] = []
    for raw_name, raw_value in headers:  # type: ignore[misc]
        try:
            name = bytes(raw_name).decode("latin-1").lower()
            value = bytes(raw_value).decode("latin-1")
        except (UnicodeDecodeError, TypeError):
            return False, None
        if name == "authorization":
            found.append(value)
    if not found:
        return True, None
    if len(found) > 1:
        return False, found[0]
    return True, found[0]


def _content_length(scope: Scope) -> int | None:
    for raw_name, raw_value in scope.get("headers") or ():  # type: ignore[misc]
        try:
            name = bytes(raw_name).decode("latin-1").lower()
            value = bytes(raw_value).decode("latin-1").strip()
        except (UnicodeDecodeError, TypeError):
            return None
        if name == "content-length":
            if value.isdigit():
                return int(value)
            return None
    return None


async def _send_json(
    send: Send,
    status: int,
    payload: dict[str, object],
    *,
    headers: tuple[tuple[str, str], ...] = (),
) -> None:
    body = json.dumps(
        payload, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    raw_headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        *((name.encode("ascii"), value.encode("latin-1")) for name, value in headers),
    ]
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": raw_headers,
        }
    )
    await send({"type": "http.response.body", "body": body, "more_body": False})


class BearerAuthMiddleware:
    """Authenticate every HTTP request with a per-client bearer token.

    Rejects missing, malformed, wrong, and expired tokens with the same
    content-free 401 response. Successful requests carry the authenticated
    client id in a context variable for content-free audit records.
    """

    def __init__(
        self,
        app: ASGIApp,
        authenticator: FileTokenAuthenticator,
        audit: object,
        *,
        realm: str = "unified-context",
        max_request_bytes: int = 1_048_576,
        clock: object = None,
    ) -> None:
        self.app = app
        self.authenticator = authenticator
        self.audit = audit
        self.realm = realm.replace('"', "").replace("\\", "") or "unified-context"
        self.max_request_bytes = int(max_request_bytes)
        self._clock = clock

    def _record_denied(
        self,
        *,
        error_code: str,
        tool: str = "http_request",
        outcome: str = "DENIED",
    ) -> None:
        record = getattr(self.audit, "record", None)
        if not callable(record):
            return
        try:
            record(
                tool=tool,
                outcome=outcome,
                error_code=error_code,
                latency_ms=0,
                client_id="redacted",
            )
        except Exception:
            pass

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        valid_headers, header = _authorization_header(scope)
        if not valid_headers:
            decision = self.authenticator.authenticate_header(None)
            decision = type(decision)(False, None, "INVALID_TOKEN")
        else:
            now = None
            if callable(self._clock):
                now = self._clock()
            decision = self.authenticator.authenticate_header(header, now=now)
        if not decision.authenticated or decision.client_id is None:
            self._record_denied(error_code=decision.reason)
            await _send_json(
                send,
                401,
                decision.public_error(),
                headers=(
                    ("www-authenticate", f'Bearer realm="{self.realm}"'),
                ),
            )
            return
        length = _content_length(scope)
        if length is not None and length > self.max_request_bytes:
            self._record_denied(error_code="REQUEST_TOO_LARGE")
            await _send_json(
                send,
                413,
                {
                    "error": {
                        "code": "INVALID_ARGUMENT",
                        "message": "request is too large",
                        "retryable": False,
                    }
                },
            )
            return
        state = scope.setdefault("state", {})
        if isinstance(state, dict):
            state["client_id"] = decision.client_id
        token = set_client_id(decision.client_id)
        try:
            await self.app(scope, receive, send)
        finally:
            reset_client_id(token)


__all__ = ["BearerAuthMiddleware"]
