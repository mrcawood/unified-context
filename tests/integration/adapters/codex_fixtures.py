"""Synthetic Codex rollout fixture builders for adapter tests.

Every value here is synthetic and created in temporary test directories.  No
real Codex rollout, state store, host path, or personal data is read or copied.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Iterable, Mapping, Sequence


def text_block(text: str, block_type: str = "input_text") -> dict[str, object]:
    return {"type": block_type, "text": text}


def thinking_block(text: str = "SYNTHETIC_THINKING_MARKER") -> dict[str, object]:
    return {"type": "thinking", "thinking": text}


def tool_block(name: str = "synthetic_tool") -> dict[str, object]:
    return {
        "type": "tool_use",
        "name": name,
        "input": {"path": "synthetic/path.txt"},
    }


def session_meta_record(
    session_id: str,
    *,
    cli_version: str = "0.178.0",
    timestamp: str | None = None,
    ordinal: int | None = None,
    use_id_only: bool = False,
    metadata: Mapping[str, object] | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "cli_version": cli_version,
        "cwd": "synthetic/project-alpha",
        "instructions": "SYNTHETIC_INSTRUCTIONS_MARKER",
        "git": {"branch": "synthetic-branch"},
        "auth": "SYNTHETIC_AUTH_MARKER",
    }
    if use_id_only:
        payload["id"] = session_id
    else:
        payload["session_id"] = session_id
    if metadata:
        payload.update(dict(metadata))
    record: dict[str, object] = {"type": "session_meta", "payload": payload}
    if timestamp is not None:
        record["timestamp"] = timestamp
    if ordinal is not None:
        record["ordinal"] = ordinal
    return record


def message_record(
    role: str,
    content: str | Sequence[Mapping[str, object]],
    *,
    timestamp: str | None = None,
    ordinal: int | None = None,
) -> dict[str, object]:
    if isinstance(content, str):
        rendered_content: object = content
    else:
        rendered_content = [dict(block) for block in content]
    payload: dict[str, object] = {
        "type": "message",
        "role": role,
        "content": rendered_content,
    }
    record: dict[str, object] = {"type": "response_item", "payload": payload}
    if timestamp is not None:
        record["timestamp"] = timestamp
    if ordinal is not None:
        record["ordinal"] = ordinal
    return record


def response_item_record(
    payload_type: str,
    *,
    timestamp: str | None = None,
    ordinal: int | None = None,
    extra: Mapping[str, object] | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "type": payload_type,
        "encrypted_content": "SYNTHETIC_ENCRYPTED_MARKER",
    }
    if extra:
        payload.update(dict(extra))
    record: dict[str, object] = {"type": "response_item", "payload": payload}
    if timestamp is not None:
        record["timestamp"] = timestamp
    if ordinal is not None:
        record["ordinal"] = ordinal
    return record


def event_record(
    record_type: str = "event_msg",
    *,
    payload: object = None,
    timestamp: str | None = None,
    ordinal: int | None = None,
) -> dict[str, object]:
    record: dict[str, object] = {
        "type": record_type,
        "payload": {"type": "synthetic_event", "marker": "SYNTHETIC_EVENT_MARKER"}
        if payload is None
        else payload,
    }
    if timestamp is not None:
        record["timestamp"] = timestamp
    if ordinal is not None:
        record["ordinal"] = ordinal
    return record


def write_lines(path: Path, lines: Iterable[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def write_records(path: Path, records: Iterable[Mapping[str, object]]) -> Path:
    return write_lines(
        path,
        [json.dumps(dict(item), sort_keys=True) for item in records],
    )


def write_rollout(
    root: Path,
    relative_path: str,
    records: Sequence[Mapping[str, object]] | None = None,
    *,
    lines: Sequence[str] | None = None,
) -> Path:
    path = root.joinpath(*Path(relative_path).parts)
    if lines is not None:
        return write_lines(path, lines)
    return write_records(path, records or [])


def write_session(
    root: Path,
    session_id: str,
    records: Sequence[Mapping[str, object]] | None = None,
    *,
    cli_version: str = "0.178.0",
    date: tuple[str, str, str] = ("2026", "01", "02"),
    filename: str | None = None,
    use_id_only: bool = False,
    meta_timestamp: str | None = None,
    meta_metadata: Mapping[str, object] | None = None,
    lines: Sequence[str] | None = None,
) -> Path:
    relative_path = (
        f"sessions/{date[0]}/{date[1]}/{date[2]}/"
        f"{filename or f'rollout-{session_id}.jsonl'}"
    )
    path = root.joinpath(*Path(relative_path).parts)
    if lines is not None:
        return write_lines(path, lines)
    all_records: list[Mapping[str, object]] = [
        session_meta_record(
            session_id,
            cli_version=cli_version,
            timestamp=meta_timestamp,
            use_id_only=use_id_only,
            metadata=meta_metadata,
        )
    ]
    if records:
        all_records.extend(records)
    return write_records(path, all_records)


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
