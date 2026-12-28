"""Telemetry sinks: null default, SQLite WAL sink, bounded async queue.

Retrieval events are non-blocking and fail open.  Evaluation events are
synchronous and fail closed.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import threading
import time
from typing import Any, Mapping, Protocol, Sequence
import uuid

from .errors import (
    TelemetryDisabledError,
    TelemetryError,
    TelemetryKeyError,
    TelemetryValidationError,
    TelemetryWriteError,
)
from .fingerprint import TelemetryKeyRing, load_key_ring
from .schema import (
    ENVELOPE_FIELDS,
    OUTCOME_ALIASES,
    make_event,
    utc_now,
    validate_event,
)
from .store import DEFAULT_BUSY_TIMEOUT_MS, TelemetryStore

_TODAY = lambda: utc_now()[:10]


class TelemetrySink(Protocol):
    @property
    def enabled(self) -> bool: ...

    @property
    def health_code(self) -> str: ...

    def health(self) -> dict[str, Any]: ...

    def record_retrieval_event(
        self,
        event: Mapping[str, Any] | None = None,
        *,
        query: str | None = None,
        **fields: Any,
    ) -> bool: ...

    def record_index_event(
        self, event: Mapping[str, Any] | None = None, **fields: Any
    ) -> bool: ...

    def record_ops_event(
        self, event: Mapping[str, Any] | None = None, **fields: Any
    ) -> bool: ...

    def write_evaluation(
        self,
        event: Mapping[str, Any] | None = None,
        queries: Sequence[Mapping[str, Any]] = (),
        *,
        required: bool = True,
        **fields: Any,
    ) -> str | None: ...

    def close(self) -> None: ...


class NullTelemetrySink:
    """Default sink: all retrieval/index/ops writes are no-ops."""

    def __init__(self, health_code: str = "TELEMETRY_DISABLED") -> None:
        self._health_code = health_code

    @property
    def enabled(self) -> bool:
        return False

    @property
    def health_code(self) -> str:
        return self._health_code

    def health(self) -> dict[str, Any]:
        return {
            "enabled": False,
            "health_code": self._health_code,
            "dropped_total": 0,
            "write_failures_total": 0,
            "queue_depth": 0,
        }

    def record_retrieval_event(
        self, event: Mapping[str, Any] | None = None, **fields: Any
    ) -> bool:
        del event, fields
        return False

    def record_index_event(
        self, event: Mapping[str, Any] | None = None, **fields: Any
    ) -> bool:
        del event, fields
        return False

    def record_ops_event(
        self, event: Mapping[str, Any] | None = None, **fields: Any
    ) -> bool:
        del event, fields
        return False

    def write_evaluation(
        self,
        event: Mapping[str, Any] | None = None,
        queries: Sequence[Mapping[str, Any]] = (),
        *,
        required: bool = True,
        **fields: Any,
    ) -> str | None:
        del event, queries, fields
        if required:
            raise TelemetryDisabledError(
                "telemetry is disabled", code=self._health_code
            )
        return None

    def close(self) -> None:
        return None


def _merge_event_input(
    event: Mapping[str, Any] | None, fields: Mapping[str, Any]
) -> dict[str, Any]:
    if event is not None:
        if not isinstance(event, Mapping):
            raise TelemetryValidationError(
                "event must be an object", field_name="event"
            )
        data = dict(event)
    else:
        data = {}
    for key, value in fields.items():
        if key in data:
            raise TelemetryValidationError(
                "field was supplied twice", field_name=key
            )
        data[key] = value
    return data


def _derive_status(event_type: str, data: Mapping[str, Any]) -> str:
    if event_type == "evaluation":
        gate = data.get("gate_status")
        if gate == "PASS":
            return "pass"
        if gate == "FAIL":
            return "fail"
        return "ok"
    if event_type == "retrieval":
        raw = data.get("outcome", "ok")
        outcome = OUTCOME_ALIASES.get(str(raw), raw)
        if outcome == "error":
            return "error"
        if outcome == "denied":
            return "denied"
        if outcome == "timeout":
            return "timeout"
        if outcome == "not_applicable":
            return "skipped"
        return "ok"
    return "ok"


class SQLiteTelemetrySink:
    """SQLite-backed sink with a bounded asynchronous retrieval queue."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        key_ring: TelemetryKeyRing | None = None,
        queue_size: int = 2048,
        batch_size: int = 100,
        flush_seconds: float = 2.0,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
        start_worker: bool = True,
        thread_name: str = "uc-telemetry-writer",
    ) -> None:
        if queue_size < 1:
            raise ValueError("queue_size must be positive")
        if batch_size < 1:
            raise ValueError("batch_size must be positive")
        if flush_seconds <= 0:
            raise ValueError("flush_seconds must be positive")
        self.path = Path(path)
        self.key_ring = key_ring
        self._store = TelemetryStore(
            self.path, busy_timeout_ms=busy_timeout_ms, initialize=False
        )
        self._queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=queue_size)
        self._queue_size = int(queue_size)
        self._batch_size = int(batch_size)
        self._flush_seconds = float(flush_seconds)
        self._start_worker = bool(start_worker)
        self._thread_name = thread_name
        self._worker: threading.Thread | None = None
        self._worker_lock = threading.Lock()
        self._stop = threading.Event()
        self._condition = threading.Condition()
        self._active_batch = 0
        self._closed = False
        self._dropped_total = 0
        self._write_failures_total = 0
        self._invalid_total = 0
        self._health_code = "OK"
        self._store_ready = True
        self._store_error_code: str | None = None
        try:
            self._store.initialize()
        except TelemetryError as exc:
            self._store_ready = False
            self._store_error_code = exc.code
            self._health_code = exc.code
            self._write_failures_total += 1

    @property
    def enabled(self) -> bool:
        return True

    @property
    def health_code(self) -> str:
        return self._health_code

    def health(self) -> dict[str, Any]:
        with self._condition:
            dropped = self._dropped_total
            failures = self._write_failures_total
            invalid = self._invalid_total
        return {
            "enabled": True,
            "health_code": self._health_code,
            "path": str(self.path),
            "store_ready": self._store_ready,
            "queue_size": self._queue_size,
            "queue_depth": self._queue.qsize(),
            "dropped_total": dropped,
            "write_failures_total": failures,
            "invalid_events_total": invalid,
            "fingerprinting": self.key_ring is not None,
            "key_id": self.key_ring.active_key_id if self.key_ring else None,
            "worker_started": bool(self._worker and self._worker.is_alive()),
        }

    def fingerprint(self, query: str) -> tuple[str, str] | None:
        if self.key_ring is None:
            return None
        return self.key_ring.fingerprint(query)

    def _bump_ctr(self, kind: str, count: int = 1, *, invalid: bool = False) -> None:
        if count <= 0:
            return
        with self._condition:
            if kind == "dropped_total":
                self._dropped_total += count
            elif kind == "write_failures_total":
                self._write_failures_total += count
            if invalid:
                self._invalid_total += count
        if self._store_ready:
            try:
                self._store.increment_counter(kind, count, day=_TODAY())
            except Exception:  # noqa: BLE001 - counter persistence is best effort
                pass

    def _current_epoch(self) -> str | None:
        if not self._store_ready:
            return None
        try:
            return self._store.open_epoch_id()
        except Exception:  # noqa: BLE001 - epoch lookup must not affect writes
            return None

    def _prepare(
        self, event_type: str, data: Mapping[str, Any], *, fill_epoch: bool = True
    ) -> dict[str, Any]:
        payload = dict(data)
        if "event_type" in payload and payload["event_type"] != event_type:
            raise TelemetryValidationError(
                "event_type does not match the sink method", field_name="event_type"
            )
        if "schema_version" not in payload:
            payload["schema_version"] = "1.0.0"
        if "event_id" not in payload:
            payload["event_id"] = str(uuid.uuid4())
        if "ts" not in payload:
            payload["ts"] = utc_now()
        payload["event_type"] = event_type
        if "status" not in payload:
            payload["status"] = _derive_status(event_type, payload)
        if fill_epoch and payload.get("epoch_id") is None:
            epoch_id = self._current_epoch()
            if epoch_id is not None:
                payload["epoch_id"] = epoch_id
        if event_type == "retrieval":
            if payload.get("query_fingerprint") is not None and payload.get("key_id") is None:
                if self.key_ring is not None:
                    payload["key_id"] = self.key_ring.active_key_id
        return validate_event(payload)

    # -- retrieval async path ------------------------------------------

    def _ensure_worker(self) -> None:
        if not self._start_worker:
            return
        if self._worker is not None:
            return
        with self._worker_lock:
            if self._worker is not None:
                return
            worker = threading.Thread(
                target=self._worker_loop,
                name=f"{self._thread_name}-0",
                daemon=True,
            )
            self._worker = worker
            worker.start()

    def record_retrieval_event(
        self,
        event: Mapping[str, Any] | None = None,
        *,
        query: str | None = None,
        **fields: Any,
    ) -> bool:
        if self._closed:
            return False
        try:
            data = _merge_event_input(event, fields)
            if query is not None and self.key_ring is not None:
                fingerprint, key_id = self.key_ring.fingerprint(query)
                if data.get("query_fingerprint") is None:
                    data["query_fingerprint"] = fingerprint
                if data.get("key_id") is None:
                    data["key_id"] = key_id
            normalized = self._prepare("retrieval", data)
        except TelemetryError:
            self._bump_ctr("write_failures_total", invalid=True)
            return False
        if not self._store_ready:
            self._bump_ctr("write_failures_total")
            return False
        self._ensure_worker()
        try:
            self._queue.put_nowait(normalized)
        except queue.Full:
            self._bump_ctr("dropped_total")
            return False
        return True

    def _write_batch(self, batch: list[dict[str, Any]]) -> bool:
        try:
            self._store.write_events(batch)
        except Exception:  # noqa: BLE001 - retrieval failure must not block
            self._bump_ctr("write_failures_total", len(batch))
            return False
        return True

    def _worker_loop(self) -> None:
        while True:
            if self._stop.is_set() and self._queue.empty():
                with self._condition:
                    self._condition.notify_all()
                return
            try:
                first = self._queue.get(timeout=0.05)
            except queue.Empty:
                continue
            with self._condition:
                self._active_batch = 1
            batch = [first]
            deadline = time.monotonic() + self._flush_seconds
            while len(batch) < self._batch_size:
                if self._stop.is_set():
                    try:
                        batch.append(self._queue.get_nowait())
                        continue
                    except queue.Empty:
                        break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    batch.append(self._queue.get(timeout=min(remaining, 0.05)))
                except queue.Empty:
                    continue
            with self._condition:
                self._active_batch = len(batch)
            try:
                self._write_batch(batch)
            finally:
                for _ in batch:
                    self._queue.task_done()
                with self._condition:
                    self._active_batch = 0
                    self._condition.notify_all()

    def flush(self, timeout: float = 5.0) -> int:
        """Flush queued retrieval events (used by tests and shutdown)."""

        if self._worker is not None and self._worker.is_alive():
            deadline = time.monotonic() + timeout
            with self._condition:
                while self._queue.qsize() or self._active_batch:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._condition.wait(timeout=min(remaining, 0.05))
            return 0
        written = 0
        batch: list[dict[str, Any]] = []
        while True:
            try:
                batch.append(self._queue.get_nowait())
            except queue.Empty:
                break
            if len(batch) >= self._batch_size:
                if self._write_batch(batch):
                    written += len(batch)
                for _ in batch:
                    self._queue.task_done()
                batch = []
        if batch:
            if self._write_batch(batch):
                written += len(batch)
            for _ in batch:
                self._queue.task_done()
        return written

    # -- synchronous index/ops path ------------------------------------

    def _record_sync(
        self, event_type: str, event: Mapping[str, Any] | None, fields: Mapping[str, Any]
    ) -> bool:
        if self._closed:
            return False
        try:
            data = _merge_event_input(event, fields)
            normalized = self._prepare(event_type, data)
        except TelemetryError:
            self._bump_ctr("write_failures_total", invalid=True)
            return False
        if not self._store_ready:
            self._bump_ctr("write_failures_total")
            return False
        try:
            self._store.write_event(normalized)
        except Exception:  # noqa: BLE001 - index/ops failure is recorded, not raised
            self._bump_ctr("write_failures_total")
            return False
        return True

    def record_index_event(
        self, event: Mapping[str, Any] | None = None, **fields: Any
    ) -> bool:
        return self._record_sync("index", event, fields)

    def record_ops_event(
        self, event: Mapping[str, Any] | None = None, **fields: Any
    ) -> bool:
        return self._record_sync("ops", event, fields)

    # -- fail-closed evaluation path -----------------------------------

    def write_evaluation(
        self,
        event: Mapping[str, Any] | None = None,
        queries: Sequence[Mapping[str, Any]] = (),
        *,
        required: bool = True,
        **fields: Any,
    ) -> str | None:
        del required
        data = _merge_event_input(event, fields)
        normalized = self._prepare("evaluation", data)
        if not self._store_ready:
            self._bump_ctr("write_failures_total")
            raise TelemetryWriteError(
                "evaluation telemetry store is unavailable",
                code=self._store_error_code or "TELEMETRY_STORE_UNAVAILABLE",
            )
        try:
            return self._store.write_evaluation(normalized, queries)
        except TelemetryError:
            self._bump_ctr("write_failures_total")
            raise
        except Exception as exc:  # noqa: BLE001 - normalized fail-closed error
            self._bump_ctr("write_failures_total")
            raise TelemetryWriteError(
                "evaluation telemetry write failed", code="TELEMETRY_WRITE_FAILED"
            ) from exc

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        worker = self._worker
        if worker is not None and worker.is_alive():
            worker.join(timeout=5.0)
            if not worker.is_alive():
                self._worker = None
        else:
            self.flush()


def telemetry_config_health(config: Any) -> dict[str, Any]:
    """Report config-level telemetry health without opening the store."""

    if config is None or not bool(getattr(config, "enabled", False)):
        return {
            "enabled": False,
            "health_code": "TELEMETRY_DISABLED",
            "path": str(getattr(config, "path", "") or "") or None,
            "fingerprinting": False,
            "key_id": None,
        }
    path = getattr(config, "path", None)
    if path is None:
        return {
            "enabled": False,
            "health_code": "TELEMETRY_STORE_UNAVAILABLE",
            "path": None,
            "fingerprinting": False,
            "key_id": None,
        }
    key_file = getattr(config, "key_file", None)
    key_id = None
    fingerprinting = False
    if key_file is not None:
        try:
            ring = load_key_ring(key_file)
        except TelemetryKeyError as exc:
            return {
                "enabled": False,
                "health_code": exc.code,
                "path": str(path),
                "fingerprinting": False,
                "key_id": None,
            }
        key_id = ring.active_key_id
        fingerprinting = True
    return {
        "enabled": True,
        "health_code": "OK",
        "path": str(path),
        "fingerprinting": fingerprinting,
        "key_id": key_id,
    }


def build_telemetry_sink(
    config: Any, *, start_worker: bool = True
) -> TelemetrySink:
    """Build the configured sink; unavailable key files disable telemetry."""

    health = telemetry_config_health(config)
    if not health["enabled"]:
        return NullTelemetrySink(str(health["health_code"]))
    key_ring = None
    key_file = getattr(config, "key_file", None)
    if key_file is not None:
        try:
            key_ring = load_key_ring(key_file)
        except TelemetryKeyError as exc:
            return NullTelemetrySink(exc.code)
    return SQLiteTelemetrySink(
        config.path,
        key_ring=key_ring,
        queue_size=int(getattr(config, "queue_size", 2048)),
        batch_size=int(getattr(config, "batch_size", 100)),
        flush_seconds=float(getattr(config, "flush_seconds", 2.0)),
        start_worker=start_worker,
    )


__all__ = [
    "NullTelemetrySink",
    "SQLiteTelemetrySink",
    "TelemetrySink",
    "build_telemetry_sink",
    "telemetry_config_health",
]
