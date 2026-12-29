"""Synthetic Hermes export fixture builders for adapter tests.

Every value here is synthetic and created in temporary test directories.  No
real Hermes export, live state database, host path, or personal data is read.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Iterable, Mapping, Sequence

UNSET: object = object()


def text_block(text: str) -> dict[str, object]:
    return {"type": "text", "text": text}


def non_text_block(
    block_type: str = "tool_use",
    marker: str = "SYNTHETIC_IGNORED_BLOCK_PAYLOAD",
) -> dict[str, object]:
    return {"type": block_type, "data": {"marker": marker}}


def message(
    role: str,
    content: object,
    *,
    timestamp: object = UNSET,
    active: object = UNSET,
    compacted: object = UNSET,
    extra: Mapping[str, object] | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {"role": role, "content": content}
    if timestamp is not UNSET:
        payload["timestamp"] = timestamp
    if active is not UNSET:
        payload["active"] = active
    if compacted is not UNSET:
        payload["compacted"] = compacted
    if extra:
        payload.update(dict(extra))
    return payload


def session(
    session_id: str,
    messages: Sequence[object],
    *,
    title: object = UNSET,
    source: object = UNSET,
    started_at: object = UNSET,
    ended_at: object = UNSET,
    extra: Mapping[str, object] | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {"id": session_id, "messages": list(messages)}
    if title is not UNSET:
        payload["title"] = title
    if source is not UNSET:
        payload["source"] = source
    if started_at is not UNSET:
        payload["started_at"] = started_at
    if ended_at is not UNSET:
        payload["ended_at"] = ended_at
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
