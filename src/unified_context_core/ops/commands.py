"""CLI subcommand wiring for WP-I operations.

Registered from ``unified_context_core.cli.build_parser`` as the ``ops``
group and dispatched via ``run_ops_command``.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time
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
    cycle.add_argument("--metrics-state")
    cycle.add_argument("--metrics-silo")
    cycle.add_argument(
        "--backend-registry", default="builtin:sqlite", metavar="MODULE:FACTORY"
    )
    cycle.add_argument("--json", action="store_true")

    metrics = ops_sub.add_parser("metrics-export", help="export Prometheus text metrics")
    metrics.add_argument("--state", required=True)
    metrics.add_argument("--output")
    metrics.add_argument("--silo")
    metrics.add_argument("--json", action="store_true")

    record = ops_sub.add_parser(
        "metrics-record", help="record content-free metrics state from real observations"
    )
    record.add_argument("--state", required=True)
    record.add_argument("--config")
    record.add_argument("--silo")
    record.add_argument("--health-file")
    record.add_argument("--search-latency-ms", type=float)
    record.add_argument("--search-failed", action="store_true")
    record.add_argument("--search-vector-degraded", action="store_true")
    record.add_argument("--search-grep-fallback", action="store_true")
    record.add_argument("--authority-tier")
    record.add_argument("--golden-report")
    record.add_argument("--golden-recall", type=float)
    record.add_argument("--golden-precision", type=float)
    record.add_argument("--golden-ndcg", type=float)
    record.add_argument("--probe-mcp", action="store_true")
    record.add_argument("--mcp-up", choices=("true", "false"))
    record.add_argument("--json", action="store_true")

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
    produce.add_argument("--key-file")
    produce.add_argument("--per-store-counts")
    produce.add_argument("--min-documents", type=int, default=1)
    produce.add_argument("--min-chunks", type=int, default=1)
    produce.add_argument("--json", action="store_true")
    validate = receipt_sub.add_parser("validate", help="validate a receipt")
    validate.add_argument("--receipt", required=True)
    validate.add_argument("--receipts-dir", required=True)
    validate.add_argument("--store-id", action="append", required=True)
    validate.add_argument("--realm-id", action="append", required=True)
    validate.add_argument("--source-build-id", required=True)
    validate.add_argument("--now", required=True)
    validate.add_argument("--key-file")
    validate.add_argument("--json", action="store_true")
    renew = receipt_sub.add_parser("renew", help="re-verify and renew a receipt")
    renew.add_argument("--receipt", required=True)
    renew.add_argument("--receipts-dir", required=True)
    renew.add_argument("--dump", required=True)
    renew.add_argument("--ttl-seconds", type=int, default=86400)
    renew.add_argument("--new-receipt-id")
    renew.add_argument("--now")
    renew.add_argument("--key-file")
    renew.add_argument("--min-documents", type=int, default=1)
    renew.add_argument("--min-chunks", type=int, default=1)
    renew.add_argument("--json", action="store_true")

    drill = ops_sub.add_parser("restore-drill", help="non-destructive restore drill")
    drill.add_argument("--dump", required=True)
    drill.add_argument("--production-database", default="unified_context")
    drill.add_argument("--restore-target")
    drill.add_argument("--reserved-database", action="append")
    drill.add_argument("--config", help="optional core config for telemetry ops events")
    drill.add_argument("--json", action="store_true")

    reduction = ops_sub.add_parser(
        "reduction-dry-run", help="content-safe dry-run plan for a rule pack"
    )
    reduction.add_argument("--policy", required=True)
    reduction.add_argument("--records", required=True)
    reduction.add_argument("--max-reason-samples", type=int, default=0)
    reduction.add_argument(
        "--synthetic-only",
        action="store_true",
        help="label the dry-run input as synthetic fixtures",
    )
    reduction.add_argument(
        "--live-dry-run",
        help="provenance label for a live/approved-sample dry run",
    )
    reduction.add_argument("--json", action="store_true")

    review = ops_sub.add_parser(
        "reduction-review-record", help="record a content-safe operator dry-run review"
    )
    review.add_argument("--report", required=True)
    review.add_argument("--output", required=True)
    review.add_argument("--operator", required=True)
    review.add_argument(
        "--operator-review", choices=("PENDING_OPERATOR_REVIEW", "REVIEWED"), required=True
    )
    review.add_argument("--note", default="")
    review.add_argument(
        "--input-provenance",
        choices=("synthetic", "live"),
        default=None,
        help="override report provenance as synthetic or live input",
    )
    review.add_argument(
        "--live-dry-run",
        default=None,
        help="override report live_dry_run provenance label",
    )
    review.add_argument("--json", action="store_true")

    dump = ops_sub.add_parser("dump", help="dump the dedicated unified_context database")
    dump.add_argument("--output", required=True)
    dump.add_argument("--database", default="unified_context")
    dump.add_argument("--manifest")
    dump.add_argument("--db-user")
    dump.add_argument("--db-host")
    dump.add_argument("--db-port", type=int)
    dump.add_argument("--reserved-database", action="append")
    dump.add_argument("--config", help="optional core config for telemetry ops events")
    dump.add_argument("--json", action="store_true")

    stage = ops_sub.add_parser("stage-dump", help="stage a dump and tag the restic backup")
    stage.add_argument("--dump", required=True)
    stage.add_argument("--staging-dir", required=True)
    stage.add_argument("--manifest")
    stage.add_argument("--tag", action="append")
    stage.add_argument("--repository")
    stage.add_argument("--stage-only", action="store_true")
    stage.add_argument("--config", help="optional core config for telemetry ops events")
    stage.add_argument("--json", action="store_true")

    tag = ops_sub.add_parser("tag-snapshot", help="add/remove restic snapshot tags")
    tag.add_argument("--snapshot-id", required=True)
    tag.add_argument("--add", action="append")
    tag.add_argument("--remove", action="append")
    tag.add_argument("--repository")
    tag.add_argument("--config", help="optional core config for telemetry ops events")
    tag.add_argument("--json", action="store_true")

    webhook = ops_sub.add_parser("webhook", help="run the HMAC webhook receiver")
    webhook.add_argument("--repo")
    webhook.add_argument("--secret-file")
    webhook.add_argument("--branch")
    webhook.add_argument("--remote")
    webhook.add_argument("--allowed-repo")
    webhook.add_argument("--bind")
    webhook.add_argument("--port", type=int)
    webhook.add_argument("--indexer-unit")

    retire = ops_sub.add_parser(
        "retirement-readiness",
        help="validate incumbent retirement readiness evidence (read-only)",
    )
    retire.add_argument("--evidence", required=True)
    retire.add_argument("--disposition", required=True)
    retire.add_argument("--dual-run-log")
    retire.add_argument(
        "--telemetry-db",
        help="telemetry SQLite database for evaluation-event shadow evidence",
    )
    retire.add_argument(
        "--epoch",
        help="telemetry epoch id (closed historical epochs allowed) with --telemetry-db",
    )
    retire.add_argument("--output")
    retire.add_argument("--json", action="store_true")

    raw = ops_sub.add_parser(
        "raw-chatgpt", help="reduced raw ChatGPT export preflight/plan/review/ingest"
    )
    raw_sub = raw.add_subparsers(dest="raw_command", required=True)
    raw_preflight = raw_sub.add_parser(
        "preflight", help="classify a raw export root without opening excluded paths"
    )
    raw_preflight.add_argument("--root", required=True)
    raw_preflight.add_argument("--policy", required=True)
    raw_preflight.add_argument("--json", action="store_true")

    raw_plan = raw_sub.add_parser(
        "plan", help="content-safe dry-run reduction plan for a raw export root"
    )
    raw_plan.add_argument("--root", required=True)
    raw_plan.add_argument("--policy", required=True)
    raw_plan.add_argument(
        "--max-reason-samples", type=int, default=16
    )
    raw_plan.add_argument(
        "--synthetic-only",
        action="store_true",
        help="label the dry-run input as synthetic fixtures",
    )
    raw_plan.add_argument("--live-dry-run", help="provenance label for an approved-sample plan")
    raw_plan.add_argument("--json", action="store_true")

    raw_review = raw_sub.add_parser(
        "review-record", help="create a signed PII review artifact for a plan"
    )
    raw_review.add_argument("--report", required=True)
    raw_review.add_argument("--output", required=True)
    raw_review.add_argument("--operator", required=True)
    raw_review.add_argument(
        "--approval",
        choices=("PENDING_OPERATOR_REVIEW", "APPROVED"),
        required=True,
    )
    raw_review.add_argument("--key-file", required=True)
    raw_review.add_argument("--ttl-seconds", type=int, default=86400)
    raw_review.add_argument("--note", default="")
    raw_review.add_argument(
        "--input-provenance",
        choices=("synthetic", "live"),
        default=None,
        help="override report provenance as synthetic or live input",
    )
    raw_review.add_argument("--live-dry-run", default=None)
    raw_review.add_argument("--json", action="store_true")

    raw_ingest = raw_sub.add_parser(
        "ingest", help="dry-run or signed-review-gated reduced archive ingest"
    )
    raw_ingest.add_argument("--root", required=True)
    raw_ingest.add_argument("--policy", required=True)
    raw_ingest.add_argument("--output", required=True)
    raw_ingest.add_argument("--pii-review")
    raw_ingest.add_argument("--key-file")
    raw_ingest.add_argument("--apply", action="store_true")
    raw_ingest.add_argument("--max-reason-samples", type=int, default=16)
    raw_ingest.add_argument("--synthetic-only", action="store_true")
    raw_ingest.add_argument("--live-dry-run")
    raw_ingest.add_argument("--json", action="store_true")

    raw_verify = raw_sub.add_parser(
        "verify-citations", help="verify D7 archive citations on a reduced archive"
    )
    raw_verify.add_argument("--archive", required=True)
    raw_verify.add_argument("--json", action="store_true")

    archive = ops_sub.add_parser(
        "archive", help="canonical archive projection preflight/build/rollback/canary"
    )
    archive_sub = archive.add_subparsers(dest="archive_command", required=True)
    for name, help_text in (
        ("preflight", "read-only archive projection preflight/dry-run"),
        ("build", "build a deterministic reduced archive projection generation"),
        ("rollback", "roll back the active archive projection generation"),
        ("drop", "drop a non-active archive projection generation"),
        ("canary", "run the isolated tombstone canary"),
    ):
        sub = archive_sub.add_parser(name, help=help_text)
        if name in {"preflight", "build", "canary"}:
            sub.add_argument("--config", required=True)
            sub.add_argument("--archive-root", required=True)
            sub.add_argument("--reduction-policy", required=True)
            sub.add_argument("--d7-record", required=True)
            sub.add_argument("--source-id", default="archive-main")
            sub.add_argument("--synthetic-only", action="store_true")
        if name == "preflight":
            sub.add_argument("--expected-conversations", type=int)
            sub.add_argument("--expected-turns", type=int)
        if name == "build":
            sub.add_argument("--work-dir", required=True)
            sub.add_argument("--build-id", required=True)
            sub.add_argument("--authorize-reduction", action="store_true")
            sub.add_argument("--activate", action="store_true")
            sub.add_argument("--built-at")
            sub.add_argument("--expected-conversations", type=int)
            sub.add_argument("--expected-turns", type=int)
        if name == "canary":
            sub.add_argument("--work-dir", required=True)
            sub.add_argument("--authorize-reduction", action="store_true")
            sub.add_argument("--canary-session-id")
            sub.add_argument("--built-at")
        if name in {"rollback", "drop"}:
            sub.add_argument("--config", required=True)
            sub.add_argument("--work-dir", required=True)
            sub.add_argument("--build-id", required=True)
            sub.add_argument("--synthetic-only", action="store_true")
        if name == "drop":
            sub.add_argument("--confirm-drop", action="store_true")
        sub.add_argument("--key-file", required=True)
        sub.add_argument("--json", action="store_true")

    enable = ops_sub.add_parser(
        "session-enablement",
        help="session enablement gates, approval, config apply, and rollback",
    )
    enable_sub = enable.add_subparsers(
        dest="session_enablement_command", required=True
    )
    gates = enable_sub.add_parser(
        "gates", help="evaluate session enablement gates from evidence reports"
    )
    gates.add_argument("--config", required=True)
    gates.add_argument("--d7-record", required=True)
    gates.add_argument("--preflight-report", required=True)
    gates.add_argument("--projection-report", required=True)
    gates.add_argument("--rollback-report", required=True)
    gates.add_argument("--canary-report", required=True)
    gates.add_argument("--erasure-probe")
    gates.add_argument("--waiver")
    gates.add_argument("--key-file", required=True)
    gates.add_argument("--json", action="store_true")
    approve = enable_sub.add_parser(
        "approve", help="record an operator approval for READY gates"
    )
    approve.add_argument("--gate-report", required=True)
    approve.add_argument("--output", required=True)
    approve.add_argument("--operator", required=True)
    approve.add_argument("--wp-e-parity-verified", action="store_true")
    approve.add_argument("--note", default="")
    approve.add_argument("--timestamp")
    approve.add_argument("--key-file", required=True)
    approve.add_argument("--config", help="optional core config for telemetry ops events")
    approve.add_argument("--json", action="store_true")
    apply_cmd = enable_sub.add_parser(
        "apply", help="write a validated config with sessions enabled"
    )
    apply_cmd.add_argument("--config", required=True)
    apply_cmd.add_argument("--settings", required=True)
    apply_cmd.add_argument("--gate-report", required=True)
    apply_cmd.add_argument("--approval", required=True)
    apply_cmd.add_argument("--output", required=True)
    apply_cmd.add_argument("--key-file", required=True)
    apply_cmd.add_argument("--json", action="store_true")
    rollback_cmd = enable_sub.add_parser(
        "rollback", help="write a validated config with sessions disabled"
    )
    rollback_cmd.add_argument("--config", required=True)
    rollback_cmd.add_argument("--output", required=True)
    rollback_cmd.add_argument("--previous-config")
    rollback_cmd.add_argument("--json", action="store_true")
    _ = (gates, approve, apply_cmd, rollback_cmd)

    adapter_probe = ops_sub.add_parser(
        "backup-adapter", help="probe the configured managed backup erasure adapter"
    )
    adapter_sub = adapter_probe.add_subparsers(
        dest="backup_adapter_command", required=True
    )
    probe_cmd = adapter_sub.add_parser("probe", help="probe adapter readiness")
    probe_cmd.add_argument("--config", required=True)
    probe_cmd.add_argument("--key-file", required=True)
    probe_cmd.add_argument("--json", action="store_true")

    waiver = ops_sub.add_parser(
        "erasure-waiver", help="record an explicit backup-erasure operator waiver"
    )
    waiver_sub = waiver.add_subparsers(dest="erasure_waiver_command", required=True)
    waiver_record = waiver_sub.add_parser(
        "record", help="persist an explicit WAIVE_BACKUP_ERASURE decision"
    )
    waiver_record.add_argument("--output", required=True)
    waiver_record.add_argument("--operator", required=True)
    waiver_record.add_argument(
        "--decision", required=True, choices=("WAIVE_BACKUP_ERASURE",)
    )
    waiver_record.add_argument("--scope", default="managed-backups")
    waiver_record.add_argument("--note", default="")
    waiver_record.add_argument("--recorded-at")
    waiver_record.add_argument("--acknowledge-unsupported", action="store_true")
    waiver_record.add_argument("--key-file", required=True)
    waiver_record.add_argument("--json", action="store_true")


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
            metrics_state=args.metrics_state,
            metrics_silo=args.metrics_silo,
        )
        _emit(report)
        return 0 if report["status"] in {"ACTIVATED", "BUILD_ONLY"} else 1
    if command == "metrics-export":
        from .metrics import export_metrics

        result = export_metrics(args.state, args.output, silo=args.silo)
        _emit(result)
        return 0
    if command == "metrics-record":
        from .metrics import record_metrics

        health = None
        if args.health_file:
            raw_health = json.loads(Path(args.health_file).read_text(encoding="utf-8"))
            if not isinstance(raw_health, Mapping):
                raise ValueError("health file must be a JSON object")
            health = raw_health
        search = None
        if args.search_latency_ms is not None:
            search = {
                "latency_ms": args.search_latency_ms,
                "failed": bool(args.search_failed),
                "vector_degraded": bool(args.search_vector_degraded),
                "grep_fallback": bool(args.search_grep_fallback),
                "authority_tier": args.authority_tier,
            }
        elif any(
            (
                args.search_failed,
                args.search_vector_degraded,
                args.search_grep_fallback,
                args.authority_tier is not None,
            )
        ):
            raise ValueError("search metric flags require --search-latency-ms")
        golden = None
        if args.golden_report:
            raw_report = json.loads(Path(args.golden_report).read_text(encoding="utf-8"))
            if not isinstance(raw_report, Mapping):
                raise ValueError("golden report must be a JSON object")
            golden = raw_report
        elif any(
            value is not None
            for value in (args.golden_recall, args.golden_precision, args.golden_ndcg)
        ):
            golden = {
                "recall": args.golden_recall,
                "precision": args.golden_precision,
                "ndcg": args.golden_ndcg,
            }
        mcp_up = None
        if args.mcp_up is not None:
            mcp_up = args.mcp_up == "true"
        probe = None
        if args.probe_mcp:
            def probe() -> bool:
                if args.config:
                    from ..api import ContextService
                    from ..mcp.tools import build_health

                    payload = build_health(ContextService.from_config(args.config))
                    return bool(payload.get("ok", False))
                return False
        result = record_metrics(
            state_path=args.state,
            config_path=args.config,
            silo=args.silo,
            health=health,
            search=search,
            golden=golden,
            golden_precision=args.golden_precision,
            mcp_up=mcp_up,
            mcp_probe=probe,
        )
        _emit(result)
        return 0
    if command == "restore-receipt":
        return _dispatch_receipt(args)
    if command == "restore-drill":
        from .restore import run_restore_drill
        from ..telemetry.writers import emit_ops_event_for_config_path

        started = time.monotonic()
        try:
            result = run_restore_drill(
                args.dump,
                production_database=args.production_database,
                restore_target=args.restore_target,
                reserved_databases=tuple(args.reserved_database or ()),
            )
        except Exception:
            emit_ops_event_for_config_path(
                getattr(args, "config", None),
                "restore_drill",
                status="error",
                error_code="INTERNAL",
                duration_ms=(time.monotonic() - started) * 1000.0,
            )
            raise
        ok = result.status == "PASS"
        emit_ops_event_for_config_path(
            getattr(args, "config", None),
            "restore_drill",
            status="ok" if ok else "error",
            error_code=None if ok else "INTERNAL",
            duration_ms=(time.monotonic() - started) * 1000.0,
            artifact_fingerprint=getattr(result, "dump_artifact_sha256", None),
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
            synthetic_only=bool(args.synthetic_only),
            live_dry_run=args.live_dry_run,
        )
        _emit(result)
        return 0
    if command == "reduction-review-record":
        from .reduction_review import record_reduction_review

        report = json.loads(Path(args.report).read_text(encoding="utf-8"))
        if not isinstance(report, Mapping):
            raise ValueError("report file must be a JSON object")
        result = record_reduction_review(
            report,
            args.output,
            operator=args.operator,
            operator_review=args.operator_review,
            note=args.note,
            synthetic_only=(
                None
                if args.input_provenance is None
                else args.input_provenance == "synthetic"
            ),
            live_dry_run=args.live_dry_run,
        )
        _emit(result)
        return 0
    if command == "dump":
        from .backup import run_dump, write_dump_manifest
        from ..telemetry.writers import emit_ops_event_for_config_path

        started = time.monotonic()
        reserved = tuple(args.reserved_database or ())
        try:
            manifest = run_dump(
                args.output,
                database=args.database,
                db_user=args.db_user,
                db_host=args.db_host,
                db_port=args.db_port,
                reserved_databases=reserved,
            )
        except Exception:
            emit_ops_event_for_config_path(
                getattr(args, "config", None),
                "backup",
                status="error",
                error_code="INTERNAL",
                duration_ms=(time.monotonic() - started) * 1000.0,
            )
            raise
        if args.manifest:
            write_dump_manifest(manifest, args.manifest)
        emit_ops_event_for_config_path(
            getattr(args, "config", None),
            "backup",
            status="ok",
            duration_ms=(time.monotonic() - started) * 1000.0,
            artifact_fingerprint=getattr(manifest, "artifact_sha256", None),
        )
        _emit({"status": "DUMPED", "manifest": manifest.to_dict()})
        return 0
    if command == "stage-dump":
        from .backup import DEFAULT_RESTIC_TAG, DumpManifest, stage_for_restic
        from ..telemetry.writers import emit_ops_event_for_config_path

        started = time.monotonic()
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
        try:
            result = stage_for_restic(
                args.dump,
                staging_dir=args.staging_dir,
                manifest=manifest,
                tags=tags,
                repository=args.repository,
                run_backup=not bool(args.stage_only),
            )
        except Exception:
            emit_ops_event_for_config_path(
                getattr(args, "config", None),
                "backup_stage",
                status="error",
                error_code="INTERNAL",
                duration_ms=(time.monotonic() - started) * 1000.0,
            )
            raise
        emit_ops_event_for_config_path(
            getattr(args, "config", None),
            "backup_stage",
            status="ok",
            duration_ms=(time.monotonic() - started) * 1000.0,
            artifact_fingerprint=getattr(result, "dump_sha256", None),
        )
        _emit(result.to_dict())
        return 0
    if command == "tag-snapshot":
        from .backup import DEFAULT_RESTIC_TAG, tag_snapshot
        from ..telemetry.writers import emit_ops_event_for_config_path

        started = time.monotonic()
        adds = tuple(args.add) if args.add else (DEFAULT_RESTIC_TAG,)
        try:
            result = tag_snapshot(
                args.snapshot_id,
                add=adds,
                remove=tuple(args.remove or ()),
                repository=args.repository,
            )
        except Exception:
            emit_ops_event_for_config_path(
                getattr(args, "config", None),
                "backup_tag",
                status="error",
                error_code="INTERNAL",
                duration_ms=(time.monotonic() - started) * 1000.0,
            )
            raise
        emit_ops_event_for_config_path(
            getattr(args, "config", None),
            "backup_tag",
            status="ok",
            duration_ms=(time.monotonic() - started) * 1000.0,
        )
        _emit(result)
        return 0
    if command == "webhook":
        from .webhook import config_from_args_and_env, serve

        config = config_from_args_and_env(args)
        _emit({"status": "LISTENING", "bind": config.bind_host, "port": config.bind_port})
        serve(config)
        return 0
    if command == "retirement-readiness":
        from ..evaluation.parity import load_dual_run_log
        from ..evaluation.tool_parity import load_disposition
        from .retirement import RetirementEvidenceError, evaluate_retirement_readiness

        if args.dual_run_log and args.telemetry_db:
            raise RetirementEvidenceError("MIXED_SHADOW_EVIDENCE_INPUTS")
        if args.epoch and not args.telemetry_db:
            raise RetirementEvidenceError("EPOCH_REQUIRES_TELEMETRY_DB")
        if args.telemetry_db and not args.epoch:
            raise RetirementEvidenceError("TELEMETRY_EPOCH_REQUIRED")
        try:
            evidence_payload = json.loads(
                Path(args.evidence).read_text(encoding="utf-8")
            )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RetirementEvidenceError("EVIDENCE_UNREADABLE") from exc
        try:
            disposition = load_disposition(args.disposition)
        except Exception as exc:
            raise RetirementEvidenceError("DISPOSITION_UNREADABLE") from exc
        dual_records = None
        if args.dual_run_log:
            log_path = Path(args.dual_run_log)
            if not log_path.is_file():
                raise RetirementEvidenceError("DUAL_RUN_LOG_NOT_FOUND")
            try:
                dual_records = load_dual_run_log(log_path)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RetirementEvidenceError("DUAL_RUN_LOG_UNREADABLE") from exc
        telemetry_records = None
        telemetry_epoch = None
        telemetry_source = None
        if args.telemetry_db:
            db_path = Path(args.telemetry_db)
            if not db_path.is_file():
                raise RetirementEvidenceError("TELEMETRY_DB_NOT_FOUND")
            from ..telemetry.errors import TelemetryError
            from ..telemetry.store import TelemetryStore

            try:
                store = TelemetryStore(db_path, initialize=False)
                telemetry_epoch = store.get_epoch(args.epoch)
                telemetry_records = store.fetch_events(
                    event_type="evaluation",
                    epoch_id=telemetry_epoch["epoch_id"],
                )
            except TelemetryError as exc:
                raise RetirementEvidenceError("TELEMETRY_DB_UNREADABLE") from exc
            except Exception as exc:  # noqa: BLE001 - bounded CLI error surface
                raise RetirementEvidenceError("TELEMETRY_DB_UNREADABLE") from exc
            telemetry_source = {
                "used": True,
                "path": str(db_path),
                "epoch_id": telemetry_epoch["epoch_id"],
                "epoch_state": telemetry_epoch["state"],
                "epoch_label": telemetry_epoch["label"],
                "build_id": telemetry_epoch["steady_state_build_id"],
                "golden_id": telemetry_epoch["golden_id"],
                "soak_credit": bool(telemetry_epoch.get("soak_credit", True)),
                "records_source": "evaluation_event_rows",
            }
        report = evaluate_retirement_readiness(
            evidence_payload,
            disposition=disposition,
            dual_run_records=dual_records,
            telemetry_records=telemetry_records,
            telemetry_epoch=telemetry_epoch,
            telemetry_source=telemetry_source,
        )
        if args.output:
            target = Path(args.output)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(report, sort_keys=True, indent=2) + "\n",
                encoding="utf-8",
            )
        _emit(report)
        return 0 if report.get("status") == "READY" else 1
    if command == "raw-chatgpt":
        return _dispatch_raw_chatgpt(args)
    return _dispatch_archive_ops(args)


def _dispatch_raw_chatgpt(args: argparse.Namespace) -> int:
    from .raw_chatgpt import (
        ingest_raw_chatgpt_export,
        plan_raw_chatgpt_ingest,
        preflight_raw_chatgpt_export,
        record_raw_chatgpt_pii_review,
        verify_archive_citations,
    )

    subcommand = args.raw_command
    if subcommand == "preflight":
        result = preflight_raw_chatgpt_export(args.root, policy_path=args.policy)
        _emit(result)
        return 0 if result.get("status") == "OK" else 1
    if subcommand == "plan":
        result = plan_raw_chatgpt_ingest(
            args.root,
            args.policy,
            max_reason_samples=args.max_reason_samples,
            synthetic_only=bool(args.synthetic_only),
            live_dry_run=args.live_dry_run,
        )
        _emit(result)
        return 0
    if subcommand == "review-record":
        report = json.loads(Path(args.report).read_text(encoding="utf-8"))
        if not isinstance(report, Mapping):
            raise ValueError("report file must be a JSON object")
        result = record_raw_chatgpt_pii_review(
            report,
            args.output,
            operator=args.operator,
            approval=args.approval,
            key_file=args.key_file,
            ttl_seconds=args.ttl_seconds,
            note=args.note,
            synthetic_only=(
                None
                if args.input_provenance is None
                else args.input_provenance == "synthetic"
            ),
            live_dry_run=args.live_dry_run,
        )
        _emit(result)
        return 0
    if subcommand == "ingest":
        result = ingest_raw_chatgpt_export(
            args.root,
            args.policy,
            args.output,
            apply=bool(args.apply),
            pii_review_path=args.pii_review,
            key_file=args.key_file,
            max_reason_samples=args.max_reason_samples,
            synthetic_only=bool(args.synthetic_only),
            live_dry_run=args.live_dry_run,
        )
        _emit(result)
        return 0 if result.get("status") in {"DRY_RUN", "WRITTEN"} else 1
    if subcommand == "verify-citations":
        result = verify_archive_citations(args.archive)
        _emit(result)
        return 0 if result.get("status") == "PASS" else 1


def _dispatch_archive_ops(args: argparse.Namespace) -> int:
    command = args.ops_command
    if command == "archive":
        from .archive_projection import (
            build_archive_projection,
            drop_archive_generation,
            preflight_archive_projection,
            rollback_archive_generation,
            run_tombstone_canary,
        )

        action = args.archive_command
        if action == "preflight":
            report = preflight_archive_projection(
                args.config,
                archive_root=args.archive_root,
                reduction_policy_path=args.reduction_policy,
                d7_record_path=args.d7_record,
                source_id=args.source_id,
                expected_conversations=args.expected_conversations,
                expected_turns=args.expected_turns,
                synthetic_only=bool(args.synthetic_only),
                key_file=args.key_file,
            )
            _emit(report)
            return 0 if report.get("status") == "PASS" else 1
        if action == "build":
            report = build_archive_projection(
                args.config,
                archive_root=args.archive_root,
                reduction_policy_path=args.reduction_policy,
                d7_record_path=args.d7_record,
                work_dir=args.work_dir,
                build_id=args.build_id,
                authorize_reduction=bool(args.authorize_reduction),
                activate=bool(args.activate),
                built_at=args.built_at,
                source_id=args.source_id,
                expected_conversations=args.expected_conversations,
                expected_turns=args.expected_turns,
                synthetic_only=bool(args.synthetic_only),
                key_file=args.key_file,
            )
            _emit(report)
            return 0 if report.get("status") in {"BUILT", "ACTIVATED"} else 1
        if action == "canary":
            report = run_tombstone_canary(
                args.config,
                archive_root=args.archive_root,
                reduction_policy_path=args.reduction_policy,
                d7_record_path=args.d7_record,
                work_dir=args.work_dir,
                authorize_reduction=bool(args.authorize_reduction),
                canary_session_id=args.canary_session_id,
                built_at=args.built_at,
                source_id=args.source_id,
                synthetic_only=bool(args.synthetic_only),
                key_file=args.key_file,
            )
            _emit(report)
            return 0 if report.get("status") == "PASS" else 1
        if action == "rollback":
            report = rollback_archive_generation(
                args.config,
                work_dir=args.work_dir,
                build_id=args.build_id,
                synthetic_only=bool(args.synthetic_only),
                key_file=args.key_file,
            )
            _emit(report)
            return 0 if report.get("status") == "ROLLED_BACK" else 1
        if action == "drop":
            report = drop_archive_generation(
                args.config,
                work_dir=args.work_dir,
                build_id=args.build_id,
                confirm_drop=bool(args.confirm_drop),
                synthetic_only=bool(args.synthetic_only),
                key_file=args.key_file,
            )
            _emit(report)
            return 0 if report.get("status") == "DROPPED" else 1
        return 2
    if command == "session-enablement":
        from .session_enablement import (
            apply_session_enablement,
            evaluate_session_enablement_gates,
            record_session_enablement_approval,
            rollback_session_enablement,
        )

        action = args.session_enablement_command
        if action == "gates":
            report = evaluate_session_enablement_gates(
                args.config,
                d7_record_path=args.d7_record,
                preflight_report_path=args.preflight_report,
                projection_report_path=args.projection_report,
                rollback_report_path=args.rollback_report,
                canary_report_path=args.canary_report,
                erasure_probe_path=args.erasure_probe,
                waiver_path=args.waiver,
                key_file=args.key_file,
            )
            _emit(report)
            return 0 if report.get("ready_for_operator_approval") else 1
        if action == "approve":
            started = time.monotonic()
            try:
                report = record_session_enablement_approval(
                    args.gate_report,
                    args.output,
                    operator=args.operator,
                    wp_e_parity_verified=bool(args.wp_e_parity_verified),
                    note=args.note,
                    timestamp=args.timestamp,
                    key_file=args.key_file,
                )
            except Exception:
                from ..telemetry.writers import emit_ops_event_for_config_path

                emit_ops_event_for_config_path(
                    getattr(args, "config", None),
                    "session_enablement",
                    status="error",
                    error_code="POLICY_VIOLATION",
                    duration_ms=(time.monotonic() - started) * 1000.0,
                )
                raise
            from ..telemetry.writers import emit_ops_event_for_config_path

            approval_fp = report.get("approval_fingerprint")
            emit_ops_event_for_config_path(
                getattr(args, "config", None),
                "session_enablement",
                status="ok",
                duration_ms=(time.monotonic() - started) * 1000.0,
                receipt_fingerprint=approval_fp
                if isinstance(approval_fp, str) and len(approval_fp) == 64
                else None,
            )
            _emit(report)
            return 0
        if action == "apply":
            report = apply_session_enablement(
                args.config,
                settings=args.settings,
                gate_report_path=args.gate_report,
                approval_path=args.approval,
                output_path=args.output,
                key_file=args.key_file,
            )
            _emit(report)
            return 0
        if action == "rollback":
            report = rollback_session_enablement(
                args.config,
                output_path=args.output,
                previous_config_path=args.previous_config,
            )
            _emit(report)
            return 0
        return 2
    if command == "backup-adapter":
        from ..config import load_config
        from ..sessions.backup import probe_backup_adapter

        if args.backup_adapter_command != "probe":
            return 2
        config = load_config(args.config).config
        report = probe_backup_adapter(
            config.sessions.backup_adapter,
            config.sessions.backup_adapter_options,
            key_file=args.key_file,
        )
        _emit(report)
        return 0 if report.get("status") == "READY" else 1
    if command == "erasure-waiver":
        from ..sessions.backup import record_backup_erasure_waiver

        if args.erasure_waiver_command != "record":
            return 2
        report = record_backup_erasure_waiver(
            args.output,
            operator=args.operator,
            decision=args.decision,
            note=args.note,
            scope=args.scope,
            recorded_at=args.recorded_at,
            acknowledge_unsupported=bool(args.acknowledge_unsupported),
            key_file=args.key_file,
        )
        _emit(report)
        return 0
    return 2


def _dispatch_receipt(args: argparse.Namespace) -> int:
    from .restore import (
        produce_restore_receipt,
        renew_restore_receipt,
        validate_receipt_document,
    )

    if args.receipt_command == "produce":
        per_store_counts = None
        if args.per_store_counts:
            raw_counts = json.loads(
                Path(args.per_store_counts).read_text(encoding="utf-8")
            )
            if not isinstance(raw_counts, Mapping):
                raise ValueError("per-store counts must be a JSON object")
            per_store_counts = raw_counts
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
            per_store_counts=per_store_counts,
            min_documents=args.min_documents,
            min_chunks=args.min_chunks,
            key_file=args.key_file,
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
            key_file=args.key_file,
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
            min_documents=args.min_documents,
            min_chunks=args.min_chunks,
            key_file=args.key_file,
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
