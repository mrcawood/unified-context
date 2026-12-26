#!/usr/bin/env python3
"""Produce or renew a unified-context restore receipt from a dump."""

from __future__ import annotations

import argparse
import json

from unified_context_core.ops.restore import (
    produce_restore_receipt,
    renew_restore_receipt,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    produce = sub.add_parser("produce")
    produce.add_argument("--dump", required=True)
    produce.add_argument("--source-build-id", required=True)
    produce.add_argument("--restore-target", required=True)
    produce.add_argument("--owner", required=True)
    produce.add_argument("--store-id", action="append", required=True)
    produce.add_argument("--realm-id", action="append", required=True)
    produce.add_argument("--receipts-dir", required=True)
    produce.add_argument("--verified-at")
    produce.add_argument("--ttl-seconds", type=int, default=86400)
    produce.add_argument("--receipt-id")
    produce.add_argument("--signature-ref")
    produce.add_argument("--expected-sha256")
    produce.add_argument("--text-search-config", default="english")
    renew = sub.add_parser("renew")
    renew.add_argument("--receipt", required=True)
    renew.add_argument("--receipts-dir", required=True)
    renew.add_argument("--dump", required=True)
    renew.add_argument("--ttl-seconds", type=int, default=86400)
    renew.add_argument("--new-receipt-id")
    renew.add_argument("--now")
    args = parser.parse_args(argv)
    if args.command == "produce":
        result = produce_restore_receipt(
            dump_path=args.dump,
            source_build_id=args.source_build_id,
            restore_target=args.restore_target,
            owner=args.owner,
            covered_store_ids=args.store_id,
            covered_realm_ids=args.realm_id,
            receipts_dir=args.receipts_dir,
            text_search_config=args.text_search_config,
            verified_at=args.verified_at,
            ttl_seconds=args.ttl_seconds,
            receipt_id=args.receipt_id,
            signature_ref=args.signature_ref,
            expected_dump_sha256=args.expected_sha256,
        )
    else:
        result = renew_restore_receipt(
            args.receipt,
            receipts_dir=args.receipts_dir,
            dump_path=args.dump,
            ttl_seconds=args.ttl_seconds,
            now=args.now,
            new_receipt_id=args.new_receipt_id,
        )
    print(json.dumps(result.to_dict(), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
