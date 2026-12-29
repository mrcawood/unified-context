"""Synthetic omp session fixture builders for adapter tests.

Every value here is synthetic and created in temporary test directories.  No
real omp transcript, state root, host path, or personal data is read.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Iterable, Mapping, Sequence

DEFAULT_SESSION_TIMESTAMP = "2026-01-05T10:00:00+00:00"


def session_record(
    session_id: object,
    *,
    version: object = 3,
    timestamp: object = DEFAULT_SESSION_TIMESTAMP,
    cwd: object = "synthetic-workspace-marker",
) -> dict[str, object]:
    payload: dict[str, object] = {
        "type": "session",
        "version": version,
        "id": session_id,
    }
    if timestamp is not None:
        payload["timestamp"] = timestamp
    if cwd is not None:
        payload["cwd"] = cwd
    return payload


def text_block(text: str) -> dict[str, object]:
    return {"type": "text", "text": text}


def thinking_block(text: str = "SYNTHETIC_THINKING_PAYLOAD") -> dict[str, object]:
    return {"type": "thinking", "thinking": text, "text": text}


def tool_call_block(
    name: str = "read_file", arguments: object = None
) -> dict[str, object]:
    return {
        "type": "toolCall",
        "name": name,
        "arguments": arguments if arguments is not None else {"path": "synthetic.txt"},
    }


def message_record(
    role: object,
    content: object,
    *,
    timestamp: object = None,
    extra_message: Mapping[str, object] | None = None,
) -> dict[str, object]:
    message: dict[str, object] = {"role": role, "content": content}
    if extra_message:
        message.update(extra_message)
    payload: dict[str, object] = {"type": "message", "message": message}
    if timestamp is not None:
        payload["timestamp"] = timestamp
    return payload


def message_blocks(
    role: object,
    blocks: Sequence[Mapping[str, object]],
    *,
    timestamp: object = None,
) -> dict[str, object]:
    return message_record(
        role, [dict(block) for block in blocks], timestamp=timestamp
    )


def non_message_record(
    record_type: str, **fields: object
) -> dict[str, object]:
    payload: dict[str, object] = {"type": record_type}
    payload.update(fields)
    return payload


def write_lines(path: Path, lines: Iterable[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def write_records(path: Path, records: Iterable[Mapping[str, object]]) -> Path:
    return write_lines(
        path,
        [json.dumps(dict(item), sort_keys=True) for item in records],
    )


def session_path(
    root: Path, project: str, file_stem: str
) -> Path:
    return root / "agent" / "sessions" / project / f"{file_stem}.jsonl"


def write_session(
    root: Path,
    project: str,
    file_stem: str,
    records: Sequence[Mapping[str, object]] | None = None,
    *,
    lines: Sequence[str] | None = None,
    raw: bytes | None = None,
) -> Path:
    path = session_path(root, project, file_stem)
    path.parent.mkdir(parents=True, exist_ok=True)
    if raw is not None:
        path.write_bytes(raw)
    elif lines is not None:
        write_lines(path, lines)
    else:
        write_records(path, records or [])
    return path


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
