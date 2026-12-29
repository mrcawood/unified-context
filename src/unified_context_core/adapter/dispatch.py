"""Bounded tool invocation with content-free structured audit."""

from __future__ import annotations

import queue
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
DEFAULT_TOOL_WORKERS = 8


class ToolTimeout(Exception):
    """Raised when a tool call exceeds the configured request budget."""


class _ToolJob:
    __slots__ = ("function", "done", "value", "error")

    def __init__(self, function: Callable[[], object]) -> None:
        self.function = function
        self.done = threading.Event()
        self.value: object = None
        self.error: BaseException | None = None


class BoundedToolExecutor:
    """Fixed daemon worker pool with a bounded in-flight job cap.

    Python threads cannot be cancelled cooperatively.  A timed-out tool call
    still occupies its worker until it returns, but the fixed pool and
    semaphore cap how many jobs can be outstanding: repeated timeouts shed
    capacity instead of accumulating unbounded threads, and new calls return
    a bounded TIMEOUT while no slot is available.
    """

    def __init__(
        self,
        *,
        max_workers: int = DEFAULT_TOOL_WORKERS,
        thread_name_prefix: str = "uc-adapter-tool",
    ) -> None:
        if max_workers < 1:
            raise ValueError("max_workers must be positive")
        self.max_workers = int(max_workers)
        self._slots = threading.BoundedSemaphore(self.max_workers)
        self._queue: queue.Queue[_ToolJob | None] = queue.Queue(
            maxsize=self.max_workers
        )
        self._start_lock = threading.Lock()
        self._workers: list[threading.Thread] = []
        self._thread_name_prefix = thread_name_prefix

    def _ensure_workers(self) -> None:
        if self._workers:
            return
        with self._start_lock:
            if self._workers:
                return
            for index in range(self.max_workers):
                worker = threading.Thread(
                    target=self._worker_loop,
                    name=f"{self._thread_name_prefix}-{index}",
                    daemon=True,
                )
                worker.start()
                self._workers.append(worker)

    def _worker_loop(self) -> None:
        while True:
            job = self._queue.get()
            try:
                if job is None:
                    return
                try:
                    job.value = job.function()
                except BaseException as exc:  # noqa: BLE001 - re-raised by caller
                    job.error = exc
                finally:
                    job.done.set()
                    self._slots.release()
            finally:
                self._queue.task_done()

    def submit(self, function: Callable[[], object], timeout_s: float) -> object:
        if timeout_s <= 0:
            return function()
        self._ensure_workers()
        deadline = time.monotonic() + timeout_s
        if not self._slots.acquire(timeout=timeout_s):
            raise ToolTimeout()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            self._slots.release()
            raise ToolTimeout()
        job = _ToolJob(function)
        try:
            self._queue.put_nowait(job)
        except queue.Full:
            self._slots.release()
            raise ToolTimeout() from None
        if not job.done.wait(remaining):
            raise ToolTimeout()
        if job.error is not None:
            error = job.error
            if isinstance(error, Exception):
                raise error
            raise RuntimeError("tool execution aborted")
        return job.value


_DEFAULT_TOOL_EXECUTOR = BoundedToolExecutor(max_workers=DEFAULT_TOOL_WORKERS)


def run_with_timeout(
    function: Callable[[], object],
    timeout_ms: int,
    *,
    executor: BoundedToolExecutor | None = None,
) -> object:
    """Run a synchronous tool call in a bounded fixed worker pool."""

    if timeout_ms <= 0:
        return function()
    active = executor or _DEFAULT_TOOL_EXECUTOR
    return active.submit(function, timeout_ms / 1000.0)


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


def _extract_result_count(tool: str, result: object) -> int:
    """Return a content-free result count for search and document tools."""

    if isinstance(result, Mapping):
        if result.get("ok") is False or result.get("error"):
            return 0
        data = result.get("data")
        if isinstance(data, Mapping):
            for key in ("results", "hits", "documents"):
                value = data.get(key)
                if isinstance(value, list):
                    return len(value)
            if data.get("document") is not None or data.get("content") is not None:
                return 1
        return 0
    if not isinstance(result, str) or result.startswith("Error:"):
        return 0
    if tool in {"search_homelab_kb", "search_personal_corpus"}:
        match = re.search(r"\bHits:\s*(\d+)\b", result)
        if match is not None:
            return int(match.group(1))
        return 0
    if tool in {"get_homelab_doc", "kb_get_page", "context_get_document_v1"}:
        return 1 if result.strip() else 0
    return 0


class AdapterToolRunner:
    """Invoke adapter tools with timeout, bounded errors, and audit."""

    def __init__(
        self,
        service: object,
        audit: object,
        *,
        timeout_ms: int = 10_000,
        executor: BoundedToolExecutor | None = None,
    ) -> None:
        self.service = service
        self.audit = audit
        self.timeout_ms = int(timeout_ms)
        self._executor = executor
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
        result_count: int | None = None,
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
                result_count=(
                    result_count
                    if result_count is not None
                    else _extract_result_count(tool, result)
                ),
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
        call_scope = getattr(self.service, "call_scope", None)
        release_reader = getattr(self.service, "release_call_reader", None)

        def guarded() -> object:
            try:
                if callable(call_scope):
                    with call_scope():
                        return function()
                return function()
            finally:
                if callable(release_reader):
                    release_reader()

        try:
            result = run_with_timeout(guarded, self.timeout_ms, executor=self._executor)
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
    "BoundedToolExecutor",
    "DEFAULT_TOOL_WORKERS",
    "ToolTimeout",
    "run_with_timeout",
]
