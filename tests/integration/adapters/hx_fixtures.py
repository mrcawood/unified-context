"""Synthetic hx export fixture builders for adapter tests.

Every value here is synthetic and created in temporary test directories.  No
real hx export, live hx database, WAL/state path, host path, or personal data
is read.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Iterable, Mapping, Sequence

UNSET: object = object()


def artifact(
    artifact_id: object = 42,
    kind: object = "log",
    blob_path: object = "path/to/blob.zst",
    *,
    extra: Mapping[str, object] | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {}
    if artifact_id is not UNSET:
        payload["artifact_id"] = artifact_id
    if kind is not UNSET:
        payload["kind"] = kind
    if blob_path is not UNSET:
        payload["blob_path"] = blob_path
    if extra:
        payload.update(dict(extra))
    return payload


def event(
    cmd: object = "make test",
    *,
    event_id: object = 1,
    seq: object = 1,
    started_at: object = 1767600000,
    ended_at: object = UNSET,
    duration_ms: object = 1000,
    exit_code: object = 0,
    cwd: object = "path/to/workdir",
    extra: Mapping[str, object] | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {}
    for key, value in (
        ("event_id", event_id),
        ("seq", seq),
        ("started_at", started_at),
        ("ended_at", ended_at),
        ("duration_ms", duration_ms),
        ("exit_code", exit_code),
        ("cwd", cwd),
        ("cmd", cmd),
    ):
        if value is not UNSET:
            payload[key] = value
    if extra:
        payload.update(dict(extra))
    return payload


def session(
    session_id: object,
    events: Sequence[object] = (),
    *,
    schema_version: object = "1.0.0",
    host: object = "example.test",
    started_at: object = 1767600000,
    ended_at: object = UNSET,
    artifacts: Sequence[object] = (),
    extra: Mapping[str, object] | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {}
    for key, value in (
        ("schema_version", schema_version),
        ("session_id", session_id),
        ("host", host),
        ("started_at", started_at),
        ("ended_at", ended_at),
        ("events", list(events) if isinstance(events, (list, tuple)) else events),
        ("artifacts", list(artifacts) if isinstance(artifacts, (list, tuple)) else artifacts),
    ):
        if value is not UNSET:
            payload[key] = value
    if extra:
        payload.update(dict(extra))
    return payload


def write_export_lines(path: Path, lines: Iterable[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def write_export(
    path: Path, sessions: Iterable[Mapping[str, object]]
) -> Path:
    return write_export_lines(
        path, [json.dumps(dict(item), sort_keys=True) for item in sessions]
    )


def snapshot_tree(root: Path) -> dict[str, tuple[int, int, str]]:
    """Return a path -> (size, mtime_ns, sha256) map for immutability tests."""

    snapshot: dict[str, tuple[int, int, str]] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            snapshot[relative] = (-1, -1, "symlink")
            continue
        info = path.stat()
        if path.is_file():
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            snapshot[relative] = (info.st_size, info.st_mtime_ns, digest)
        else:
            snapshot[relative] = (-1, info.st_mtime_ns, "dir")
    return snapshot


def synthetic_token() -> str:
    """Assemble a credential-shaped synthetic marker at runtime."""

    return "ghp_" + "A1b2C3d4" * 4
