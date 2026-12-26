"""CLI subcommand wiring for WP-I operations.

Registered from ``unified_context_core.cli.build_parser`` as the ``ops``
group and dispatched via ``run_ops_command``.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Mapping


def add_ops_parser(subparsers) -> None:
    ops = subparsers.add_parser("ops", help="operations and policy tooling (WP-I)")
    ops_sub = ops.add_subparsers(dest="ops_command", required=True)

    cycle = ops_sub.add_parser("index-cycle", help="build and safely activate one generation")
    cycle.add_argument("--config", required=True)
    cycle.add_argument("--work-dir", required=True)
    cycle.add_argument("--trigger", help="content-safe trigger label")
    cycle.add_argument("--restore-receipt")
    cycle.add_argument("--authorize-first-prune", action="store_true")
    cycle.add_argument("--no-activate", action="store_true")
    cycle.add_argument(
        "--backend-registry", default="builtin:sqlite", metavar="MODULE:FACTORY"
    )
    cycle.add_argument("--json", action="store_true")

    metrics = ops_sub.add_parser("metrics-export", help="export Prometheus text metrics")
    metrics.add_argument("--state", required=True)
    metrics.add_argument("--output")
    metrics.add_argument("--silo")
    metrics.add_argument("--json", action="store_true")

    receipt = ops_sub.add_parser("restore-receipt", help="restore receipt producer/validator")
    receipt_sub = receipt.add_subparsers(dest="receipt_command", required=True)
    produce = receipt_sub.add_parser("produce", help="produce a receipt from a real dump")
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
    produce.add_argument("--json", action="store_true")
    validate = receipt_sub.add_parser("validate", help="validate a receipt")
    validate.add_argument("--receipt", required=True)
    validate.add_argument("--receipts-dir", required=True)
    validate.add_argument("--store-id", action="append", required=True)
    validate.add_argument("--realm-id", action="append", required=True)
    validate.add_argument("--source-build-id", required=True)
    validate.add_argument("--now", required=True)
    validate.add_argument("--json", action="store_true")
    renew = receipt_sub.add_parser("renew", help="re-verify and renew a receipt")
    renew.add_argument("--receipt", required=True)
    renew.add_argument("--receipts-dir", required=True)
    renew.add_argument("--dump", required=True)
    renew.add_argument("--ttl-seconds", type=int, default=86400)
    renew.add_argument("--new-receipt-id")
    renew.add_argument("--now")
    renew.add_argument("--json", action="store_true")

    drill = ops_sub.add_parser("restore-drill", help="non-destructive restore drill")
    drill.add_argument("--dump", required=True)
    drill.add_argument("--production-database", default="unified_context")
    drill.add_argument("--restore-target")
    drill.add_argument("--json", action="store_true")

    reduction = ops_sub.add_parser(
        "reduction-dry-run", help="content-safe dry-run plan for a rule pack"
    )
    reduction.add_argument("--policy", required=True)
    reduction.add_argument("--records", required=True)
    reduction.add_argument("--max-reason-samples", type=int, default=0)
    reduction.add_argument("--json", action="store_true")

    dump = ops_sub.add_parser("dump", help="dump the dedicated unified_context database")
    dump.add_argument("--output", required=True)
    dump.add_argument("--database", default="unified_context")
    dump.add_argument("--manifest")
    dump.add_argument("--db-user")
    dump.add_argument("--db-host")
    dump.add_argument("--db-port", type=int)
    dump.add_argument("--json", action="store_true")

    stage = ops_sub.add_parser("stage-dump", help="stage a dump and tag the restic backup")
    stage.add_argument("--dump", required=True)
    stage.add_argument("--staging-dir", required=True)
    stage.add_argument("--manifest")
    stage.add_argument("--tag", action="append")
    stage.add_argument("--repository")
    stage.add_argument("--json", action="store_true")

    webhook = ops_sub.add_parser("webhook", help="run the HMAC webhook receiver")
    webhook.add_argument("--repo", required=True)
    webhook.add_argument("--secret-file", required=True)
    webhook.add_argument("--branch", default="main")
    webhook.add_argument("--remote", default="origin")
    webhook.add_argument("--allowed-repo")
    webhook.add_argument("--bind", default="127.0.0.1")
    webhook.add_argument("--port", type=int, default=8788)
    webhook.add_argument("--indexer-unit")


def _emit(payload: object) -> None:
    sys.stdout.write(json.dumps(payload, sort_keys=True, default=str) + "\n")


def _dispatch(args: argparse.Namespace) -> int:
    command = args.ops_command
    if command == "index-cycle":
        from .index_cycle import run_index_cycle

        report = run_index_cycle(
            config_path=args.config,
            work_dir=args.work_dir,
            activate=not bool(args.no_activate),
            restore_receipt=args.restore_receipt,
            authorize_first_prune=bool(args.authorize_first_prune),
            trigger=args.trigger,
            registry=args.backend_registry,
        )
        _emit(report)
        return 0 if report["status"] in {"ACTIVATED", "BUILD_ONLY"} else 1
    if command == "metrics-export":
        from .metrics import export_metrics

        result = export_metrics(args.state, args.output, silo=args.silo)
        _emit(result)
        return 0
    if command == "restore-receipt":
        return _dispatch_receipt(args)
    if command == "restore-drill":
        from .restore import run_restore_drill

        result = run_restore_drill(
            args.dump,
            production_database=args.production_database,
            restore_target=args.restore_target,
        )
        _emit(result.to_dict())
        return 0 if result.status == "PASS" else 1
    if command == "reduction-dry-run":
        from .reduction_review import run_reduction_dry_run

        records = json.loads(Path(args.records).read_text(encoding="utf-8"))
        if not isinstance(records, list):
            raise ValueError("records file must be a JSON array")
        result = run_reduction_dry_run(
            args.policy,
            records,
            max_reason_samples=args.max_reason_samples,
        )
        _emit(result)
        return 0
    if command == "dump":
        from .backup import run_dump, write_dump_manifest

        manifest = run_dump(
            args.output,
            database=args.database,
            db_user=args.db_user,
            db_host=args.db_host,
            db_port=args.db_port,
        )
        if args.manifest:
            write_dump_manifest(manifest, args.manifest)
        _emit({"status": "DUMPED", "manifest": manifest.to_dict()})
        return 0
    if command == "stage-dump":
        from .backup import DEFAULT_RESTIC_TAG, DumpManifest, stage_for_restic

        tags = tuple(args.tag) if args.tag else (DEFAULT_RESTIC_TAG,)
        manifest = None
        if args.manifest:
            raw = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
            if not isinstance(raw, Mapping):
                raise ValueError("dump manifest must be an object")
            manifest = DumpManifest(
                manifest_version=str(raw.get("manifest_version", "1.0.0")),
                database=str(raw.get("database", "unified_context")),
                artifact_name=str(raw.get("artifact_name", Path(args.dump).name)),
                artifact_sha256=str(raw.get("artifact_sha256", "")),
                artifact_bytes=int(raw.get("artifact_bytes", 0)),
                created_at=str(raw.get("created_at", "")),
                toc_table_count=int(raw.get("toc_table_count", 0)),
                tables_present=tuple(str(item) for item in raw.get("tables_present", ())),
            )
        result = stage_for_restic(
            args.dump,
            staging_dir=args.staging_dir,
            manifest=manifest,
            tags=tags,
            repository=args.repository,
        )
        _emit(result.to_dict())
        return 0
    if command == "webhook":
        from .webhook import WebhookConfig, load_secret_file, serve

        secret = load_secret_file(args.secret_file)
        unit = args.indexer_unit or f"uc-indexer@{args.branch.replace('/', '-')}.service"
        config = WebhookConfig(
            secret=secret,
            repo_path=Path(args.repo),
            branch=args.branch,
            remote=args.remote,
            allowed_repo=args.allowed_repo,
            bind_host=args.bind,
            bind_port=args.port,
            indexer_unit=unit,
        )
        _emit({"status": "LISTENING", "bind": config.bind_host, "port": config.bind_port})
        serve(config)
        return 0
    return 2


def _dispatch_receipt(args: argparse.Namespace) -> int:
    from .restore import (
        produce_restore_receipt,
        renew_restore_receipt,
        validate_receipt_document,
    )

    if args.receipt_command == "produce":
        produced = produce_restore_receipt(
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
        _emit(produced.to_dict())
        return 0
    if args.receipt_command == "validate":
        result = validate_receipt_document(
            args.receipt,
            receipts_dir=args.receipts_dir,
            required_store_ids=args.store_id,
            required_realm_ids=args.realm_id,
            source_build_id=args.source_build_id,
            now=args.now,
        )
        _emit(result)
        return 0 if result.get("status") == "READY" else 1
    if args.receipt_command == "renew":
        produced = renew_restore_receipt(
            args.receipt,
            receipts_dir=args.receipts_dir,
            dump_path=args.dump,
            ttl_seconds=args.ttl_seconds,
            now=args.now,
            new_receipt_id=args.new_receipt_id,
        )
        _emit(produced.to_dict())
        return 0
    return 2


def run_ops_command(args: argparse.Namespace) -> int:
    try:
        return _dispatch(args)
    except Exception as exc:
        reason = getattr(exc, "reason", None) or "OPS_FAILED"
        _emit({"error": reason, "message": "operations command failed"})
        return 2


__all__ = ["add_ops_parser", "run_ops_command"]
