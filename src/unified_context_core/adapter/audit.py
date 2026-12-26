"""Content-free structured audit for adapter tool calls."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
import json
import os
from pathlib import Path
import threading
from typing import Iterator, Mapping, Sequence, TextIO

from ..mcp.transport_security import (
    assert_content_free_audit,
    build_audit_record,
)

_CLIENT_ID: ContextVar[str] = ContextVar("uc_adapter_client_id", default="local")


def current_client_id() -> str:
    return _CLIENT_ID.get()


def set_client_id(client_id: str) -> Token[str]:
    return _CLIENT_ID.set(client_id)


def reset_client_id(token: Token[str]) -> None:
    _CLIENT_ID.reset(token)


class StructuredAuditLog:
    """Append-only JSONL audit sink that accepts only contract fields."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        stream: TextIO | None = None,
    ) -> None:
        self._path = Path(path) if path is not None else None
        self._stream = stream
        self._lock = threading.Lock()

    @property
    def path(self) -> Path | None:
        return self._path

    def write(self, record: Mapping[str, object]) -> dict[str, object]:
        sanitized = build_audit_record(record)
        assert_content_free_audit(sanitized)
        line = json.dumps(sanitized, sort_keys=True, separators=(",", ":"))
        with self._lock:
            if self._stream is not None:
                self._stream.write(line + "\n")
                self._stream.flush()
                return sanitized
            if self._path is None:
                return sanitized
            self._path.parent.mkdir(parents=True, exist_ok=True)
            flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_APPEND
                | getattr(os, "O_NOFOLLOW", 0)
            )
            descriptor = os.open(self._path, flags, 0o600)
            try:
                os.write(descriptor, (line + "\n").encode("utf-8"))
            finally:
                os.close(descriptor)
        return sanitized

    def record(
        self,
        *,
        tool: str,
        outcome: str = "OK",
        error_code: str | None = None,
        latency_ms: int = 0,
        source_instances: Sequence[str] = (),
        silo: str | None = None,
        client_id: str | None = None,
        index_build_id: str | None = None,
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "client_id": client_id or current_client_id(),
            "tool": tool,
            "source_instances": list(source_instances),
            "outcome": outcome,
            "latency_ms": latency_ms,
        }
        if silo is not None:
            payload["silo"] = silo
        if error_code is not None:
            payload["error_code"] = error_code
        if index_build_id is not None:
            payload["index_build_id"] = index_build_id
        return self.write(payload)


@contextmanager
def client_context(client_id: str) -> Iterator[None]:
    token = set_client_id(client_id)
    try:
        yield
    finally:
        reset_client_id(token)


__all__ = [
    "StructuredAuditLog",
    "client_context",
    "current_client_id",
    "reset_client_id",
    "set_client_id",
]
