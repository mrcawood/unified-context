"""Workstream manifest/notes connector."""

from __future__ import annotations

import fnmatch
import json
import os
from pathlib import Path
from typing import Mapping

from ..errors import CoreError, ErrorCode
from ..screening import ScreeningSettings, resolve_screening_settings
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
_DEFAULT_FIELDS = {
    "workstream_id": "workstream_id",
    "jira_key": "jira_key",
    "title": "title",
    "status": "status",
    "git_branches": "git_branches",
}


def _not_requested():
    from ..models import PruneOutcome

    return PruneOutcome("NOT_REQUESTED")


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _read_bounded(
    path: Path,
    *,
    max_bytes: int,
    source_instance: str,
) -> bytes:
    if path.stat().st_size > max_bytes:
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "workstream file exceeds its size limit",
            source_instance=source_instance,
            field_name="limits.max_file_bytes",
            reason="FILE_TOO_LARGE",
        )
    with path.open("rb") as handle:
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "workstream file exceeds its size limit",
            source_instance=source_instance,
            field_name="limits.max_file_bytes",
            reason="FILE_TOO_LARGE",
        )
    return data


class WorkstreamConnector:
    def __init__(self, connector_id: str = "builtin.workstream") -> None:
        self.connector_id = connector_id

    def describe(self) -> ConnectorDescriptor:
        return ConnectorDescriptor(
            id=self.connector_id,
            version=CONNECTOR_VERSION,
            source_kinds=("workstream",),
            document_schema_versions=("1.0.0",),
            turn_schema_versions=(),
            capabilities=frozenset(
                {
                    "full_snapshot",
                    "delta",
                    "revision_pin",
                    "manifest_mapping",
                    "containment_safe_notes",
                }
            ),
            network_access=False,
            mutates_sources=False,
        )

    def _manifest_fields(
        self, manifest: Mapping[str, object], field_map: Mapping[str, str]
    ) -> dict[str, object]:
        return {
            canonical: manifest.get(source_key, "")
            for canonical, source_key in field_map.items()
        }

    def _collect_one(
        self,
        *,
        request: CollectRequest,
        native_id: str,
        manifest: Mapping[str, object],
        notes: str,
        display_path: str,
        observed_at: str,
        field_map: Mapping[str, str],
        screening: ScreeningSettings | None = None,
    ) -> object | None:
        effective_screening = screening or ScreeningSettings()
        fields = self._manifest_fields(manifest, field_map)
        workstream_id = str(fields.get("workstream_id") or native_id)
        title = str(fields.get("title") or workstream_id)
        status = str(fields.get("status") or "active")
        jira_key = str(fields.get("jira_key") or "")
        git_branches = fields.get("git_branches") or []
        if not isinstance(git_branches, (list, tuple)):
            git_branches = [str(git_branches)]
        metadata: dict[str, object] = {
            "workstream_id": workstream_id,
            "jira_key": jira_key,
            "title": title,
            "status": status,
            "git_branches": [str(value) for value in git_branches],
        }
        if "manifest_version" in manifest:
            metadata["manifest_version"] = str(manifest["manifest_version"])
        if "schema_version" in manifest:
            metadata["manifest_schema_version"] = str(manifest["schema_version"])
        metadata_text = "\n".join(
            f"{key}: {value}" for key, value in metadata.items()
        )
        searchable = metadata_text + "\n" + notes
        identifiers = list(request.policy.extract_identifiers(searchable))
        if jira_key:
            identifiers.append(
                _identifier(jira_key, "jira_key")
            )
        if workstream_id:
            identifiers.append(
                _identifier(workstream_id, "workstream_id")
            )
        return normalize_document(
            request.policy,
            request.secrets,
            silo=request.silo,
            source_kind="workstream",
            source_instance=request.source.id,
            native_id=workstream_id,
            title=title,
            body=searchable,
            temporal="living",
            status=status,
            updated_at=None,
            observed_at=observed_at,
            identifiers=tuple(identifiers),
            display_path=display_path,
            legacy_aliases=(workstream_id,),
            metadata=metadata,
            screening_preset=effective_screening.preset,
            screening_permissive_acknowledged=(
                effective_screening.permissive_acknowledged
            ),
        )

    def collect(self, request: CollectRequest) -> ConnectorBatch:
        descriptor = self.describe()
        with network_guard(descriptor.network_access) as guard:
            source = request.source
            started_at = request.clock.now().isoformat()
            options = dict(source.options)
            screening = resolve_screening_settings(options, field_name="source.options")
            root = Path(source.root).resolve(strict=True)
            manifest_name = str(options.get("manifest_name", "workstream.json"))
            notes_globs = option_tuple(options.get("notes_globs", ("notes.md",)))
            recursive = bool(options.get("recursive", True))
            field_map = dict(_DEFAULT_FIELDS)
            configured_map = options.get("field_map", {})
            if isinstance(configured_map, Mapping):
                field_map.update(
                    {str(key): str(value) for key, value in configured_map.items()}
                )
            max_documents = int(
                getattr(request.limits, "max_documents_per_source", 100_000)
            )
            max_file_bytes = int(
                getattr(request.limits, "max_file_bytes", 10 * 1024 * 1024)
            )

            documents = []
            errors: list[str] = []
            scanned = 0
            screening_excluded = 0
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
                tree = GitPinnedTree.from_directory(
                    root, source.revision_pin.commit
                )
                dirty = tree.worktree_dirty()
                resolved_revision = ResolvedRevision(
                    vcs="git",
                    commit=source.revision_pin.commit,
                    dirty=dirty,
                    observed_at=started_at,
                )
                files = tree.relative_files()
                workstream_dirs = _pinned_workstream_dirs(
                    files,
                    manifest_name=manifest_name,
                    notes_globs=notes_globs,
                    max_documents=max_documents,
                    cancellation=request.cancellation,
                )
                for relative_dir in workstream_dirs:
                    request.cancellation.check()
                    if len(documents) >= max_documents:
                        raise CoreError(
                            ErrorCode.POLICY_VIOLATION,
                            "source exceeds its document limit",
                            source_instance=source.id,
                            field_name="limits.max_documents_per_source",
                            reason="DOCUMENT_LIMIT",
                        )
                    scanned += 1
                    manifest: dict[str, object] = {}
                    manifest_path = (
                        f"{relative_dir}/{manifest_name}"
                        if relative_dir
                        else manifest_name
                    )
                    if manifest_path in files:
                        raw = tree.read_bytes(
                            manifest_path, max_bytes=max_file_bytes
                        )
                        manifest = _parse_manifest(raw)
                    notes_parts: list[str] = []
                    for name in files:
                        request.cancellation.check()
                        if not _notes_match(
                            name,
                            relative_dir,
                            notes_globs=notes_globs,
                            recursive=recursive,
                        ):
                            continue
                        notes_parts.append(
                            tree.read_bytes(
                                name, max_bytes=max_file_bytes
                            ).decode("utf-8", errors="replace")
                        )
                    native_id = relative_dir or root.name
                    document = self._collect_one(
                        request=request,
                        native_id=native_id,
                        manifest=manifest,
                        notes="\n".join(notes_parts),
                        display_path=relative_dir or ".",
                        observed_at=started_at,
                        field_map=field_map,
                        screening=screening,
                    )
                    if document is not None:
                        documents.append(document)
                    else:
                        screening_excluded += 1
            else:
                workstream_dirs = _local_workstream_dirs(
                    root,
                    manifest_name=manifest_name,
                    notes_globs=notes_globs,
                    max_documents=max_documents,
                    cancellation=request.cancellation,
                )
                for directory in workstream_dirs:
                    request.cancellation.check()
                    if len(documents) >= max_documents:
                        raise CoreError(
                            ErrorCode.POLICY_VIOLATION,
                            "source exceeds its document limit",
                            source_instance=source.id,
                            field_name="limits.max_documents_per_source",
                            reason="DOCUMENT_LIMIT",
                        )
                    scanned += 1
                    manifest: dict[str, object] = {}
                    manifest_path = directory / manifest_name
                    if manifest_path.is_file():
                        resolved_manifest = manifest_path.resolve(strict=True)
                        if not _within(resolved_manifest, root):
                            raise CoreError(
                                ErrorCode.POLICY_VIOLATION,
                                "workstream manifest escapes the source root",
                                source_instance=source.id,
                                field_name="root",
                                reason="SOURCE_CONTAINMENT",
                            )
                        manifest = _parse_manifest(
                            _read_bounded(
                                resolved_manifest,
                                max_bytes=max_file_bytes,
                                source_instance=source.id,
                            )
                        )
                    notes_parts = []
                    for notes_path in _local_notes(
                        directory,
                        notes_globs=notes_globs,
                        recursive=recursive,
                        root=root,
                        cancellation=request.cancellation,
                    ):
                        request.cancellation.check()
                        notes_parts.append(
                            _read_bounded(
                                notes_path,
                                max_bytes=max_file_bytes,
                                source_instance=source.id,
                            ).decode("utf-8", errors="replace")
                        )
                    relative_dir = (
                        directory.relative_to(root).as_posix()
                        if directory != root
                        else ""
                    )
                    native_id = relative_dir or root.name
                    document = self._collect_one(
                        request=request,
                        native_id=native_id,
                        manifest=manifest,
                        notes="\n".join(notes_parts),
                        display_path=relative_dir or ".",
                        observed_at=started_at,
                        field_map=field_map,
                        screening=screening,
                    )
                    if document is not None:
                        documents.append(document)
                    else:
                        screening_excluded += 1
            if len(documents) > max_documents:
                raise CoreError(
                    ErrorCode.POLICY_VIOLATION,
                    "source exceeds its document limit",
                    source_instance=source.id,
                    field_name="limits.max_documents_per_source",
                    reason="DOCUMENT_LIMIT",
                )
            completed_at = request.clock.now().isoformat()
            policy_fingerprint = request.policy.describe().fingerprint
            counters = RunCounters(
                scanned=scanned,
                indexed=len(documents),
                skipped=max(0, scanned - len(documents)),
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
                    "workstreams_scanned": scanned,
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


def _identifier(value: str, kind: str):
    from ..models import Identifier

    return Identifier(value=value, kind=kind)


def _parse_manifest(raw: bytes) -> dict[str, object]:
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return dict(value) if isinstance(value, dict) else {}


def _local_workstream_dirs(
    root: Path,
    *,
    manifest_name: str,
    notes_globs: tuple[str, ...],
    max_documents: int,
    cancellation: object,
) -> tuple[Path, ...]:
    result: list[Path] = []

    def add(path: Path) -> None:
        result.append(path)
        if len(result) > max_documents:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "source exceeds its document limit",
                field_name="limits.max_documents_per_source",
                reason="DOCUMENT_LIMIT",
            )

    if (root / manifest_name).is_file() or _has_notes(
        root, notes_globs, cancellation=cancellation
    ):
        add(root)
    for child in sorted(root.iterdir(), key=lambda path: path.name):
        cancellation.check()  # type: ignore[attr-defined]
        if not child.is_dir():
            continue
        if (child / manifest_name).is_file() or _has_notes(
            child, notes_globs, cancellation=cancellation
        ):
            add(child)
    return tuple(result)


def _has_notes(
    directory: Path,
    patterns: tuple[str, ...],
    *,
    cancellation: object,
) -> bool:
    for pattern in patterns:
        for path in directory.glob(pattern):
            cancellation.check()  # type: ignore[attr-defined]
            if path.is_file():
                return True
    return False


def _local_notes(
    directory: Path,
    *,
    notes_globs: tuple[str, ...],
    recursive: bool,
    root: Path,
    cancellation: object,
) -> tuple[Path, ...]:
    found: list[Path] = []
    for pattern in notes_globs:
        iterator = directory.rglob(pattern) if recursive else directory.glob(pattern)
        for path in iterator:
            cancellation.check()  # type: ignore[attr-defined]
            if not path.is_file():
                continue
            resolved = path.resolve(strict=True)
            if not _within(resolved, root):
                raise CoreError(
                    ErrorCode.POLICY_VIOLATION,
                    "workstream notes escape the source root",
                    field_name="root",
                    reason="SOURCE_CONTAINMENT",
                )
            found.append(resolved)
    return tuple(sorted(set(found), key=lambda path: path.as_posix()))


def _pinned_workstream_dirs(
    files: tuple[str, ...],
    *,
    manifest_name: str,
    notes_globs: tuple[str, ...],
    max_documents: int,
    cancellation: object,
) -> tuple[str, ...]:
    dirs: set[str] = set()

    def add(value: str) -> None:
        dirs.add(value)
        if len(dirs) > max_documents:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "source exceeds its document limit",
                field_name="limits.max_documents_per_source",
                reason="DOCUMENT_LIMIT",
            )

    root_is_workstream = manifest_name in files or any(
        "/" not in name and fnmatch.fnmatch(name, pattern)
        for name in files
        for pattern in notes_globs
    )
    if root_is_workstream:
        add("")
    for name in files:
        cancellation.check()  # type: ignore[attr-defined]
        if "/" not in name:
            continue
        top = name.split("/", 1)[0]
        remainder = name.split("/", 1)[1]
        if remainder == manifest_name or any(
            fnmatch.fnmatch(remainder, pattern) for pattern in notes_globs
        ):
            add(top)
    return tuple(sorted(dirs))


def _notes_match(
    name: str,
    relative_dir: str,
    *,
    notes_globs: tuple[str, ...],
    recursive: bool,
) -> bool:
    if relative_dir:
        if not name.startswith(relative_dir + "/"):
            return False
        remainder = name[len(relative_dir) + 1 :]
    else:
        remainder = name
    if not recursive and "/" in remainder:
        return False
    return any(fnmatch.fnmatch(remainder, pattern) for pattern in notes_globs)


__all__ = ["CONNECTOR_VERSION", "WorkstreamConnector"]