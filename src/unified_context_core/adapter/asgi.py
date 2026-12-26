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


def _content_length(scope: Scope) -> tuple[int | None, bool]:
    """Return (declared_length, invalid) for Content-Length headers.

    Missing Content-Length is valid (chunked/streamed).  Duplicate identical
    values are accepted; conflicting or non-numeric values are rejected.
    """

    values: list[int] = []
    for raw_name, raw_value in scope.get("headers") or ():  # type: ignore[misc]
        try:
            name = bytes(raw_name).decode("latin-1").lower()
            value = bytes(raw_value).decode("latin-1").strip()
        except (UnicodeDecodeError, TypeError):
            return None, True
        if name != "content-length":
            continue
        if not value or not value.isascii() or not value.isdigit():
            return None, True
        try:
            values.append(int(value))
        except ValueError:
            return None, True
    if not values:
        return None, False
    if len(set(values)) > 1:
        return None, True
    return values[0], False


async def _buffer_bounded_request(
    receive: Receive, max_bytes: int
) -> tuple[list[dict[str, object]] | None, int]:
    """Read the actual HTTP request stream, capped at max_bytes.

    Returns (buffered_messages, total_bytes).  buffered_messages is None when
    the limit was exceeded, so the caller can emit a bounded 413 without
    forwarding anything to the inner app.
    """

    messages: list[dict[str, object]] = []
    total = 0
    while True:
        message = await receive()
        if not isinstance(message, dict):
            return None, total
        message_type = message.get("type")
        if message_type == "http.disconnect":
            messages.append(message)
            return messages, total
        if message_type != "http.request":
            messages.append(message)
            return messages, total
        body = message.get("body", b"")
        if not isinstance(body, (bytes, bytearray, memoryview)):
            return None, total
        body_bytes = bytes(body)
        total += len(body_bytes)
        if total > max_bytes:
            return None, total
        buffered = dict(message)
        buffered["body"] = body_bytes
        messages.append(buffered)
        if not message.get("more_body", False):
            return messages, total


def _invalid_content_length() -> dict[str, object]:
    return {
        "error": {
            "code": "INVALID_ARGUMENT",
            "message": "invalid content-length",
            "retryable": False,
        }
    }


def _request_too_large() -> dict[str, object]:
    return {
        "error": {
            "code": "INVALID_ARGUMENT",
            "message": "request is too large",
            "retryable": False,
        }
    }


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
        scope_type = scope.get("type")
        if scope_type == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope_type == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope_type != "http":
            raise RuntimeError("unsupported ASGI scope type")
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
        length, invalid_length = _content_length(scope)
        if invalid_length:
            self._record_denied(error_code="INVALID_CONTENT_LENGTH")
            await _send_json(send, 400, _invalid_content_length())
            return
        if length is not None and length > self.max_request_bytes:
            self._record_denied(error_code="REQUEST_TOO_LARGE")
            await _send_json(
                send,
                413,
                _request_too_large(),
                headers=(("connection", "close"),),
            )
            return
        buffered, total = await _buffer_bounded_request(
            receive, self.max_request_bytes
        )
        if buffered is None:
            self._record_denied(error_code="REQUEST_TOO_LARGE")
            await _send_json(
                send,
                413,
                _request_too_large(),
                headers=(("connection", "close"),),
            )
            return
        replay_index = 0

        async def replay_receive() -> dict[str, object]:
            nonlocal replay_index
            if replay_index < len(buffered):
                message = buffered[replay_index]
                replay_index += 1
                return message
            return await receive()

        state = scope.setdefault("state", {})
        if isinstance(state, dict):
            state["client_id"] = decision.client_id
        token = set_client_id(decision.client_id)
        try:
            await self.app(scope, replay_receive, send)
        finally:
            reset_client_id(token)


__all__ = ["BearerAuthMiddleware"]
