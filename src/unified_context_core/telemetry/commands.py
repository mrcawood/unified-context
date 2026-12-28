"""CLI wiring for telemetry status, rollups, pruning, epochs, and soak status.

Registered from ``unified_context_core.cli.build_parser`` as ``telemetry`` and
dispatched through ``run_telemetry_command``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Mapping

from ..models import TelemetryConfig
from .errors import TelemetryError
from .sink import telemetry_config_health
from .store import TelemetryStore


def add_telemetry_parser(subparsers) -> None:
    telemetry = subparsers.add_parser(
        "telemetry", help="content-free telemetry event log and soak queries"
    )
    sub = telemetry.add_subparsers(dest="telemetry_command", required=True)

    status = sub.add_parser("status", help="telemetry config and store health")
    _add_common_store_args(status)
    status.add_argument("--json", action="store_true")

    summary = sub.add_parser("summary", help="event counts, bounds, and counters")
    _add_common_store_args(summary)
    summary.add_argument("--json", action="store_true")

    rollup = sub.add_parser(
        "rollup", help="derive idempotent soak-day and daily rollup rows"
    )
    _add_common_store_args(rollup)
    rollup.add_argument("--day", help="UTC day YYYY-MM-DD (default: all event days)")
    rollup.add_argument("--json", action="store_true")

    prune = sub.add_parser("prune", help="apply telemetry retention targets")
    _add_common_store_args(prune)
    prune.add_argument("--now", help="UTC ISO timestamp for deterministic pruning")
    prune.add_argument("--detail-retention-days", type=int)
    prune.add_argument("--evaluation-retention-days", type=int)
    prune.add_argument("--rollup-retention-days", type=int)
    prune.add_argument("--max-detail-bytes", type=int)
    prune.add_argument("--json", action="store_true")

    epoch = sub.add_parser("epoch", help="steady-state soak epoch administration")
    epoch_sub = epoch.add_subparsers(dest="telemetry_epoch_command", required=True)
    start = epoch_sub.add_parser("start", help="start the single open soak epoch")
    _add_common_store_args(start)
    start.add_argument("--epoch-id")
    start.add_argument("--label", required=True)
    start.add_argument("--build-id", required=True)
    start.add_argument("--golden-id", required=True)
    start.add_argument(
        "--golden-status", choices=("PROVISIONAL", "FROZEN"), default="PROVISIONAL"
    )
    start.add_argument(
        "--mode", choices=("lexical", "hybrid", "lexical-first"), default="hybrid"
    )
    start.add_argument("--route-policy")
    start.add_argument("--target-chunks", type=int, default=0)
    start.add_argument(
        "--required-comparable-count",
        "--comparable-count",
        dest="required_comparable_count",
        type=int,
        default=0,
    )
    start.add_argument("--config-fingerprint")
    start.add_argument("--policy-fingerprint")
    start.add_argument("--started-at")
    start.add_argument(
        "--require-production-scale",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    start.add_argument(
        "--require-production-claim",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    start.add_argument("--json", action="store_true")
    close = epoch_sub.add_parser("close", help="close the open epoch")
    _add_common_store_args(close)
    close.add_argument("--epoch", default="current")
    close.add_argument("--ended-at")
    close.add_argument("--json", action="store_true")
    listing = epoch_sub.add_parser("list", help="list all epochs including closed")
    _add_common_store_args(listing)
    listing.add_argument("--json", action="store_true")
    _add_legacy_import_parser(
        epoch_sub.add_parser(
            "import-legacy",
            help="import historical dual-run JSONL into a closed pre-steady-state epoch",
        )
    )

    legacy = sub.add_parser(
        "import-legacy",
        aliases=["backfill-legacy"],
        help="import historical dual-run JSONL into a closed pre-steady-state epoch",
    )
    _add_legacy_import_parser(legacy)

    soak = sub.add_parser(
        "soak-status", help="query soak eligibility over telemetry for an epoch"
    )
    _add_common_store_args(soak)
    soak.add_argument("--epoch", default="current")
    soak.add_argument("--json", action="store_true")

    export = sub.add_parser(
        "export-prometheus",
        help="export telemetry rollups and latest soak status as Prometheus text",
    )
    _add_common_store_args(export)
    export.add_argument("--output", required=True, help="Prometheus textfile output path")
    export.add_argument(
        "--epoch",
        default="latest",
        help="epoch id, current, or latest (default: open epoch, else latest epoch)",
    )
    export.add_argument("--json", action="store_true")


def _add_legacy_import_parser(parser: argparse.ArgumentParser) -> None:
    _add_common_store_args(parser)
    parser.add_argument(
        "--dual-run-log",
        required=True,
        help="read-only legacy dual-run JSONL ledger path",
    )
    parser.add_argument("--epoch-id", default="pre-steady-state")
    parser.add_argument("--label", default="pre-steady-state")
    parser.add_argument("--ended-at")
    parser.add_argument("--json", action="store_true")


def _add_common_store_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", help="core config JSON with a telemetry block")
    parser.add_argument("--db", help="explicit telemetry SQLite database path")


def _emit(payload: object) -> None:
    sys.stdout.write(
        json.dumps(payload, sort_keys=True, allow_nan=False, default=str) + "\n"
    )


def _load_config(args: argparse.Namespace) -> Any:
    config_path = getattr(args, "config", None)
    if not config_path:
        return None
    from ..config import load_config

    return load_config(config_path).config


def _resolve_db_path(args: argparse.Namespace, config: Any) -> Path | None:
    db = getattr(args, "db", None)
    if db:
        return Path(db)
    if config is not None and getattr(config.telemetry, "path", None) is not None:
        return Path(config.telemetry.path)
    return None


def _require_db_path(args: argparse.Namespace, config: Any) -> Path:
    path = _resolve_db_path(args, config)
    if path is None:
        raise TelemetryError(
            "telemetry database path is required", code="TELEMETRY_PATH_REQUIRED"
        )
    return path


def _config_fingerprint(config: Any) -> str | None:
    if config is None:
        return None
    try:
        payload = config.to_fingerprint_dict()
    except Exception:  # noqa: BLE001 - optional convenience fingerprint
        return None
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _status_command(args: argparse.Namespace) -> int:
    config = _load_config(args)
    telemetry_config = config.telemetry if config is not None else None
    health = telemetry_config_health(telemetry_config)
    path = _resolve_db_path(args, config)
    payload: dict[str, Any] = {
        "ok": True,
        "enabled": bool(health["enabled"]),
        "health_code": health["health_code"],
        "path": str(path) if path is not None else None,
        "fingerprinting": bool(health["fingerprinting"]),
        "key_id": health["key_id"],
        "exists": bool(path is not None and path.is_file()),
        "schema_version": None,
        "journal_mode": None,
        "counters": {
            "dropped_total": 0,
            "write_failures_total": 0,
            "detail_truncated": False,
        },
        "total_events": 0,
        "counts_by_type": {},
        "counts_by_status": {},
        "epochs": {"total": 0, "open": 0, "closed": 0},
        "open_epoch": None,
    }
    if path is not None and path.is_file():
        store = TelemetryStore(path, initialize=False)
        try:
            status = store.status()
        except TelemetryError as exc:
            payload["store_health_code"] = exc.code
            payload["error"] = {"code": exc.code, "message": str(exc)}
        else:
            payload["schema_version"] = status["meta"]["schema_version"]
            payload["journal_mode"] = status["journal_mode"]
            payload["counters"] = {
                "dropped_total": status["counters"]["dropped_total"],
                "write_failures_total": status["counters"]["write_failures_total"],
                "detail_truncated": status["counters"]["detail_truncated"],
                "last_prune_at": status["counters"]["last_prune_at"],
            }
            payload["total_events"] = status["total_events"]
            payload["counts_by_type"] = status["counts_by_type"]
            payload["counts_by_status"] = status["counts_by_status"]
            payload["epochs"] = status["epochs"]
            payload["open_epoch"] = status["open_epoch"]
            payload["first_event"] = status["first_event"]
            payload["last_event"] = status["last_event"]
    _emit(payload)
    return 0


def _summary_command(args: argparse.Namespace) -> int:
    config = _load_config(args)
    path = _require_db_path(args, config)
    store = TelemetryStore(path, initialize=False)
    payload = store.summary()
    payload["ok"] = True
    payload["path"] = str(path)
    _emit(payload)
    return 0


def _rollup_command(args: argparse.Namespace) -> int:
    config = _load_config(args)
    path = _require_db_path(args, config)
    if not path.is_file():
        raise TelemetryError(
            "telemetry store does not exist", code="TELEMETRY_STORE_UNAVAILABLE"
        )
    store = TelemetryStore(path)
    report = store.derive_rollups(args.day)
    report["ok"] = True
    _emit(report)
    return 0


def _prune_command(args: argparse.Namespace) -> int:
    config = _load_config(args)
    path = _require_db_path(args, config)
    if not path.is_file():
        raise TelemetryError(
            "telemetry store does not exist", code="TELEMETRY_STORE_UNAVAILABLE"
        )
    telemetry_config = (
        config.telemetry if config is not None else TelemetryConfig()
    )
    store = TelemetryStore(path)
    report = store.prune(
        now=args.now,
        detail_retention_days=(
            args.detail_retention_days
            if args.detail_retention_days is not None
            else telemetry_config.detail_retention_days
        ),
        evaluation_retention_days=(
            args.evaluation_retention_days
            if args.evaluation_retention_days is not None
            else telemetry_config.evaluation_retention_days
        ),
        rollup_retention_days=(
            args.rollup_retention_days
            if args.rollup_retention_days is not None
            else telemetry_config.rollup_retention_days
        ),
        max_detail_bytes=(
            args.max_detail_bytes
            if args.max_detail_bytes is not None
            else telemetry_config.max_detail_bytes
        ),
    )
    report["ok"] = True
    _emit(report)
    return 0


def _epoch_command(args: argparse.Namespace) -> int:
    config = _load_config(args)
    path = _require_db_path(args, config)
    command = args.telemetry_epoch_command
    if command == "import-legacy":
        return _legacy_import_command(args, path)
    store = TelemetryStore(path)
    if command == "start":
        route_policy = args.route_policy
        if route_policy is None:
            route_policy = (
                "lexical_only"
                if args.mode == "lexical"
                else "lexical_first_hybrid_conceptual"
            )
        config_fingerprint = args.config_fingerprint or _config_fingerprint(config)
        epoch = store.start_epoch(
            epoch_id=args.epoch_id,
            label=args.label,
            steady_state_build_id=args.build_id,
            golden_id=args.golden_id,
            required_golden_status=args.golden_status,
            required_mode=args.mode,
            required_route_policy=route_policy,
            target_chunks=args.target_chunks,
            required_comparable_count=args.required_comparable_count,
            require_production_scale=bool(args.require_production_scale),
            require_production_claim=bool(args.require_production_claim),
            config_fingerprint=config_fingerprint,
            policy_fingerprint=args.policy_fingerprint,
            started_at=args.started_at,
        )
        _emit({"ok": True, "epoch": epoch})
        return 0
    if command == "close":
        epoch = store.close_epoch(args.epoch, ended_at=args.ended_at)
        _emit({"ok": True, "epoch": epoch})
        return 0
    if command == "list":
        _emit({"ok": True, "epochs": store.list_epochs()})
        return 0
    raise TelemetryError("unsupported epoch command", code="INVALID_ARGUMENT")


def _legacy_import_command(args: argparse.Namespace, path: Path) -> int:
    from ..evaluation.parity import load_dual_run_log

    log_path = Path(args.dual_run_log)
    if not log_path.is_file():
        raise TelemetryError(
            "legacy dual-run ledger not found", code="TELEMETRY_LEGACY_LOG_NOT_FOUND"
        )
    try:
        records = load_dual_run_log(log_path)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise TelemetryError(
            "legacy dual-run ledger is unreadable", code="TELEMETRY_LEGACY_LOG_INVALID"
        ) from exc
    store = TelemetryStore(path)
    report = store.import_legacy_dual_run(
        records,
        epoch_id=args.epoch_id,
        label=args.label,
        ended_at=args.ended_at,
    )
    report["ok"] = True
    report["path"] = str(path)
    report["source_ledger"] = str(log_path)
    _emit(report)
    return 0


def _soak_status_command(args: argparse.Namespace) -> int:
    config = _load_config(args)
    path = _require_db_path(args, config)
    store = TelemetryStore(path, initialize=False)
    payload = store.soak_status(args.epoch)
    payload["ok"] = True
    _emit(payload)
    return 0


def _export_prometheus_command(args: argparse.Namespace) -> int:
    from .metrics import export_prometheus

    config = _load_config(args)
    path = _require_db_path(args, config)
    telemetry_config = config.telemetry if config is not None else TelemetryConfig()
    epoch = getattr(args, "epoch", "latest")
    report = export_prometheus(
        path,
        args.output,
        telemetry_config=telemetry_config,
        epoch=epoch,
    )
    report["ok"] = True
    _emit(report)
    return 0


def _dispatch(args: argparse.Namespace) -> int:
    command = args.telemetry_command
    if command == "status":
        return _status_command(args)
    if command == "summary":
        return _summary_command(args)
    if command == "rollup":
        return _rollup_command(args)
    if command == "prune":
        return _prune_command(args)
    if command == "epoch":
        return _epoch_command(args)
    if command in {"import-legacy", "backfill-legacy"}:
        config = _load_config(args)
        path = _require_db_path(args, config)
        return _legacy_import_command(args, path)
    if command == "soak-status":
        return _soak_status_command(args)
    if command == "export-prometheus":
        return _export_prometheus_command(args)
    raise TelemetryError("unsupported telemetry command", code="INVALID_ARGUMENT")


def run_telemetry_command(args: argparse.Namespace) -> int:
    try:
        return _dispatch(args)
    except TelemetryError as exc:
        _emit(
            {
                "ok": False,
                "error": {
                    "code": exc.code,
                    "message": str(exc),
                    "reason": exc.code,
                },
            }
        )
        return 2
    except (ValueError, TypeError) as exc:
        _emit(
            {
                "ok": False,
                "error": {
                    "code": "INVALID_ARGUMENT",
                    "message": str(exc),
                    "reason": "INVALID_ARGUMENT",
                },
            }
        )
        return 2
    except Exception:  # noqa: BLE001 - stable CLI error surface
        _emit(
            {
                "ok": False,
                "error": {
                    "code": "INTERNAL",
                    "message": "telemetry command failed",
                    "reason": "INTERNAL",
                },
            }
        )
        return 2


__all__ = [
    "add_telemetry_parser",
    "run_telemetry_command",
]
