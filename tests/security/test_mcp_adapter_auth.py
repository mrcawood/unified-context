"""Adapter loopback bearer auth, audit, and bounded-error security tests."""

from __future__ import annotations

from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest

import unified_context_core.adapter.auth as auth_module
from unified_context_core.adapter.asgi import BearerAuthMiddleware
from unified_context_core.adapter.audit import (
    StructuredAuditLog,
    client_context,
    current_client_id,
)
from unified_context_core.adapter.auth import (
    AUTH_REASON_EXPIRED,
    AUTH_REASON_INVALID,
    AUTH_REASON_MISSING,
    AUTH_REASON_OK,
    FileTokenAuthenticator,
)
from unified_context_core.adapter.dispatch import (
    AdapterToolRunner,
    BoundedToolExecutor,
    ToolTimeout,
)
from unified_context_core.errors import ConfigError

FIXED_NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
VALID_TOKEN = "synthetic-hermes-token-0123456789"
EXPIRED_TOKEN = "synthetic-expired-token-0123456789"
OTHER_TOKEN = "synthetic-cursor-token-0123456789"


def _write_token_file(
    path: Path,
    entries: list[dict[str, object]],
    *,
    mode: int = 0o600,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"schema_version": "1.0.0", "tokens": entries}),
        encoding="utf-8",
    )
    path.chmod(mode)
    return path


def _entries() -> list[dict[str, object]]:
    return [
        {
            "client_id": "hermes",
            "token": VALID_TOKEN,
            "expires_at": "2027-01-01T00:00:00+00:00",
        },
        {
            "client_id": "cursor",
            "token": OTHER_TOKEN,
            "expires_at": "2027-01-01T00:00:00+00:00",
        },
        {
            "client_id": "expired-client",
            "token": EXPIRED_TOKEN,
            "expires_at": "2026-01-01T00:00:00+00:00",
        },
    ]


def _authenticator(tmp_path: Path) -> FileTokenAuthenticator:
    token_file = _write_token_file(tmp_path / "tokens.json", _entries())
    return FileTokenAuthenticator.from_file(token_file, clock=lambda: FIXED_NOW)


def test_token_file_rejects_unsafe_files_and_shapes(tmp_path: Path) -> None:
    token_file = _write_token_file(tmp_path / "tokens.json", _entries())
    symlink = tmp_path / "tokens-link.json"
    symlink.symlink_to(token_file)
    with pytest.raises(ConfigError) as excinfo:
        FileTokenAuthenticator.from_file(symlink)
    assert excinfo.value.reason == "TOKEN_FILE_UNSAFE"

    loose = _write_token_file(
        tmp_path / "loose.json", _entries(), mode=0o644
    )
    with pytest.raises(ConfigError) as excinfo:
        FileTokenAuthenticator.from_file(loose)
    assert excinfo.value.reason == "TOKEN_FILE_UNSAFE"
    assert VALID_TOKEN not in str(excinfo.value)

    with pytest.raises(ConfigError) as excinfo:
        FileTokenAuthenticator.from_file(tmp_path / "missing.json")
    assert excinfo.value.reason == "TOKEN_FILE_UNAVAILABLE"

    duplicate = _write_token_file(
        tmp_path / "duplicate.json",
        [
            {"client_id": "hermes", "token": VALID_TOKEN},
            {"client_id": "cursor", "token": VALID_TOKEN},
        ],
    )
    with pytest.raises(ConfigError) as excinfo:
        FileTokenAuthenticator.from_file(duplicate)
    assert excinfo.value.reason == "TOKEN_FILE_DUPLICATE_TOKEN"
    assert VALID_TOKEN not in str(excinfo.value)

    no_tz = _write_token_file(
        tmp_path / "no-tz.json",
        [
            {
                "client_id": "hermes",
                "token": VALID_TOKEN,
                "expires_at": "2027-01-01T00:00:00",
            }
        ],
    )
    with pytest.raises(ConfigError) as excinfo:
        FileTokenAuthenticator.from_file(no_tz)
    assert excinfo.value.reason == "TOKEN_FILE_INVALID"

    duplicate_key = tmp_path / "duplicate-key.json"
    duplicate_key.write_text(
        '{"tokens": [], "tokens": []}', encoding="utf-8"
    )
    duplicate_key.chmod(0o600)
    with pytest.raises(ConfigError) as excinfo:
        FileTokenAuthenticator.from_file(duplicate_key)
    assert excinfo.value.reason == "TOKEN_FILE_DUPLICATE_KEY"


def test_token_file_rejects_non_0600_modes_and_untrusted_owner(
    tmp_path: Path, monkeypatch
) -> None:
    for mode in (0o700, 0o400, 0o640, 0o440, 0o644, 0o660):
        token_file = _write_token_file(
            tmp_path / f"mode-{mode:o}.json", _entries(), mode=mode
        )
        with pytest.raises(ConfigError) as excinfo:
            FileTokenAuthenticator.from_file(token_file)
        assert excinfo.value.reason == "TOKEN_FILE_UNSAFE", oct(mode)
        assert VALID_TOKEN not in str(excinfo.value)

    strict = _write_token_file(tmp_path / "strict-0600.json", _entries(), mode=0o600)
    assert FileTokenAuthenticator.from_file(strict).client_ids == (
        "hermes",
        "cursor",
        "expired-client",
    )

    untrusted = _write_token_file(
        tmp_path / "untrusted.json", _entries(), mode=0o600
    )
    real_fstat = auth_module.os.fstat

    def fake_fstat(fd: int) -> SimpleNamespace:
        info = real_fstat(fd)
        return SimpleNamespace(
            st_mode=info.st_mode,
            st_uid=424242,
            st_size=info.st_size,
            st_nlink=info.st_nlink,
        )

    monkeypatch.setattr(auth_module.os, "fstat", fake_fstat)
    with pytest.raises(ConfigError) as excinfo:
        FileTokenAuthenticator.from_file(untrusted)
    assert excinfo.value.reason == "TOKEN_FILE_UNSAFE"
    assert "untrusted owner" in str(excinfo.value)
    assert VALID_TOKEN not in str(excinfo.value)


def test_token_file_uses_no_follow_and_reads_verified_descriptor(
    tmp_path: Path, monkeypatch
) -> None:
    token_file = _write_token_file(tmp_path / "tokens.json", _entries(), mode=0o600)
    attacker = _write_token_file(
        tmp_path / "attacker.json",
        [
            {
                "client_id": "attacker",
                "token": "attacker-token-0123456789",
                "expires_at": "2027-01-01T00:00:00+00:00",
            }
        ],
        mode=0o600,
    )
    real_open = auth_module.os.open
    observed_flags: list[int] = []

    def swapping_open(path, flags, *args, **kwargs):
        observed_flags.append(flags)
        descriptor = real_open(path, flags, *args, **kwargs)
        if os.fspath(path) == os.fspath(token_file):
            # Swap the validated path for a symlink to the attacker file after
            # the descriptor is opened but before fstat/read.
            token_file.unlink()
            token_file.symlink_to(attacker)
        return descriptor

    monkeypatch.setattr(auth_module.os, "open", swapping_open)
    authenticator = FileTokenAuthenticator.from_file(
        token_file, clock=lambda: FIXED_NOW
    )
    assert authenticator.client_ids == ("hermes", "cursor", "expired-client")
    assert observed_flags and (observed_flags[0] & os.O_NOFOLLOW)
    assert authenticator.authenticate_header(f"Bearer {VALID_TOKEN}").authenticated
    assert not authenticator.authenticate_header(
        "Bearer attacker-token-0123456789"
    ).authenticated


def test_missing_wrong_malformed_and_expired_tokens_are_rejected(
    tmp_path: Path,
) -> None:
    authenticator = _authenticator(tmp_path)
    assert authenticator.authenticate_header(None).reason == AUTH_REASON_MISSING
    assert (
        authenticator.authenticate_header("Bearer wrong-token").reason
        == AUTH_REASON_INVALID
    )
    assert (
        authenticator.authenticate_header("Basic abc").reason
        == AUTH_REASON_INVALID
    )
    assert (
        authenticator.authenticate_header("Bearer").reason
        == AUTH_REASON_INVALID
    )
    assert (
        authenticator.authenticate_header(f"Bearer {VALID_TOKEN} extra").reason
        == AUTH_REASON_INVALID
    )
    expired = authenticator.authenticate_header(f"Bearer {EXPIRED_TOKEN}")
    assert not expired.authenticated
    assert expired.reason == AUTH_REASON_EXPIRED
    assert expired.client_id is None
    valid = authenticator.authenticate_header(f"Bearer {VALID_TOKEN}")
    assert valid.authenticated
    assert valid.client_id == "hermes"
    assert valid.reason == AUTH_REASON_OK
    # All denials share one content-free public error shape.
    assert (
        authenticator.authenticate_header(None).public_error()
        == expired.public_error()
        == authenticator.authenticate_header("Bearer wrong").public_error()
    )
    assert "error" in valid.public_error()
    assert VALID_TOKEN not in repr(authenticator)
    assert VALID_TOKEN not in repr(valid)
    assert VALID_TOKEN not in json.dumps(expired.public_error())
    # Core authenticator protocol still returns CallerIdentity only.
    identity = authenticator.authenticate({"token": VALID_TOKEN})
    assert identity is not None and identity.client_id == "hermes"
    assert authenticator.authenticate({"token": "wrong"}) is None


def test_token_compare_is_constant_time_and_checks_every_entry(
    tmp_path: Path, monkeypatch
) -> None:
    authenticator = _authenticator(tmp_path)
    original = auth_module.hmac.compare_digest
    calls: list[tuple[bytes, bytes]] = []

    def spy(left: bytes, right: bytes) -> bool:
        calls.append((left, right))
        return original(left, right)

    monkeypatch.setattr(auth_module.hmac, "compare_digest", spy)
    decision = authenticator.verify_token(VALID_TOKEN, now=FIXED_NOW)
    assert decision.authenticated
    assert len(calls) == 3
    assert all(len(left) == len(right) for left, right in calls)
    calls.clear()
    denied = authenticator.verify_token("wrong-token", now=FIXED_NOW)
    assert not denied.authenticated
    assert len(calls) == 3


class _FakeApp:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def __call__(self, scope, receive, send) -> None:
        self.calls.append(
            {
                "path": scope.get("path"),
                "state_client": (scope.get("state") or {}).get("client_id"),
                "context_client": current_client_id(),
            }
        )
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send(
            {"type": "http.response.body", "body": b'{"ok":true}', "more_body": False}
        )


async def _invoke_asgi(
    app,
    headers=(),
    *,
    content_length: str | None = None,
    body_chunks: list[tuple[bytes, bool]] | None = None,
):
    sent: list[dict[str, object]] = []
    chunks = list(body_chunks) if body_chunks is not None else [(b"", False)]
    chunk_index = 0

    async def receive():
        nonlocal chunk_index
        if chunk_index < len(chunks):
            body, more_body = chunks[chunk_index]
            chunk_index += 1
            return {"type": "http.request", "body": body, "more_body": more_body}
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    raw_headers = [(b"host", b"127.0.0.1:8787")]
    for name, value in headers:
        raw_headers.append(
            (name.lower().encode("ascii"), value.encode("latin-1"))
        )
    if content_length is not None:
        raw_headers.append((b"content-length", content_length.encode("ascii")))
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": raw_headers,
    }
    await app(scope, receive, send)
    status = next(
        item["status"] for item in sent if item["type"] == "http.response.start"
    )
    body = b"".join(
        item.get("body", b"")
        for item in sent
        if item["type"] == "http.response.body"
    )
    response_headers = next(
        item["headers"]
        for item in sent
        if item["type"] == "http.response.start"
    )
    return status, body, response_headers


def test_asgi_middleware_rejects_negative_tokens_and_audits_content_free(
    tmp_path: Path,
) -> None:
    import asyncio

    authenticator = _authenticator(tmp_path)
    stream = io.StringIO()
    audit = StructuredAuditLog(stream=stream)
    inner = _FakeApp()
    app = BearerAuthMiddleware(
        inner,
        authenticator,
        audit,
        realm="unified-context",
        max_request_bytes=32,
        clock=lambda: FIXED_NOW,
    )

    missing = asyncio.run(_invoke_asgi(app))
    wrong = asyncio.run(
        _invoke_asgi(
            app,
            headers=[("Authorization", "Bearer wrong-token")],
        )
    )
    expired = asyncio.run(
        _invoke_asgi(
            app,
            headers=[("Authorization", f"Bearer {EXPIRED_TOKEN}")],
        )
    )
    assert missing[0] == wrong[0] == expired[0] == 401
    assert missing[1] == wrong[1] == expired[1]
    assert b"authentication required" in missing[1]
    assert VALID_TOKEN.encode() not in missing[1]
    assert EXPIRED_TOKEN.encode() not in expired[1]
    assert any(
        name.lower() == b"www-authenticate"
        for name, _value in missing[2]
    )
    assert inner.calls == []

    duplicate = asyncio.run(
        _invoke_asgi(
            app,
            headers=[
                ("Authorization", f"Bearer {VALID_TOKEN}"),
                ("Authorization", f"Bearer {VALID_TOKEN}"),
            ],
        )
    )
    assert duplicate[0] == 401

    valid = asyncio.run(
        _invoke_asgi(
            app,
            headers=[("Authorization", f"Bearer {VALID_TOKEN}")],
        )
    )
    assert valid[0] == 200
    assert inner.calls == [
        {
            "path": "/mcp",
            "state_client": "hermes",
            "context_client": "hermes",
        }
    ]

    too_large = asyncio.run(
        _invoke_asgi(
            app,
            headers=[("Authorization", f"Bearer {VALID_TOKEN}")],
            content_length="999",
        )
    )
    assert too_large[0] == 413

    records = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert len(records) == 5
    assert [record["error_code"] for record in records] == [
        AUTH_REASON_MISSING,
        AUTH_REASON_INVALID,
        AUTH_REASON_EXPIRED,
        AUTH_REASON_INVALID,
        "REQUEST_TOO_LARGE",
    ]
    for record in records:
        assert set(record) <= {
            "timestamp",
            "client_id",
            "tool",
            "source_instances",
            "silo",
            "outcome",
            "error_code",
            "latency_ms",
            "index_build_id",
        }
        assert "query" not in record
        assert VALID_TOKEN not in json.dumps(record)
        assert EXPIRED_TOKEN not in json.dumps(record)
        assert record["outcome"] == "DENIED"
        assert record["client_id"] == "redacted"


class _BodyReadingApp:
    def __init__(self) -> None:
        self.bodies: list[bytes] = []
        self.scopes: list[object] = []

    async def __call__(self, scope, receive, send) -> None:
        self.scopes.append(scope.get("type"))
        chunks: list[bytes] = []
        while True:
            message = await receive()
            if message.get("type") != "http.request":
                break
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        self.bodies.append(b"".join(chunks))
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send(
            {"type": "http.response.body", "body": b'{"ok":true}', "more_body": False}
        )


def test_asgi_enforces_size_over_actual_receive_stream(tmp_path: Path) -> None:
    import asyncio

    authenticator = _authenticator(tmp_path)
    stream = io.StringIO()
    audit = StructuredAuditLog(stream=stream)
    inner = _BodyReadingApp()
    app = BearerAuthMiddleware(
        inner,
        authenticator,
        audit,
        max_request_bytes=32,
        clock=lambda: FIXED_NOW,
    )
    auth = [("Authorization", f"Bearer {VALID_TOKEN}")]

    chunked_too_large = asyncio.run(
        _invoke_asgi(
            app,
            auth,
            body_chunks=[(b"x" * 20, True), (b"y" * 20, False)],
        )
    )
    assert chunked_too_large[0] == 413
    assert len(chunked_too_large[1]) < 256
    assert b"request is too large" in chunked_too_large[1]
    assert inner.bodies == []

    lying_length = asyncio.run(
        _invoke_asgi(
            app,
            auth + [("Content-Length", "10")],
            body_chunks=[(b"z" * 100, False)],
        )
    )
    assert lying_length[0] == 413
    assert inner.bodies == []

    at_limit = asyncio.run(
        _invoke_asgi(
            app,
            auth,
            body_chunks=[(b"a" * 16, True), (b"b" * 16, False)],
        )
    )
    assert at_limit[0] == 200
    assert inner.bodies == [b"a" * 16 + b"b" * 16]

    missing_header_too_large = asyncio.run(
        _invoke_asgi(app, auth, body_chunks=[(b"q" * 33, False)])
    )
    assert missing_header_too_large[0] == 413

    records = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [record["error_code"] for record in records] == [
        "REQUEST_TOO_LARGE",
        "REQUEST_TOO_LARGE",
        "REQUEST_TOO_LARGE",
    ]
    assert all(record["outcome"] == "DENIED" for record in records)
    assert all(record["client_id"] == "redacted" for record in records)


def test_asgi_rejects_invalid_and_conflicting_content_length(tmp_path: Path) -> None:
    import asyncio

    authenticator = _authenticator(tmp_path)
    stream = io.StringIO()
    audit = StructuredAuditLog(stream=stream)
    inner = _BodyReadingApp()
    app = BearerAuthMiddleware(
        inner,
        authenticator,
        audit,
        max_request_bytes=32,
        clock=lambda: FIXED_NOW,
    )
    auth = [("Authorization", f"Bearer {VALID_TOKEN}")]

    invalid = asyncio.run(
        _invoke_asgi(app, auth + [("Content-Length", "abc")])
    )
    assert invalid[0] == 400
    assert len(invalid[1]) < 256
    assert b"invalid content-length" in invalid[1]
    assert inner.bodies == []

    negative = asyncio.run(
        _invoke_asgi(app, auth + [("Content-Length", "-1")])
    )
    assert negative[0] == 400

    conflicting = asyncio.run(
        _invoke_asgi(
            app,
            auth + [("Content-Length", "10"), ("Content-Length", "20")],
        )
    )
    assert conflicting[0] == 400
    assert inner.bodies == []

    identical = asyncio.run(
        _invoke_asgi(
            app,
            auth + [("Content-Length", "10"), ("Content-Length", "10")],
            body_chunks=[(b"0123456789", False)],
        )
    )
    assert identical[0] == 200
    assert inner.bodies == [b"0123456789"]

    records = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [record["error_code"] for record in records[:3]] == [
        "INVALID_CONTENT_LENGTH",
        "INVALID_CONTENT_LENGTH",
        "INVALID_CONTENT_LENGTH",
    ]


def test_asgi_only_lifespan_passes_unauth_and_websocket_unknown_fail_closed(
    tmp_path: Path,
) -> None:
    import asyncio

    authenticator = _authenticator(tmp_path)
    audit = StructuredAuditLog(stream=io.StringIO())
    inner = _BodyReadingApp()
    app = BearerAuthMiddleware(inner, authenticator, audit, clock=lambda: FIXED_NOW)

    async def send_noop(_message):
        return None

    async def receive_noop():
        return {"type": "lifespan.startup"}

    asyncio.run(app({"type": "lifespan"}, receive_noop, send_noop))
    assert inner.scopes == ["lifespan"]

    websocket_sent: list[dict[str, object]] = []

    async def send_record(message):
        websocket_sent.append(message)

    asyncio.run(
        app(
            {"type": "websocket", "path": "/mcp", "headers": []},
            receive_noop,
            send_record,
        )
    )
    assert websocket_sent == [{"type": "websocket.close", "code": 1008}]
    assert inner.scopes == ["lifespan"]

    with pytest.raises(RuntimeError):
        asyncio.run(
            app({"type": "custom-scope"}, receive_noop, send_noop)
        )
    assert inner.scopes == ["lifespan"]


def test_bounded_tool_executor_caps_inflight_and_workers() -> None:
    executor = BoundedToolExecutor(max_workers=2, thread_name_prefix="uc-test-tool")
    started = threading.Event()
    release = threading.Event()

    def blocking() -> str:
        started.set()
        release.wait(5)
        return "done"

    for _ in range(2):
        with pytest.raises(ToolTimeout):
            executor.submit(blocking, 0.02)
    assert started.wait(1)
    active = [
        thread for thread in threading.enumerate()
        if thread.name.startswith("uc-test-tool")
    ]
    assert len(active) == 2

    begin = time.monotonic()
    with pytest.raises(ToolTimeout):
        executor.submit(lambda: "never", 0.02)
    assert time.monotonic() - begin < 0.5
    still_active = [
        thread for thread in threading.enumerate()
        if thread.name.startswith("uc-test-tool")
    ]
    assert len(still_active) == 2

    release.set()
    deadline = time.monotonic() + 2.0
    while True:
        try:
            assert executor.submit(lambda: "ok", 0.5) == "ok"
            break
        except ToolTimeout:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)
    assert len(
        [
            thread for thread in threading.enumerate()
            if thread.name.startswith("uc-test-tool")
        ]
    ) == 2


def test_tool_runner_timeout_and_bounded_errors_are_content_free() -> None:
    import time

    class _SlowFailure(Exception):
        pass

    config = SimpleNamespace(
        sources=(SimpleNamespace(id="kb-main"),),
        silo="silo-a",
    )
    service = SimpleNamespace(config=config)
    stream = io.StringIO()
    audit = StructuredAuditLog(stream=stream)
    runner = AdapterToolRunner(service, audit, timeout_ms=25)

    def slow() -> str:
        time.sleep(0.25)
        return "late"

    with client_context("hermes"):
        structured = runner.invoke("context_health_v1", slow)
        legacy = runner.invoke("search_context", slow, legacy=True)
    assert structured["ok"] is False
    assert structured["error"]["code"] == "TIMEOUT"
    assert legacy.startswith("Error: TIMEOUT:")

    def explode() -> object:
        raise _SlowFailure("private /synthetic/secret/path query text")

    with client_context("hermes"):
        structured_error = runner.invoke("context_search_v1", explode)
        legacy_error = runner.invoke("search_context", explode, legacy=True)
        ok = runner.invoke(
            "context_health_v1", lambda: {"ok": True, "data": {}}
        )
    assert structured_error["ok"] is False
    assert structured_error["error"]["code"] == "INTERNAL"
    assert "private /synthetic/secret/path" not in json.dumps(structured_error)
    assert "query text" not in str(legacy_error)
    assert legacy_error == "Error: INTERNAL: an internal operation failed"
    assert ok["ok"] is True

    records = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [record["outcome"] for record in records] == [
        "TIMEOUT",
        "TIMEOUT",
        "ERROR",
        "ERROR",
        "OK",
    ]
    assert records[0]["error_code"] == "TIMEOUT"
    assert records[2]["error_code"] == "INTERNAL"
    for record in records:
        assert record["client_id"] == "hermes"
        assert "private" not in json.dumps(record)
        assert "query" not in record
        assert "source_instances" in record
        assert record["source_instances"] == ["kb-main"]


def test_audit_log_drops_non_contract_fields(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    log = StructuredAuditLog(path)
    record = log.write(
        {
            "client_id": "hermes",
            "tool": "context_search_v1",
            "outcome": "OK",
            "latency_ms": 3,
            "query": "raw private query",
            "body": "private body",
            "headers": {"Authorization": f"Bearer {VALID_TOKEN}"},
            "path": "/synthetic/private/root",
        }
    )
    assert "query" not in record
    assert VALID_TOKEN not in path.read_text(encoding="utf-8")
    assert "raw private query" not in path.read_text(encoding="utf-8")
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert os.access(path, os.R_OK)
