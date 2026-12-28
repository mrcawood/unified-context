"""Git connector and pinned-tree reader.

Unpinned collection is local-only (``git log --all``).  A ``kind=git`` pin
reads exactly one commit; directory pins read the configured subdirectory
from the pinned commit tree, never the working tree.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import selectors
import subprocess
import time
from typing import Iterable, Sequence

from ..config import GIT_PIN_CONFLICT_OPTIONS
from ..errors import CoreError, ErrorCode
from ..screening import ScreeningSettings, resolve_screening_settings
from ..models import (
    Completeness,
    ConnectorDescriptor,
    Document,
    ResolvedRevision,
    RunCounters,
    SourceState,
)
from .base import (
    DELTA,
    FULL_SNAPSHOT,
    CollectRequest,
    ConnectorBatch,
    apply_collection_dedupe,
    fingerprint_json,
    network_guard,
    normalize_document,
    option_tuple,
)

CONNECTOR_VERSION = "1.0.0"
_GIT_TIMEOUT_SECONDS = 10
_MAX_GIT_OUTPUT_BYTES = 8 * 1024 * 1024


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_OPTIONAL_LOCKS": "0",
            "LC_ALL": "C",
        }
    )
    return env


def _run_git(
    repo: Path,
    args: Sequence[str],
    *,
    binary: bool = False,
    max_bytes: int = _MAX_GIT_OUTPUT_BYTES,
) -> bytes | str:
    """Run local Git with bounded stdout/stderr capture and a hard timeout.

    ``subprocess.run(capture_output=True)`` reads an unbounded stream before
    callers can enforce their limits.  This reader stops at ``max_bytes`` and
    terminates Git instead of materializing the rest of the output.
    """

    command = ["git", "--no-pager", "-C", str(repo), *args]
    process = subprocess.Popen(
        command,
        env=_git_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    assert process.stdout is not None and process.stderr is not None
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ, "stdout")
    selector.register(process.stderr, selectors.EVENT_READ, "stderr")
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    deadline = time.monotonic() + _GIT_TIMEOUT_SECONDS
    timed_out = False
    limit_exceeded = False
    try:
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            events = selector.select(remaining)
            if not events:
                timed_out = True
                break
            for key, _mask in events:
                chunk = os.read(key.fileobj.fileno(), 65536)  # type: ignore[union-attr]
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                target = buffers[str(key.data)]
                if len(target) + len(chunk) > max_bytes:
                    limit_exceeded = True
                    break
                target.extend(chunk)
            if limit_exceeded:
                break
    finally:
        selector.close()
        if timed_out or limit_exceeded:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        try:
            returncode = process.wait(timeout=_GIT_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            timed_out = True
            returncode = process.returncode
        process.stdout.close()
        process.stderr.close()
    if limit_exceeded:
        raise CoreError(
            ErrorCode.SOURCE_UNAVAILABLE,
            "local Git output exceeded its bound",
            field_name="git",
            reason="GIT_OUTPUT_LIMIT",
        )
    if timed_out:
        raise CoreError(
            ErrorCode.SOURCE_UNAVAILABLE,
            "local Git command timed out",
            field_name="git",
            reason="GIT_TIMEOUT",
        )
    if returncode != 0:
        raise CoreError(
            ErrorCode.SOURCE_UNAVAILABLE,
            "local Git command failed",
            field_name="git",
            reason="GIT_COMMAND_FAILED",
        )
    raw = bytes(buffers["stdout"])
    if binary:
        return raw
    return raw.decode("utf-8", errors="strict")


def _git_text(repo: Path, args: Sequence[str]) -> str:
    return str(_run_git(repo, args))


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _repository_identity(repo: Path) -> str:
    return str(repo.resolve())


def _parse_watermark_map(value: str | None) -> dict[str, str]:
    """Decode per-repository watermarks; accept one legacy bare Git SHA."""

    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {"*": value}
    if isinstance(parsed, dict):
        return {
            str(key): str(item)
            for key, item in parsed.items()
            if isinstance(item, str) and item
        }
    return {"*": value}


def _repository_watermark(
    repo: Path,
    watermarks: dict[str, str],
    *,
    allow_legacy: bool,
) -> str | None:
    for key in (_repository_identity(repo), str(repo), repo.name):
        if key in watermarks:
            return watermarks[key]
    if allow_legacy:
        return watermarks.get("*")
    return None


@dataclass(frozen=True)
class GitPinnedTree:
    """Read-only view of a configured directory at one commit."""

    repository: Path
    commit: str
    prefix: str
    root: Path

    @classmethod
    def from_directory(
        cls, root: Path, commit: str, *, field_name: str = "revision_pin"
    ) -> "GitPinnedTree":
        if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "revision pin must be a full 40-character lowercase hex commit",
                field_name=field_name,
                reason="REVISION_PIN_INVALID",
            )
        resolved = root.resolve(strict=True)
        try:
            top = Path(
                _git_text(resolved, ["rev-parse", "--show-toplevel"]).strip()
            ).resolve(strict=True)
        except CoreError as exc:
            raise CoreError(
                ErrorCode.SOURCE_UNAVAILABLE,
                "pinned source is not inside a Git work tree",
                field_name=field_name,
                reason="REVISION_PIN_NOT_GIT",
            ) from exc
        if not _is_within(resolved, top):
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "pinned source escapes its repository",
                field_name=field_name,
                reason="REVISION_PIN_ESCAPE",
            )
        try:
            prefix = _git_text(
                resolved, ["rev-parse", "--show-prefix"]
            ).strip().strip("/")
        except CoreError as exc:
            raise CoreError(
                ErrorCode.SOURCE_UNAVAILABLE,
                "pinned source prefix could not be resolved",
                field_name=field_name,
                reason="REVISION_PIN_INVALID",
            ) from exc
        tree_path = f"{commit}:{prefix}" if prefix else f"{commit}:"
        try:
            object_type = _git_text(
                top, ["cat-file", "-t", tree_path]
            ).strip()
        except CoreError as exc:
            raise CoreError(
                ErrorCode.SOURCE_UNAVAILABLE,
                "configured path is absent at the pinned commit",
                field_name=field_name,
                reason="REVISION_PIN_PATH_MISSING",
            ) from exc
        if object_type != "tree":
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "pinned source path is not a directory tree",
                field_name=field_name,
                reason="REVISION_PIN_NOT_DIRECTORY",
            )
        return cls(repository=top, commit=commit, prefix=prefix, root=resolved)

    def relative_files(self) -> tuple[str, ...]:
        args = ["ls-tree", "-r", "-z", "--name-only", self.commit]
        if self.prefix:
            args.extend(["--", self.prefix])
        raw = _run_git(self.repository, args, binary=True)
        assert isinstance(raw, bytes)
        names = [item.decode("utf-8") for item in raw.split(b"\x00") if item]
        result: list[str] = []
        for name in names:
            if self.prefix:
                if not name.startswith(self.prefix + "/"):
                    continue
                relative = name[len(self.prefix) + 1 :]
            else:
                relative = name
            if relative:
                result.append(relative)
        return tuple(sorted(result))

    def read_bytes(self, relative: str, *, max_bytes: int) -> bytes:
        if "\x00" in relative or relative.startswith("/") or ".." in relative.split("/"):
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "pinned path is invalid",
                field_name="path",
                reason="PATH_INVALID",
            )
        path = f"{self.prefix}/{relative}" if self.prefix else relative
        try:
            data = _run_git(
                self.repository,
                ["show", f"{self.commit}:{path}"],
                binary=True,
                max_bytes=max_bytes + 1,
            )
        except CoreError as exc:
            if exc.reason == "GIT_OUTPUT_LIMIT":
                raise CoreError(
                    ErrorCode.POLICY_VIOLATION,
                    "pinned file exceeds its size limit",
                    field_name="path",
                    reason="FILE_TOO_LARGE",
                ) from exc
            raise
        assert isinstance(data, bytes)
        if len(data) > max_bytes:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "pinned file exceeds its size limit",
                field_name="path",
                reason="FILE_TOO_LARGE",
            )
        return data

    def worktree_dirty(self) -> bool:
        """Dirty state of this source subtree, independent of the pin."""

        pathspec = self.prefix if self.prefix else "."
        return bool(
            _git_text(
                self.repository,
                ["status", "--porcelain", "--", pathspec],
            ).strip()
        )


def discover_repositories(
    root: Path,
    *,
    discovery_roots: Sequence[str] = (),
    max_depth: int = 3,
    cancellation: object = None,
) -> tuple[Path, ...]:
    """Return repositories in deterministic discovery order."""

    resolved_root = root.resolve(strict=True)
    bases: list[Path] = []
    if discovery_roots:
        for value in discovery_roots:
            candidate = (resolved_root / value).resolve(strict=True)
            if not _is_within(candidate, resolved_root) or not candidate.is_dir():
                raise CoreError(
                    ErrorCode.POLICY_VIOLATION,
                    "discovery root escapes the configured source root",
                    field_name="discovery_roots",
                    reason="DISCOVERY_ESCAPE",
                )
            bases.append(candidate)
    else:
        bases.append(resolved_root)

    found: list[Path] = []
    seen: set[Path] = set()
    for base in bases:
        if (base / ".git").exists():
            if base not in seen:
                seen.add(base)
                found.append(base)
            continue
        for dirpath, dirnames, _filenames in os.walk(base, followlinks=False):
            if cancellation is not None:
                cancellation.check()  # type: ignore[attr-defined]
            current = Path(dirpath)
            try:
                relative = current.relative_to(base)
            except ValueError:
                continue
            depth = len(relative.parts)
            dirnames[:] = sorted(
                name
                for name in dirnames
                if name not in {".git", ".venv", "node_modules", "__pycache__"}
                and not name.startswith(".")
            )
            if depth >= max_depth:
                dirnames[:] = []
            if (current / ".git").exists():
                resolved = current.resolve(strict=True)
                if resolved not in seen:
                    seen.add(resolved)
                    found.append(resolved)
                dirnames[:] = []
    return tuple(found)


@dataclass(frozen=True)
class GitConnector:
    connector_id: str = "builtin.git"

    def describe(self) -> ConnectorDescriptor:
        return ConnectorDescriptor(
            id=self.connector_id,
            version=CONNECTOR_VERSION,
            source_kinds=("git",),
            document_schema_versions=("1.0.0",),
            turn_schema_versions=(),
            capabilities=frozenset(
                {
                    "full_snapshot",
                    "delta",
                    "revision_pin",
                    "collection_dedupe",
                    "opaque_checkpoint",
                }
            ),
            network_access=False,
            mutates_sources=False,
        )

    def _commit_record(
        self,
        repo: Path,
        commit: str,
        timestamp: str,
        subject: str,
        *,
        request: CollectRequest,
        observed_at: str,
        screening: ScreeningSettings | None = None,
    ) -> Document | None:
        source = request.source
        effective_screening = screening or ScreeningSettings()
        alias = f"{repo.name}@{commit[:10]}"
        return normalize_document(
            request.policy,
            request.secrets,
            silo=request.silo,
            source_kind="git",
            source_instance=source.id,
            native_id=commit,
            title=subject,
            body=subject,
            temporal="unknown",
            status="unknown",
            updated_at=timestamp,
            observed_at=observed_at,
            identifiers=tuple(
                request.policy.extract_identifiers(subject)
            ),
            display_path=alias,
            legacy_aliases=(alias,),
            metadata={
                "commit_sha": commit,
                "repository": repo.name,
            },
            screening_preset=effective_screening.preset,
            screening_permissive_acknowledged=(
                effective_screening.permissive_acknowledged
            ),
        )

    def _one_commit(
        self,
        repo: Path,
        commit: str,
        request: CollectRequest,
        observed_at: str,
        *,
        screening: ScreeningSettings | None = None,
    ) -> Document | None:
        if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "revision pin must be a full 40-character lowercase hex commit",
                field_name="revision_pin",
                reason="REVISION_PIN_INVALID",
            )
        raw = _git_text(
            repo,
            [
                "show",
                "-s",
                "--format=%H%x1f%aI%x1f%s",
                commit,
            ],
        )
        parts = raw.rstrip("\n").split("\x1f", 2)
        if len(parts) != 3:
            raise CoreError(
                ErrorCode.SOURCE_UNAVAILABLE,
                "pinned commit metadata is malformed",
                field_name="revision_pin",
                reason="REVISION_PIN_INVALID",
            )
        actual, timestamp, subject = parts
        if actual != commit:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "pinned commit did not resolve to exactly one object",
                field_name="revision_pin",
                reason="REVISION_PIN_INVALID",
            )
        return self._commit_record(
            repo,
            actual,
            timestamp,
            subject,
            request=request,
            observed_at=observed_at,
            screening=screening,
        )

    def _collect_repository(
        self,
        repo: Path,
        request: CollectRequest,
        observed_at: str,
        *,
        max_commits: int,
        refs: Sequence[str],
        resume_from: str | None,
        overlap: int,
        screening: ScreeningSettings | None = None,
    ) -> tuple[list[Document], dict[str, int], bool]:
        source = request.source
        stats = {
            "repositories": 1,
            "commits_scanned": 0,
            "checkpoint_expired": 0,
            "screening_excluded": 0,
        }
        if source.revision_pin is not None:
            document = self._one_commit(
                repo,
                source.revision_pin.commit,
                request,
                observed_at,
                screening=screening,
            )
            stats["commits_scanned"] = 1
            if document is None:
                stats["screening_excluded"] = 1
                return [], stats, False
            return [document], stats, False
        args = ["log"]
        if refs:
            args.extend(refs)
        else:
            args.append("--all")
        args.extend(["-n", str(max_commits), "--format=%H%x1f%aI%x1f%s"])
        raw = _git_text(repo, args)
        records: list[tuple[str, str, str]] = []
        for line in raw.splitlines():
            parts = line.split("\x1f", 2)
            if len(parts) == 3:
                records.append((parts[0], parts[1], parts[2]))
        stats["commits_scanned"] = len(records)
        expired = False
        if resume_from:
            index = next(
                (i for i, record in enumerate(records) if record[0] == resume_from),
                None,
            )
            if index is None:
                # Missing cursor: full scan for this repository only.
                expired = True
                stats["checkpoint_expired"] = 1
            else:
                # git log is newest-first.  Keep every commit newer than the
                # cursor, the cursor itself, and ``overlap`` older commits.
                records = records[: index + 1 + max(0, overlap)]
        documents = []
        for commit, timestamp, subject in records:
            request.cancellation.check()
            document = self._commit_record(
                repo,
                commit,
                timestamp,
                subject,
                request=request,
                observed_at=observed_at,
                screening=screening,
            )
            if document is None:
                stats["screening_excluded"] += 1
            else:
                documents.append(document)
        return documents, stats, expired

    def collect(self, request: CollectRequest) -> ConnectorBatch:
        descriptor = self.describe()
        with network_guard(descriptor.network_access) as guard:
            source = request.source
            started_at = request.clock.now().isoformat()
            options = dict(source.options)
            screening = resolve_screening_settings(options, field_name="source.options")
            max_commits = int(options.get("max_commits", 50))
            if max_commits < 1:
                raise CoreError(
                    ErrorCode.POLICY_VIOLATION,
                    "max_commits must be >= 1",
                    field_name="max_commits",
                    reason="CONFIG_VALUE",
                )
            mode = str(options.get("mode", FULL_SNAPSHOT))
            if mode not in {FULL_SNAPSHOT, DELTA}:
                raise CoreError(
                    ErrorCode.POLICY_VIOLATION,
                    "connector mode is invalid",
                    field_name="mode",
                    reason="CONFIG_VALUE",
                )
            if source.revision_pin is not None:
                if source.revision_pin.vcs != "git":
                    raise CoreError(
                        ErrorCode.POLICY_VIOLATION,
                        "revision pin VCS is unsupported",
                        field_name="revision_pin.vcs",
                        reason="REVISION_PIN_INVALID",
                    )
                conflicts = sorted(set(options) & GIT_PIN_CONFLICT_OPTIONS)
                if conflicts:
                    raise CoreError(
                        ErrorCode.POLICY_VIOLATION,
                        "kind=git pin conflicts with discovery/ref options",
                        field_name="revision_pin",
                        reason="REVISION_PIN_INVALID",
                    )
            root = Path(source.root)
            policy_fingerprint = request.policy.describe().fingerprint
            checkpoint_binding = fingerprint_json(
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
            )
            resume_value = (
                request.resume_from.value
                if request.resume_from is not None
                else None
            )
            resume_valid = (
                request.resume_from is None
                or request.resume_from.fingerprint == checkpoint_binding
            )
            if not resume_valid:
                resume_value = None
            dirty = False
            resolved_revision: ResolvedRevision | None = None
            watermarks: dict[str, str] = {}
            if source.revision_pin is not None:
                repo = root.resolve(strict=True)
                dirty = bool(
                    _git_text(repo, ["status", "--porcelain"]).strip()
                )
                resolved_revision = ResolvedRevision(
                    vcs="git",
                    commit=source.revision_pin.commit,
                    dirty=dirty,
                    observed_at=started_at,
                )
                watermarks[_repository_identity(repo)] = source.revision_pin.commit
                documents, stats, expired = self._collect_repository(
                    repo,
                    request,
                    started_at,
                    max_commits=1,
                    refs=(),
                    resume_from=None,
                    overlap=0,
                    screening=screening,
                )
            else:
                repos = discover_repositories(
                    root,
                    discovery_roots=option_tuple(options.get("discovery_roots", ())),
                    max_depth=int(options.get("max_depth", 3)),
                    cancellation=request.cancellation,
                )
                if not repos:
                    raise CoreError(
                        ErrorCode.SOURCE_UNAVAILABLE,
                        "no Git repositories were discovered",
                        source_instance=source.id,
                        field_name="root",
                        reason="NO_REPOSITORIES",
                    )
                dirty = any(
                    bool(_git_text(repo, ["status", "--porcelain"]).strip())
                    for repo in repos
                )
                documents = []
                stats = {
                    "repositories": len(repos),
                    "commits_scanned": 0,
                    "checkpoint_expired": 0,
                    "screening_excluded": 0,
                }
                expired = False
                resume_map = (
                    _parse_watermark_map(resume_value) if resume_valid else {}
                )
                for repo in repos:
                    repo_cursor = _repository_watermark(
                        repo,
                        resume_map,
                        allow_legacy=len(repos) == 1,
                    )
                    repo_docs, repo_stats, repo_expired = self._collect_repository(
                        repo,
                        request,
                        started_at,
                        max_commits=max_commits,
                        refs=option_tuple(options.get("refs", ())),
                        resume_from=repo_cursor,
                        overlap=int(options.get("overlap", 0)),
                        screening=screening,
                    )
                    if repo_docs:
                        watermarks[_repository_identity(repo)] = (
                            repo_docs[0].native_id
                        )
                    elif repo_cursor is not None:
                        watermarks[_repository_identity(repo)] = repo_cursor
                    documents.extend(repo_docs)
                    stats["commits_scanned"] += repo_stats["commits_scanned"]
                    stats["checkpoint_expired"] += repo_stats[
                        "checkpoint_expired"
                    ]
                    stats["screening_excluded"] += repo_stats[
                        "screening_excluded"
                    ]
                    expired = expired or repo_expired
                if not resume_valid:
                    stats["checkpoint_expired"] += 1
                    expired = True
                if repos:
                    head = _git_text(repos[0], ["rev-parse", "HEAD"]).strip()
                    resolved_revision = ResolvedRevision(
                        vcs="git",
                        commit=head,
                        dirty=dirty,
                        observed_at=started_at,
                    )
            deduped, dedupe_report = apply_collection_dedupe(
                tuple(documents), request.policy
            )
            completed_at = request.clock.now().isoformat()
            completeness = Completeness(
                complete=True,
                coverage="full",
                reason_codes=("CHECKPOINT_EXPIRED_FULL_SCAN",)
                if expired
                else (),
            )
            counters = RunCounters(
                scanned=stats["commits_scanned"],
                indexed=len(deduped),
                skipped=stats["commits_scanned"] - len(deduped),
            )
            state = SourceState(
                source_instance=source.id,
                connector=descriptor.id,
                connector_version=descriptor.version,
                status=(
                    "NON_CURRENT"
                    if dirty and not bool(options.get("allow_dirty", False))
                    else "OK"
                ),
                started_at=started_at,
                completed_at=completed_at,
                watermark=(
                    json.dumps(watermarks, sort_keys=True, separators=(",", ":"))
                    if watermarks
                    else None
                ),
                checkpoint_fingerprint=checkpoint_binding,
                record_count=len(deduped),
                error_codes=(),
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
            batch_stats = {
                **stats,
                "documents": len(deduped),
                "duplicates": dedupe_report["duplicate_count"],
                "network_attempts": guard.attempts,
                "required": 1 if source.required else 0,
                "screening_preset": screening.preset,
            }
            return ConnectorBatch(
                documents=tuple(deduped),
                turns=(),
                state=state,
                warnings=(),
                stats=batch_stats,
                completeness=completeness,
                counters=counters,
                prune=_not_requested(),
                mode=mode,
                resolved_revision=resolved_revision,
            )


def _not_requested():
    from ..models import PruneOutcome

    return PruneOutcome("NOT_REQUESTED")


__all__ = [
    "CONNECTOR_VERSION",
    "GitConnector",
    "GitPinnedTree",
    "discover_repositories",
]
