"""Explicit connector registration; no entry-point auto-discovery."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Mapping

from ..errors import CoreError, ErrorCode
from ..models import ConnectorDescriptor
from .base import CollectRequest, PolicyPack
from .conversation_archive import ConversationArchiveConnector
from .git import GitConnector
from .markdown_kb import MarkdownKBConnector
from .workstream import WorkstreamConnector

ConnectorFactory = Callable[[], object]


class ConnectorRegistry:
    def __init__(self) -> None:
        self._factories: dict[str, ConnectorFactory] = {}

    def register(self, connector_id: str, factory: ConnectorFactory) -> None:
        if connector_id in self._factories:
            raise ValueError(f"connector already registered: {connector_id}")
        self._factories[connector_id] = factory

    def resolve(self, connector_id: str) -> object:
        try:
            factory = self._factories[connector_id]
        except KeyError as exc:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "requested connector is not registered",
                field_name="connector",
                reason="CONNECTOR_NOT_REGISTERED",
            ) from exc
        return factory()

    def ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._factories))

    def descriptors(self) -> tuple[ConnectorDescriptor, ...]:
        descriptors = []
        for connector_id in self.ids():
            connector = self.resolve(connector_id)
            describe = getattr(connector, "describe", None)
            if not callable(describe):
                raise CoreError(
                    ErrorCode.POLICY_VIOLATION,
                    "registered connector has no descriptor",
                    field_name="connector",
                    reason="CONNECTOR_INVALID",
                )
            descriptors.append(describe())
        return tuple(descriptors)

    def for_source(self, source: object) -> object:
        kind = getattr(source, "kind")
        configured = getattr(source, "connector", "builtin")
        if configured != "builtin":
            connector = self.resolve(configured)
            descriptor = connector.describe()  # type: ignore[attr-defined]
            if kind not in descriptor.source_kinds:
                raise CoreError(
                    ErrorCode.POLICY_VIOLATION,
                    "connector does not support the configured source kind",
                    field_name="connector",
                    reason="CONNECTOR_KIND_MISMATCH",
                )
            return connector
        matches = [
            self.resolve(connector_id)
            for connector_id in self.ids()
            if kind in self.resolve(connector_id).describe().source_kinds  # type: ignore[attr-defined]
        ]
        if len(matches) != 1:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "builtin connector resolution is ambiguous or missing",
                field_name="connector",
                reason="CONNECTOR_NOT_REGISTERED",
            )
        return matches[0]


def builtin_connector_registry() -> ConnectorRegistry:
    registry = ConnectorRegistry()
    registry.register("builtin.markdown-kb", MarkdownKBConnector)
    registry.register("builtin.git", GitConnector)
    registry.register("builtin.workstream", WorkstreamConnector)
    registry.register(
        "builtin.conversation-archive", ConversationArchiveConnector
    )
    return registry


def collect_source(
    source: object,
    *,
    silo: str,
    policy: PolicyPack,
    secrets: object = None,
    limits: object = None,
    clock: object = None,
    cancellation: object = None,
    resume_from: object = None,
    tombstones: object = None,
    registry: ConnectorRegistry | None = None,
):
    from .base import EmptySecretProvider, NeverCancelled, SystemClock

    connector_registry = registry or builtin_connector_registry()
    connector = connector_registry.for_source(source)
    request = CollectRequest(
        silo=silo,
        source=source,
        policy=policy,
        secrets=secrets if secrets is not None else EmptySecretProvider(),
        limits=limits,
        clock=clock if clock is not None else SystemClock(),
        cancellation=(
            cancellation if cancellation is not None else NeverCancelled()
        ),
        resume_from=resume_from,
        tombstones=tombstones,
    )
    return connector.collect(request)  # type: ignore[attr-defined]


__all__ = [
    "ConnectorFactory",
    "ConnectorRegistry",
    "builtin_connector_registry",
    "collect_source",
]
