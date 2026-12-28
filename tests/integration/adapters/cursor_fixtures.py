"""Synthetic Cursor agent-transcript fixture builders for adapter tests.

Every value here is synthetic and created in temporary test directories.  No
real Cursor transcript, editor store, host path, or personal data is read.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Mapping, Sequence


def text_block(text: str) -> dict[str, object]:
    return {"type": "text", "text": text}


def tool_block(name: str = "read_file") -> dict[str, object]:
    return {
        "type": "tool_use",
        "name": name,
        "input": {"path": "path/to/synthetic.txt"},
    }


def record(
    role: str,
    blocks: Sequence[Mapping[str, object]],
    *,
    timestamp: str | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "role": role,
        "message": {"content": [dict(block) for block in blocks]},
    }
    if timestamp is not None:
        payload["timestamp"] = timestamp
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


def write_session(
    root: Path,
    project: str,
    session_id: str,
    main_records: Sequence[Mapping[str, object]] | None = None,
    *,
    main_lines: Sequence[str] | None = None,
    subagents: Mapping[str, Sequence[Mapping[str, object]]] | None = None,
    compaction: Mapping[str, str] | None = None,
) -> Path:
    session_dir = root / project / "agent-transcripts" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    main_path = session_dir / f"{session_id}.jsonl"
    if main_lines is not None:
        write_lines(main_path, main_lines)
    else:
        write_records(main_path, main_records or [])
    if subagents:
        for name, records in subagents.items():
            write_records(session_dir / "subagents" / name, records)
    if compaction:
        for name, text in compaction.items():
            artifact = session_dir / "compaction" / name
            artifact.parent.mkdir(parents=True, exist_ok=True)
            artifact.write_text(text, encoding="utf-8")
    return session_dir


def snapshot_tree(root: Path) -> dict[str, tuple[int, int, str]]:
    """Return a path -> (size, mtime_ns, sha256) map for immutability tests."""

    import hashlib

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
