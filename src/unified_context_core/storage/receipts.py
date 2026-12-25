"""Restore-receipt schema enforcement and restore-gated prune decisions.

The receipt is an *authorization artifact*: it proves a verified restore
covers every store/realm affected by source-driven removal.  It is never
fetched implicitly and is only accepted from the configured private
``restore_receipts_dir``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
from typing import Any, Mapping

from ..config import (
    RESTORE_RECEIPT_MAX_BYTES,
    validate_restore_receipt_file,
)
from ..errors import CoreError, ErrorCode
from ..models import PruneOutcome, PrunePlan, RestoreReceipt, RestoreStoreCheck

_ALLOWED_CLOCK_SKEW = timedelta(minutes=5)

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


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value)


class RestoreReceiptValidator:
    """Authenticity/freshness/coverage checks for a restore receipt."""

    def __init__(
        self,
        *,
        restore_receipts_dir: str | Path | None = None,
        trusted_uids: frozenset[int] = frozenset(),
    ) -> None:
        self.restore_receipts_dir = restore_receipts_dir
        self.trusted_uids = trusted_uids

    def load(self, path: str | Path) -> RestoreReceipt:
        if self.restore_receipts_dir is None:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "restore_receipts_dir is not configured",
                field_name="restore_receipts_dir",
                reason="RESTORE_RECEIPT_DIR_UNAVAILABLE",
            )
        return load_restore_receipt(
            path,
            restore_receipts_dir=self.restore_receipts_dir,
            trusted_uids=self.trusted_uids,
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
    validator = validator or RestoreReceiptValidator(
        restore_receipts_dir=restore_receipts_dir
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