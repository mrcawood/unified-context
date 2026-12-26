"""WP-I dedicated dump, verification, REDACTED staging and tag tests."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from unified_context_core.ops.backup import (
    DEFAULT_DATABASE,
    DEFAULT_RESTIC_TAG,
    BackupError,
    build_pg_dump_command,
    build_restic_backup_command,
    build_restic_tag_command,
    run_dump,
    sha256_file,
    stage_for_restic,
    tag_snapshot,
    validate_database_name,
    validate_restic_tag,
    verify_dump_list,
)

DUMP_BYTES = b"PGDMP-synthetic-custom-dump"
TOC = """;\n; Archive created at synthetic\n1234; 0 16384 TABLE public uc_generation postgres\n1235; 0 16384 TABLE public uc_document postgres\n1236; 0 16384 TABLE public uc_chunk postgres\n1237; 0 16384 TABLE public uc_activation postgres\n"""


class _Runner:
    def __init__(self, *, code: int = 0, stdout: str = TOC) -> None:
        self.code = code
        self.stdout = stdout
        self.commands: list[list[str]] = []

    def __call__(self, argv, *, timeout=300.0):
        self.commands.append(list(argv))
        if argv[0] == "pg_dump":
            output = argv[argv.index("--file") + 1]
            Path(output).write_bytes(DUMP_BYTES)
            return SimpleNamespace(returncode=self.code, stdout="", stderr="")
        if argv[0] == "pg_restore" and "--list" in argv:
            return SimpleNamespace(returncode=self.code, stdout=self.stdout, stderr="")
        if argv[0] == "restic":
            return SimpleNamespace(
                returncode=self.code,
                stdout='{"message_type":"summary","snapshot_id":"abcdef123456"}\n',
                stderr="",
            )
        return SimpleNamespace(returncode=self.code, stdout="", stderr="")


def test_dedicated_database_and_restic_tag_validation() -> None:
    assert validate_database_name("unified_context") == "unified_context"
    homelab_reserved = ("rag", "rag_homelab", "rag_personal", "postgres")
    for legacy in homelab_reserved:
        with pytest.raises(BackupError) as excinfo:
            validate_database_name(legacy, reserved_databases=homelab_reserved)
        assert excinfo.value.reason == "DATABASE_NOT_DEDICATED"
    # Core default reserves only generic PostgreSQL system databases; a
    # deployment must configure its legacy names explicitly.
    with pytest.raises(BackupError):
        validate_database_name("postgres")
    assert validate_database_name("rag") == "rag"
    with pytest.raises(BackupError):
        validate_database_name("bad name;drop")
    assert DEFAULT_DATABASE == "unified_context"
    assert DEFAULT_RESTIC_TAG == "unified-context"
    assert validate_restic_tag("uc-postgres-REDACTED") == "uc-postgres-REDACTED"
    with pytest.raises(BackupError):
        validate_restic_tag("bad tag")


def test_pg_dump_command_uses_dedicated_database_and_no_password_args(tmp_path: Path) -> None:
    output = tmp_path / "dump.pgdmp"
    argv = build_pg_dump_command(output, db_user="rag", db_host="db.example.test", db_port=5432)
    assert argv[:2] == ["pg_dump", "--format=custom"]
    assert argv[argv.index("--file") + 1] == str(output)
    assert argv[argv.index("--dbname") + 1] == "unified_context"
    assert not any("password" in item.lower() for item in argv)


def test_run_dump_verifies_toc_and_writes_manifest(tmp_path: Path) -> None:
    runner = _Runner()
    output = tmp_path / "backups" / "unified-context.dump"
    manifest = run_dump(output, runner=runner, now="2026-01-02T00:00:00+00:00")
    assert output.read_bytes() == DUMP_BYTES
    assert manifest.artifact_sha256 == sha256_file(output)
    assert manifest.artifact_bytes == len(DUMP_BYTES)
    assert manifest.database == "unified_context"
    assert manifest.toc_table_count == 4
    assert set(manifest.tables_present) == {
        "uc_generation",
        "uc_document",
        "uc_chunk",
        "uc_activation",
    }
    assert output.stat().st_mode & 0o077 == 0
    dump_commands = [cmd for cmd in runner.commands if cmd[0] == "pg_dump"]
    assert dump_commands and "--dbname" in dump_commands[0]
    assert "unified_context" in dump_commands[0]
    list_commands = [cmd for cmd in runner.commands if cmd[0] == "pg_restore"]
    assert list_commands and "--list" in list_commands[0]


def test_run_dump_fails_closed_on_empty_or_bad_toc(tmp_path: Path) -> None:
    class _EmptyRunner(_Runner):
        def __call__(self, argv, *, timeout=300.0):
            if argv[0] == "pg_dump":
                output = argv[argv.index("--file") + 1]
                Path(output).write_bytes(b"")
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return super().__call__(argv, timeout=timeout)

    with pytest.raises(BackupError) as excinfo:
        run_dump(tmp_path / "dump", runner=_EmptyRunner())
    assert excinfo.value.reason == "DUMP_EMPTY"
    with pytest.raises(BackupError) as excinfo:
        verify_dump_list(tmp_path / "missing", runner=_Runner())
    assert excinfo.value.reason == "DUMP_UNAVAILABLE"
    bad_toc = _Runner(stdout="1234; TABLE public uc_generation\n")
    dump = tmp_path / "exists.dump"
    dump.write_bytes(DUMP_BYTES)
    with pytest.raises(BackupError) as excinfo:
        verify_dump_list(dump, runner=bad_toc)
    assert excinfo.value.reason == "DUMP_TABLES_MISSING"


def test_d022_staging_copies_dump_manifest_and_restic_tag(tmp_path: Path) -> None:
    dump = tmp_path / "source" / "uc.dump"
    dump.parent.mkdir()
    dump.write_bytes(DUMP_BYTES)
    runner = _Runner()
    staging = tmp_path / "staging"
    result = stage_for_restic(
        dump,
        staging_dir=staging,
        tags=("uc-postgres-REDACTED",),
        runner=runner,
    )
    staged = Path(result.staged_dump)
    assert staged.read_bytes() == DUMP_BYTES
    assert staged.stat().st_mode & 0o077 == 0
    manifest = json.loads(Path(result.manifest_path).read_text())
    assert manifest["artifact_sha256"] == sha256_file(dump)
    assert manifest["database"] == "unified_context"
    assert result.tag == "uc-postgres-REDACTED"
    assert result.snapshot_id == "abcdef123456"
    backup_commands = [cmd for cmd in runner.commands if cmd[0] == "restic"]
    assert backup_commands
    argv = backup_commands[0]
    assert "backup" in argv
    assert "--tag" in argv
    assert argv[argv.index("--tag") + 1] == "uc-postgres-REDACTED"
    assert "--json" in argv


def test_d022_homelab_wrapper_and_config_record_expected_tag(repo_root: Path) -> None:
    config = json.loads(
        (repo_root / "examples" / "homelab" / "ops" / "ops-config.json").read_text()
    )
    assert config["database"] == "unified_context"
    assert config["restic_tag"] == "uc-postgres-REDACTED"
    script = (
        repo_root / "examples" / "homelab" / "scripts" / "uc-stage-dump.sh"
    ).read_text()
    assert "uc-postgres-REDACTED" in script
    dump_script = (
        repo_root / "examples" / "homelab" / "scripts" / "uc-dump.sh"
    ).read_text()
    assert "unified_context" in dump_script
    assert "--reserved-database" in dump_script
    tag_script = (
        repo_root / "examples" / "homelab" / "scripts" / "uc-tag-snapshot.sh"
    ).read_text()
    assert "ops tag-snapshot" in tag_script
    assert config["reserved_database_names"] == [
        "rag",
        "rag_homelab",
        "rag_personal",
        "postgres",
    ]


def test_stage_only_and_existing_staging_dir_mode_preserved(tmp_path: Path) -> None:
    dump = tmp_path / "source" / "uc.dump"
    dump.parent.mkdir()
    dump.write_bytes(DUMP_BYTES)
    staging = tmp_path / "shared-staging"
    staging.mkdir(mode=0o750)
    staging.chmod(0o750)
    runner = _Runner()
    result = stage_for_restic(
        dump,
        staging_dir=staging,
        tags=("uc-postgres-REDACTED",),
        runner=runner,
        run_backup=False,
    )
    assert result.snapshot_id is None
    assert staging.stat().st_mode & 0o777 == 0o750
    assert not any(cmd[0] == "restic" for cmd in runner.commands)
    assert Path(result.staged_dump).read_bytes() == DUMP_BYTES
    manifest = json.loads(Path(result.manifest_path).read_text())
    assert manifest["artifact_sha256"] == sha256_file(dump)


def test_restic_commands_and_tag_update(tmp_path: Path) -> None:
    argv = build_restic_backup_command(tmp_path / "x", repository="repo:test")
    assert argv[:3] == ["restic", "-r", "repo:test"]
    tag_argv = build_restic_tag_command(
        "abcdef123456", add=("uc-postgres-REDACTED",), remove=("rag-postgres-REDACTED",)
    )
    assert tag_argv[0] == "restic" and tag_argv[1] == "tag"
    assert "--add" in tag_argv and "--remove" in tag_argv
    runner = _Runner()
    report = tag_snapshot(
        "abcdef123456", add=("uc-postgres-REDACTED",), runner=runner
    )
    assert report["status"] == "TAGGED"
    assert runner.commands[-1][:2] == ["restic", "tag"]
    with pytest.raises(BackupError):
        tag_snapshot("not-a-snapshot", runner=runner)
