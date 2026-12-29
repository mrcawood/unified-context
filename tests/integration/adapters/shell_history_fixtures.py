"""Synthetic shell-history snapshot fixtures for adapter tests.

Every value here is synthetic and created in temporary test directories.  No
real shell-history file, host path, or personal data is read.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Iterable, Sequence

UNSET: object = object()


def history_session_id(relative_path: str) -> str:
    """Return the opaque deterministic session ID for a snapshot filename."""

    return hashlib.sha256(relative_path.encode("utf-8")).hexdigest()


def write_history(path: Path, content: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        path.write_text(content, encoding="utf-8")
    else:
        path.write_bytes(content)
    return path


def write_bash_history(path: Path, lines: Sequence[str]) -> Path:
    return write_history(path, "".join(f"{line}\n" for line in lines))


def write_zsh_history(path: Path, lines: Sequence[str]) -> Path:
    return write_history(path, "".join(f"{line}\n" for line in lines))


def bash_timestamp(epoch: int) -> str:
    return f"#{epoch}"


def zsh_extended(epoch: int, elapsed: int, command: str) -> str:
    return f": {epoch}:{elapsed};{command}"


def metafy_bytes(data: bytes) -> bytes:
    """Encode bytes using zsh metafication (0x83 + byte XOR 0x20)."""

    encoded = bytearray()
    for byte in data:
        if byte >= 0x80:
            encoded.append(0x83)
            encoded.append(byte ^ 0x20)
        else:
            encoded.append(byte)
    return bytes(encoded)


def zsh_metafied_line(command: str, *, epoch: int | None = 1767600000) -> bytes:
    prefix = b"" if epoch is None else f": {epoch}:0;".encode("utf-8")
    suffix = b"\n"
    return prefix + metafy_bytes(command.encode("utf-8")) + suffix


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


def lines_bytes(lines: Iterable[str]) -> bytes:
    return "".join(f"{line}\n" for line in lines).encode("utf-8")
