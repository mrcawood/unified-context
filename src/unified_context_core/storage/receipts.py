"""Restore-receipt schema enforcement and restore-gated prune decisions.

The receipt is an *authorization artifact*: it proves a verified restore
covers every store/realm affected by source-driven removal.  It is never
fetched implicitly and is only accepted from the configured private
``restore_receipts_dir``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import hmac
import json
import os
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..config import (
    RESTORE_RECEIPT_MAX_BYTES,
    validate_restore_receipt_file,
    validate_restore_receipts_directory,
)
from ..errors import CoreError, ErrorCode
from ..models import PruneOutcome, PrunePlan, RestoreReceipt, RestoreStoreCheck

_ALLOWED_CLOCK_SKEW = timedelta(minutes=5)
RECEIPT_HMAC_PREFIX = "hmac-sha256:"
RECEIPT_DIGEST_PREFIX = "sha256:"
_SIGNATURE_TOKEN_PREFIXES = (RECEIPT_HMAC_PREFIX, RECEIPT_DIGEST_PREFIX)

_RECEIPT_FIELDS = frozenset(
    {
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
)
_STORE_CHECK_FIELDS = frozenset(
    {
        "store_id",
        "realm_id",
        "document_count",
        "chunk_count",
        "integrity_check",
        "read_query_check",
        "verified_at",
    }
)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate receipt key")
        result[key] = value
    return result


def parse_restore_receipt(payload: object) -> RestoreReceipt:
    if not isinstance(payload, Mapping):
        raise ValueError("restore receipt must be an object")
    unknown = set(payload) - _RECEIPT_FIELDS
    if unknown:
        raise ValueError("restore receipt contains unknown fields")
    missing = _RECEIPT_FIELDS - set(payload)
    if missing:
        raise ValueError("restore receipt is missing required fields")
    checks_payload = payload.get("store_checks")
    if not isinstance(checks_payload, list):
        raise ValueError("store_checks must be an array")
    checks: list[RestoreStoreCheck] = []
    for item in checks_payload:
        if not isinstance(item, Mapping):
            raise ValueError("store check must be an object")
        if set(item) != _STORE_CHECK_FIELDS:
            raise ValueError("store check fields are invalid")
        checks.append(
            RestoreStoreCheck(
                store_id=item["store_id"],
                realm_id=item["realm_id"],
                document_count=item["document_count"],
                chunk_count=item["chunk_count"],
                integrity_check=item["integrity_check"],
                read_query_check=item["read_query_check"],
                verified_at=item["verified_at"],
            )
        )
    return RestoreReceipt(
        receipt_id=payload["receipt_id"],
        covered_store_ids=tuple(payload["covered_store_ids"]),
        covered_realm_ids=tuple(payload["covered_realm_ids"]),
        dump_artifact_sha256=payload["dump_artifact_sha256"],
        source_build_id=payload["source_build_id"],
        restore_target=payload["restore_target"],
        verified_at=payload["verified_at"],
        expires_at=payload["expires_at"],
        document_count=payload["document_count"],
        chunk_count=payload["chunk_count"],
        integrity_check_result=payload["integrity_check_result"],
        read_query_check_result=payload["read_query_check_result"],
        owner=payload["owner"],
        signature_ref=payload.get("signature_ref"),
        store_checks=tuple(checks),
    )


def load_restore_receipt(
    path: str | Path,
    *,
    restore_receipts_dir: str | Path,
    trusted_uids: frozenset[int] = frozenset(),
    max_bytes: int = RESTORE_RECEIPT_MAX_BYTES,
) -> RestoreReceipt:
    checked = validate_restore_receipt_file(
        path,
        restore_receipts_dir=restore_receipts_dir,
        max_bytes=max_bytes,
        trusted_uids=trusted_uids,
    )
    try:
        payload = json.loads(
            checked.path.read_text(),
            object_pairs_hook=_reject_duplicate_keys,
        )
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError("restore receipt is not valid JSON") from exc
    return parse_restore_receipt(payload)


def canonical_receipt_bytes(payload: Mapping[str, object]) -> bytes:
    """Canonical JSON bytes for receipt authentication (all fields but signature_ref)."""

    body = {
        key: value
        for key, value in payload.items()
        if key != "signature_ref"
    }
    return json.dumps(
        body,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def compute_receipt_signature(
    payload: Mapping[str, object],
    *,
    signing_key: bytes | None = None,
) -> str:
    """Return an authentication token bound to every canonical receipt field.

    With an operator key the token is ``hmac-sha256:<hex>`` (recommended,
    defeats coherent field tampering).  Without a key it is a deterministic
    ``sha256:<hex>`` canonical digest that still rejects partial/coherent field
    tampering and filename swaps; the private 0700 receipts directory is then
    part of the trust model.
    """

    canonical = canonical_receipt_bytes(payload)
    if signing_key is not None:
        if not isinstance(signing_key, (bytes, bytearray)) or not bytes(signing_key):
            raise ValueError("receipt signing key must be non-empty bytes")
        digest = hmac.new(bytes(signing_key), canonical, hashlib.sha256).hexdigest()
        return RECEIPT_HMAC_PREFIX + digest
    return RECEIPT_DIGEST_PREFIX + hashlib.sha256(canonical).hexdigest()


def load_receipt_signing_key(path: str | Path) -> bytes:
    """Load an operator receipt signing key from a private regular file."""

    target = Path(path)
    if not target.exists() or target.is_symlink() or not target.is_file():
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "restore receipt key file is unavailable",
            field_name="restore_receipt_key_file",
            reason="RECEIPT_KEY_UNAVAILABLE",
        )
    info = target.stat()
    if info.st_size == 0 or info.st_size > 4096:
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "restore receipt key file is invalid",
            field_name="restore_receipt_key_file",
            reason="RECEIPT_KEY_INVALID",
        )
    if os.name == "posix" and info.st_mode & 0o077:
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "restore receipt key file permissions are unsafe",
            field_name="restore_receipt_key_file",
            reason="RECEIPT_KEY_PERMISSIONS_UNSAFE",
        )
    value = target.read_bytes().strip()
    if not value:
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "restore receipt key file is invalid",
            field_name="restore_receipt_key_file",
            reason="RECEIPT_KEY_INVALID",
        )
    return value


def signature_token(signature_ref: str | None) -> str | None:
    """Extract the authentication token from ``signature_ref``.

    A caller may prefix an optional opaque label separated by ``|``; only the
    final segment is verified.
    """

    if not isinstance(signature_ref, str) or not signature_ref:
        return None
    token = signature_ref.rsplit("|", 1)[-1]
    if not any(token.startswith(prefix) for prefix in _SIGNATURE_TOKEN_PREFIXES):
        return None
    return token


def verify_receipt_signature(
    payload: Mapping[str, object],
    signature_ref: str | None,
    *,
    signing_key: bytes | None = None,
) -> bool:
    token = signature_token(signature_ref)
    if token is None:
        return False
    try:
        expected = compute_receipt_signature(payload, signing_key=signing_key)
    except ValueError:
        return False
    if signing_key is not None and not token.startswith(RECEIPT_HMAC_PREFIX):
        return False
    if signing_key is None and not token.startswith(RECEIPT_DIGEST_PREFIX):
        return False
    return hmac.compare_digest(expected, token)


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value)


class RestoreReceiptValidator:
    """Authenticity/freshness/coverage checks for a restore receipt."""

    def __init__(
        self,
        *,
        restore_receipts_dir: str | Path | None = None,
        trusted_uids: frozenset[int] = frozenset(),
        signing_key: bytes | None = None,
    ) -> None:
        self.restore_receipts_dir = restore_receipts_dir
        self.trusted_uids = trusted_uids
        self.signing_key = signing_key

    def load(self, path: str | Path) -> RestoreReceipt:
        if self.restore_receipts_dir is None:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "restore_receipts_dir is not configured",
                field_name="restore_receipts_dir",
                reason="RESTORE_RECEIPT_DIR_UNAVAILABLE",
            )
        receipt = load_restore_receipt(
            path,
            restore_receipts_dir=self.restore_receipts_dir,
            trusted_uids=self.trusted_uids,
        )
        # Bind receipt_id to the file name; reject copied/replayed receipts
        # under a different name and duplicate ids elsewhere in the directory.
        if Path(path).name != f"{receipt.receipt_id}.json":
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "restore receipt filename does not match receipt_id",
                field_name="restore_receipt",
                reason="RECEIPT_FILENAME_MISMATCH",
            )
        directory = Path(self.restore_receipts_dir)
        if directory.is_dir():
            resolved_target = Path(path).resolve()
            for candidate in directory.glob("*.json"):
                try:
                    if candidate.resolve() == resolved_target:
                        continue
                    raw = json.loads(
                        candidate.read_text(encoding="utf-8"),
                        object_pairs_hook=_reject_duplicate_keys,
                    )
                except (OSError, UnicodeDecodeError, ValueError):
                    continue
                if isinstance(raw, Mapping) and raw.get("receipt_id") == receipt.receipt_id:
                    raise CoreError(
                        ErrorCode.POLICY_VIOLATION,
                        "duplicate restore receipt id in receipts directory",
                        field_name="restore_receipt",
                        reason="RECEIPT_ID_DUPLICATE",
                    )
        return receipt

    def _authenticate(self, receipt: RestoreReceipt) -> bool:
        return verify_receipt_signature(
            receipt.to_dict(),
            receipt.signature_ref,
            signing_key=self.signing_key,
        )

    def validate(
        self,
        receipt: RestoreReceipt,
        required_store_ids: tuple[str, ...],
        required_realm_ids: tuple[str, ...],
        source_build_id: str,
        now: str,
    ) -> PruneOutcome:
        required_stores = tuple(dict.fromkeys(required_store_ids))
        required_realms = tuple(dict.fromkeys(required_realm_ids))
        covered_stores = set(receipt.covered_store_ids)
        covered_realms = set(receipt.covered_realm_ids)
        if not self._authenticate(receipt):
            return PruneOutcome(
                "BLOCKED_RESTORE_FAILURE",
                reason_codes=("RESTORE_RECEIPT_SIGNATURE_INVALID",),
                restore_receipt_id=receipt.receipt_id,
                restore_receipt_expires_at=receipt.expires_at,
            )
        if not set(required_stores) <= covered_stores:
            return PruneOutcome(
                "BLOCKED_COVERAGE",
                reason_codes=("STORE_COVERAGE_MISSING",),
            )
        if not set(required_realms) <= covered_realms:
            return PruneOutcome(
                "BLOCKED_COVERAGE",
                reason_codes=("REALM_COVERAGE_MISSING",),
            )
        if receipt.source_build_id != source_build_id:
            return PruneOutcome(
                "BLOCKED_COVERAGE",
                reason_codes=("SOURCE_BUILD_MISMATCH",),
            )
        try:
            expires = _parse_time(receipt.expires_at)
            verified = _parse_time(receipt.verified_at)
            current = _parse_time(now)
        except (ValueError, TypeError):
            return PruneOutcome(
                "BLOCKED_RESTORE_FAILURE",
                reason_codes=("RECEIPT_TIME_INVALID",),
            )
        if expires <= current:
            return PruneOutcome(
                "BLOCKED_STALE_RECEIPT",
                reason_codes=("RECEIPT_EXPIRED",),
                restore_receipt_id=receipt.receipt_id,
                restore_receipt_expires_at=receipt.expires_at,
            )
        if verified > current + _ALLOWED_CLOCK_SKEW:
            return PruneOutcome(
                "BLOCKED_STALE_RECEIPT",
                reason_codes=("RECEIPT_NOT_YET_VERIFIED",),
                restore_receipt_id=receipt.receipt_id,
                restore_receipt_expires_at=receipt.expires_at,
            )
        if (
            receipt.integrity_check_result != "PASS"
            or receipt.read_query_check_result != "PASS"
        ):
            return PruneOutcome(
                "BLOCKED_RESTORE_FAILURE",
                reason_codes=("RESTORE_CHECK_FAILED",),
                restore_receipt_id=receipt.receipt_id,
                restore_receipt_expires_at=receipt.expires_at,
            )
        if receipt.document_count < 0 or receipt.chunk_count < 0:
            return PruneOutcome(
                "BLOCKED_RESTORE_FAILURE",
                reason_codes=("RECEIPT_COUNT_INVALID",),
                restore_receipt_id=receipt.receipt_id,
                restore_receipt_expires_at=receipt.expires_at,
            )
        checks_by_store: dict[tuple[str, str], RestoreStoreCheck] = {}
        for check in receipt.store_checks:
            key = (check.store_id, check.realm_id)
            if key in checks_by_store:
                return PruneOutcome(
                    "BLOCKED_COVERAGE",
                    reason_codes=("DUPLICATE_STORE_CHECK",),
                    restore_receipt_id=receipt.receipt_id,
                    restore_receipt_expires_at=receipt.expires_at,
                )
            if (
                check.store_id not in covered_stores
                or check.realm_id not in covered_realms
            ):
                return PruneOutcome(
                    "BLOCKED_COVERAGE",
                    reason_codes=("STORE_CHECK_NOT_COVERED",),
                    restore_receipt_id=receipt.receipt_id,
                    restore_receipt_expires_at=receipt.expires_at,
                )
            if check.document_count < 0 or check.chunk_count < 0:
                return PruneOutcome(
                    "BLOCKED_RESTORE_FAILURE",
                    reason_codes=("STORE_COUNT_INVALID",),
                    restore_receipt_id=receipt.receipt_id,
                    restore_receipt_expires_at=receipt.expires_at,
                )
            try:
                store_verified = _parse_time(check.verified_at)
            except (ValueError, TypeError):
                return PruneOutcome(
                    "BLOCKED_RESTORE_FAILURE",
                    reason_codes=("STORE_CHECK_TIME_INVALID",),
                    restore_receipt_id=receipt.receipt_id,
                    restore_receipt_expires_at=receipt.expires_at,
                )
            if store_verified > current + _ALLOWED_CLOCK_SKEW:
                return PruneOutcome(
                    "BLOCKED_STALE_RECEIPT",
                    reason_codes=("STORE_CHECK_NOT_YET_VERIFIED",),
                    restore_receipt_id=receipt.receipt_id,
                    restore_receipt_expires_at=receipt.expires_at,
                )
            if store_verified < verified - _ALLOWED_CLOCK_SKEW:
                return PruneOutcome(
                    "BLOCKED_STALE_RECEIPT",
                    reason_codes=("STORE_CHECK_STALE",),
                    restore_receipt_id=receipt.receipt_id,
                    restore_receipt_expires_at=receipt.expires_at,
                )
            checks_by_store[key] = check
        for store_id in required_stores:
            for realm_id in required_realms:
                check = checks_by_store.get((store_id, realm_id))
                if check is None:
                    return PruneOutcome(
                        "BLOCKED_COVERAGE",
                        reason_codes=("STORE_CHECK_MISSING",),
                        restore_receipt_id=receipt.receipt_id,
                        restore_receipt_expires_at=receipt.expires_at,
                    )
                if (
                    check.integrity_check != "PASS"
                    or check.read_query_check != "PASS"
                ):
                    return PruneOutcome(
                        "BLOCKED_RESTORE_FAILURE",
                        reason_codes=("STORE_CHECK_FAILED",),
                        restore_receipt_id=receipt.receipt_id,
                        restore_receipt_expires_at=receipt.expires_at,
                    )
        unique_stores = {check.store_id for check in receipt.store_checks}
        if len(unique_stores) == 1:
            for check in receipt.store_checks:
                if (
                    check.document_count != receipt.document_count
                    or check.chunk_count != receipt.chunk_count
                ):
                    return PruneOutcome(
                        "BLOCKED_COVERAGE",
                        reason_codes=("STORE_COUNT_MISMATCH",),
                        restore_receipt_id=receipt.receipt_id,
                        restore_receipt_expires_at=receipt.expires_at,
                    )
        else:
            if (
                sum(check.document_count for check in receipt.store_checks)
                != receipt.document_count
                or sum(check.chunk_count for check in receipt.store_checks)
                != receipt.chunk_count
            ):
                return PruneOutcome(
                    "BLOCKED_COVERAGE",
                    reason_codes=("STORE_COUNT_MISMATCH",),
                    restore_receipt_id=receipt.receipt_id,
                    restore_receipt_expires_at=receipt.expires_at,
                )
        return PruneOutcome(
            "READY",
            reason_codes=("RESTORE_RECEIPT_VALID",),
            restore_receipt_id=receipt.receipt_id,
            restore_receipt_expires_at=receipt.expires_at,
        )


def evaluate_prune_gate(
    plan: PrunePlan,
    *,
    receipt_path: str | Path | None,
    restore_receipts_dir: str | Path | None,
    authorize_first_prune: bool,
    now: str,
    source_complete: bool = True,
    validator: RestoreReceiptValidator | None = None,
    restore_receipt_key_file: str | Path | None = None,
) -> PruneOutcome:
    """Apply the §13.4 gate to a non-empty source-driven removal set."""

    removals = bool(
        plan.absence_candidates or plan.explicit_deletions
    )
    if not removals:
        return plan.outcome
    if not source_complete or plan.outcome.status == "BLOCKED_INCOMPLETE_SCAN":
        return PruneOutcome(
            "BLOCKED_INCOMPLETE_SCAN",
            reason_codes=("SOURCE_SCAN_INCOMPLETE",),
        )
    if receipt_path is None:
        return PruneOutcome(
            "BLOCKED_NO_RESTORE_RECEIPT",
            reason_codes=("RESTORE_RECEIPT_REQUIRED",),
        )
    if validator is None:
        signing_key = None
        if restore_receipt_key_file is not None:
            try:
                signing_key = load_receipt_signing_key(restore_receipt_key_file)
            except CoreError as exc:
                return PruneOutcome(
                    "BLOCKED_RESTORE_FAILURE",
                    reason_codes=(exc.reason or "RECEIPT_KEY_UNAVAILABLE",),
                )
        validator = RestoreReceiptValidator(
            restore_receipts_dir=restore_receipts_dir,
            signing_key=signing_key,
        )
    try:
        receipt = validator.load(receipt_path)
    except CoreError as exc:
        reason = exc.reason or ""
        if reason in {
            "RESTORE_RECEIPT_UNAVAILABLE",
            "RESTORE_RECEIPT_DIR_UNAVAILABLE",
        }:
            return PruneOutcome(
                "BLOCKED_NO_RESTORE_RECEIPT",
                reason_codes=("RESTORE_RECEIPT_UNAVAILABLE",),
            )
        return PruneOutcome(
            "BLOCKED_COVERAGE",
            reason_codes=("RESTORE_RECEIPT_UNSAFE",),
        )
    except (OSError, ValueError, TypeError):
        return PruneOutcome(
            "BLOCKED_RESTORE_FAILURE",
            reason_codes=("RESTORE_RECEIPT_INVALID",),
        )
    outcome = validator.validate(
        receipt,
        tuple(plan.required_store_ids),
        tuple(plan.required_realm_ids),
        plan.build_id,
        now,
    )
    if outcome.status != "READY":
        return outcome
    if plan.first_prune_required and not authorize_first_prune:
        return PruneOutcome(
            "BLOCKED_FIRST_PRUNE_UNAUTHORIZED",
            reason_codes=("FIRST_PRUNE_AUTHORIZATION_REQUIRED",),
            restore_receipt_id=outcome.restore_receipt_id,
            restore_receipt_expires_at=outcome.restore_receipt_expires_at,
        )
    return PruneOutcome(
        "READY",
        reason_codes=outcome.reason_codes,
        restore_receipt_id=outcome.restore_receipt_id,
        restore_receipt_expires_at=outcome.restore_receipt_expires_at,
        first_prune_authorized=bool(authorize_first_prune),
    )


def select_latest_valid_receipt(
    *,
    restore_receipts_dir: str | Path | None,
    required_store_ids: Sequence[str],
    required_realm_ids: Sequence[str],
    source_build_id: str,
    now: str,
    signing_key: bytes | None = None,
) -> dict[str, object] | None:
    """Select the newest READY receipt in the configured private directory.

    The gate still blocks when no receipt matches the current build, coverage,
    freshness, signature, or filename/id binding.
    """

    if restore_receipts_dir is None:
        return None
    directory = Path(restore_receipts_dir)
    if not directory.is_dir() or directory.is_symlink():
        return None
    try:
        validate_restore_receipts_directory(directory)
    except CoreError:
        return None
    validator = RestoreReceiptValidator(
        restore_receipts_dir=directory,
        signing_key=signing_key,
    )
    candidates: list[tuple[datetime, str, str]] = []
    for path in sorted(directory.glob("*.json")):
        try:
            receipt = validator.load(path)
        except (CoreError, OSError, ValueError, TypeError):
            continue
        outcome = validator.validate(
            receipt,
            tuple(required_store_ids),
            tuple(required_realm_ids),
            source_build_id,
            now,
        )
        if outcome.status != "READY":
            continue
        try:
            verified = _parse_time(receipt.verified_at)
        except (ValueError, TypeError):
            continue
        candidates.append((verified, receipt.receipt_id, str(path)))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    verified, receipt_id, path = candidates[-1]
    return {
        "receipt_id": receipt_id,
        "path": path,
        "verified_at": verified.isoformat(),
    }


def prune_blocked_error(outcome: PruneOutcome) -> CoreError:
    return CoreError(
        ErrorCode.PRUNE_BLOCKED,
        "source-driven removal requires restore/authorization gates",
        field_name="prune_plan",
        reason=outcome.status,
    )


__all__ = [
    "RestoreReceiptValidator",
    "evaluate_prune_gate",
    "load_restore_receipt",
    "parse_restore_receipt",
    "prune_blocked_error",
]