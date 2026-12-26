"""WP-I restore receipt producer/validator, tamper, renewal and drill tests."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from unified_context_core.errors import CoreError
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
    verify_receipt_signature,
)

DUMP_BYTES = b"PGDMP-synthetic-backup"
TOC = """1234; 0 16384 TABLE public uc_generation postgres
1235; 0 16384 TABLE public uc_document postgres
1236; 0 16384 TABLE public uc_chunk postgres
1237; 0 16384 TABLE public uc_activation postgres
"""
NOW = "2026-01-02T00:00:00+00:00"
BUILD = "build-2026-01-02"


class _Adapter:
    def __init__(
        self,
        result: RestoreCheckResult | None = None,
        toc: str = TOC,
        *,
        active_build_id: str = BUILD,
        activation_present: bool = True,
    ) -> None:
        self.result = result or RestoreCheckResult(
            "PASS",
            "PASS",
            5,
            9,
            active_build_id=active_build_id,
            activation_present=activation_present,
        )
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


def _key(tmp_path: Path, value: bytes = b"operator-receipt-key") -> Path:
    key = tmp_path / "receipt.key"
    key.write_bytes(value)
    key.chmod(0o600)
    return key


def _produce(tmp_path: Path, adapter: _Adapter | None = None, **overrides):
    dump = _dump(tmp_path)
    receipts = tmp_path / "receipts"
    values = {
        "dump_path": dump,
        "source_build_id": BUILD,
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
    assert payload["signature_ref"].startswith("sha256:")
    assert verify_receipt_signature(
        payload, payload["signature_ref"], signing_key=None
    )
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
        BUILD,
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
            adapter=_Adapter(RestoreCheckResult("FAIL", "PASS", 1, 1, BUILD, True)),
            verified_at=NOW,
        )
    assert excinfo.value.reason == "RESTORE_INTEGRITY_CHECK_FAILED"
    assert not any(receipts.glob("*.json"))

    with pytest.raises(RestoreError) as excinfo:
        produce_restore_receipt(
            dump_path=dump,
            source_build_id=BUILD,
            restore_target="target",
            owner="owner",
            covered_store_ids=["context-index"],
            covered_realm_ids=["homelab"],
            receipts_dir=receipts,
            adapter=_Adapter(RestoreCheckResult("PASS", "FAIL", 1, 1, BUILD, True)),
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


def test_producer_rejects_empty_store_zero_read_and_wrong_active_build(
    tmp_path: Path,
) -> None:
    empty = RestoreCheckResult("PASS", "PASS", 0, 0, BUILD, True)
    with pytest.raises(RestoreError) as excinfo:
        _produce(tmp_path, adapter=_Adapter(empty))
    assert excinfo.value.reason == "RESTORE_STORE_EMPTY"

    with pytest.raises(RestoreError) as excinfo:
        _produce(
            tmp_path,
            adapter=_Adapter(RestoreCheckResult("PASS", "PASS", 5, 0, BUILD, True)),
        )
    assert excinfo.value.reason == "RESTORE_STORE_EMPTY"

    with pytest.raises(RestoreError) as excinfo:
        _produce(tmp_path, adapter=_Adapter(activation_present=False))
    assert excinfo.value.reason == "RESTORE_ACTIVATION_MISSING"

    with pytest.raises(RestoreError) as excinfo:
        _produce(tmp_path, adapter=_Adapter(active_build_id="victim-build"))
    assert excinfo.value.reason == "RESTORE_ACTIVE_BUILD_MISMATCH"

    # Configurable threshold: zero counts are allowed only with explicit 0.
    produced = _produce(tmp_path, adapter=_Adapter(empty), min_documents=0, min_chunks=0)
    assert produced.receipt.document_count == 0
    assert produced.receipt.chunk_count == 0


def test_tampered_receipt_is_rejected_after_signature_and_filename_binding(
    tmp_path: Path,
) -> None:
    produced = _produce(tmp_path)
    path = Path(produced.path)
    original = json.loads(path.read_text())
    validator = RestoreReceiptValidator(restore_receipts_dir=tmp_path / "receipts")

    # Partial field tampering under another filename is rejected by filename
    # binding (receipt_id no longer matches the path).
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
        with pytest.raises(CoreError) as excinfo:
            validator.load(tampered)
        assert excinfo.value.reason == "RECEIPT_FILENAME_MISMATCH"

    # Coherent field tampering (all fields changed consistently) under a
    # matching filename with the old signature fails authentication.
    payload = json.loads(json.dumps(original))
    payload["source_build_id"] = "victim-build"
    payload["dump_artifact_sha256"] = "e" * 64
    payload["document_count"] = 999
    payload["store_checks"][0]["document_count"] = 999
    payload["receipt_id"] = "receipt-victim"
    coherent = tmp_path / "receipts" / "receipt-victim.json"
    coherent.write_text(json.dumps(payload))
    coherent.chmod(0o600)
    loaded = validator.load(coherent)
    outcome = validator.validate(
        loaded, ("context-index",), ("homelab",), "victim-build", NOW
    )
    assert outcome.status == "BLOCKED_RESTORE_FAILURE"
    assert "RESTORE_RECEIPT_SIGNATURE_INVALID" in outcome.reason_codes

    # Renamed receipt with matching filename/id but stale signature is blocked.
    renamed = tmp_path / "receipts" / "receipt-renamed.json"
    renamed_payload = json.loads(json.dumps(original))
    renamed_payload["receipt_id"] = "receipt-renamed"
    renamed.write_text(json.dumps(renamed_payload))
    renamed.chmod(0o600)
    renamed_loaded = validator.load(renamed)
    renamed_outcome = validator.validate(
        renamed_loaded, ("context-index",), ("homelab",), BUILD, NOW
    )
    assert renamed_outcome.status == "BLOCKED_RESTORE_FAILURE"

    # Operator HMAC key: coherent tamper fails, and digest receipts are refused.
    key = _key(tmp_path)
    signed = _produce(tmp_path, receipt_id="receipt-hmac-1", key_file=key)
    assert signed.receipt.signature_ref.startswith("hmac-sha256:")
    key_validator = RestoreReceiptValidator(
        restore_receipts_dir=tmp_path / "receipts",
        signing_key=key.read_bytes().strip(),
    )
    signed_outcome = key_validator.validate(
        key_validator.load(signed.path),
        ("context-index",),
        ("homelab",),
        BUILD,
        NOW,
    )
    assert signed_outcome.status == "READY"
    no_key_outcome = validator.validate(
        validator.load(signed.path),
        ("context-index",),
        ("homelab",),
        BUILD,
        NOW,
    )
    assert no_key_outcome.status == "BLOCKED_RESTORE_FAILURE"
    coherent_payload = json.loads(Path(signed.path).read_text())
    coherent_payload["source_build_id"] = "victim-build"
    coherent_payload["document_count"] = 777
    coherent_payload["store_checks"][0]["document_count"] = 777
    coherent_payload["receipt_id"] = "receipt-victim-hmac"
    coherent_file = tmp_path / "receipts" / "receipt-victim-hmac.json"
    coherent_file.write_text(json.dumps(coherent_payload))
    coherent_file.chmod(0o600)
    blocked = key_validator.validate(
        key_validator.load(coherent_file),
        ("context-index",),
        ("homelab",),
        "victim-build",
        NOW,
    )
    assert blocked.status == "BLOCKED_RESTORE_FAILURE"

    # Unknown/duplicate receipt ids: a copy of an existing id under another
    # filename triggers duplicate-id detection.
    extra = tmp_path / "receipts" / "receipt-canary-1-copy.json"
    extra.write_text(Path(produced.path).read_text())
    extra.chmod(0o600)
    with pytest.raises(CoreError) as excinfo:
        validator.load(produced.path)
    assert excinfo.value.reason == "RECEIPT_ID_DUPLICATE"

    # Unknown fields are rejected by schema parsing.
    payload = json.loads(json.dumps(original))
    payload["extra"] = True
    bad = tmp_path / "receipts" / "receipt-canary-1.json.bad"
    bad.write_text(json.dumps(payload))
    bad.chmod(0o600)
    with pytest.raises(ValueError):
        # Filename mismatch happens after parse; parse rejects unknown fields.
        validator.load(bad)

    # Expected dump sha mismatch is enforced at production.
    with pytest.raises(RestoreError) as excinfo:
        produce_restore_receipt(
            dump_path=tmp_path / "unified-context.dump",
            source_build_id=BUILD,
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


def test_expiry_and_renewal_reverify_dump(tmp_path: Path) -> None:
    produced = _produce(tmp_path)
    path = Path(produced.path)
    expired = validate_receipt_document(
        path,
        receipts_dir=tmp_path / "receipts",
        required_store_ids=["context-index"],
        required_realm_ids=["homelab"],
        source_build_id=BUILD,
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
        source_build_id=BUILD,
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


def test_postgres_check_adapter_queries_counts_integrity_read_and_build(
    tmp_path: Path,
) -> None:
    class _Runner:
        def __init__(
            self,
            *,
            integrity_row: str = "1|5|9|0|1|build-2026-01-02",
            read_row: str = "1",
        ) -> None:
            self.integrity_row = integrity_row
            self.read_row = read_row
            self.commands: list[list[str]] = []

        def __call__(self, argv, *, timeout=300.0):
            self.commands.append(list(argv))
            if argv[0] == "psql":
                sql = argv[argv.index("--command") + 1]
                if "websearch_to_tsquery" in sql:
                    return SimpleNamespace(
                        returncode=0, stdout=self.read_row + "\n", stderr=""
                    )
                return SimpleNamespace(
                    returncode=0, stdout=self.integrity_row + "\n", stderr=""
                )
            if argv[0] == "pg_restore":
                return SimpleNamespace(returncode=0, stdout=TOC, stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

    dump = _dump(tmp_path)
    runner = _Runner()
    checks = PostgresRestoreChecks(runner=runner, text_search_config="english")
    toc = checks.list_dump(dump)
    assert "uc_document" in toc
    result = checks.check("synthetic-target")
    assert result == RestoreCheckResult(
        "PASS",
        "PASS",
        5,
        9,
        active_build_id=BUILD,
        activation_present=True,
    )
    psql_commands = [cmd for cmd in runner.commands if cmd[0] == "psql"]
    assert len(psql_commands) == 2
    assert "uc_chunk" in psql_commands[0][psql_commands[0].index("--command") + 1]
    assert "uc_activation" in psql_commands[0][psql_commands[0].index("--command") + 1]
    assert "english" in psql_commands[1][psql_commands[1].index("--command") + 1]
    assert not any("password" in item.lower() for cmd in runner.commands for item in cmd)

    # Empty store fails integrity and zero-hit read query fails.
    empty = PostgresRestoreChecks(
        runner=_Runner(integrity_row="1|0|0|0|0|", read_row="0")
    ).check("synthetic-target")
    assert empty.integrity_check == "FAIL"
    assert empty.read_query_check == "FAIL"
    assert empty.document_count == 0
    assert empty.activation_present is False

    zero_docs = PostgresRestoreChecks(
        runner=_Runner(integrity_row="1|0|9|0|1|build-2026-01-02")
    ).check("synthetic-target")
    assert zero_docs.integrity_check == "FAIL"

    no_activation = PostgresRestoreChecks(
        runner=_Runner(integrity_row="1|5|9|0|0|")
    ).check("synthetic-target")
    assert no_activation.integrity_check == "FAIL"
    assert no_activation.active_build_id is None

    zero_hit = PostgresRestoreChecks(runner=_Runner(read_row="0")).check(
        "synthetic-target"
    )
    assert zero_hit.read_query_check == "FAIL"

    customizable = PostgresRestoreChecks(
        runner=_Runner(integrity_row="1|0|0|0|1|build-2026-01-02"),
        min_documents=0,
        min_chunks=0,
    ).check("synthetic-target")
    assert customizable.integrity_check == "PASS"
    assert customizable.activation_present is True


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
                return SimpleNamespace(
                    returncode=0, stdout="1|5|9|0|1|build-2026-01-02\n", stderr=""
                )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

    runner = _Runner()
    result = run_restore_drill(
        dump, adapter=_Adapter(), createdb="createdb", dropdb="dropdb", runner=runner
    )
    assert result.status == "PASS"
    assert result.production_touched is False
    assert result.production_data_mutated is False
    assert result.shared_cluster_target is True
    assert "production database itself was never targeted" in result.to_dict()[
        "production_touched_semantics"
    ]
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
        run_restore_drill(dump, production_database="postgres", runner=runner)
    assert excinfo.value.reason == "DATABASE_NOT_DEDICATED"
    with pytest.raises(RestoreError) as excinfo:
        run_restore_drill(
            dump,
            production_database="rag",
            reserved_databases=("rag", "rag_homelab", "rag_personal"),
            runner=runner,
        )
    assert excinfo.value.reason == "DATABASE_NOT_DEDICATED"
