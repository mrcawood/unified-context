"""Restore-receipt producer/validator helpers and non-destructive restore drill.

The receipt writer fills every field required by
``contracts/restore-receipt.schema.json`` from the real dump artifact
(sha256 over the actual bytes), a ``pg_restore --list`` check, an integrity
check, and a read-query check.  It fails closed unless all checks pass.

The restore drill only ever targets a freshly named temporary database and
drops it in a ``finally`` block; the production database name is rejected.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Callable, Mapping, Protocol, Sequence
import uuid

from ..config import (
    validate_restore_receipt_file,
    validate_restore_receipts_directory,
)
from ..errors import CoreError
from ..models import RestoreReceipt, RestoreStoreCheck
from ..policy.base import validate_text_search_config
from ..storage.receipts import (
    RestoreReceiptValidator,
    compute_receipt_signature,
    load_receipt_signing_key,
    parse_restore_receipt,
    verify_receipt_signature,
)
from .backup import (
    DEFAULT_DATABASE,
    REQUIRED_DUMP_TABLES,
    BackupError,
    _default_runner,
    _run,
    sha256_file,
    validate_database_name,
    verify_dump_list,
)

RESTORE_RECEIPT_SCHEMA = "urn:unified-context:core:restore-receipt:1.0.0"
DEFAULT_TTL_SECONDS = 86_400
MAX_TTL_SECONDS = 366 * 86_400
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_FILE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_DRILL_TARGET_RE = re.compile(r"^unified_context_drill_[a-z0-9_]{6,40}$")
_OWNER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
CommandRunner = Callable[..., object]

_RECEIPT_FIELDS = (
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
)


class RestoreError(Exception):
    def __init__(self, reason: str, message: str = "restore operation failed") -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message

    def to_dict(self) -> dict[str, str]:
        return {"error": self.reason, "message": self.message}


def _field(value: object, field_name: str, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise RestoreError("FIELD_INVALID", f"{field_name} is invalid")
    return value


def _string_list(values: Sequence[str], field_name: str) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple)) or not values:
        raise RestoreError("FIELD_INVALID", f"{field_name} must be non-empty")
    result: list[str] = []
    for value in values:
        clean = _field(value, field_name, _ID_RE)
        if clean not in result:
            result.append(clean)
    return tuple(result)


def _parse_iso(value: str | datetime | None, field_name: str) -> datetime:
    if value is None:
        parsed = datetime.now(timezone.utc)
    elif isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise RestoreError("TIME_INVALID", f"{field_name} is invalid") from exc
    else:
        raise RestoreError("TIME_INVALID", f"{field_name} is invalid")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).replace(microsecond=0)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat()


@dataclass(frozen=True)
class RestoreCheckResult:
    integrity_check: str
    read_query_check: str
    document_count: int
    chunk_count: int
    active_build_id: str | None = None
    activation_present: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "integrity_check": self.integrity_check,
            "read_query_check": self.read_query_check,
            "document_count": self.document_count,
            "chunk_count": self.chunk_count,
            "active_build_id": self.active_build_id,
            "activation_present": self.activation_present,
        }


class RestoreCheckAdapter(Protocol):
    def list_dump(self, dump_path: Path) -> str: ...

    def check(self, restore_target: str) -> RestoreCheckResult: ...


@dataclass(frozen=True)
class PostgresRestoreChecks:
    """Default adapter using ``pg_restore`` and ``psql`` argv commands."""

    runner: CommandRunner = _default_runner
    pg_restore: str = "pg_restore"
    psql: str = "psql"
    text_search_config: str = "english"
    min_documents: int = 1
    min_chunks: int = 1
    read_query_term: str = "decision"

    def __post_init__(self) -> None:
        validate_text_search_config(self.text_search_config)
        for name in ("min_documents", "min_chunks"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise RestoreError("CHECK_THRESHOLD_INVALID", f"{name} is invalid")
        term = self.read_query_term
        if (
            not isinstance(term, str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", term) is None
        ):
            raise RestoreError("READ_QUERY_TERM_INVALID", "read_query_term is invalid")

    def list_dump(self, dump_path: Path) -> str:
        stdout, _present = verify_dump_list(
            dump_path,
            pg_restore=self.pg_restore,
            REDACTED,
            runner=self.runner,
        )
        return stdout

    def _psql(self, target: str, sql: str) -> tuple[int, str]:
        argv = [
            self.psql,
            "--no-psqlrc",
            "--tuples-only",
            "--no-align",
            "--field-separator",
            "|",
            "--command",
            sql,
            "--dbname",
            target,
        ]
        code, stdout, _stderr = _run(self.runner, argv, timeout=300.0)
        return code, stdout.strip()

    def check(self, restore_target: str) -> RestoreCheckResult:
        integrity_sql = (
            "SELECT "
            "(SELECT count(*) FROM public.uc_generation), "
            "(SELECT count(*) FROM public.uc_document), "
            "(SELECT count(*) FROM public.uc_chunk), "
            "(SELECT count(*) FROM public.uc_chunk c "
            "LEFT JOIN public.uc_document d "
            "ON d.generation_id = c.generation_id "
            "AND d.uri = c.document_uri "
            "WHERE d.uri IS NULL), "
            "(SELECT count(*) FROM public.uc_activation), "
            "COALESCE((SELECT active_build_id FROM public.uc_activation WHERE id = 1), '');"
        )
        read_sql = (
            "SELECT count(*) FROM (SELECT 1 FROM public.uc_document "
            f"WHERE tsv @@ websearch_to_tsquery('{self.text_search_config}'::regconfig, "
            f"'{self.read_query_term}') LIMIT 1) AS q;"
        )
        code, stdout = self._psql(restore_target, integrity_sql)
        integrity = "FAIL"
        documents = 0
        chunks = 0
        active_build_id: str | None = None
        activation_present = False
        if code == 0:
            row = next(
                (line for line in stdout.splitlines() if line.count("|") >= 5),
                "",
            )
            parts = [part.strip() for part in row.split("|")]
            if len(parts) >= 6 and all(part.isdigit() for part in parts[:5]):
                generations, documents, chunks, orphans, activations = (
                    int(part) for part in parts[:5]
                )
                active_build_id = parts[5] or None
                activation_present = activations >= 1
                if (
                    generations >= 1
                    and orphans == 0
                    and documents >= self.min_documents
                    and chunks >= self.min_chunks
                    and activation_present
                ):
                    integrity = "PASS"
        read_code, read_out = self._psql(restore_target, read_sql)
        read_value = read_out.splitlines()[0].strip() if read_out else ""
        read_query = (
            "PASS"
            if read_code == 0 and read_value.isdigit() and int(read_value) > 0
            else "FAIL"
        )
        return RestoreCheckResult(
            integrity_check=integrity,
            read_query_check=read_query,
            document_count=documents if isinstance(documents, int) else 0,
            chunk_count=chunks if isinstance(chunks, int) else 0,
            active_build_id=active_build_id,
            activation_present=activation_present,
        )


@dataclass(frozen=True)
class ProducedReceipt:
    receipt_id: str
    path: str | None
    receipt: RestoreReceipt
    payload: Mapping[str, object]

    def to_dict(self) -> dict[str, object]:
        return {
            "status": "PRODUCED",
            "receipt_id": self.receipt_id,
            "path": self.path,
            "receipt": dict(self.payload),
        }


def _write_receipt_atomic(
    payload: Mapping[str, object],
    receipts_dir: str | Path,
    receipt_id: str,
    *,
    overwrite: bool = False,
) -> Path:
    directory = Path(receipts_dir)
    if directory.exists() or directory.is_symlink():
        if directory.is_symlink() or not directory.is_dir():
            raise RestoreError("RECEIPTS_DIR_UNSAFE")
        try:
            validate_restore_receipts_directory(directory)
        except CoreError as exc:
            raise RestoreError("RECEIPTS_DIR_UNSAFE") from exc
    else:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(directory, 0o700)
    target = directory / f"{receipt_id}.json"
    if target.exists() and not overwrite:
        raise RestoreError("RECEIPT_EXISTS")
    if target.is_symlink():
        raise RestoreError("RECEIPT_PATH_UNSAFE")
    temp = directory / f".{receipt_id}.{os.getpid()}.tmp"
    data = json.dumps(dict(payload), sort_keys=True, indent=2) + "\n"
    with open(temp, "w", encoding="utf-8") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(temp, 0o600)
    os.replace(temp, target)
    return target


def _check_result(result: object) -> RestoreCheckResult:
    if isinstance(result, RestoreCheckResult):
        return result
    integrity = getattr(result, "integrity_check", None)
    read_query = getattr(result, "read_query_check", None)
    documents = getattr(result, "document_count", None)
    chunks = getattr(result, "chunk_count", None)
    active_build_id = getattr(result, "active_build_id", None)
    activation_present = getattr(result, "activation_present", False)
    for name, value in (
        ("integrity_check", integrity),
        ("read_query_check", read_query),
    ):
        if value not in {"PASS", "FAIL"}:
            raise RestoreError("CHECK_RESULT_INVALID", f"{name} is invalid")
    for name, value in (("document_count", documents), ("chunk_count", chunks)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise RestoreError("CHECK_RESULT_INVALID", f"{name} is invalid")
    if active_build_id is not None:
        active_build_id = _field(active_build_id, "active_build_id", _ID_RE)
    if not isinstance(activation_present, bool):
        raise RestoreError("CHECK_RESULT_INVALID", "activation_present is invalid")
    return RestoreCheckResult(
        integrity_check=str(integrity),
        read_query_check=str(read_query),
        document_count=int(documents),
        chunk_count=int(chunks),
        active_build_id=active_build_id,
        activation_present=activation_present,
    )


def _build_store_checks(
    *,
    stores: tuple[str, ...],
    realms: tuple[str, ...],
    result: RestoreCheckResult,
    verified_at: str,
    per_store_counts: Mapping[str, object] | None,
) -> tuple[tuple[RestoreStoreCheck, ...], int, int]:
    checks: list[RestoreStoreCheck] = []
    allocation: dict[str, tuple[int, int]] = {}
    if len(stores) == 1:
        allocation[stores[0]] = (result.document_count, result.chunk_count)
        total_documents = result.document_count
        total_chunks = result.chunk_count
    else:
        if not isinstance(per_store_counts, Mapping):
            raise RestoreError("STORE_COUNTS_REQUIRED")
        total_documents = 0
        total_chunks = 0
        for store in stores:
            entry = per_store_counts.get(store)
            if not isinstance(entry, Mapping):
                raise RestoreError("STORE_COUNTS_REQUIRED")
            documents = entry.get("document_count")
            chunks = entry.get("chunk_count")
            if (
                isinstance(documents, bool)
                or not isinstance(documents, int)
                or documents < 0
                or isinstance(chunks, bool)
                or not isinstance(chunks, int)
                or chunks < 0
            ):
                raise RestoreError("STORE_COUNTS_INVALID")
            allocation[store] = (documents, chunks)
            total_documents += documents
            total_chunks += chunks
        if total_documents != result.document_count or total_chunks != result.chunk_count:
            raise RestoreError("STORE_COUNTS_MISMATCH")
        if len(realms) != 1:
            raise RestoreError("STORE_COUNTS_MULTI_REALM_UNSUPPORTED")
    for store in stores:
        documents, chunks = allocation[store]
        for realm in realms:
            checks.append(
                RestoreStoreCheck(
                    store_id=store,
                    realm_id=realm,
                    document_count=documents,
                    chunk_count=chunks,
                    integrity_check=result.integrity_check,
                    read_query_check=result.read_query_check,
                    verified_at=verified_at,
                )
            )
    return tuple(checks), total_documents, total_chunks


def _validate_minimum(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise RestoreError("CHECK_THRESHOLD_INVALID", f"{name} is invalid")
    return value


def _resolve_signing_key(
    signing_key: bytes | None, key_file: str | Path | None
) -> bytes | None:
    if signing_key is not None and key_file is not None:
        raise RestoreError("SIGNING_KEY_INVALID", "provide signing_key or key_file, not both")
    if key_file is not None:
        try:
            return load_receipt_signing_key(key_file)
        except CoreError as exc:
            raise RestoreError(exc.reason or "RECEIPT_KEY_UNAVAILABLE") from exc
    if signing_key is not None:
        if not isinstance(signing_key, (bytes, bytearray)) or not bytes(signing_key):
            raise RestoreError("SIGNING_KEY_INVALID", "signing key must be non-empty bytes")
        return bytes(signing_key)
    return None


def produce_restore_receipt(
    *,
    dump_path: str | Path,
    source_build_id: str,
    restore_target: str,
    owner: str,
    covered_store_ids: Sequence[str],
    covered_realm_ids: Sequence[str],
    receipts_dir: str | Path,
    adapter: object = None,
    runner: CommandRunner = _default_runner,
    pg_restore: str = "pg_restore",
    psql: str = "psql",
    text_search_config: str = "english",
    verified_at: str | datetime | None = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    receipt_id: str | None = None,
    signature_ref: str | None = None,
    expected_dump_sha256: str | None = None,
    per_store_counts: Mapping[str, object] | None = None,
    min_documents: int = 1,
    min_chunks: int = 1,
    signing_key: bytes | None = None,
    key_file: str | Path | None = None,
    write: bool = True,
    overwrite: bool = False,
) -> ProducedReceipt:
    """Produce and validate a restore receipt from a real dump and checks."""

    dump = Path(dump_path)
    if not dump.is_file() or dump.is_symlink():
        raise RestoreError("DUMP_UNAVAILABLE")
    build_id = _field(source_build_id, "source_build_id", _ID_RE)
    target_name = _field(restore_target, "restore_target", _TARGET_RE)
    owner_value = _field(owner, "owner", _OWNER_RE)
    stores = _string_list(covered_store_ids, "covered_store_ids")
    realms = _string_list(covered_realm_ids, "covered_realm_ids")
    min_docs = _validate_minimum("min_documents", min_documents)
    min_chunks_value = _validate_minimum("min_chunks", min_chunks)
    signing = _resolve_signing_key(signing_key, key_file)
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int):
        raise RestoreError("TTL_INVALID")
    if not 1 <= ttl_seconds <= MAX_TTL_SECONDS:
        raise RestoreError("TTL_INVALID")
    verified_dt = _parse_iso(verified_at, "verified_at")
    expires_dt = verified_dt + timedelta(seconds=ttl_seconds)
    if expires_dt <= verified_dt:
        raise RestoreError("TTL_INVALID")
    verified_iso = _iso(verified_dt)
    expires_iso = _iso(expires_dt)
    signature_label: str | None = None
    if signature_ref is not None:
        if not isinstance(signature_ref, str) or not signature_ref or len(signature_ref) > 192:
            raise RestoreError("SIGNATURE_REF_INVALID")
        if any(ord(char) < 32 or ord(char) == 127 for char in signature_ref):
            raise RestoreError("SIGNATURE_REF_INVALID")
        if "|" in signature_ref:
            raise RestoreError("SIGNATURE_REF_INVALID")
        signature_label = signature_ref
    if receipt_id is None:
        receipt_id = (
            f"rcpt-{verified_dt.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
        )
    receipt_id_value = _field(receipt_id, "receipt_id", _FILE_ID_RE)
    if expected_dump_sha256 is not None:
        if not isinstance(expected_dump_sha256, str) or _SHA_RE.fullmatch(
            expected_dump_sha256
        ) is None:
            raise RestoreError("EXPECTED_SHA_INVALID")
    try:
        dump_sha = sha256_file(dump)
    except BackupError as exc:
        raise RestoreError(exc.reason) from exc
    if expected_dump_sha256 is not None and dump_sha != expected_dump_sha256:
        raise RestoreError("DUMP_HASH_MISMATCH")
    check_adapter = adapter or PostgresRestoreChecks(
        runner=runner,
        pg_restore=pg_restore,
        psql=psql,
        text_search_config=text_search_config,
        min_documents=min_docs,
        min_chunks=min_chunks_value,
    )
    list_dump = getattr(check_adapter, "list_dump", None)
    check_method = getattr(check_adapter, "check", None)
    if not callable(list_dump) or not callable(check_method):
        raise RestoreError("ADAPTER_INVALID")
    try:
        toc = list_dump(dump)
    except (RestoreError, BackupError, CoreError) as exc:
        reason = getattr(exc, "reason", "") or "DUMP_LIST_FAILED"
        raise RestoreError(reason) from exc
    if not isinstance(toc, str) or not toc.strip():
        raise RestoreError("DUMP_LIST_EMPTY")
    for table in REQUIRED_DUMP_TABLES:
        if re.search(rf"\b{re.escape(table)}\b", toc) is None:
            raise RestoreError("DUMP_TABLES_MISSING")
    try:
        raw_check = check_method(target_name)
    except (RestoreError, BackupError, CoreError) as exc:
        reason = getattr(exc, "reason", "") or "RESTORE_CHECK_FAILED"
        raise RestoreError(reason) from exc
    result = _check_result(raw_check)
    if result.integrity_check != "PASS":
        raise RestoreError("RESTORE_INTEGRITY_CHECK_FAILED")
    if result.read_query_check != "PASS":
        raise RestoreError("RESTORE_READ_QUERY_CHECK_FAILED")
    if result.document_count < min_docs or result.chunk_count < min_chunks_value:
        raise RestoreError("RESTORE_STORE_EMPTY")
    if not result.activation_present:
        raise RestoreError("RESTORE_ACTIVATION_MISSING")
    if result.active_build_id != build_id:
        raise RestoreError("RESTORE_ACTIVE_BUILD_MISMATCH")
    store_checks, document_count, chunk_count = _build_store_checks(
        stores=stores,
        realms=realms,
        result=result,
        verified_at=verified_iso,
        per_store_counts=per_store_counts,
    )
    payload: dict[str, object] = {
        "receipt_id": receipt_id_value,
        "covered_store_ids": list(stores),
        "covered_realm_ids": list(realms),
        "dump_artifact_sha256": dump_sha,
        "source_build_id": build_id,
        "restore_target": target_name,
        "verified_at": verified_iso,
        "expires_at": expires_iso,
        "document_count": document_count,
        "chunk_count": chunk_count,
        "integrity_check_result": result.integrity_check,
        "read_query_check_result": result.read_query_check,
        "owner": owner_value,
        "signature_ref": None,
        "store_checks": [check.to_dict() for check in store_checks],
    }
    token = compute_receipt_signature(payload, signing_key=signing)
    payload["signature_ref"] = (
        f"{signature_label}|{token}" if signature_label is not None else token
    )
    if tuple(payload) != _RECEIPT_FIELDS:
        raise RestoreError("RECEIPT_FIELDS_INVALID")
    try:
        receipt = parse_restore_receipt(payload)
    except (TypeError, ValueError) as exc:
        raise RestoreError("RECEIPT_SCHEMA_INVALID") from exc
    if not verify_receipt_signature(
        receipt.to_dict(), receipt.signature_ref, signing_key=signing
    ):
        raise RestoreError("RECEIPT_SIGNATURE_INVALID")
    path: Path | None = None
    if write:
        path = _write_receipt_atomic(
            payload, receipts_dir, receipt_id_value, overwrite=overwrite
        )
        try:
            validate_restore_receipt_file(path, restore_receipts_dir=receipts_dir)
        except CoreError as exc:
            path.unlink(missing_ok=True)
            raise RestoreError("RECEIPT_FILE_UNSAFE") from exc
    return ProducedReceipt(
        receipt_id=receipt.receipt_id,
        path=str(path) if path is not None else None,
        receipt=receipt,
        payload=payload,
    )


def renew_restore_receipt(
    receipt_path: str | Path,
    *,
    receipts_dir: str | Path,
    dump_path: str | Path,
    adapter: object = None,
    runner: CommandRunner = _default_runner,
    pg_restore: str = "pg_restore",
    psql: str = "psql",
    text_search_config: str = "english",
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    now: str | datetime | None = None,
    new_receipt_id: str | None = None,
    min_documents: int = 1,
    min_chunks: int = 1,
    signing_key: bytes | None = None,
    key_file: str | Path | None = None,
    write: bool = True,
) -> ProducedReceipt:
    """Re-verify and renew an existing receipt without modifying the original."""

    signing = _resolve_signing_key(signing_key, key_file)
    validator = RestoreReceiptValidator(
        restore_receipts_dir=receipts_dir, signing_key=signing
    )
    try:
        existing = validator.load(receipt_path)
    except (CoreError, OSError, ValueError, TypeError) as exc:
        raise RestoreError("RECEIPT_INVALID") from exc
    if not verify_receipt_signature(
        existing.to_dict(), existing.signature_ref, signing_key=signing
    ):
        raise RestoreError("RECEIPT_SIGNATURE_INVALID")
    per_store_counts: dict[str, dict[str, int]] | None = None
    unique_stores = tuple(dict.fromkeys(c.store_id for c in existing.store_checks))
    if len(unique_stores) > 1:
        per_store_counts = {}
        for store in unique_stores:
            checks = [check for check in existing.store_checks if check.store_id == store]
            per_store_counts[store] = {
                "document_count": checks[0].document_count if checks else 0,
                "chunk_count": checks[0].chunk_count if checks else 0,
            }
    verified_dt = _parse_iso(now, "now")
    return produce_restore_receipt(
        dump_path=dump_path,
        source_build_id=existing.source_build_id,
        restore_target=existing.restore_target,
        owner=existing.owner,
        covered_store_ids=existing.covered_store_ids,
        covered_realm_ids=existing.covered_realm_ids,
        receipts_dir=receipts_dir,
        adapter=adapter,
        runner=runner,
        pg_restore=pg_restore,
        psql=psql,
        text_search_config=text_search_config,
        verified_at=verified_dt,
        ttl_seconds=ttl_seconds,
        receipt_id=new_receipt_id,
        signature_ref=None,
        expected_dump_sha256=existing.dump_artifact_sha256,
        per_store_counts=per_store_counts,
        min_documents=min_documents,
        min_chunks=min_chunks,
        signing_key=signing,
        write=write,
    )


def validate_receipt_document(
    receipt_path: str | Path,
    *,
    receipts_dir: str | Path,
    required_store_ids: Sequence[str],
    required_realm_ids: Sequence[str],
    source_build_id: str,
    now: str | datetime,
    signing_key: bytes | None = None,
    key_file: str | Path | None = None,
) -> dict[str, object]:
    """Load and validate a receipt against prune-gate coverage and freshness."""

    signing = _resolve_signing_key(signing_key, key_file)
    validator = RestoreReceiptValidator(
        restore_receipts_dir=receipts_dir, signing_key=signing
    )
    try:
        receipt = validator.load(receipt_path)
    except CoreError as exc:
        return {"status": "BLOCKED", "reason": exc.reason or exc.code, "receipt_id": None}
    except (OSError, ValueError, TypeError):
        return {"status": "BLOCKED", "reason": "RESTORE_RECEIPT_INVALID", "receipt_id": None}
    outcome = validator.validate(
        receipt,
        tuple(required_store_ids),
        tuple(required_realm_ids),
        source_build_id,
        _iso(_parse_iso(now, "now")),
    )
    payload = outcome.to_dict()
    payload["receipt"] = receipt.to_dict()
    return payload


@dataclass(frozen=True)
class RestoreDrillResult:
    drill_id: str
    dump_artifact_sha256: str
    restore_target: str
    list_check: str
    integrity_check_result: str
    read_query_check_result: str
    document_count: int
    chunk_count: int
    cleaned_up: bool
    production_touched: bool
    status: str
    reasons: tuple[str, ...]
    production_data_mutated: bool = False
    shared_cluster_target: bool = True

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": "1.0.0",
            "kind": "restore-drill-result",
            "drill_id": self.drill_id,
            "dump_artifact_sha256": self.dump_artifact_sha256,
            "restore_target": self.restore_target,
            "list_check": self.list_check,
            "integrity_check_result": self.integrity_check_result,
            "read_query_check_result": self.read_query_check_result,
            "document_count": self.document_count,
            "chunk_count": self.chunk_count,
            "cleaned_up": self.cleaned_up,
            "production_touched": self.production_touched,
            "production_data_mutated": self.production_data_mutated,
            "shared_cluster_target": self.shared_cluster_target,
            "production_touched_semantics": (
                "False means the production database itself was never targeted or "
                "modified; the temporary drill database is created and dropped in "
                "the same PostgreSQL cluster (shared_cluster_target=true)."
            ),
            "status": self.status,
            "reasons": list(self.reasons),
        }


def run_restore_drill(
    dump_path: str | Path,
    *,
    production_database: str = DEFAULT_DATABASE,
    restore_target: str | None = None,
    adapter: object = None,
    pg_restore: str = "pg_restore",
    createdb: str = "createdb",
    dropdb: str = "dropdb",
    psql: str = "psql",
    text_search_config: str = "english",
    reserved_databases: Sequence[str] = (),
    runner: CommandRunner = _default_runner,
) -> RestoreDrillResult:
    """Restore into a temporary database, run checks, and always drop it."""

    try:
        production = validate_database_name(
            production_database, reserved_databases=reserved_databases
        )
    except BackupError as exc:
        raise RestoreError(exc.reason) from exc
    drill_id = uuid.uuid4().hex[:12]
    if restore_target is None:
        target_name = f"unified_context_drill_{drill_id}"
    else:
        if _DRILL_TARGET_RE.fullmatch(restore_target) is None:
            raise RestoreError("DRILL_TARGET_INVALID")
        target_name = restore_target
    if target_name == production or target_name == DEFAULT_DATABASE:
        raise RestoreError("DRILL_TARGET_IS_PRODUCTION")
    dump = Path(dump_path)
    try:
        dump_sha = sha256_file(dump)
    except BackupError as exc:
        raise RestoreError(exc.reason) from exc
    reasons: list[str] = []
    list_check = "FAIL"
    try:
        verify_dump_list(dump, pg_restore=pg_restore, runner=runner)
        list_check = "PASS"
    except BackupError as exc:
        reasons.append(exc.reason)
    created = False
    cleaned_up = True
    result = RestoreCheckResult("FAIL", "FAIL", 0, 0)
    try:
        if list_check != "PASS":
            raise RestoreError("DUMP_LIST_FAILED")
        code, _stdout, _stderr = _run(runner, [createdb, target_name], timeout=300.0)
        if code != 0:
            reasons.append("CREATEDB_FAILED")
            raise RestoreError("CREATEDB_FAILED")
        created = True
        code, _stdout, _stderr = _run(
            runner,
            [
                pg_restore,
                "--no-owner",
                "--no-privileges",
                "--exit-on-error",
                "--dbname",
                target_name,
                str(dump),
            ],
            timeout=3600.0,
        )
        if code != 0:
            reasons.append("PG_RESTORE_FAILED")
            raise RestoreError("PG_RESTORE_FAILED")
        check_adapter = adapter or PostgresRestoreChecks(
            runner=runner,
            pg_restore=pg_restore,
            psql=psql,
            text_search_config=text_search_config,
        )
        try:
            result = _check_result(check_adapter.check(target_name))
        except Exception:
            reasons.append("RESTORE_CHECK_FAILED")
            result = RestoreCheckResult("FAIL", "FAIL", 0, 0)
    except RestoreError:
        pass
    finally:
        if created:
            drop_code, _stdout, _stderr = _run(
                runner, [dropdb, "--if-exists", target_name], timeout=300.0
            )
            if drop_code != 0:
                cleaned_up = False
                reasons.append("DROPDB_FAILED")
    if result.integrity_check != "PASS":
        reasons.append("INTEGRITY_CHECK_FAILED")
    if result.read_query_check != "PASS":
        reasons.append("READ_QUERY_CHECK_FAILED")
    status = (
        "PASS"
        if list_check == "PASS"
        and result.integrity_check == "PASS"
        and result.read_query_check == "PASS"
        and cleaned_up
        and not reasons
        else "FAIL"
    )
    return RestoreDrillResult(
        drill_id=drill_id,
        dump_artifact_sha256=dump_sha,
        restore_target=target_name,
        list_check=list_check,
        integrity_check_result=result.integrity_check,
        read_query_check_result=result.read_query_check,
        document_count=result.document_count,
        chunk_count=result.chunk_count,
        cleaned_up=cleaned_up,
        production_touched=False,
        production_data_mutated=False,
        shared_cluster_target=True,
        status=status,
        reasons=tuple(dict.fromkeys(reasons)),
    )


__all__ = [
    "DEFAULT_TTL_SECONDS",
    "MAX_TTL_SECONDS",
    "PostgresRestoreChecks",
    "ProducedReceipt",
    "RESTORE_RECEIPT_SCHEMA",
    "RestoreCheckAdapter",
    "RestoreCheckResult",
    "RestoreDrillResult",
    "RestoreError",
    "produce_restore_receipt",
    "renew_restore_receipt",
    "run_restore_drill",
    "validate_receipt_document",
]
