"""Adapter service facade and backend-resolved reader injection.

Core MCP tools accept a duck-typed service and call ``service.reader()`` when
available. The adapter resolves the configured backend through the explicit
backend registry (``builtin:sqlite`` or ``builtin:postgres``) and injects the
resulting reader, so the tool layer never silently falls back to SQLite.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import threading
from threading import local as _thread_local_storage
from typing import Any, Iterator

from ..api import ContextService
from ..config import ConfigLoadResult, load_config
from ..conformance.runner import load_profile
from ..errors import CoreError, ErrorCode
from ..models import CoreConfig
from ..sessions.tombstones import TombstoneStore
from ..storage.registry import (
    BackendRegistry,
    load_backend_registry,
)
from ..storage.sqlite import SQLiteIndexReader


def load_policy(config: CoreConfig) -> object:
    """Load the configured default policy pack for the adapter facade."""

    policy_config = config.policy_scopes[config.default_policy_ref]
    if policy_config.path is not None:
        return load_profile(policy_config.path).policy
    return load_profile(policy_config.builtin or "generic-v1").policy


@dataclass
class BackendReaderLease:
    """One resolved backend reader plus the other factory parts for cleanup."""

    reader: object
    parts: tuple[object, ...]

    def __post_init__(self) -> None:
        self._closed = False
        self._lock = threading.RLock()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            seen: set[int] = set()
            for part in self.parts:
                if part is None or id(part) in seen:
                    continue
                seen.add(id(part))
                close = getattr(part, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass


def resolve_backend_reader(
    config: CoreConfig,
    policy: object,
    *,
    registry: BackendRegistry | None = None,
    registry_spec: str = "builtin:sqlite",
    tombstones: object = None,
) -> BackendReaderLease:
    """Resolve and construct the configured backend reader, side-effect free.

    Construction stays lazy: neither SQLite nor Postgres opens storage until a
    query executes. Both builtin backends are dispatched by
    ``config.index.backend`` through the explicit registry.
    """

    backend_id = str(getattr(config.index, "backend", "sqlite"))
    active_registry = registry or load_backend_registry(registry_spec)
    factory = active_registry.resolve(backend_id)
    produced: Any = factory(config=config, policy=policy)
    if hasattr(produced, "as_tuple"):
        produced = produced.as_tuple()
    parts = tuple(produced)
    if len(parts) != 4:
        raise CoreError(
            ErrorCode.INTERNAL,
            "configured backend factory did not return a backend tuple",
            field_name="index.backend",
            reason="BACKEND_FACTORY_INVALID",
        )
    reader = parts[0]
    # Backend factories construct lazily; attach the configured silo and
    # tombstone view consistently for both SQLite and Postgres readers.
    if hasattr(reader, "silo") and getattr(reader, "silo", None) is None:
        try:
            setattr(reader, "silo", getattr(config, "silo", None))
        except Exception:
            pass
    if tombstones is not None and hasattr(reader, "tombstones"):
        try:
            setattr(reader, "tombstones", tombstones)
        except Exception:
            pass
    return BackendReaderLease(reader=reader, parts=(reader, *parts[1:]))


class AdapterService:
    """Facade passed to the core MCP tool implementation."""

    def __init__(
        self,
        *,
        core: ContextService,
        policy: object,
        lease: BackendReaderLease,
    ) -> None:
        self.core = core
        self.policy = policy
        self._lease = lease
        self._closed = False
        self._lock = threading.RLock()
        self._shared_lock = threading.RLock()
        self._thread_local = _thread_local_storage()
        self._sqlite_readers: set[object] = set()
        self._uses_sqlite = isinstance(lease.reader, SQLiteIndexReader)
        if self._uses_sqlite:
            self._sqlite_path = getattr(lease.reader, "path", None) or getattr(
                getattr(core.config, "index", None), "path", None
            )
            self._sqlite_silo = getattr(lease.reader, "silo", None) or getattr(
                core.config, "silo", None
            )
            self._sqlite_tombstones = getattr(lease.reader, "tombstones", None)

    @property
    def config(self) -> CoreConfig:
        return self.core.config

    def _new_sqlite_reader(self) -> SQLiteIndexReader:
        reader = SQLiteIndexReader(
            self._sqlite_path,
            policy=self.policy,
            lazy=True,
            silo=self._sqlite_silo,
            tombstones=self._sqlite_tombstones,
        )
        with self._lock:
            if self._closed:
                raise CoreError(
                    ErrorCode.INDEX_UNAVAILABLE,
                    "adapter service is closed",
                    field_name="index",
                    reason="SERVICE_CLOSED",
                )
            self._sqlite_readers.add(reader)
        return reader

    @contextmanager
    def call_scope(self) -> Iterator[None]:
        """Bound one adapter tool invocation.

        SQLite tool executions use a per-thread fresh reader (closed on call
        completion) so sqlite3 thread affinity never crosses worker threads.
        Shared Postgres readers serialize through a lock while retaining
        active-generation refresh.
        """

        if self._uses_sqlite:
            yield
            return
        with self._shared_lock:
            yield

    def release_call_reader(self) -> None:
        """Close the current thread's SQLite reader after one tool call."""

        if not self._uses_sqlite:
            return
        reader = getattr(self._thread_local, "sqlite_reader", None)
        if reader is None:
            return
        try:
            delattr(self._thread_local, "sqlite_reader")
        except AttributeError:
            pass
        with self._lock:
            self._sqlite_readers.discard(reader)
        close = getattr(reader, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass

    def reader(self) -> object:
        with self._lock:
            if self._closed:
                raise CoreError(
                    ErrorCode.INDEX_UNAVAILABLE,
                    "adapter service is closed",
                    field_name="index",
                    reason="SERVICE_CLOSED",
                )
        if self._uses_sqlite:
            # sqlite3 connections are thread-bound.  Each calling thread gets
            # its own reader (rebuilt when the index file changes underneath
            # it) and the tool runner closes it when the call returns.
            reader = getattr(self._thread_local, "sqlite_reader", None)
            if reader is None:
                reader = self._new_sqlite_reader()
                self._thread_local.sqlite_reader = reader
            return reader
        reader = self._lease.reader
        # Postgres readers pin/cache the active generation; refresh on every
        # MCP call so activation/rollback flips are visible without restart.
        # Serialize refresh with tool calls using the shared reader.
        with self._shared_lock:
            refresh = getattr(reader, "refresh_active_generation", None)
            if callable(refresh):
                refresh()
        return reader

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            readers = list(self._sqlite_readers)
            self._sqlite_readers.clear()
        for reader in readers:
            close = getattr(reader, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        try:
            delattr(self._thread_local, "sqlite_reader")
        except AttributeError:
            pass
        self._lease.close()


def create_adapter_service(
    adapter_config: object,
    *,
    registry: BackendRegistry | None = None,
) -> AdapterService:
    """Load the core config plus backend-resolved reader for an adapter."""

    core_config_path = Path(getattr(adapter_config, "core_config"))
    registry_spec = str(
        getattr(adapter_config, "backend_registry", "builtin:sqlite")
    )
    active_registry = registry or load_backend_registry(registry_spec)
    loaded: ConfigLoadResult = load_config(
        core_config_path,
        backend_registry=active_registry,
        registry_spec=registry_spec,
    )
    core_transport = loaded.config.runtime.transport
    if core_transport.mode == "non-loopback":
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "adapter requires a loopback or stdio core transport",
            field_name="runtime.transport",
            reason="LOOPBACK_REQUIRED",
        )
    core = ContextService(loaded, backend_registry=active_registry)
    policy = load_policy(loaded.config)
    tombstones = TombstoneStore(loaded.config.sessions.tombstones_path)
    lease = resolve_backend_reader(
        loaded.config,
        policy,
        registry=active_registry,
        registry_spec=registry_spec,
        tombstones=tombstones,
    )
    return AdapterService(core=core, policy=policy, lease=lease)


__all__ = [
    "AdapterService",
    "BackendReaderLease",
    "create_adapter_service",
    "load_policy",
    "resolve_backend_reader",
]
