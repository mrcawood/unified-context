"""Bounded tool invocation with content-free structured audit."""

from __future__ import annotations

import re
import threading
import time
from typing import Callable, Mapping

from ..errors import CoreError, ErrorCode
from ..mcp.schemas import (
    error_envelope,
    exception_envelope,
    stable_error_message,
)

_SAFE_CODE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class ToolTimeout(Exception):
    """Raised when a tool call exceeds the configured request budget."""


def run_with_timeout(function: Callable[[], object], timeout_ms: int) -> object:
    """Run a synchronous tool call in a daemon thread with a bounded wait."""

    if timeout_ms <= 0:
        return function()
    outcome: dict[str, object] = {}
    done = threading.Event()

    def target() -> None:
        try:
            outcome["value"] = function()
        except BaseException as exc:  # noqa: BLE001 - re-raised in caller
            outcome["error"] = exc
        finally:
            done.set()

    worker = threading.Thread(
        target=target,
        name="uc-adapter-tool",
        daemon=True,
    )
    worker.start()
    if not done.wait(timeout_ms / 1000.0):
        raise ToolTimeout()
    if "error" in outcome:
        error = outcome["error"]
        if isinstance(error, Exception):
            raise error
        raise RuntimeError("tool execution aborted")
    return outcome.get("value")


def _legacy_exception(exc: BaseException) -> str:
    if isinstance(exc, CoreError):
        return f"Error: {exc.code}: {stable_error_message(exc.code)}"
    return "Error: INTERNAL: an internal operation failed"


def _structured_exception(exc: BaseException) -> dict[str, object]:
    if isinstance(exc, CoreError):
        return exception_envelope(exc)
    return exception_envelope(RuntimeError("tool failed"))


def _extract_error_code(result: object) -> str | None:
    if isinstance(result, Mapping):
        if result.get("ok") is False:
            error = result.get("error")
            if isinstance(error, Mapping):
                code = error.get("code")
                if isinstance(code, str) and _SAFE_CODE.fullmatch(code):
                    return code
            return "ERROR"
        return None
    if isinstance(result, str) and result.startswith("Error:"):
        parts = result.split(":", 2)
        if len(parts) >= 2:
            candidate = parts[1].strip()
            if _SAFE_CODE.fullmatch(candidate):
                return candidate
        return "ERROR"
    return None


def _extract_build_id(result: object) -> str | None:
    if not isinstance(result, Mapping):
        return None
    freshness = result.get("freshness")
    if isinstance(freshness, Mapping):
        build_id = freshness.get("index_build_id")
        if isinstance(build_id, str) and _SAFE_CODE.fullmatch(build_id):
            return build_id
    data = result.get("data")
    if isinstance(data, Mapping):
        index = data.get("index")
        if isinstance(index, Mapping):
            build_id = index.get("build_id")
            if isinstance(build_id, str) and _SAFE_CODE.fullmatch(build_id):
                return build_id
    return None


class AdapterToolRunner:
    """Invoke adapter tools with timeout, bounded errors, and audit."""

    def __init__(
        self,
        service: object,
        audit: object,
        *,
        timeout_ms: int = 10_000,
    ) -> None:
        self.service = service
        self.audit = audit
        self.timeout_ms = int(timeout_ms)
        config = getattr(service, "config", None)
        self._source_instances = tuple(
            str(getattr(source, "id", ""))
            for source in getattr(config, "sources", ()) or ()
            if getattr(source, "id", None)
        )
        self._silo = getattr(config, "silo", None)

    def _record(
        self,
        tool: str,
        *,
        outcome: str,
        error_code: str | None,
        latency_ms: int,
        result: object = None,
    ) -> None:
        record = getattr(self.audit, "record", None)
        if not callable(record):
            return
        try:
            record(
                tool=tool,
                outcome=outcome,
                error_code=error_code,
                latency_ms=latency_ms,
                source_instances=self._source_instances,
                silo=self._silo,
                index_build_id=_extract_build_id(result),
            )
        except Exception:
            # Audit failures must never leak content or change tool output.
            pass

    def invoke(
        self,
        tool_name: str,
        function: Callable[[], object],
        *,
        legacy: bool = False,
    ) -> object:
        started = time.monotonic()
        result: object
        error_code: str | None = None
        outcome = "OK"
        try:
            result = run_with_timeout(function, self.timeout_ms)
        except ToolTimeout:
            outcome = "TIMEOUT"
            error_code = str(ErrorCode.TIMEOUT)
            if legacy:
                result = (
                    f"Error: {ErrorCode.TIMEOUT}: "
                    f"{stable_error_message(ErrorCode.TIMEOUT)}"
                )
            else:
                result = error_envelope(
                    ErrorCode.TIMEOUT,
                    stable_error_message(ErrorCode.TIMEOUT),
                    retryable=True,
                )
        except Exception as exc:  # noqa: BLE001 - mapped to stable error
            outcome = "ERROR"
            if isinstance(exc, CoreError):
                error_code = str(exc.code)
            else:
                error_code = str(ErrorCode.INTERNAL)
            result = _legacy_exception(exc) if legacy else _structured_exception(exc)
        else:
            result_error = _extract_error_code(result)
            if result_error is not None:
                outcome = "ERROR"
                error_code = result_error
        latency_ms = max(0, int((time.monotonic() - started) * 1000))
        self._record(
            tool_name,
            outcome=outcome,
            error_code=error_code,
            latency_ms=latency_ms,
            result=result,
        )
        return result


__all__ = [
    "AdapterToolRunner",
    "ToolTimeout",
    "run_with_timeout",
]
