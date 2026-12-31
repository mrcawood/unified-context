"""Explicit storage backend registry.

No backend is discovered from installed entry points.  The explicit registry
``sqlite`` identifier and its factory; the SQLite implementation itself is
owned by the storage layer.
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
from typing import Any, Callable, Protocol, runtime_checkable

from .._version import BACKEND_CONTRACT_VERSION
from ..errors import BackendNotRegisteredError, ConfigError

BackendFactory = Callable[..., tuple[Any, ...]]


@runtime_checkable
class BackendRegistry(Protocol):
    """The explicit backend registry contract from spec §13.1."""

    def register(self, backend_id: str, factory: BackendFactory) -> None: ...

    def resolve(self, backend_id: str) -> BackendFactory: ...

    def ids(self) -> tuple[str, ...]: ...


@dataclass(frozen=True)
class BackendRegistration:
    backend_id: str
    contract_version: str
    factory: BackendFactory


class ExplicitBackendRegistry:
    """In-memory registry; duplicate/unknown IDs fail closed."""

    def __init__(self) -> None:
        self._registrations: dict[str, BackendRegistration] = {}

    def register(self, backend_id: str, factory: BackendFactory) -> None:
        if not isinstance(backend_id, str) or not backend_id:
            raise ConfigError(
                "backend ID must be a non-empty string",
                field_name="backend_id",
                reason="BACKEND_ID_INVALID",
            )
        if backend_id in self._registrations:
            raise ConfigError(
                "backend ID is already registered",
                field_name="backend_id",
                reason="BACKEND_ALREADY_REGISTERED",
            )
        if not callable(factory):
            raise ConfigError(
                "backend factory must be callable",
                field_name="backend_id",
                reason="BACKEND_FACTORY_INVALID",
            )
        self._registrations[backend_id] = BackendRegistration(
            backend_id=backend_id,
            contract_version = BACKEND_CONTRACT_VERSION,
            factory=factory,
        )

    def resolve(self, backend_id: str) -> BackendFactory:
        registration = self._registrations.get(backend_id)
        if registration is None:
            raise BackendNotRegisteredError(backend_id)
        return registration.factory

    def ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._registrations))

    def registration(self, backend_id: str) -> BackendRegistration:
        try:
            return self._registrations[backend_id]
        except KeyError:
            raise BackendNotRegisteredError(backend_id) from None


def builtin_sqlite_factory(*args: Any, **kwargs: Any) -> tuple[Any, ...]:
    """Construct the SQLite backend through the explicit registry.

    Resolving the backend remains side-effect free.  The no-argument call is
    intentionally not a usable backend: the contract test asserts that a
    bare factory invocation cannot create or open storage.  Callers must pass
    the validated config (and may pass ``policy``/``work_dir``/``clock``).
    """

    if not args and not kwargs:
        raise NotImplementedError(
            "builtin:sqlite requires a validated config; the contract layer provides "
            "the explicit registry contract"
        )
    config = kwargs.get("config")
    if config is None and args:
        config = args[0]
    if config is None:
        raise NotImplementedError(
            "builtin:sqlite requires a validated config; no database was opened"
        )
    from .sqlite import SQLiteBackend

    backend = SQLiteBackend(
        config=config,
        policy=kwargs.get("policy"),
        work_dir=kwargs.get("work_dir"),
        clock=kwargs.get("clock"),
    )
    return backend.as_tuple()


builtin_sqlite_factory.capabilities = frozenset({"sqlite"})  # type: ignore[attr-defined]


def builtin_postgres_factory(*args: Any, **kwargs: Any) -> tuple[Any, ...]:
    """Construct the Postgres/pgvector backend through the explicit registry.

    As with ``builtin:sqlite``, resolution is side-effect free: the factory
    requires a validated config and never opens a database on a bare call.
    The DSN comes from ``index.backend_options`` or the environment; a client
    object may be injected for offline tests.
    """

    if not args and not kwargs:
        raise NotImplementedError(
            "builtin:postgres requires a validated config; no database was opened"
        )
    config = kwargs.get("config")
    if config is None and args:
        config = args[0]
    if config is None:
        raise NotImplementedError(
            "builtin:postgres requires a validated config; no database was opened"
        )
    from .postgres import PostgresBackend

    backend = PostgresBackend(
        config=config,
        policy=kwargs.get("policy"),
        work_dir=kwargs.get("work_dir"),
        clock=kwargs.get("clock"),
        client=kwargs.get("client"),
        embedder=kwargs.get("embedder"),
    )
    return backend.as_tuple()


builtin_postgres_factory.capabilities = frozenset({"postgres"})  # type: ignore[attr-defined]


def builtin_registry() -> ExplicitBackendRegistry:
    registry = ExplicitBackendRegistry()
    registry.register("sqlite", builtin_sqlite_factory)
    registry.register("postgres", builtin_postgres_factory)
    return registry


#: Short alias used by callers that just need the default runtime registry.
default_registry = builtin_registry


def load_backend_registry(spec: str = "builtin:sqlite") -> ExplicitBackendRegistry:
    """Resolve an explicit ``builtin:sqlite`` or ``module:factory`` spec.

    There is no entry-point/plugin discovery.  A custom factory is imported
    exactly once from the named module and must return a BackendRegistry.
    """

    if spec in {"builtin:sqlite", "builtin:postgres"}:
        return builtin_registry()
    if not isinstance(spec, str) or spec.count(":") != 1:
        raise ConfigError(
            "backend registry must be builtin:sqlite, builtin:postgres, or module:factory",
            field_name="backend_registry",
            reason="BACKEND_REGISTRY_SPEC_INVALID",
        )
    if spec.startswith("builtin:"):
        raise ConfigError(
            "unknown builtin backend registry",
            field_name="backend_registry",
            reason="BACKEND_REGISTRY_SPEC_INVALID",
        )
    module_name, factory_name = spec.split(":", 1)
    if not module_name or not factory_name:
        raise ConfigError(
            "backend registry must be builtin:sqlite, builtin:postgres, or module:factory",
            field_name="backend_registry",
            reason="BACKEND_REGISTRY_SPEC_INVALID",
        )
    try:
        module = import_module(module_name)
        factory = getattr(module, factory_name)
    except (ImportError, AttributeError):
        raise ConfigError(
            "backend registry module:factory could not be imported",
            field_name="backend_registry",
            reason="BACKEND_REGISTRY_IMPORT_FAILED",
        ) from None
    if not callable(factory):
        raise ConfigError(
            "backend registry factory must be callable",
            field_name="backend_registry",
            reason="BACKEND_REGISTRY_FACTORY_INVALID",
        )
    registry = factory()
    if not isinstance(registry, BackendRegistry):
        raise ConfigError(
            "backend registry factory must return a BackendRegistry",
            field_name="backend_registry",
            reason="BACKEND_REGISTRY_FACTORY_INVALID",
        )
    return registry


__all__ = [
    "BACKEND_CONTRACT_VERSION",
    "BackendFactory",
    "BackendRegistration",
    "BackendRegistry",
    "ExplicitBackendRegistry",
    "builtin_postgres_factory",
    "builtin_registry",
    "builtin_sqlite_factory",
    "default_registry",
    "load_backend_registry",
]