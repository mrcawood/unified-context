"""Markdown/frontmatter knowledge-base connector."""

from __future__ import annotations

from datetime import date, datetime
import fnmatch
import json
import os
from pathlib import Path
from typing import Iterable

import yaml

from ..errors import CoreError, ErrorCode
from ..screening import resolve_screening_settings
from ..models import (
    Completeness,
    ConnectorDescriptor,
    ResolvedRevision,
    RunCounters,
    SourceState,
)
from .base import (
    DELTA,
    FULL_SNAPSHOT,
    CollectRequest,
    ConnectorBatch,
    fingerprint_json,
    network_guard,
    normalize_document,
    option_tuple,
)
from .git import GitPinnedTree

CONNECTOR_VERSION = "1.0.0"


def _not_requested():
    from ..models import PruneOutcome

    return PruneOutcome("NOT_REQUESTED")


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _local_markdown_files(
    root: Path,
    *,
    recursive: bool,
    include_globs: tuple[str, ...],
    exclude_globs: tuple[str, ...],
    max_depth: int,
    max_documents: int,
    cancellation: object,
) -> tuple[tuple[str, Path], ...]:
    found: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        cancellation.check()  # type: ignore[attr-defined]
        current = Path(dirpath)
        relative_dir = current.relative_to(root)
        depth = len(relative_dir.parts)
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in {".git", ".venv", "node_modules", "__pycache__"}
            and not name.startswith(".")
        )
        if not recursive or depth >= max_depth:
            dirnames[:] = []
        for filename in sorted(filenames):
            cancellation.check()  # type: ignore[attr-defined]
            if not filename.endswith(".md"):
                continue
            candidate = current / filename
            relative = (relative_dir / filename).as_posix()
            if include_globs and not any(
                fnmatch.fnmatch(relative, pattern) for pattern in include_globs
            ):
                continue
            if exclude_globs and any(
                fnmatch.fnmatch(relative, pattern) for pattern in exclude_globs
            ):
                continue
            resolved = candidate.resolve(strict=True)
            if not _within(resolved, root):
                raise CoreError(
                    ErrorCode.POLICY_VIOLATION,
                    "indexed file escapes the configured source root",
                    field_name="root",
                    reason="SOURCE_CONTAINMENT",
                )
            if not resolved.is_file():
                continue
            found.append((relative, resolved))
            if len(found) > max_documents:
                raise CoreError(
                    ErrorCode.POLICY_VIOLATION,
                    "source exceeds its document limit",
                    field_name="limits.max_documents_per_source",
                    reason="DOCUMENT_LIMIT",
                )
    return tuple(sorted(found, key=lambda item: item[0]))


def _scalar_metadata(value: object) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def parse_markdown(
    raw: bytes,
    *,
    fallback_title: str,
    max_frontmatter_bytes: int,
) -> tuple[str, str, dict[str, str]]:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "Markdown source is not valid UTF-8",
            field_name="body",
            reason="SOURCE_ENCODING",
        ) from exc
    metadata: dict[str, str] = {}
    body = text
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            front = parts[1]
            if len(front.encode("utf-8")) > max_frontmatter_bytes:
                raise CoreError(
                    ErrorCode.POLICY_VIOLATION,
                    "frontmatter exceeds its size limit",
                    field_name="frontmatter",
                    reason="FRONTMATTER_TOO_LARGE",
                )
            try:
                loaded = yaml.safe_load(front) or {}
            except yaml.YAMLError:
                loaded = {}
            if isinstance(loaded, dict):
                for key, value in loaded.items():
                    metadata[str(key)] = _scalar_metadata(value)
                body = parts[2].lstrip()
    title = metadata.get("title") or next(
        (
            line.lstrip("# ").strip()
            for line in body.splitlines()
            if line.startswith("#")
        ),
        fallback_title,
    )
    return title, body, metadata


def _valid_timestamp(value: str) -> str | None:
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        # Frontmatter dates such as ``updated: 2026-12-26`` parse as a
        # timezone-naive date. Normalize date-only values to UTC midnight so
        # artifact time metadata is not silently dropped; naive datetimes
        # with a time component remain invalid.
        if len(text) == 10:
            try:
                parsed_date = date.fromisoformat(text)
            except ValueError:
                return None
            return f"{parsed_date.isoformat()}T00:00:00+00:00"
        return None
    return text


class MarkdownKBConnector:
    def __init__(self, connector_id: str = "builtin.markdown-kb") -> None:
        self.connector_id = connector_id

    def describe(self) -> ConnectorDescriptor:
        return ConnectorDescriptor(
            id=self.connector_id,
            version=CONNECTOR_VERSION,
            source_kinds=("kb",),
            document_schema_versions=("1.0.0",),
            turn_schema_versions=(),
            capabilities=frozenset(
                {
                    "full_snapshot",
                    "delta",
                    "revision_pin",
                    "frontmatter",
                    "per_field_redaction",
                }
            ),
            network_access=False,
            mutates_sources=False,
        )

    def collect(self, request: CollectRequest) -> ConnectorBatch:
        descriptor = self.describe()
        with network_guard(descriptor.network_access) as guard:
            source = request.source
            started_at = request.clock.now().isoformat()
            options = dict(source.options)
            screening = resolve_screening_settings(options, field_name="source.options")
            source_kind_option = str(options.get("source_kind", "kb"))
            if source_kind_option != "kb":
                from ..identity import validate_source_kind

                validate_source_kind(
                    source_kind_option,
                    field_name="sources.options.source_kind",
                )
            recursive = bool(options.get("recursive", True))
            include_globs = option_tuple(options.get("include_globs", ()))
            exclude_globs = option_tuple(options.get("exclude_globs", ()))
            max_depth = int(options.get("max_depth", 32))
            max_documents = int(
                getattr(request.limits, "max_documents_per_source", 100_000)
            )
            max_file_bytes = int(
                getattr(request.limits, "max_file_bytes", 10 * 1024 * 1024)
            )
            max_frontmatter_bytes = int(
                getattr(request.limits, "max_frontmatter_bytes", 64 * 1024)
            )
            root = Path(source.root).resolve(strict=True)
            pinned: GitPinnedTree | None = None
            resolved_revision: ResolvedRevision | None = None
            dirty: bool | None = None
            if source.revision_pin is not None:
                if source.revision_pin.vcs != "git":
                    raise CoreError(
                        ErrorCode.POLICY_VIOLATION,
                        "revision pin VCS is unsupported",
                        field_name="revision_pin.vcs",
                        reason="REVISION_PIN_INVALID",
                    )
                pinned = GitPinnedTree.from_directory(
                    root, source.revision_pin.commit
                )
                dirty = pinned.worktree_dirty()
                resolved_revision = ResolvedRevision(
                    vcs="git",
                    commit=source.revision_pin.commit,
                    dirty=dirty,
                    observed_at=started_at,
                )
                selected: list[str] = []
                for name in pinned.relative_files():
                    if not (
                        name.endswith(".md")
                        and (
                            not include_globs
                            or any(
                                fnmatch.fnmatch(name, pattern)
                                for pattern in include_globs
                            )
                        )
                        and not any(
                            fnmatch.fnmatch(name, pattern)
                            for pattern in exclude_globs
                        )
                        and (recursive or "/" not in name)
                        and name.count("/") <= max_depth
                    ):
                        continue
                    selected.append(name)
                    if len(selected) > max_documents:
                        raise CoreError(
                            ErrorCode.POLICY_VIOLATION,
                            "source exceeds its document limit",
                            source_instance=source.id,
                            field_name="limits.max_documents_per_source",
                            reason="DOCUMENT_LIMIT",
                        )
                relative_files = tuple(selected)
            else:
                local = _local_markdown_files(
                    root,
                    recursive=recursive,
                    include_globs=include_globs,
                    exclude_globs=exclude_globs,
                    max_depth=max_depth,
                    max_documents=max_documents,
                    cancellation=request.cancellation,
                )
                relative_files = tuple(name for name, _ in local)
            if len(relative_files) > max_documents:
                raise CoreError(
                    ErrorCode.POLICY_VIOLATION,
                    "source exceeds its document limit",
                    source_instance=source.id,
                    field_name="limits.max_documents_per_source",
                    reason="DOCUMENT_LIMIT",
                )
            documents = []
            errors: list[str] = []
            scanned = 0
            screening_excluded = 0
            for relative in relative_files:
                request.cancellation.check()
                scanned += 1
                if pinned is not None:
                    raw = pinned.read_bytes(relative, max_bytes=max_file_bytes)
                else:
                    path = (root / relative).resolve(strict=True)
                    if not _within(path, root):
                        raise CoreError(
                            ErrorCode.POLICY_VIOLATION,
                            "indexed file escapes the configured source root",
                            source_instance=source.id,
                            field_name="root",
                            reason="SOURCE_CONTAINMENT",
                        )
                    if path.stat().st_size > max_file_bytes:
                        raise CoreError(
                            ErrorCode.POLICY_VIOLATION,
                            "indexed file exceeds its size limit",
                            source_instance=source.id,
                            field_name="limits.max_file_bytes",
                            reason="FILE_TOO_LARGE",
                        )
                    with path.open("rb") as handle:
                        raw = handle.read(max_file_bytes + 1)
                    if len(raw) > max_file_bytes:
                        raise CoreError(
                            ErrorCode.POLICY_VIOLATION,
                            "indexed file exceeds its size limit",
                            source_instance=source.id,
                            field_name="limits.max_file_bytes",
                            reason="FILE_TOO_LARGE",
                        )
                title, body, metadata = parse_markdown(
                    raw,
                    fallback_title=Path(relative).stem,
                    max_frontmatter_bytes=max_frontmatter_bytes,
                )
                # Redact metadata before choosing the summary-first ordering.
                from ..policy.base import RedactionContext

                redacted_meta_result = request.policy.redact(
                    metadata,
                    RedactionContext(
                        silo=request.silo,
                        source_instance=source.id,
                        source_kind=source_kind_option,
                        field_path="metadata",
                        screening_preset=screening.preset,
                        permissive_acknowledged=screening.permissive_acknowledged,
                    ),
                )
                if bool(getattr(redacted_meta_result, "excluded", False)):
                    screening_excluded += 1
                    continue
                redacted_metadata = {
                    str(key): str(value)
                    for key, value in redacted_meta_result.record.items()
                }
                summary_key = next(
                    (
                        key
                        for key in ("description", "summary")
                        if redacted_metadata.get(key)
                    ),
                    None,
                )
                meta_items = list(redacted_metadata.items())
                if summary_key and bool(options.get("summary_first", True)):
                    preferred = [
                        (key, redacted_metadata[key])
                        for key in ("title", summary_key)
                        if key in redacted_metadata
                    ]
                    preferred.extend(
                        (key, value)
                        for key, value in meta_items
                        if key not in {"title", summary_key}
                    )
                    meta_items = preferred
                searchable = (
                    "\n".join(f"{key}: {value}" for key, value in meta_items)
                    + "\n"
                    + body
                )
                temporal = (
                    redacted_metadata.get("temporal_policy")
                    or redacted_metadata.get("temporal")
                    or "living"
                )
                status = redacted_metadata.get("status", "active")
                updated_raw = (
                    redacted_metadata.get("updated")
                    or redacted_metadata.get("created")
                    or ""
                )
                updated_at = _valid_timestamp(updated_raw)
                identifiers = request.policy.extract_identifiers(
                    f"{title}\n{searchable}"
                )
                display_path = (
                    str(root / relative)
                    if bool(options.get("absolute_display_paths", False))
                    else relative
                )
                document = normalize_document(
                    request.policy,
                    request.secrets,
                    silo=request.silo,
                    source_kind=source_kind_option,
                    source_instance=source.id,
                    native_id=relative,
                    title=title,
                    body=searchable,
                    temporal=temporal,
                    status=status,
                    updated_at=updated_at,
                    observed_at=started_at,
                    identifiers=identifiers,
                    display_path=display_path,
                    legacy_aliases=(relative,),
                    metadata=redacted_metadata,
                    screening_preset=screening.preset,
                    screening_permissive_acknowledged=screening.permissive_acknowledged,
                )
                if document is not None:
                    documents.append(document)
                else:
                    screening_excluded += 1
            completed_at = request.clock.now().isoformat()
            policy_fingerprint = request.policy.describe().fingerprint
            counters = RunCounters(
                scanned=scanned,
                indexed=len(documents),
                skipped=scanned - len(documents),
            )
            completeness = Completeness(complete=True, coverage="full")
            state = SourceState(
                source_instance=source.id,
                connector=descriptor.id,
                connector_version=descriptor.version,
                status="OK",
                started_at=started_at,
                completed_at=completed_at,
                watermark=None,
                checkpoint_fingerprint=fingerprint_json(
                    {
                        "source": source.id,
                        "connector": descriptor.id,
                        "connector_version": descriptor.version,
                        "policy": policy_fingerprint,
                        "root": str(root),
                        "options": options,
                        "revision": (
                            source.revision_pin.commit
                            if source.revision_pin is not None
                            else None
                        ),
                    }
                ),
                record_count=len(documents),
                error_codes=tuple(errors),
                refresh_owner=None,
                expected_refresh_seconds=source.expected_refresh_seconds,
                freshness_deadline=None,
                policy_fingerprint=policy_fingerprint,
                resolved_revision=resolved_revision,
                dirty=dirty,
                completeness=completeness,
                counters=counters,
                prune_outcome=_not_requested(),
            )
            return ConnectorBatch(
                documents=tuple(documents),
                turns=(),
                state=state,
                warnings=(),
                stats={
                    "files_scanned": scanned,
                    "documents": len(documents),
                    "errors": len(errors),
                    "network_attempts": guard.attempts,
                    "required": 1 if source.required else 0,
                    "screening_preset": screening.preset,
                    "screening_excluded": screening_excluded,
                },
                completeness=completeness,
                counters=counters,
                prune=_not_requested(),
                mode=str(options.get("mode", FULL_SNAPSHOT)),
                resolved_revision=resolved_revision,
            )


__all__ = ["CONNECTOR_VERSION", "MarkdownKBConnector", "parse_markdown"]