"""Explicit first-party adapter contract for Unified Context (UC-R3).

An adapter is a read-only connector that lives in this repository and this
Python distribution.  Adapters are registered explicitly by
``unified_context_adapters.registry``; no entry point, module, or plugin
auto-discovery is performed.

This module owns only the shared contract and safe file helpers.  Format
normalization, screening, provenance, and typed fail-closed diagnostics stay
with each adapter.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path
import stat
import unicodedata
from typing import ClassVar

from unified_context_core.connectors.base import (
    CollectRequest,
    ConnectorBatch,
    network_guard,
)
from unified_context_core.errors import CoreError, ErrorCode
from unified_context_core.models import ConnectorDescriptor

ADAPTER_ID_PREFIX = "firstparty."
ADAPTER_VERSION = "1.0.0"
DESCRIPTOR_CONTRACT_REASON = "ADAPTER_CONTRACT_VIOLATION"


def adapter_error(
    message: str,
    *,
    reason: str,
    field_name: str | None = None,
    source_instance: str | None = None,
    code: ErrorCode = ErrorCode.POLICY_VIOLATION,
) -> CoreError:
    """Build a content-safe adapter error with fixed message text."""

    return CoreError(
        code,
        message,
        field_name=field_name,
        reason=reason,
        source_instance=source_instance,
    )


def validate_adapter_descriptor(descriptor: ConnectorDescriptor) -> ConnectorDescriptor:
    """Enforce the read-only first-party descriptor contract.

    First-party adapters never declare network access or source mutation, and
    their IDs live under the ``firstparty.`` prefix so builtin kind-based
    resolution is never made ambiguous.
    """

    if not isinstance(descriptor, ConnectorDescriptor):
        raise adapter_error(
            "first-party adapter descriptor is invalid",
            reason=DESCRIPTOR_CONTRACT_REASON,
            field_name="connector",
        )
    if not descriptor.id.startswith(ADAPTER_ID_PREFIX):
        raise adapter_error(
            "first-party adapter id must use the firstparty. prefix",
            reason=DESCRIPTOR_CONTRACT_REASON,
            field_name="connector.id",
        )
    if descriptor.network_access:
        raise adapter_error(
            "first-party adapter must declare network_access=false",
            reason=DESCRIPTOR_CONTRACT_REASON,
            field_name="connector.network_access",
        )
    if descriptor.mutates_sources:
        raise adapter_error(
            "first-party adapter must declare mutates_sources=false",
            reason=DESCRIPTOR_CONTRACT_REASON,
            field_name="connector.mutates_sources",
        )
    return descriptor


class FirstPartyAdapter:
    """Small reusable base for explicit read-only first-party adapters.

    Subclasses declare their descriptor metadata as class attributes and
    implement ``_collect``.  ``collect`` always re-validates the descriptor
    and runs the shared network guard so a false declaration fails closed.
    """

    connector_id: ClassVar[str] = ""
    version: ClassVar[str] = ADAPTER_VERSION
    source_kinds: ClassVar[tuple[str, ...]] = ()
    document_schema_versions: ClassVar[tuple[str, ...]] = ()
    turn_schema_versions: ClassVar[tuple[str, ...]] = ()
    capabilities: ClassVar[frozenset[str]] = frozenset()

    def __init__(self, connector_id: str | None = None) -> None:
        resolved = connector_id if connector_id is not None else type(self).connector_id
        if not isinstance(resolved, str) or not resolved.startswith(ADAPTER_ID_PREFIX):
            raise ValueError("first-party adapter requires a firstparty. connector id")
        self.connector_id = resolved

    def describe(self) -> ConnectorDescriptor:
        return validate_adapter_descriptor(
            ConnectorDescriptor(
                id=self.connector_id,
                version=self.version,
                source_kinds=tuple(self.source_kinds),
                document_schema_versions=tuple(self.document_schema_versions),
                turn_schema_versions=tuple(self.turn_schema_versions),
                capabilities=frozenset(self.capabilities),
                network_access=False,
                mutates_sources=False,
            )
        )

    def collect(self, request: CollectRequest) -> ConnectorBatch:
        descriptor = validate_adapter_descriptor(self.describe())
        with network_guard(descriptor.network_access) as guard:
            return self._collect(request, guard=guard)

    def _collect(self, request: CollectRequest, *, guard: object) -> ConnectorBatch:
        raise NotImplementedError


def within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def safe_name(
    value: object,
    *,
    field_name: str,
    reason: str,
    max_chars: int = 512,
    source_instance: str | None = None,
) -> str:
    """Validate a filesystem-derived identifier without leaking its value."""

    if not isinstance(value, str) or not value or len(value) > max_chars:
        raise adapter_error(
            "source identifier value is invalid",
            reason=reason,
            field_name=field_name,
            source_instance=source_instance,
        )
    if unicodedata.normalize("NFC", value) != value:
        raise adapter_error(
            "source identifier is not Unicode NFC",
            reason=reason,
            field_name=field_name,
            source_instance=source_instance,
        )
    for character in value:
        if unicodedata.category(character) in {"Cc", "Cs"}:
            raise adapter_error(
                "source identifier contains a control character",
                reason=reason,
                field_name=field_name,
                source_instance=source_instance,
            )
    return value


def read_contained_bytes(
    path: Path,
    *,
    root: Path,
    max_bytes: int,
    field_name: str,
    source_instance: str,
) -> bytes:
    """Read a bounded regular file without following symlink components.

    Every path component below ``root`` is opened relative to its parent
    directory descriptor with ``O_NOFOLLOW`` so a parent-directory symlink
    swap between scan and read cannot escape containment.  The file must be a
    regular non-symlink file beneath ``root`` and reads are capped at
    ``max_bytes``.
    """

    try:
        relative = path.relative_to(root)
    except ValueError:
        raise adapter_error(
            "adapter source file escapes the configured source root",
            reason="SOURCE_CONTAINMENT",
            field_name=field_name,
            source_instance=source_instance,
        ) from None
    parts = relative.parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise adapter_error(
            "adapter source file escapes the configured source root",
            reason="SOURCE_CONTAINMENT",
            field_name=field_name,
            source_instance=source_instance,
        )
    o_directory = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_nonblock = getattr(os, "O_NONBLOCK", 0)
    try:
        dir_fd = os.open(root, os.O_RDONLY | o_directory)
    except FileNotFoundError:
        raise adapter_error(
            "adapter source file is missing",
            reason="SOURCE_UNAVAILABLE",
            field_name=field_name,
            source_instance=source_instance,
            code=ErrorCode.SOURCE_UNAVAILABLE,
        ) from None
    except OSError:
        raise adapter_error(
            "adapter source file is unreadable",
            reason="SOURCE_UNAVAILABLE",
            field_name=field_name,
            source_instance=source_instance,
            code=ErrorCode.SOURCE_UNAVAILABLE,
        ) from None
    try:
        for part in parts[:-1]:
            try:
                next_fd = os.open(
                    part,
                    os.O_RDONLY | o_directory | o_nofollow,
                    dir_fd=dir_fd,
                )
            except FileNotFoundError:
                raise adapter_error(
                    "adapter source file is missing",
                    reason="SOURCE_UNAVAILABLE",
                    field_name=field_name,
                    source_instance=source_instance,
                    code=ErrorCode.SOURCE_UNAVAILABLE,
                ) from None
            except OSError as exc:
                if exc.errno in {errno.ELOOP, errno.ENOTDIR, errno.EMLINK}:
                    raise adapter_error(
                        "adapter source path contains a symlink",
                        reason="SOURCE_CONTAINMENT",
                        field_name=field_name,
                        source_instance=source_instance,
                    ) from None
                raise adapter_error(
                    "adapter source file is unreadable",
                    reason="SOURCE_UNAVAILABLE",
                    field_name=field_name,
                    source_instance=source_instance,
                    code=ErrorCode.SOURCE_UNAVAILABLE,
                ) from None
            os.close(dir_fd)
            dir_fd = next_fd
        try:
            file_fd = os.open(
                parts[-1],
                os.O_RDONLY | o_nofollow | o_nonblock,
                dir_fd=dir_fd,
            )
        except FileNotFoundError:
            raise adapter_error(
                "adapter source file is missing",
                reason="SOURCE_UNAVAILABLE",
                field_name=field_name,
                source_instance=source_instance,
                code=ErrorCode.SOURCE_UNAVAILABLE,
            ) from None
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.EMLINK, errno.EISDIR}:
                raise adapter_error(
                    "adapter source file must not be a symlink",
                    reason="SOURCE_CONTAINMENT",
                    field_name=field_name,
                    source_instance=source_instance,
                ) from None
            raise adapter_error(
                "adapter source file is unreadable",
                reason="SOURCE_UNAVAILABLE",
                field_name=field_name,
                source_instance=source_instance,
                code=ErrorCode.SOURCE_UNAVAILABLE,
            ) from None
        try:
            try:
                info = os.fstat(file_fd)
            except OSError:
                raise adapter_error(
                    "adapter source file is unreadable",
                    reason="SOURCE_UNAVAILABLE",
                    field_name=field_name,
                    source_instance=source_instance,
                    code=ErrorCode.SOURCE_UNAVAILABLE,
                ) from None
            if not stat.S_ISREG(info.st_mode):
                raise adapter_error(
                    "adapter source file must be a regular file",
                    reason="SOURCE_CONTAINMENT",
                    field_name=field_name,
                    source_instance=source_instance,
                )
            if info.st_size > max_bytes:
                raise adapter_error(
                    "adapter source file exceeds its size limit",
                    reason="FILE_TOO_LARGE",
                    field_name=field_name,
                    source_instance=source_instance,
                )
            chunks: list[bytes] = []
            remaining = max_bytes + 1
            try:
                while remaining > 0:
                    chunk = os.read(file_fd, min(65536, remaining))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
            except OSError:
                raise adapter_error(
                    "adapter source file is unreadable",
                    reason="SOURCE_UNAVAILABLE",
                    field_name=field_name,
                    source_instance=source_instance,
                    code=ErrorCode.SOURCE_UNAVAILABLE,
                ) from None
            data = b"".join(chunks)
        finally:
            os.close(file_fd)
    finally:
        os.close(dir_fd)
    if len(data) > max_bytes:
        raise adapter_error(
            "adapter source file exceeds its size limit",
            reason="FILE_TOO_LARGE",
            field_name=field_name,
            source_instance=source_instance,
        )
    return data


__all__ = [
    "ADAPTER_ID_PREFIX",
    "ADAPTER_VERSION",
    "FirstPartyAdapter",
    "adapter_error",
    "read_contained_bytes",
    "safe_name",
    "validate_adapter_descriptor",
    "within",
]
