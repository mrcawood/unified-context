"""WP-I restore receipt producer/validator, tamper, renewal and drill tests."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from unified_context_core.ops.restore import (
    PostgresRestoreChecks,
    RestoreCheckResult,
    RestoreError,
    produce_restore_receipt,
    renew_restore_receipt,
    run_restore_drill,
    validate_receipt_document,
)
from unified_context_core.storage.receipts import (
    RestoreReceiptValidator,
    parse_restore_receipt,
)

DUMP_BYTES = b"PGDMP-synthetic-backup"
TOC = """1234; 0 16384 TABLE public uc_generation postgres
1235; 0 16384 TABLE public uc_document postgres
1236; 0 16384 TABLE public uc_chunk postgres
1237; 0 16384 TABLE public uc_activation postgres
"""
NOW = "2026-01-02T00:00:00+00:00"


class _Adapter:
    def __init__(self, result: RestoreCheckResult | None = None, toc: str = TOC) -> None:
        self.result = result or RestoreCheckResult("PASS", "PASS", 5, 9)
        self.toc = toc
        self.list_calls: list[Path] = []
        self.check_calls: list[str] = []

    def list_dump(self, dump_path: Path) -> str:
        self.list_calls.append(dump_path)
        return self.toc

    def check(self, restore_target: str) -> RestoreCheckResult:
        self.check_calls.append(restore_target)
        return self.result


def _dump(tmp_path: Path) -> Path:
    dump = tmp_path / "unified-context.dump"
    dump.write_bytes(DUMP_BYTES)
    return dump


def _produce(tmp_path: Path, adapter: _Adapter | None = None, **overrides):
    dump = _dump(tmp_path)
    receipts = tmp_path / "receipts"
    values = {
        "dump_path": dump,
        "source_build_id": "build-2026-01-02",
        "restore_target": "synthetic-restore-target",
        "owner": "synthetic-owner",
        "covered_store_ids": ["context-index"],
        "covered_realm_ids": ["homelab"],
        "receipts_dir": receipts,
        "adapter": adapter or _Adapter(),
        "verified_at": NOW,
        "ttl_seconds": 3600,
        "receipt_id": "receipt-canary-1",
    }
    values.update(overrides)
    return produce_restore_receipt(**values)


def test_receipt_contains_every_schema_field_from_real_dump(
    tmp_path: Path, repo_root: Path
) -> None:
    produced = _produce(tmp_path)
    assert produced.path is not None
    assert Path(produced.path).stat().st_mode & 0o077 == 0
    payload = json.loads(Path(produced.path).read_text())
    schema = json.loads(
        (repo_root / "contracts" / "restore-receipt.schema.json").read_text()
    )
    assert set(schema["required"]) == set(payload)
    store_required = set(schema["properties"]["store_checks"]["items"]["required"])
    assert store_required == set(payload["store_checks"][0])
    assert set(payload) == {
        "receipt_id",
        "covered_store_ids",
        "covered_realm_ids",
        "dump_artifact_sha256",
        "source_build_id",
        "restore_target",
        "verified_at",
        "expires_at",
        "document_count",
        "chunk_count",
        "integrity_check_result",
        "read_query_check_result",
        "owner",
        "signature_ref",
        "store_checks",
    }
    assert payload["dump_artifact_sha256"] == __import__("hashlib").sha256(DUMP_BYTES).hexdigest()
    assert payload["verified_at"] == NOW
    assert payload["expires_at"] == "2026-01-02T01:00:00+00:00"
    assert payload["document_count"] == 5
    assert payload["chunk_count"] == 9
    assert payload["integrity_check_result"] == "PASS"
    assert payload["read_query_check_result"] == "PASS"
    assert payload["signature_ref"] is None
    assert payload["store_checks"] == [
        {
            "store_id": "context-index",
            "realm_id": "homelab",
            "document_count": 5,
            "chunk_count": 9,
            "integrity_check": "PASS",
            "read_query_check": "PASS",
            "verified_at": NOW,
        }
    ]
    # Existing core validator accepts the produced receipt.
    loaded = RestoreReceiptValidator(restore_receipts_dir=tmp_path / "receipts").load(
        produced.path
    )
    outcome = RestoreReceiptValidator(restore_receipts_dir=tmp_path / "receipts").validate(
        loaded,
        ("context-index",),
        ("homelab",),
        "build-2026-01-02",
        NOW,
    )
    assert outcome.status == "READY"


def test_producer_fails_closed_on_checks_hash_and_schema(tmp_path: Path) -> None:
    dump = _dump(tmp_path)
    receipts = tmp_path / "receipts"
    with pytest.raises(RestoreError) as excinfo:
        produce_restore_receipt(
            dump_path=dump,
            source_build_id="build-1",
            restore_target="target",
            owner="owner",
            covered_store_ids=["context-index"],
            covered_realm_ids=["homelab"],
            receipts_dir=receipts,
            adapter=_Adapter(RestoreCheckResult("FAIL", "PASS", 1, 1)),
            verified_at=NOW,
        )
    assert excinfo.value.reason == "RESTORE_INTEGRITY_CHECK_FAILED"
    assert not any(receipts.glob("*.json"))

    with pytest.raises(RestoreError) as excinfo:
        produce_restore_receipt(
            dump_path=dump,
            source_build_id="build-1",
            restore_target="target",
            owner="owner",
            covered_store_ids=["context-index"],
            covered_realm_ids=["homelab"],
            receipts_dir=receipts,
            adapter=_Adapter(RestoreCheckResult("PASS", "FAIL", 1, 1)),
            verified_at=NOW,
        )
    assert excinfo.value.reason == "RESTORE_READ_QUERY_CHECK_FAILED"

    with pytest.raises(RestoreError) as excinfo:
        _produce(tmp_path, expected_dump_sha256="0" * 64)
    assert excinfo.value.reason == "DUMP_HASH_MISMATCH"

    with pytest.raises(RestoreError) as excinfo:
        _produce(tmp_path, adapter=_Adapter(toc="1234; TABLE public uc_document\n"))
    assert excinfo.value.reason == "DUMP_TABLES_MISSING"

    with pytest.raises(RestoreError) as excinfo:
        _produce(tmp_path, covered_store_ids=["context-index", "session-snapshots"])
    assert excinfo.value.reason == "STORE_COUNTS_REQUIRED"

    with pytest.raises(RestoreError) as excinfo:
        _produce(tmp_path, ttl_seconds=0)
    assert excinfo.value.reason == "TTL_INVALID"

    with pytest.raises(RestoreError) as excinfo:
        _produce(tmp_path, owner="bad;name")
    assert excinfo.value.reason == "FIELD_INVALID"


def test_tampered_receipt_is_rejected(tmp_path: Path) -> None:
    produced = _produce(tmp_path)
    path = Path(produced.path)
    original = json.loads(path.read_text())
    validator = RestoreReceiptValidator(restore_receipts_dir=tmp_path / "receipts")
    for index, mutate in enumerate(
        (
            lambda data: data.update(document_count=999),
            lambda data: data.update(integrity_check_result="FAIL"),
            lambda data: data.update(covered_realm_ids=["other"]),
            lambda data: data["store_checks"][0].update(chunk_count=123),
        )
    ):
        payload = json.loads(json.dumps(original))
        mutate(payload)
        tampered = tmp_path / "receipts" / f"tampered-{index}.json"
        tampered.write_text(json.dumps(payload))
        tampered.chmod(0o600)
        try:
            loaded = validator.load(tampered)
        except (ValueError, Exception):
            continue
        outcome = validator.validate(
            loaded, ("context-index",), ("homelab",), "build-2026-01-02", NOW
        )
        assert outcome.status != "READY", payload

    # Changing only the dump hash is caught against the real dump bytes by the
    # producer/drill expected-sha check.
    payload = json.loads(json.dumps(original))
    payload["receipt_id"] = "receipt-bad-hash"
    payload["dump_artifact_sha256"] = "e" * 64
    bad = tmp_path / "receipts" / "bad-hash.json"
    bad.write_text(json.dumps(payload))
    bad.chmod(0o600)
    with pytest.raises(RestoreError) as excinfo:
        produce_restore_receipt(
            dump_path=tmp_path / "unified-context.dump",
            source_build_id="build-2026-01-02",
            restore_target="synthetic-restore-target",
            owner="synthetic-owner",
            covered_store_ids=["context-index"],
            covered_realm_ids=["homelab"],
            receipts_dir=tmp_path / "receipts",
            adapter=_Adapter(),
            verified_at=NOW,
            receipt_id="receipt-check-sha",
            expected_dump_sha256="e" * 64,
        )
    assert excinfo.value.reason == "DUMP_HASH_MISMATCH"
    # Unknown fields are rejected by schema parsing.
    payload = json.loads(json.dumps(original))
    payload["extra"] = True
    bad.write_text(json.dumps(payload))
    bad.chmod(0o600)
    with pytest.raises(ValueError):
        validator.load(bad)


def test_expiry_and_renewal_reverify_dump(tmp_path: Path) -> None:
    produced = _produce(tmp_path)
    path = Path(produced.path)
    validator = RestoreReceiptValidator(restore_receipts_dir=tmp_path / "receipts")
    expired = validate_receipt_document(
        path,
        receipts_dir=tmp_path / "receipts",
        required_store_ids=["context-index"],
        required_realm_ids=["homelab"],
        source_build_id="build-2026-01-02",
        now="2026-01-03T00:00:00+00:00",
    )
    assert expired["status"] == "BLOCKED_STALE_RECEIPT"

    adapter = _Adapter()
    renewed = renew_restore_receipt(
        path,
        receipts_dir=tmp_path / "receipts",
        dump_path=tmp_path / "unified-context.dump",
        adapter=adapter,
        ttl_seconds=7200,
        now="2026-01-03T00:00:00+00:00",
        new_receipt_id="receipt-canary-2",
    )
    assert renewed.receipt_id == "receipt-canary-2"
    assert renewed.receipt.dump_artifact_sha256 == produced.receipt.dump_artifact_sha256
    assert renewed.path != str(path)
    assert Path(path).exists()
    outcome = validate_receipt_document(
        renewed.path,
        receipts_dir=tmp_path / "receipts",
        required_store_ids=["context-index"],
        required_realm_ids=["homelab"],
        source_build_id="build-2026-01-02",
        now="2026-01-03T00:00:00+00:00",
    )
    assert outcome["status"] == "READY"
    assert adapter.list_calls and adapter.check_calls

    # Renewal refuses a changed dump artifact.
    (tmp_path / "unified-context.dump").write_bytes(DUMP_BYTES + b"tamper")
    with pytest.raises(RestoreError) as excinfo:
        renew_restore_receipt(
            renewed.path,
            receipts_dir=tmp_path / "receipts",
            dump_path=tmp_path / "unified-context.dump",
            adapter=adapter,
            ttl_seconds=7200,
            now="2026-01-03T01:00:00+00:00",
            new_receipt_id="receipt-canary-3",
        )
    assert excinfo.value.reason == "DUMP_HASH_MISMATCH"


def test_postgres_check_adapter_queries_counts_integrity_and_read(tmp_path: Path) -> None:
    class _Runner:
        def __init__(self) -> None:
            self.commands: list[list[str]] = []

        def __call__(self, argv, *, timeout=300.0):
            self.commands.append(list(argv))
            if argv[0] == "psql":
                sql = argv[argv.index("--command") + 1]
                if "websearch_to_tsquery" in sql:
                    return SimpleNamespace(returncode=0, stdout="1\n", stderr="")
                return SimpleNamespace(returncode=0, stdout="1|5|9|0|1\n", stderr="")
            if argv[0] == "pg_restore":
                return SimpleNamespace(returncode=0, stdout=TOC, stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

    dump = _dump(tmp_path)
    runner = _Runner()
    checks = PostgresRestoreChecks(runner=runner, text_search_config="english")
    toc = checks.list_dump(dump)
    assert "uc_document" in toc
    result = checks.check("synthetic-target")
    assert result == RestoreCheckResult("PASS", "PASS", 5, 9)
    psql_commands = [cmd for cmd in runner.commands if cmd[0] == "psql"]
    assert len(psql_commands) == 2
    assert "uc_chunk" in psql_commands[0][psql_commands[0].index("--command") + 1]
    assert "english" in psql_commands[1][psql_commands[1].index("--command") + 1]
    assert not any("password" in item.lower() for cmd in runner.commands for item in cmd)


def test_restore_drill_is_non_destructive_and_always_drops(tmp_path: Path) -> None:
    dump = _dump(tmp_path)

    class _Runner:
        def __init__(self, restore_fail: bool = False) -> None:
            self.restore_fail = restore_fail
            self.commands: list[list[str]] = []

        def __call__(self, argv, *, timeout=300.0):
            self.commands.append(list(argv))
            if argv[0] == "pg_restore" and "--list" in argv:
                return SimpleNamespace(returncode=0, stdout=TOC, stderr="")
            if argv[0] == "createdb":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if argv[0] == "pg_restore" and "--dbname" in argv:
                return SimpleNamespace(
                    returncode=1 if self.restore_fail else 0, stdout="", stderr=""
                )
            if argv[0] == "dropdb":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if argv[0] == "psql":
                sql = argv[argv.index("--command") + 1]
                if "websearch_to_tsquery" in sql:
                    return SimpleNamespace(returncode=0, stdout="1\n", stderr="")
                return SimpleNamespace(returncode=0, stdout="1|5|9|0|1\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

    runner = _Runner()
    result = run_restore_drill(
        dump, adapter=_Adapter(), createdb="createdb", dropdb="dropdb", runner=runner
    )
    assert result.status == "PASS"
    assert result.production_touched is False
    assert result.cleaned_up is True
    assert result.restore_target.startswith("unified_context_drill_")
    assert result.restore_target != "unified_context"
    created = [cmd for cmd in runner.commands if cmd[0] == "createdb"]
    dropped = [cmd for cmd in runner.commands if cmd[0] == "dropdb"]
    assert created and dropped
    assert created[0][1] == result.restore_target
    assert dropped[0][1:] == ["--if-exists", result.restore_target]
    assert "--no-owner" in next(cmd for cmd in runner.commands if cmd[0] == "pg_restore" and "--dbname" in cmd)

    # A failed restore still drops the temporary database.
    failing = _Runner(restore_fail=True)
    failed = run_restore_drill(
        dump, adapter=_Adapter(), createdb="createdb", dropdb="dropdb", runner=failing
    )
    assert failed.status == "FAIL"
    assert failed.cleaned_up is True
    assert any(cmd[0] == "dropdb" for cmd in failing.commands)

    # Production targets are refused before any command runs.
    with pytest.raises(RestoreError) as excinfo:
        run_restore_drill(dump, restore_target="unified_context", runner=runner)
    assert excinfo.value.reason == "DRILL_TARGET_INVALID"
    with pytest.raises(RestoreError) as excinfo:
        run_restore_drill(dump, production_database="rag", runner=runner)
    assert excinfo.value.reason == "DATABASE_NOT_DEDICATED"
