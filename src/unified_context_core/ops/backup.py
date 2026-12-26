"""Dedicated ``unified_context`` dump, verification, staging, and tags.

This module builds commands with argv lists (no shell), never embeds
passwords or repository credentials, and writes a content-safe dump manifest
with the real artifact sha256.  The portable core default restic tag is
``unified-context``; deployment configuration supplies environment-specific
tags and reserved database names.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Callable, Iterable, Mapping, Sequence

DEFAULT_DATABASE = "unified_context"
DEFAULT_RESTIC_TAG = "unified-context"
DEFAULT_RESERVED_DATABASES: frozenset[str] = frozenset(
    {"postgres", "template0", "template1"}
)
REQUIRED_DUMP_TABLES: tuple[str, ...] = (
    "uc_generation",
    "uc_document",
    "uc_chunk",
    "uc_activation",
)
_DB_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
_TAG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_SNAPSHOT_RE = re.compile(r"^[0-9a-f]{8,64}$")
CommandRunner = Callable[..., object]


class BackupError(Exception):
    def __init__(self, reason: str, message: str = "backup operation failed") -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message

    def to_dict(self) -> dict[str, str]:
        return {"error": self.reason, "message": self.message}


def validate_database_name(
    database: str,
    *,
    reserved_databases: Iterable[str] = (),
) -> str:
    """Validate a dedicated database name.

    Only generic PostgreSQL system databases are reserved in core; deployment
    configuration may add legacy/application names via ``reserved_databases``.
    """

    if not isinstance(database, str) or _DB_RE.fullmatch(database) is None:
        raise BackupError("DATABASE_INVALID")
    reserved = set(DEFAULT_RESERVED_DATABASES)
    for item in reserved_databases:
        if not isinstance(item, str) or _DB_RE.fullmatch(item) is None:
            raise BackupError("RESERVED_DATABASE_INVALID")
        reserved.add(item)
    if database in reserved:
        raise BackupError("DATABASE_NOT_DEDICATED")
    return database


def validate_restic_tag(tag: str) -> str:
    if not isinstance(tag, str) or _TAG_RE.fullmatch(tag) is None:
        raise BackupError("RESTIC_TAG_INVALID")
    return tag


def sha256_file(path: str | Path) -> str:
    target = Path(path)
    if not target.is_file() or target.is_symlink():
        raise BackupError("ARTIFACT_UNAVAILABLE")
    digest = hashlib.sha256()
    with target.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _default_runner(argv: Sequence[str], *, timeout: float = 300.0):
    return subprocess.run(
        list(argv),
        capture_output=True,
        text=True,
        shell=False,
        timeout=timeout,
        check=False,
    )


def _run(runner: CommandRunner, argv: Sequence[str], timeout: float = 300.0) -> tuple[int, str, str]:
    result = runner(list(argv), timeout=timeout)
    return (
        int(getattr(result, "returncode", 1)),
        str(getattr(result, "stdout", "") or ""),
        str(getattr(result, "stderr", "") or ""),
    )


def build_pg_dump_command(
    output_path: str | Path,
    *,
    database: str = DEFAULT_DATABASE,
    pg_dump: str = "pg_dump",
    db_user: str | None = None,
    db_host: str | None = None,
    db_port: int | None = None,
    reserved_databases: Iterable[str] = (),
) -> list[str]:
    """Build a custom-format ``pg_dump`` argv with no credential arguments."""

    validated = validate_database_name(
        database, reserved_databases=reserved_databases
    )
    target = str(Path(output_path))
    argv = [pg_dump, "--format=custom", "--file", target]
    if db_user:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", db_user):
            raise BackupError("DB_USER_INVALID")
        argv.extend(["--username", db_user])
    if db_host:
        if any(char.isspace() for char in db_host) or db_host.startswith("-"):
            raise BackupError("DB_HOST_INVALID")
        argv.extend(["--host", db_host])
    if db_port is not None:
        if isinstance(db_port, bool) or not isinstance(db_port, int) or not 1 <= db_port <= 65535:
            raise BackupError("DB_PORT_INVALID")
        argv.extend(["--port", str(db_port)])
    argv.extend(["--dbname", validated])
    return argv


@dataclass(frozen=True)
class DumpManifest:
    manifest_version: str
    database: str
    artifact_name: str
    artifact_sha256: str
    artifact_bytes: int
    created_at: str
    toc_table_count: int
    tables_present: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "manifest_version": self.manifest_version,
            "database": self.database,
            "artifact_name": self.artifact_name,
            "artifact_sha256": self.artifact_sha256,
            "artifact_bytes": self.artifact_bytes,
            "created_at": self.created_at,
            "toc_table_count": self.toc_table_count,
            "tables_present": list(self.tables_present),
        }


def verify_dump_list(
    dump_path: str | Path,
    *,
    pg_restore: str = "pg_restore",
    required_tables: Sequence[str] = REQUIRED_DUMP_TABLES,
    runner: CommandRunner = _default_runner,
) -> tuple[str, tuple[str, ...]]:
    """Run ``pg_restore --list`` and require core tables in the archive TOC."""

    target = Path(dump_path)
    if not target.is_file() or target.is_symlink():
        raise BackupError("DUMP_UNAVAILABLE")
    code, stdout, _stderr = _run(
        runner, [pg_restore, "--list", str(target)], timeout=120.0
    )
    if code != 0:
        raise BackupError("PG_RESTORE_LIST_FAILED")
    lines = [line for line in stdout.splitlines() if line.strip()]
    if not lines:
        raise BackupError("PG_RESTORE_LIST_EMPTY")
    joined = "\n".join(lines)
    present = tuple(
        table for table in required_tables if re.search(rf"\b{re.escape(table)}\b", joined)
    )
    missing = [table for table in required_tables if table not in present]
    if missing:
        raise BackupError("DUMP_TABLES_MISSING")
    return stdout, present


def run_dump(
    output_path: str | Path,
    *,
    database: str = DEFAULT_DATABASE,
    pg_dump: str = "pg_dump",
    pg_restore: str = "pg_restore",
    db_user: str | None = None,
    db_host: str | None = None,
    db_port: int | None = None,
    reserved_databases: Iterable[str] = (),
    runner: CommandRunner = _default_runner,
    now: str | datetime | None = None,
) -> DumpManifest:
    """Dump the dedicated database atomically and verify the archive TOC."""

    validate_database_name(database, reserved_databases=reserved_databases)
    target = Path(output_path)
    if target.is_symlink():
        raise BackupError("DUMP_TARGET_UNSAFE")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = target.with_name(f".{target.name}.{os.getpid()}.partial")
    if temp.exists():
        temp.unlink()
    argv = build_pg_dump_command(
        temp,
        database=database,
        pg_dump=pg_dump,
        db_user=db_user,
        db_host=db_host,
        db_port=db_port,
        reserved_databases=reserved_databases,
    )
    code, _stdout, _stderr = _run(runner, argv, timeout=3600.0)
    if code != 0:
        if temp.exists():
            temp.unlink()
        raise BackupError("PG_DUMP_FAILED")
    if not temp.is_file() or temp.stat().st_size == 0:
        if temp.exists():
            temp.unlink()
        raise BackupError("DUMP_EMPTY")
    os.chmod(temp, 0o600)
    os.replace(temp, target)
    stdout, present = verify_dump_list(
        target,
        pg_restore=pg_restore,
        runner=runner,
    )
    stamp = (
        now
        if isinstance(now, str) and now
        else datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    )
    return DumpManifest(
        manifest_version="1.0.0",
        database=database,
        artifact_name=target.name,
        artifact_sha256=sha256_file(target),
        artifact_bytes=target.stat().st_size,
        created_at=stamp,
        toc_table_count=len(
            [
                line
                for line in stdout.splitlines()
                if line.strip() and not line.lstrip().startswith(";")
            ]
        ),
        tables_present=present,
    )


def write_dump_manifest(manifest: DumpManifest, path: str | Path) -> Path:
    target = Path(path)
    if target.is_symlink():
        raise BackupError("MANIFEST_TARGET_UNSAFE")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    with open(temp, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(manifest.to_dict(), sort_keys=True, indent=2) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(temp, 0o600)
    os.replace(temp, target)
    return target


def build_restic_backup_command(
    staged_path: str | Path,
    *,
    tags: Sequence[str] = (DEFAULT_RESTIC_TAG,),
    restic: str = "restic",
    repository: str | None = None,
) -> list[str]:
    validated_tags = [validate_restic_tag(tag) for tag in tags]
    if not validated_tags:
        raise BackupError("RESTIC_TAG_REQUIRED")
    argv = [restic]
    if repository:
        if any(char.isspace() for char in repository) or repository.startswith("-"):
            raise BackupError("RESTIC_REPOSITORY_INVALID")
        argv.extend(["-r", repository])
    argv.extend(["backup", str(Path(staged_path))])
    for tag in validated_tags:
        argv.extend(["--tag", tag])
    argv.extend(["--json"])
    return argv


def build_restic_tag_command(
    snapshot_id: str,
    *,
    add: Sequence[str] = (DEFAULT_RESTIC_TAG,),
    remove: Sequence[str] = (),
    restic: str = "restic",
    repository: str | None = None,
) -> list[str]:
    if not isinstance(snapshot_id, str) or _SNAPSHOT_RE.fullmatch(snapshot_id) is None:
        raise BackupError("SNAPSHOT_INVALID")
    adds = [validate_restic_tag(tag) for tag in add]
    removes = [validate_restic_tag(tag) for tag in remove]
    if not adds and not removes:
        raise BackupError("RESTIC_TAG_REQUIRED")
    argv = [restic]
    if repository:
        if any(char.isspace() for char in repository) or repository.startswith("-"):
            raise BackupError("RESTIC_REPOSITORY_INVALID")
        argv.extend(["-r", repository])
    argv.append("tag")
    for tag in adds:
        argv.extend(["--add", tag])
    for tag in removes:
        argv.extend(["--remove", tag])
    argv.append(snapshot_id)
    return argv


@dataclass(frozen=True)
class StageResult:
    dump_sha256: str
    staged_dump: str
    manifest_path: str
    tag: str
    snapshot_id: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "status": "STAGED",
            "dump_sha256": self.dump_sha256,
            "staged_dump": self.staged_dump,
            "manifest_path": self.manifest_path,
            "tag": self.tag,
            "snapshot_id": self.snapshot_id,
        }


def stage_for_restic(
    dump_path: str | Path,
    *,
    staging_dir: str | Path,
    manifest: DumpManifest | None = None,
    tags: Sequence[str] = (DEFAULT_RESTIC_TAG,),
    restic: str = "restic",
    repository: str | None = None,
    run_backup: bool = True,
    runner: CommandRunner = _default_runner,
) -> StageResult:
    """Stage the dump plus manifest and optionally run the portable restic backup.

    ``run_backup=False`` performs staging only (for an external REDACTED
    sync/restic script).  An existing staging directory is never chmodded.
    """

    source = Path(dump_path)
    if not source.is_file() or source.is_symlink():
        raise BackupError("DUMP_UNAVAILABLE")
    if manifest is not None and manifest.artifact_sha256 != sha256_file(source):
        raise BackupError("DUMP_HASH_MISMATCH")
    staging = Path(staging_dir)
    if staging.is_symlink():
        raise BackupError("STAGING_DIR_UNSAFE")
    created = not staging.exists()
    staging.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not staging.is_dir():
        raise BackupError("STAGING_DIR_UNSAFE")
    if created:
        os.chmod(staging, 0o700)
    staged = staging / source.name
    temp = staging / f".{source.name}.{os.getpid()}.tmp"
    shutil.copyfile(source, temp)
    os.chmod(temp, 0o600)
    os.replace(temp, staged)
    artifact_sha = sha256_file(staged)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    if manifest is None:
        manifest = DumpManifest(
            manifest_version="1.0.0",
            database=DEFAULT_DATABASE,
            artifact_name=source.name,
            artifact_sha256=artifact_sha,
            artifact_bytes=staged.stat().st_size,
            created_at=now,
            toc_table_count=0,
            tables_present=(),
        )
    manifest = DumpManifest(
        manifest_version=manifest.manifest_version,
        database=manifest.database,
        artifact_name=manifest.artifact_name,
        artifact_sha256=artifact_sha,
        artifact_bytes=staged.stat().st_size,
        created_at=manifest.created_at,
        toc_table_count=manifest.toc_table_count,
        tables_present=manifest.tables_present,
    )
    manifest_path = write_dump_manifest(
        manifest, staging / f"{source.name}.manifest.json"
    )
    snapshot_id = None
    if run_backup:
        argv = build_restic_backup_command(
            staged, tags=tags, restic=restic, repository=repository
        )
        code, stdout, _stderr = _run(runner, argv, timeout=3600.0)
        if code != 0:
            raise BackupError("RESTIC_BACKUP_FAILED")
        for line in reversed(stdout.splitlines()):
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, Mapping):
                candidate = payload.get("snapshot_id") or payload.get("short_id")
                if isinstance(candidate, str) and _SNAPSHOT_RE.fullmatch(candidate):
                    snapshot_id = candidate
                    break
    return StageResult(
        dump_sha256=artifact_sha,
        staged_dump=str(staged),
        manifest_path=str(manifest_path),
        tag=validate_restic_tag(tags[0]),
        snapshot_id=snapshot_id,
    )


def tag_snapshot(
    snapshot_id: str,
    *,
    add: Sequence[str] = (DEFAULT_RESTIC_TAG,),
    remove: Sequence[str] = (),
    restic: str = "restic",
    repository: str | None = None,
    runner: CommandRunner = _default_runner,
) -> dict[str, object]:
    """Update REDACTED restic snapshot tags explicitly."""

    argv = build_restic_tag_command(
        snapshot_id, add=add, remove=remove, restic=restic, repository=repository
    )
    code, _stdout, _stderr = _run(runner, argv, timeout=300.0)
    if code != 0:
        raise BackupError("RESTIC_TAG_FAILED")
    return {
        "status": "TAGGED",
        "snapshot_id": snapshot_id,
        "added": list(add),
        "removed": list(remove),
    }


__all__ = [
    "BackupError",
    "DEFAULT_DATABASE",
    "DEFAULT_RESTIC_TAG",
    "DEFAULT_RESERVED_DATABASES",
    "DumpManifest",
    "REQUIRED_DUMP_TABLES",
    "StageResult",
    "build_pg_dump_command",
    "build_restic_backup_command",
    "build_restic_tag_command",
    "run_dump",
    "sha256_file",
    "stage_for_restic",
    "tag_snapshot",
    "validate_database_name",
    "validate_restic_tag",
    "verify_dump_list",
    "write_dump_manifest",
]
