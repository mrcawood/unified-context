"""Command-line surface.

WP-01 owns ``validate-config``.  WP-02 adds the initial ``conformance run``
and content-safe ``index plan`` commands.  Later work packages add their
owned commands without changing the explicit-registry contract.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from typing import Mapping, Sequence

from .config import load_config
from .errors import CoreError, ErrorCode
from .storage.registry import load_backend_registry


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="unified-context-core",
        description="Portable unified-context core contract CLI",
    )
    parser.add_argument(
        "--backend-registry",
        default="builtin:sqlite",
        metavar="MODULE:FACTORY",
        help="explicit backend registry (default: builtin:sqlite)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate = subparsers.add_parser(
        "validate-config", help="validate a JSON config and emit effective values"
    )
    validate.add_argument("--config", required=True, help="path to config JSON")
    validate.add_argument(
        "--json", action="store_true", help="emit machine-readable JSON"
    )

    conformance = subparsers.add_parser(
        "conformance", help="run synthetic conformance suites"
    )
    conformance_sub = conformance.add_subparsers(
        dest="conformance_command", required=True
    )
    run = conformance_sub.add_parser("run", help="run a conformance suite")
    run.add_argument("--profile", default="generic-v1")
    run.add_argument("--suite", default="retrieval")
    run.add_argument("--backend", default="sqlite")
    run.add_argument("--fixtures")
    run.add_argument("--junit")
    run.add_argument(
        "--test-results",
        action="append",
        default=[],
        help="JUnit XML test report backing requirement statuses (repeatable)",
    )
    run.add_argument("--json-report")

    compatibility = subparsers.add_parser(
        "compatibility", help="frozen compatibility capture comparison"
    )
    compatibility_sub = compatibility.add_subparsers(
        dest="compatibility_command", required=True
    )
    diff = compatibility_sub.add_parser(
        "diff", help="classify baseline/candidate capture differences"
    )
    diff.add_argument("--baseline", required=True, help="WP-00 raw capture JSON")
    diff.add_argument("--candidate", required=True, help="candidate capture JSON")
    diff.add_argument("--profile", required=True, help="compatibility profile ID")
    diff.add_argument(
        "--classification", required=True, help="reviewed classification ledger"
    )
    diff.add_argument("--json", action="store_true", help="emit JSON")

    index = subparsers.add_parser("index", help="index planning and administration")
    index_sub = index.add_subparsers(dest="index_command", required=True)
    plan = index_sub.add_parser(
        "plan", help="content-safe connector/reduction/prune dry-run"
    )
    plan.add_argument("--config", required=True, help="path to config JSON")
    plan.add_argument("--source", help="limit the plan to one source instance")
    plan.add_argument(
        "--work-dir",
        help="private generation base (defaults to the configured index parent)",
    )
    plan.add_argument(
        "--json", action="store_true", help="emit machine-readable JSON"
    )

    build = index_sub.add_parser(
        "build", help="build a private v3 generation without activating it"
    )
    build.add_argument("--config", required=True, help="path to config JSON")
    build.add_argument("--work-dir", required=True, help="private generation base")
    build.add_argument("--json", action="store_true", help="emit JSON")

    validate = index_sub.add_parser(
        "validate", help="validate exactly one generation read-only"
    )
    validate.add_argument("--config", required=True, help="path to config JSON")
    validate.add_argument("--index", dest="index_path", help="explicit DB path")
    validate.add_argument("--work-dir", help="private generation base")
    validate.add_argument("--build-id", help="generation build ID")
    validate.add_argument(
        "--active", action="store_true", help="validate the configured active DB"
    )
    validate.add_argument("--json", action="store_true", help="emit JSON")

    migrate = index_sub.add_parser(
        "migrate", help="copy and migrate legacy v1/v2 DBs side-by-side"
    )
    migrate.add_argument("--config", help="optional config JSON for silo/policy")
    migrate.add_argument("--legacy-v1", help="path to a legacy v1 DB")
    migrate.add_argument("--legacy-v2", help="path to a legacy v2 DB")
    migrate.add_argument("--work-dir", required=True, help="private generation base")
    migrate.add_argument("--json", action="store_true", help="emit JSON")

    prune = index_sub.add_parser(
        "prune", help="write a restore-gated pruned generation (never activates)"
    )
    prune.add_argument("--config", required=True, help="path to config JSON")
    prune.add_argument("--work-dir", required=True, help="private generation base")
    prune.add_argument("--build-id", required=True, help="source generation ID")
    prune.add_argument("--restore-receipt", help="restore receipt path")
    prune.add_argument(
        "--authorize-first-prune",
        action="store_true",
        help="explicit local first-prune authorization",
    )
    prune.add_argument("--json", action="store_true", help="emit JSON")

    activate = index_sub.add_parser(
        "activate", help="atomically activate a validated generation"
    )
    activate.add_argument("--config", required=True, help="path to config JSON")
    activate.add_argument("--work-dir", required=True, help="private generation base")
    activate.add_argument("--build-id", required=True, help="generation build ID")
    activate.add_argument("--restore-receipt", help="restore receipt path")
    activate.add_argument(
        "--authorize-first-prune",
        action="store_true",
        help="explicit local first-prune authorization",
    )
    activate.add_argument("--json", action="store_true", help="emit JSON")

    rollback = index_sub.add_parser(
        "rollback", help="restore the previous generation or legacy DB"
    )
    rollback.add_argument("--config", required=True, help="path to config JSON")
    rollback.add_argument("--work-dir", required=True, help="private generation base")
    rollback.add_argument("--build-id", required=True, help="target build ID")
    rollback.add_argument("--restore-receipt", help="restore receipt path")
    rollback.add_argument(
        "--authorize-first-prune",
        action="store_true",
        help="explicit local first-prune authorization",
    )
    rollback.add_argument("--json", action="store_true", help="emit JSON")

    search = subparsers.add_parser(
        "search", help="search the active index read-only"
    )
    search.add_argument("--config", required=True, help="path to config JSON")
    search.add_argument("--query", required=True, help="bounded search query")
    search.add_argument("--limit", type=int, default=10, help="result limit (caller maximum)")
    search.add_argument(
        "--verbosity",
        type=int,
        default=2,
        help="presentation verbosity 0-5 (default 2: at most 5 hits)",
    )
    search.add_argument("--metrics-state", help="record content-free search metrics state")
    search.add_argument(
        "--grep-fallback",
        action="store_true",
        help="record that this search was answered by the documented grep fallback",
    )
    search.add_argument("--json", action="store_true", help="emit JSON")

    health = subparsers.add_parser(
        "health", help="report active index health/freshness read-only"
    )
    health.add_argument("--config", required=True, help="path to config JSON")
    health.add_argument("--json", action="store_true", help="emit JSON")

    serve = subparsers.add_parser(
        "serve", help="serve MCP over the validated transport"
    )
    serve.add_argument("--config", required=True, help="path to config JSON")
    serve.add_argument(
        "--json",
        action="store_true",
        help="emit a content-safe READY JSONL status before serving",
    )

    sessions = subparsers.add_parser(
        "sessions", help="silo-isolated session administration"
    )
    sessions_sub = sessions.add_subparsers(
        dest="sessions_command", required=True
    )
    sessions_delete = sessions_sub.add_parser(
        "delete", help="durably tombstone one session and filter managed stores"
    )
    sessions_delete.add_argument("--silo", required=True)
    sessions_delete.add_argument("--session-id", required=True)
    sessions_delete.add_argument("--config", required=True)
    sessions_delete.add_argument("--json", action="store_true")
    sessions_purge = sessions_sub.add_parser(
        "purge", help="tombstone sessions older than the retention window"
    )
    sessions_purge.add_argument("--config", required=True)
    sessions_purge.add_argument("--retention-days", required=True, type=int)
    sessions_purge.add_argument("--json", action="store_true")
    sessions_reexport = sessions_sub.add_parser(
        "re-export", help="write new validated v2 envelopes for legacy snapshots"
    )
    sessions_reexport.add_argument("--silo", required=True)
    sessions_reexport.add_argument("--config", required=True)
    sessions_reexport.add_argument("--json", action="store_true")

    golden = subparsers.add_parser(
        "golden", help="golden-set validation, wall-clock harness, and tool parity"
    )
    golden_sub = golden.add_subparsers(dest="golden_command", required=True)

    golden_validate = golden_sub.add_parser(
        "validate", help="validate the golden set split and provenance"
    )
    golden_validate.add_argument("--golden", required=True)
    golden_validate.add_argument("--json", action="store_true")

    golden_run = golden_sub.add_parser(
        "run", help="run the wall-clock harness against a configured index"
    )
    golden_run.add_argument("--golden", required=True)
    golden_run.add_argument("--config", required=True)
    golden_run.add_argument(
        "--mode", choices=("lexical", "hybrid", "lexical-first"), default="lexical"
    )
    golden_run.add_argument(
        "--scale", choices=("synthetic", "derived", "production"), default="derived"
    )
    golden_run.add_argument("--production-chunks", type=int)
    golden_run.add_argument("--limit", type=int, default=10)
    golden_run.add_argument("--include-new-capability", action="store_true")
    golden_run.add_argument("--dual-run-log")
    golden_run.add_argument("--output")
    golden_run.add_argument("--metrics-state")
    golden_run.add_argument("--json", action="store_true")

    golden_score = golden_sub.add_parser(
        "score", help="score recorded top-k rankings with the harness metrics"
    )
    golden_score.add_argument("--golden", required=True)
    golden_score.add_argument("--rankings", required=True)
    golden_score.add_argument(
        "--mode", choices=("lexical", "hybrid", "lexical-first"), default="hybrid"
    )
    golden_score.add_argument(
        "--scale", choices=("synthetic", "derived", "production"), default="production"
    )
    golden_score.add_argument("--production-chunks", type=int)
    golden_score.add_argument("--metrics-state")
    golden_score.add_argument("--json", action="store_true")

    golden_compare = golden_sub.add_parser(
        "compare", help="evaluate parity thresholds between baseline and candidate reports"
    )
    golden_compare.add_argument("--golden")
    golden_compare.add_argument("--baseline", required=True)
    golden_compare.add_argument("--candidate", required=True)
    golden_compare.add_argument(
        "--route", choices=("lexical", "hybrid", "lexical-first")
    )
    golden_compare.add_argument("--json", action="store_true")

    golden_dual = golden_sub.add_parser(
        "dual-run-status", help="summarize a dual-run JSONL ledger"
    )
    golden_dual.add_argument("--log", required=True)
    golden_dual.add_argument("--json", action="store_true")

    golden_parity = golden_sub.add_parser(
        "tool-parity", help="evaluate incumbent/core MCP tool dispositions"
    )
    golden_parity.add_argument("--disposition", required=True)
    golden_parity.add_argument("--incumbent-tools")
    golden_parity.add_argument("--core-tools")
    golden_parity.add_argument("--json", action="store_true")

    from .ops.commands import add_ops_parser

    add_ops_parser(subparsers)
    from .telemetry.commands import add_telemetry_parser

    add_telemetry_parser(subparsers)
    return parser


def _emit(payload: object, *, stream: object = None) -> None:
    target = sys.stdout if stream is None else stream
    target.write(json.dumps(payload, sort_keys=True, allow_nan=False) + "\n")


def _write_json(path: str | Path, payload: object) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(payload, sort_keys=True, indent=2, allow_nan=False) + "\n"
    )


def _write_junit(path: str | Path, report: dict[str, object]) -> None:
    cases = report.get("cases", [])
    assert isinstance(cases, list)
    failures = [case for case in cases if case.get("status") != "PASS"]
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<testsuite name="{report.get("suite", "retrieval")}" '
        f'tests="{len(cases)}" failures="{len(failures)}">',
    ]
    for case in cases:
        lines.append(
            f'  <testcase classname="{report.get("profile", "profile")}" '
            f'name="{case.get("id", "case")}">'
        )
        if case.get("status") != "PASS":
            lines.append('    <failure message="conformance case failed"/>')
        lines.append("  </testcase>")
    lines.append("</testsuite>")
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines) + "\n")


POLICY_FALLBACK_WARNING = "POLICY_FALLBACK_GENERIC"


def _policy_for_scope(
    policy_config: object,
    *,
    warnings: list[str] | None = None,
) -> object:
    """Resolve a configured policy without silent fallback.

    A configured ``path`` takes precedence over ``builtin``.  Failures honor
    ``fail_closed``; the documented non-fail-closed fallback is generic-v1 and
    is reported through ``warnings`` (and therefore in ``index plan``).
    """

    from .conformance.runner import load_profile

    path = getattr(policy_config, "path", None)
    builtin = getattr(policy_config, "builtin", None) or "generic-v1"
    fail_closed = bool(getattr(policy_config, "fail_closed", True))
    try:
        if path is not None:
            return load_profile(Path(path)).policy
        return load_profile(str(builtin)).policy
    except Exception as exc:
        if fail_closed:
            if isinstance(exc, CoreError):
                raise
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "configured policy could not be loaded",
                field_name="policy",
                reason="POLICY_LOAD_FAILED",
            ) from exc
        if warnings is not None:
            warnings.append(POLICY_FALLBACK_WARNING)
        return load_profile("generic-v1").policy


def _load_reduction_policy(config: object, policy_config: object) -> object:
    from .policy.reduction import JsonRuleReductionPolicy

    path = getattr(policy_config, "path", None)
    if path is None:
        profile_name = getattr(policy_config, "reduction_profile", None)
        if profile_name:
            candidates = [
                Path.cwd() / "tests" / "conformance" / "fixtures" / "policy" / f"{profile_name}.json",
                Path(__file__).resolve().parent
                / "conformance"
                / "fixtures"
                / "policy"
                / f"{profile_name}.json",
            ]
            path = next((candidate for candidate in candidates if candidate.is_file()), None)
    if path is None:
        return None
    raw = json.loads(Path(path).read_text())
    if not isinstance(raw, dict):
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "reduction policy document is invalid",
            field_name="reduction.policy_ref",
            reason="REDUCTION_POLICY_INVALID",
        )
    if raw.get("kind") != "reduction-rules":
        return None
    rules = tuple(raw.get("rules", ()))
    return JsonRuleReductionPolicy(
        policy_id=str(raw.get("policy_id", "reduction-local")),
        version=str(raw.get("version", "1.0.0")),
        rules=rules,
        default_eligible=bool(raw.get("default_eligible", True)),
        default_artifact_class=str(raw.get("default_artifact_class", "unspecified")),
        default_content_class=str(raw.get("default_content_class", "unspecified")),
        default_risk_class=str(raw.get("default_risk_class", "unspecified")),
        default_reasons=tuple(raw.get("default_reasons", ())),
    )


def _merge_counts(target: dict[str, int], source: Mapping[str, object]) -> None:
    for key, value in source.items():
        if isinstance(value, int) and not isinstance(value, bool):
            target[key] = target.get(key, 0) + value


def _merge_reduction_payloads(
    payloads: list[Mapping[str, object]],
    *,
    enabled: bool,
    dry_run: bool,
    max_reason_samples: int,
) -> dict[str, object]:
    if not payloads:
        return {
            "enabled": enabled,
            "dry_run": True,
            "operator_gate_required": bool(enabled and not dry_run),
            "enforced": False,
            "policy_fingerprint": None,
            "total_records": 0,
            "eligible_records": 0,
            "excluded_records": 0,
            "class_counts": {
                "artifact_class": {},
                "content_class": {},
                "risk_class": {},
            },
            "reason_counts": {},
            "reason_samples": [],
        }
    class_counts: dict[str, dict[str, int]] = {
        "artifact_class": {},
        "content_class": {},
        "risk_class": {},
    }
    reason_counts: dict[str, int] = {}
    reason_samples: set[str] = set()
    policy_fingerprint = None
    total = eligible = excluded = 0
    for payload in payloads:
        total += int(payload.get("total_records", 0))
        eligible += int(payload.get("eligible_records", 0))
        excluded += int(payload.get("excluded_records", 0))
        if policy_fingerprint is None and payload.get("policy_fingerprint"):
            policy_fingerprint = payload["policy_fingerprint"]
        for key in class_counts:
            values = payload.get("class_counts", {})
            if isinstance(values, Mapping) and isinstance(values.get(key), Mapping):
                _merge_counts(class_counts[key], values[key])  # type: ignore[arg-type]
        _merge_counts(reason_counts, payload.get("reason_counts", {}))  # type: ignore[arg-type]
        for reason in payload.get("reason_samples", []) or []:
            if isinstance(reason, str):
                reason_samples.add(reason)
    return {
        "enabled": enabled,
        "dry_run": True,
        "operator_gate_required": bool(enabled and not dry_run),
        "enforced": False,
        "policy_fingerprint": policy_fingerprint,
        "total_records": total,
        "eligible_records": eligible,
        "excluded_records": excluded,
        "class_counts": class_counts,
        "reason_counts": dict(sorted(reason_counts.items())),
        "reason_samples": sorted(reason_samples)[:max_reason_samples],
    }


def _index_plan(args: argparse.Namespace) -> int:
    from .connectors.base import (
        FULL_SNAPSHOT,
        ConnectorBatch,
        SystemClock,
        batch_is_complete,
        fingerprint_json,
        plan_build,
        publication_gate,
    )
    from .connectors.registry import collect_source
    from .models import Completeness, PruneOutcome, RunCounters, SourceState
    from .policy.reduction import apply_reduction
    from .sessions.tombstones import TombstoneStore

    loaded = _load_cli_config(args)
    config = loaded.config
    tombstones = TombstoneStore(
        getattr(getattr(config, "sessions", None), "tombstones_path", None)
    )
    selected = [
        source
        for source in config.sources
        if source.enabled and (args.source is None or source.id == args.source)
    ]
    if args.source is not None and not selected:
        _emit(
            {
                "error": {
                    "code": "NOT_FOUND",
                    "message": "requested source is not configured",
                    "retryable": False,
                    "details": {"reason": "SOURCE_NOT_FOUND"},
                }
            }
        )
        return 2
    source_entries: list[dict[str, object]] = []
    batches = []
    source_modes: dict[str, str] = {}
    reduction_payloads: list[Mapping[str, object]] = []
    policy_warnings: list[str] = []
    clock = SystemClock()

    def reduction_for(
        source: object, documents: Sequence[object]
    ) -> Mapping[str, object]:
        if not config.reduction.enabled:
            _, plan = apply_reduction(
                (),
                None,
                enabled=False,
                dry_run=True,
                max_reason_samples=config.reduction.max_reason_samples,
            )
            return plan.to_dict()
        scope = config.policy_scopes[
            config.reduction.policy_ref
            or getattr(source, "policy_ref", None)
            or config.default_policy_ref
        ]
        reduction_policy = _load_reduction_policy(config, scope)
        if reduction_policy is None:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "reduction is enabled but no reduction policy is configured",
                field_name="reduction.policy_ref",
                reason="REDUCTION_POLICY_UNRESOLVED",
            )
        records = [
            document.to_dict()
            for document in documents
            if hasattr(document, "to_dict")
        ]
        _, plan = apply_reduction(
            records,
            reduction_policy,
            enabled=True,
            dry_run=True,
            operator_authorized=False,
            max_reason_samples=config.reduction.max_reason_samples,
            silo=config.silo,
            source_instance=getattr(source, "id", "source"),
            source_kind=getattr(source, "kind", "kb"),
        )
        payload = plan.to_dict()
        payload["policy_fingerprint"] = reduction_policy.describe().fingerprint
        payload["operator_gate_required"] = bool(
            config.reduction.enabled and not config.reduction.dry_run
        )
        return payload

    for source in selected:
        policy_config = config.policy_scopes[
            source.policy_ref or config.default_policy_ref
        ]
        source_policy_warnings: list[str] = []
        policy = _policy_for_scope(
            policy_config, warnings=source_policy_warnings
        )
        policy_warnings.extend(source_policy_warnings)
        policy_fingerprint = policy.describe().fingerprint
        mode = str(source.options.get("mode", FULL_SNAPSHOT))
        if mode not in {FULL_SNAPSHOT, "DELTA"}:
            _emit(
                {
                    "error": {
                        "code": "POLICY_VIOLATION",
                        "message": "connector mode is invalid",
                        "retryable": False,
                        "details": {"reason": "CONFIG_VALUE"},
                    }
                }
            )
            return 2
        source_modes[source.id] = mode
        source_started = clock.now().isoformat()
        try:
            batch = collect_source(
                source,
                silo=config.silo,
                policy=policy,
                limits=config.limits,
                clock=clock,
                tombstones=tombstones,
            )
        except CoreError as exc:
            reason = exc.reason or "SOURCE_UNAVAILABLE"
            failed_at = clock.now().isoformat()
            completeness = Completeness(
                complete=False,
                coverage="unknown",
                reason_codes=(reason,),
            )
            counters = RunCounters()
            failed_state = SourceState(
                source_instance=source.id,
                connector=source.connector,
                connector_version="1.0.0",
                status="FAILED" if source.required else "DEGRADED",
                started_at=source_started,
                completed_at=failed_at,
                watermark=None,
                checkpoint_fingerprint=None,
                record_count=0,
                error_codes=(reason,),
                refresh_owner=None,
                expected_refresh_seconds=source.expected_refresh_seconds,
                freshness_deadline=None,
                policy_fingerprint=policy_fingerprint,
                resolved_revision=None,
                dirty=None,
                completeness=completeness,
                counters=counters,
                prune_outcome=PruneOutcome("BLOCKED_INCOMPLETE_SCAN"),
            )
            failed_batch = ConnectorBatch(
                documents=(),
                turns=(),
                state=failed_state,
                mode=mode,
                warnings=(reason,),
                stats={
                    "required": 1 if source.required else 0,
                    "complete": 0,
                    "network_attempts": 0,
                },
                completeness=completeness,
                counters=counters,
                prune=PruneOutcome("BLOCKED_INCOMPLETE_SCAN"),
            )
            batches.append(failed_batch)
            reduction_payload = reduction_for(source, ())
            reduction_payloads.append(reduction_payload)
            source_entries.append(
                {
                    "source_instance": source.id,
                    "kind": source.kind,
                    "connector": source.connector,
                    "mode": mode,
                    "status": "FAILED" if source.required else "DEGRADED",
                    "error_codes": [reason],
                    "policy_fingerprint": policy_fingerprint,
                    "policy_warnings": list(source_policy_warnings),
                    "record_count": 0,
                    "counters": counters.to_dict(),
                    "completeness": completeness.to_dict(),
                    "prune": PruneOutcome("BLOCKED_INCOMPLETE_SCAN").to_dict(),
                    "publishable": not source.required,
                    "degraded": not source.required,
                    "warnings": [] if source.required else [
                        "OPTIONAL_SOURCE_INCOMPLETE"
                    ],
                    "fingerprint": fingerprint_json(
                        {"source": source.id, "status": "FAILED", "reason": reason}
                    ),
                    "reduction": dict(reduction_payload),
                }
            )
            continue
        batches.append(batch)
        reduction_payload = reduction_for(source, batch.documents)
        reduction_payloads.append(reduction_payload)
        source_complete = batch_is_complete(batch)
        source_failed = batch.state.status == "FAILED"
        source_publishable = (
            source_complete and not source_failed
        ) or not source.required
        source_degraded = not source.required and (
            source_failed or not source_complete
        )
        if source_failed:
            status = "DEGRADED" if not source.required else "FAILED"
        elif not source_complete:
            status = "DEGRADED" if not source.required else "FAILED"
        else:
            status = batch.state.status
        warnings = list(batch.warnings)
        if not source.required and (source_failed or not source_complete):
            if "OPTIONAL_SOURCE_INCOMPLETE" not in warnings:
                warnings.append("OPTIONAL_SOURCE_INCOMPLETE")
        elif source.required and (source_failed or not source_complete):
            if "REQUIRED_SOURCE_INCOMPLETE" not in warnings:
                warnings.append("REQUIRED_SOURCE_INCOMPLETE")
        source_entries.append(
            {
                "source_instance": source.id,
                "kind": source.kind,
                "connector": batch.state.connector,
                "mode": batch.mode,
                "status": status,
                "error_codes": list(batch.state.error_codes),
                "policy_fingerprint": policy_fingerprint,
                "policy_warnings": list(source_policy_warnings),
                "record_count": len(batch.documents),
                "counters": batch.counters.to_dict(),
                "completeness": batch.completeness.to_dict(),
                "prune": batch.prune.to_dict(),
                "publishable": source_publishable,
                "degraded": source_degraded,
                "warnings": warnings,
                "fingerprint": batch.state.checkpoint_fingerprint,
                "coverage_fingerprint": fingerprint_json(
                    sorted(document.uri for document in batch.documents)
                ),
                "reduction": dict(reduction_payload),
            }
        )
    from .storage.build_planner import enrich_prune_plan, operational_coverage

    active_documents, active_metadata = _active_planning_state(
        config, _resolve_work_dir(args, config), _default_policy(config)
    )
    work_dir = _resolve_work_dir(args, config)
    plan = plan_build(
        active_documents,
        batches,
        build_id="dry-run",
        sources=config.sources,
    )

    stores, realms = operational_coverage(
        config,
        work_dir,
        active_build_id=(
            active_metadata.index_build_id if active_metadata is not None else None
        ),
    )
    removals_present = bool(
        plan.prune_plan
        and (plan.prune_plan.absence_candidates or plan.prune_plan.explicit_deletions)
    )
    first_prune_needed = bool(
        removals_present
        and _first_prune_required_for(config, work_dir)
    )
    if plan.prune_plan is not None:
        plan = replace(
            plan,
            prune_plan=enrich_prune_plan(
                plan.prune_plan,
                required_store_ids=stores,
                required_realm_ids=realms,
                first_prune_required=first_prune_needed,
            ),
        )
    reduction_payload = _merge_reduction_payloads(
        [dict(payload) for payload in reduction_payloads],
        enabled=config.reduction.enabled,
        dry_run=config.reduction.dry_run,
        max_reason_samples=config.reduction.max_reason_samples,
    )
    gate_ok, gate_warnings = publication_gate(tuple(batches))
    publishable = bool(gate_ok and plan.publishable)
    if not publishable:
        publication_status = "UNAVAILABLE"
    elif gate_warnings or plan.degraded:
        publication_status = "DEGRADED"
    else:
        publication_status = "CURRENT"
    combined_warnings = list(dict.fromkeys([*gate_warnings, *plan.warnings]))
    fingerprint_effective = {
        key: value for key, value in loaded.effective.items() if key != "telemetry"
    }
    payload = {
        "dry_run": True,
        "config_fingerprint": hashlib.sha256(
            json.dumps(fingerprint_effective, sort_keys=True).encode()
        ).hexdigest(),
        "source_modes": dict(plan.source_modes),
        "sources": source_entries,
        "planned_counts": {
            "additions": plan.additions,
            "updates": plan.updates,
            "absence_candidates": plan.absence_candidates,
            "explicit_deletions": plan.explicit_deletions,
            "carry_forward": plan.carry_forward,
        },
        "content_fingerprint": plan.content_fingerprint,
        "coverage_fingerprint": plan.coverage_fingerprint,
        "content_coverage_fingerprint": plan.content_coverage_fingerprint,
        "prune_plan": plan.prune_plan.to_dict() if plan.prune_plan else None,
        "prune_requirements": {
            "required_store_ids": list(
                plan.prune_plan.required_store_ids if plan.prune_plan else ()
            ),
            "required_realm_ids": list(
                plan.prune_plan.required_realm_ids if plan.prune_plan else ()
            ),
            "first_prune_required": bool(
                plan.prune_plan.first_prune_required if plan.prune_plan else False
            ),
            "authorization": (
                "REQUIRED"
                if plan.prune_plan and plan.prune_plan.first_prune_required
                else "NOT_REQUIRED"
            ),
            "reason_codes": list(
                plan.prune_plan.outcome.reason_codes if plan.prune_plan else ()
            ),
            "outcome": (
                plan.prune_plan.outcome.status
                if plan.prune_plan
                else "NOT_REQUESTED"
            ),
            "dry_run": True,
        },
        "publication": {
            "publishable": publishable,
            "status": publication_status,
            "warnings": combined_warnings,
        },
        "policy_warnings": list(dict.fromkeys(policy_warnings)),
        "reduction": reduction_payload,
        "operator_gate": {
            "required_before_enforcement": bool(
                config.reduction.enabled and not config.reduction.dry_run
            ),
            "enforced": False,
        },
    }
    _emit(payload)
    return 0


def _new_build_id(prefix: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{prefix}-{stamp}-{uuid.uuid4().hex[:12]}"


def _configured_index_path(config_path: str | Path) -> Path | None:
    """Read the configured CONTEXT_DB path without resolving a final symlink.

    ``load_config`` canonicalizes output paths for validation; CLI operations
    must instead act on the configured pointer path itself.
    """

    try:
        raw = json.loads(Path(config_path).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, Mapping):
        return None
    index = raw.get("index")
    if not isinstance(index, Mapping):
        return None
    value = index.get("path")
    if not isinstance(value, str) or not value:
        return None
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = Path(config_path).resolve().parent / candidate
    return Path(os.path.abspath(candidate))


def _load_cli_config(args: argparse.Namespace):
    registry = load_backend_registry(args.backend_registry)
    loaded = load_config(
        args.config,
        backend_registry=registry,
        registry_spec=args.backend_registry,
    )
    configured_index = _configured_index_path(args.config)
    if configured_index is not None:
        config = replace(
            loaded.config,
            index=replace(loaded.config.index, path=configured_index),
        )
        effective = dict(loaded.effective)
        effective_index = dict(effective.get("index", {}))
        effective_index["path"] = str(configured_index)
        effective["index"] = effective_index
        loaded = replace(loaded, config=config, effective=effective)
    return loaded


def _resolve_work_dir(args: argparse.Namespace, config: object) -> Path:
    """Shared work-dir resolution for plan/build/prune/activate/rollback."""

    value = getattr(args, "work_dir", None)
    if value:
        return Path(value)
    index_path = getattr(getattr(config, "index", None), "path", None)
    if index_path is not None:
        return Path(index_path).parent
    return Path.cwd()


def _index_backend(config: object) -> str:
    return str(getattr(getattr(config, "index", None), "backend", "sqlite"))


def _is_postgres_backend(config: object) -> bool:
    return _index_backend(config) == "postgres"


def _vector_leg_configured(config: object) -> bool:
    scopes = getattr(config, "policy_scopes", {}) or {}
    for scope in scopes.values():
        legs = getattr(scope, "retrieval_legs", None)
        if legs is None:
            continue
        configured = tuple(getattr(legs, "required", ())) + tuple(
            getattr(legs, "optional", ())
        )
        if "vector" in configured:
            return True
    return False


def _embedder_for_config(config: object) -> object | None:
    if not _vector_leg_configured(config):
        return None
    from .retrieval.ollama import (
        DEFAULT_OLLAMA_ENDPOINT_ENV,
        OllamaEmbedder,
    )

    if not os.environ.get(DEFAULT_OLLAMA_ENDPOINT_ENV):
        return None
    options = getattr(getattr(config, "index", None), "backend_options", {})
    value = options.get("embedding_dimensions") if isinstance(options, Mapping) else None
    try:
        dimensions = int(value) if value is not None else 1024
    except (TypeError, ValueError):
        dimensions = 1024
    if dimensions < 1:
        dimensions = 1024
    raw_timeout = os.environ.get("UNIFIED_CONTEXT_EMBED_TIMEOUT", "300")
    try:
        timeout = float(raw_timeout)
    except (TypeError, ValueError):
        timeout = 300.0
    if timeout <= 0:
        timeout = 300.0
    return OllamaEmbedder(dimensions=dimensions, timeout=timeout)


def _postgres_backend(config: object, policy: object, work_dir: Path):
    from .storage.postgres import PostgresBackend

    return PostgresBackend(
        config=config,
        policy=policy,
        work_dir=work_dir,
        embedder=_embedder_for_config(config),
    )


def _default_policy(config: object) -> object:
    return _policy_for_scope(
        config.policy_scopes[config.default_policy_ref]  # type: ignore[attr-defined]
    )


def _collect_batches(config: object, clock: object, tombstones: object = None):
    from .connectors.base import (
        FULL_SNAPSHOT,
        ConnectorBatch,
        batch_is_complete,
    )
    from .connectors.registry import collect_source
    from .models import Completeness, PruneOutcome, RunCounters, SourceState

    batches = []
    for source in config.sources:  # type: ignore[attr-defined]
        if not source.enabled:
            continue
        policy_config = config.policy_scopes[  # type: ignore[attr-defined]
            source.policy_ref or config.default_policy_ref  # type: ignore[attr-defined]
        ]
        policy = _policy_for_scope(policy_config)
        mode = str(source.options.get("mode", FULL_SNAPSHOT))
        if mode not in {FULL_SNAPSHOT, "DELTA"}:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "connector mode is invalid",
                field_name="source.options.mode",
                reason="CONFIG_VALUE",
            )
        started = clock.now().isoformat()
        try:
            batch = collect_source(
                source,
                silo=config.silo,  # type: ignore[attr-defined]
                policy=policy,
                limits=config.limits,  # type: ignore[attr-defined]
                clock=clock,
                tombstones=tombstones,
            )
        except CoreError as exc:
            reason = exc.reason or "SOURCE_UNAVAILABLE"
            completed = clock.now().isoformat()
            completeness = Completeness(
                complete=False, coverage="unknown", reason_codes=(reason,)
            )
            counters = RunCounters()
            state = SourceState(
                source_instance=source.id,
                connector=source.connector,
                connector_version="1.0.0",
                status="FAILED" if source.required else "DEGRADED",
                started_at=started,
                completed_at=completed,
                watermark=None,
                checkpoint_fingerprint=None,
                record_count=0,
                error_codes=(reason,),
                refresh_owner=None,
                expected_refresh_seconds=source.expected_refresh_seconds,
                freshness_deadline=None,
                policy_fingerprint=policy.describe().fingerprint,
                resolved_revision=None,
                dirty=None,
                completeness=completeness,
                counters=counters,
                prune_outcome=PruneOutcome("BLOCKED_INCOMPLETE_SCAN"),
            )
            batch = ConnectorBatch(
                documents=(),
                turns=(),
                state=state,
                mode=mode,
                warnings=(reason,),
                stats={
                    "required": 1 if source.required else 0,
                    "complete": 0,
                    "network_attempts": 0,
                },
                completeness=completeness,
                counters=counters,
                prune=PruneOutcome("BLOCKED_INCOMPLETE_SCAN"),
            )
        batches.append(batch)
    return batches


def _active_documents(
    work_dir: Path, policy: object, configured_path: object = None
):
    from .storage.sqlite import SQLiteIndexReader

    candidates: list[Path] = []
    if configured_path is not None:
        configured = Path(str(configured_path))
        try:
            configured.resolve().relative_to(work_dir.resolve())
        except (OSError, ValueError):
            pass
        else:
            candidates.append(configured)
    candidates.append(work_dir / "context_index.db")
    for context in candidates:
        if not context.is_symlink():
            continue
        reader = SQLiteIndexReader(context, policy=policy)
        try:
            return reader.all_documents(), reader.metadata()
        finally:
            reader.close()
    return (), None


def _active_planning_state(
    config: object, work_dir: Path, policy: object
) -> tuple[tuple[object, ...], object | None]:
    """Read active v3 or regular-legacy records without writing either."""

    if _is_postgres_backend(config):
        from .storage.postgres import PostgresIndexReader

        reader = PostgresIndexReader(
            None, config=config, policy=policy
        )
        try:
            try:
                metadata = reader.metadata()
                return tuple(reader.all_documents()), metadata
            except CoreError as exc:
                if exc.code == ErrorCode.INDEX_UNAVAILABLE:
                    return (), None
                raise
        finally:
            reader.close()

    from .storage.activation import SQLiteActivation

    state = SQLiteActivation(config, work_dir, policy=policy)._active_state()
    if state is None:
        return (), None
    if state.get("kind") == "v3":
        return tuple(state.get("documents", ())), state.get("metadata")
    if state.get("kind") == "legacy":
        return tuple(state.get("documents", ())), None
    return (), None


def _first_prune_required_for(
    config: object,
    work_dir: Path,
    *,
    backend: object | None = None,
) -> bool:
    if _is_postgres_backend(config):
        if backend is not None:
            return bool(backend.activation.first_prune_required())  # type: ignore[attr-defined]
        policy = _default_policy(config)
        temp_backend = _postgres_backend(config, policy, work_dir)
        try:
            return bool(temp_backend.activation.first_prune_required())
        finally:
            temp_backend.close()
    from .storage.activation import first_prune_required

    return bool(first_prune_required(work_dir / "prune-history.json"))


def _generation_path(work_dir: Path, build_id: str) -> Path:
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", build_id) is None:
        raise CoreError(
            ErrorCode.INVALID_ARGUMENT,
            "build ID is invalid",
            field_name="build_id",
            reason="BUILD_ID_INVALID",
        )
    base = (work_dir / "generations").resolve()
    target = (work_dir / "generations" / build_id / "context_index.db").resolve()
    try:
        target.relative_to(base)
    except ValueError:
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "generation path escapes the generation area",
            field_name="build_id",
            reason="GENERATION_PATH_UNSAFE",
        ) from None
    return target


def _source_complete(metadata: object) -> bool:
    for state in getattr(metadata, "source_states", ()):
        completeness = getattr(state, "completeness", None)
        if completeness is None or not completeness.complete:
            return False
        if completeness.coverage != "full":
            return False
        if getattr(state, "status", "") == "FAILED":
            return False
    return True


def _index_build(args: argparse.Namespace) -> int:
    from .connectors.base import SystemClock, publication_gate
    from .sessions.tombstones import TombstoneStore
    from .storage.build_planner import (
        StorageBuildPlanner,
        metadata_for_plan,
        operational_coverage,
    )
    from .storage.sqlite import SQLiteIndexWriter
    from .telemetry.writers import emit_index_event, policy_fingerprint

    loaded = _load_cli_config(args)
    config = loaded.config
    work_dir = _resolve_work_dir(args, config)
    clock = SystemClock()
    policy = _default_policy(config)
    policy_fp = policy_fingerprint(policy)
    source_count = len(tuple(getattr(config, "sources", ()) or ()))
    tombstones = TombstoneStore(
        getattr(getattr(config, "sessions", None), "tombstones_path", None)
    )
    backend = (
        _postgres_backend(config, policy, work_dir)
        if _is_postgres_backend(config)
        else None
    )
    if (
        backend is not None
        and _vector_leg_configured(config)
        and getattr(backend.writer, "embedder", None) is None
    ):
        backend.close()
        raise CoreError(
            ErrorCode.VECTOR_MODEL_MISMATCH,
            "vector retrieval leg is configured but the embedding endpoint is unavailable",
            field_name="retrieval_legs.optional",
            reason="EMBEDDER_ENDPOINT_UNAVAILABLE",
        )
    started = time.monotonic()
    build_id = _new_build_id("build")
    emit_index_event(
        config,
        "build_start",
        build_id=build_id,
        source_count=source_count,
        policy_fingerprint=policy_fp,
    )
    try:
        batches = _collect_batches(config, clock, tombstones)
        gate_ok, gate_warnings = publication_gate(tuple(batches))
        active_documents, active_metadata = _active_planning_state(
            config, work_dir, policy
        )
        first_prune_needed = _first_prune_required_for(
            config, work_dir, backend=backend
        )
        stores, realms = operational_coverage(
            config,
            work_dir,
            active_build_id=(
                active_metadata.index_build_id
                if active_metadata is not None
                else None
            ),
            target_build_id=build_id,
        )
        planner = StorageBuildPlanner(
            silo=config.silo,
            first_prune_required=first_prune_needed,
            extra_store_ids=stores,
            extra_realm_ids=realms,
        )
        plan = planner.plan(
            active_documents,
            tuple(batches),
            tombstones=tombstones,
            sources=config.sources,
        )
        if not gate_ok and "REQUIRED_SOURCE_INCOMPLETE" not in plan.warnings:
            plan = replace(
                plan,
                publishable=False,
                warnings=tuple(dict.fromkeys((*plan.warnings, *gate_warnings))),
            )
        prune_plan = replace(plan.prune_plan, build_id=build_id)
        plan = replace(plan, prune_plan=prune_plan)
        metadata = metadata_for_plan(
            build_id=build_id,
            built_at=clock.now().isoformat(),
            config=config,
            policy_fingerprint=policy.describe().fingerprint,
            plan=plan,
            documents=plan.documents,
            turns=plan.turns,
        )
        generation_dir = work_dir / "generations" / build_id
        writer = backend.writer if backend is not None else SQLiteIndexWriter(policy=policy)
        receipt = writer.build(
            plan, plan.documents, plan.turns, metadata, generation_dir
        )
        emit_index_event(
            config,
            "build_finish",
            build_id=build_id,
            duration_ms=(time.monotonic() - started) * 1000.0,
            document_count=int(getattr(receipt, "document_count", 0) or 0),
            chunk_count=int(getattr(metadata, "chunk_count", 0) or 0),
            source_count=source_count,
            policy_fingerprint=policy_fp,
        )
        _emit(receipt.to_dict())
        return 0
    except Exception as exc:
        emit_index_event(
            config,
            "build_finish",
            status="error",
            error_code=str(exc.code) if isinstance(exc, CoreError) else "INTERNAL",
            build_id=build_id,
            duration_ms=(time.monotonic() - started) * 1000.0,
            source_count=source_count,
            policy_fingerprint=policy_fp,
        )
        raise
    finally:
        if backend is not None:
            backend.close()


def _index_validate(args: argparse.Namespace) -> int:
    from .storage.sqlite import SQLiteIndexAdmin
    from .telemetry.writers import emit_index_event

    loaded = _load_cli_config(args)
    config = loaded.config
    policy = _default_policy(config)
    started = time.monotonic()
    source_count = len(tuple(getattr(config, "sources", ()) or ()))

    def record_validation(report: object) -> None:
        valid = bool(getattr(report, "valid", False))
        errors = getattr(report, "errors", ()) or ()
        emit_index_event(
            config,
            "validate",
            status="ok" if valid else "error",
            error_code=None if valid else (errors[0] if errors else "INTERNAL"),
            build_id=getattr(report, "build_id", None),
            duration_ms=(time.monotonic() - started) * 1000.0,
            document_count=int(getattr(report, "document_count", 0) or 0),
            chunk_count=0,
            source_count=source_count,
        )

    targets = []
    if args.index_path:
        targets.append("index")
    if args.work_dir or args.build_id:
        targets.append("generation")
    if args.active:
        targets.append("active")
    if len(targets) != 1 or (
        "generation" in targets and not (args.work_dir and args.build_id)
    ):
        _emit(
            {
                "error": {
                    "code": "INVALID_ARGUMENT",
                    "message": (
                        "exactly one of --index, --work-dir with --build-id, "
                        "or --active is required"
                    ),
                    "retryable": False,
                    "details": {"reason": "VALIDATION_TARGET_INVALID"},
                }
            }
        )
        return 2
    if _is_postgres_backend(config):
        from .storage.postgres import generation_locator

        work_dir = _resolve_work_dir(args, config)
        backend = _postgres_backend(config, policy, work_dir)
        try:
            if args.index_path:
                target = str(args.index_path)
            elif args.active:
                reader = backend.reader_for(None)
                target = generation_locator(reader.generation_id())
                reader.close()
            else:
                target = generation_locator(str(args.build_id))
            report = backend.admin.validate(target)
        finally:
            backend.close()
        record_validation(report)
        _emit(report.to_dict())
        return 0 if report.valid else 1
    if args.index_path:
        target = Path(args.index_path)
    elif args.active:
        target = Path(config.index.path)
    else:
        target = _generation_path(Path(args.work_dir), str(args.build_id))
    report = SQLiteIndexAdmin(policy=policy).validate(target)
    record_validation(report)
    _emit(report.to_dict())
    return 0 if report.valid else 1


def _index_migrate(args: argparse.Namespace) -> int:
    from .storage.migrations import migrate_legacy_databases

    config = None
    silo = "legacy"
    policy = None
    if args.config:
        loaded = _load_cli_config(args)
        config = loaded.config
        silo = config.silo
        policy = _default_policy(config)
    report = migrate_legacy_databases(
        legacy_v1=args.legacy_v1,
        legacy_v2=args.legacy_v2,
        work_dir=args.work_dir,
        silo=silo,
        config=config,
        policy=policy,
    )
    _emit(report.to_dict())
    return 0


def _index_prune(args: argparse.Namespace) -> int:
    from .connectors.base import BuildPlan, SystemClock
    from .models import PruneOutcome
    from .screening import screening_settings_by_source
    from .storage.activation import (
        load_prune_history,
        write_prune_history,
    )
    from .storage.build_planner import operational_coverage, transition_plan
    from .storage.receipts import evaluate_prune_gate
    from .storage.sqlite import (
        SQLiteIndexAdmin,
        SQLiteIndexReader,
        SQLiteIndexWriter,
    )
    from .telemetry.writers import emit_index_event

    loaded = _load_cli_config(args)
    config = loaded.config
    work_dir = _resolve_work_dir(args, config)
    policy = _default_policy(config)
    postgres = _is_postgres_backend(config)
    started = time.monotonic()
    source_count = len(tuple(getattr(config, "sources", ()) or ()))
    backend = (
        _postgres_backend(config, policy, work_dir) if postgres else None
    )

    def record_prune(
        *,
        status: str,
        build_id: object,
        document_count: int = 0,
        chunk_count: int = 0,
        error_code: object = None,
        pruned_count: int = 0,
    ) -> None:
        emit_index_event(
            config,
            "prune",
            status=status,
            error_code=error_code,
            build_id=build_id,
            duration_ms=(time.monotonic() - started) * 1000.0,
            document_count=document_count,
            chunk_count=chunk_count,
            source_count=source_count,
            pruned_count=pruned_count,
        )

    try:
        _, active_metadata = _active_planning_state(config, work_dir, policy)
        if postgres:
            from .storage.postgres import generation_locator

            target = generation_locator(str(args.build_id))
            validation = backend.admin.validate(target)  # type: ignore[union-attr]
        else:
            target = _generation_path(work_dir, args.build_id)
            validation = SQLiteIndexAdmin(policy=policy).validate(target)
        if not validation.valid:
            record_prune(
                status="error",
                error_code="INDEX_CORRUPT",
                build_id=args.build_id,
            )
            _emit(
                {
                    "error": {
                        "code": "INDEX_CORRUPT",
                        "message": "source generation failed validation",
                        "retryable": False,
                        "details": {"reason": "TARGET_VALIDATION_FAILED"},
                    },
                    "validation": validation.to_dict(),
                }
            )
            return 2
        if postgres:
            reader = backend.reader_for(target)  # type: ignore[union-attr]
        else:
            reader = SQLiteIndexReader(target, policy=policy)
        try:
            metadata = reader.metadata()
            documents = reader.all_documents()
            turns = reader.all_turns()
            session_states = reader.session_source_states()
            conflicts = reader.session_conflicts()
        finally:
            reader.close()
        plan = metadata.prune_plan
        removals = bool(plan.absence_candidates or plan.explicit_deletions)
        if not removals:
            record_prune(
                status="ok",
                build_id=metadata.index_build_id,
                document_count=int(getattr(metadata, "document_count", 0) or 0),
                chunk_count=int(getattr(metadata, "chunk_count", 0) or 0),
            )
            _emit(
                {
                    "status": "NOT_REQUESTED",
                    "build_id": metadata.index_build_id,
                    "source_modes": dict(metadata.build_modes),
                    "prune_plan": plan.to_dict(),
                    "activated": False,
                }
            )
            return 0
        if not _first_prune_required_for(
            config, work_dir, backend=backend
        ):
            plan = replace(plan, first_prune_required=False)
        else:
            plan = replace(plan, first_prune_required=True)
        clock = SystemClock()
        outcome = evaluate_prune_gate(
            plan,
            receipt_path=args.restore_receipt,
            restore_receipts_dir=config.restore_receipts_dir,
            restore_receipt_key_file=config.restore_receipt_key_file,
            authorize_first_prune=bool(args.authorize_first_prune),
            now=clock.now().isoformat(),
            source_complete=_source_complete(metadata),
        )
        if outcome.status != "READY":
            record_prune(
                status="error",
                error_code="PRUNE_BLOCKED",
                build_id=metadata.index_build_id,
                document_count=int(getattr(metadata, "document_count", 0) or 0),
                chunk_count=int(getattr(metadata, "chunk_count", 0) or 0),
            )
            _emit(
                {
                    "error": {
                        "code": "PRUNE_BLOCKED",
                        "message": "source-driven removal requires restore gates",
                        "retryable": False,
                        "details": {"reason": outcome.status},
                    },
                    "prune_outcome": outcome.to_dict(),
                }
            )
            return 2
        removed = set(plan.absence_candidate_uris) | set(
            plan.explicit_deletion_uris
        )
        kept = tuple(
            document for document in documents if document.uri not in removed
        )
        new_build_id = _new_build_id("prune")
        required_stores = tuple(plan.required_store_ids)
        required_realms = tuple(plan.required_realm_ids)
        extra_stores, extra_realms = operational_coverage(
            config,
            work_dir,
            active_build_id=(
                active_metadata.index_build_id
                if active_metadata is not None
                else None
            ),
            target_build_id=metadata.index_build_id,
        )
        required_stores = tuple(
            dict.fromkeys((*required_stores, *extra_stores))
        )
        required_realms = tuple(
            dict.fromkeys((*required_realms, *extra_realms))
        )
        transition = transition_plan(
            documents,
            kept,
            source_modes=dict(metadata.build_modes),
            build_id=new_build_id,
            required_store_ids=required_stores,
            required_realm_ids=required_realms,
            first_prune_required=False,
        )
        pruned_outcome = PruneOutcome(
            "PRUNED",
            reason_codes=("PRUNE_APPLIED",),
            restore_receipt_id=outcome.restore_receipt_id,
            restore_receipt_expires_at=outcome.restore_receipt_expires_at,
            first_prune_authorized=outcome.first_prune_authorized,
        )
        new_plan = replace(
            transition,
            absence_candidates=plan.absence_candidates,
            absence_candidate_uris=tuple(plan.absence_candidate_uris),
            explicit_deletions=plan.explicit_deletions,
            explicit_deletion_uris=tuple(plan.explicit_deletion_uris),
            carry_forward=plan.carry_forward,
            first_prune_required=False,
            outcome=pruned_outcome,
        )
        build_plan = BuildPlan(
            source_modes=dict(metadata.build_modes),
            source_requirements=dict(
                getattr(metadata, "source_requirements", {})
            ),
            documents=kept,
            turns=turns,
            source_states=tuple(metadata.source_states),
            session_states=tuple(session_states),
            session_conflicts=tuple(conflicts),
            additions=new_plan.additions,
            updates=new_plan.updates,
            absence_candidate_uris=new_plan.absence_candidate_uris,
            explicit_deletion_uris=new_plan.explicit_deletion_uris,
            carry_forward_uris=tuple(
                document.uri
                for document in kept
                if document.uri not in set(new_plan.absence_candidate_uris)
            ),
            content_fingerprint=new_plan.content_fingerprint,
            coverage_fingerprint=new_plan.coverage_fingerprint,
            content_coverage_fingerprint=new_plan.content_coverage_fingerprint,
            prune_plan=new_plan,
            publishable=bool(getattr(metadata, "publishable", True)),
            degraded=bool(getattr(metadata, "degraded", False)),
            warnings=tuple(getattr(metadata, "warnings", ())),
            source_screening=screening_settings_by_source(
                getattr(config, "sources", ())
            ),
        )
        new_metadata = replace(
            metadata,
            index_build_id=new_build_id,
            built_at=clock.now().isoformat(),
            source_states=tuple(metadata.source_states),
            document_count=len(kept),
            session_turn_count=len(turns),
            redaction_count=sum(
                document.redaction_count for document in kept
            ),
            build_modes=dict(metadata.build_modes),
            prune_plan=new_plan,
            content_fingerprint=new_plan.content_fingerprint,
            coverage_fingerprint=new_plan.coverage_fingerprint,
            content_coverage_fingerprint=new_plan.content_coverage_fingerprint,
        )
        generation_dir = work_dir / "generations" / new_build_id
        writer = (
            backend.writer  # type: ignore[union-attr]
            if backend is not None
            else SQLiteIndexWriter(policy=policy)
        )
        receipt = writer.build(
            build_plan, kept, turns, new_metadata, generation_dir
        )
        if not postgres:
            history = {
                "first_prune_authorized": True,
                "authorized_at": clock.now().isoformat(),
                "source_build_id": metadata.index_build_id,
                "pruned_build_id": new_build_id,
                "restore_receipt_id": outcome.restore_receipt_id,
                "removed_documents": len(removed),
            }
            history_path = work_dir / "prune-history.json"
            if load_prune_history(history_path) is None:
                write_prune_history(history_path, history)
        payload = receipt.to_dict()
        payload.update(
            {
                "status": "PRUNED",
                "source_build_id": metadata.index_build_id,
                "removed_document_count": len(removed),
                "prune_writes_new_generation": True,
                "activated": False,
            }
        )
        record_prune(
            status="ok",
            build_id=new_build_id,
            document_count=len(kept),
            chunk_count=int(getattr(new_metadata, "chunk_count", 0) or 0),
            pruned_count=len(removed),
        )
        _emit(payload)
        return 0
    finally:
        if backend is not None:
            backend.close()


def _index_activate(args: argparse.Namespace, *, rollback: bool = False) -> int:
    from .connectors.base import SystemClock
    from .sessions.reconciliation import TombstoneReconciler
    from .sessions.tombstones import TombstoneStore
    from .storage.activation import SQLiteActivation
    from .telemetry.writers import emit_index_event, policy_fingerprint

    loaded = _load_cli_config(args)
    config = loaded.config
    policy = _default_policy(config)
    work_dir = _resolve_work_dir(args, config)
    action = "rollback" if rollback else "activate"
    started = time.monotonic()
    policy_fp = policy_fingerprint(policy)
    source_count = len(tuple(getattr(config, "sources", ()) or ()))

    def record_result(
        payload: Mapping[str, object] | None = None,
        *,
        status: str,
        error_code: object = None,
        build_id: object = None,
    ) -> None:
        data = payload if isinstance(payload, Mapping) else {}
        emit_index_event(
            config,
            action,
            status=status,
            error_code=error_code,
            build_id=build_id or data.get("build_id") or args.build_id,
            duration_ms=(time.monotonic() - started) * 1000.0,
            document_count=0,
            chunk_count=0,
            source_count=source_count,
            activated=bool(data.get("activated", False)) if status == "ok" else False,
            policy_fingerprint=policy_fp,
        )

    if _is_postgres_backend(config):
        backend = _postgres_backend(config, policy, work_dir)
        try:
            try:
                if rollback:
                    result = backend.activation.rollback(
                        args.build_id,
                        restore_receipt=args.restore_receipt,
                        authorize_first_prune=bool(args.authorize_first_prune),
                    )
                else:
                    result = backend.activation.activate(
                        args.build_id,
                        restore_receipt=args.restore_receipt,
                        authorize_first_prune=bool(args.authorize_first_prune),
                    )
            except CoreError as exc:
                payload = exc.to_dict()
                if exc.code == ErrorCode.PRUNE_BLOCKED:
                    payload["prune_outcome"] = {"status": exc.reason}
                record_result(status="error", error_code=exc.code, build_id=args.build_id)
                _emit(payload)
                return 2
        finally:
            backend.close()
        result_payload = result.to_dict()
        record_result(result_payload, status="ok")
        _emit(result_payload)
        return 0
    activation = SQLiteActivation(
        config,
        work_dir,
        policy=policy,
        clock=SystemClock(),
    )
    tombstones = TombstoneStore(
        getattr(getattr(config, "sessions", None), "tombstones_path", None)
    )
    reconciler = TombstoneReconciler(
        config,
        tombstones,
        work_dir,
        policy=policy,
    )
    try:
        legacy_rollback = bool(
            rollback
            and args.build_id.startswith("legacy-")
            and (
                work_dir / "legacy" / args.build_id / "legacy.json"
            ).is_file()
        )
        if legacy_rollback:
            result = activation.rollback(
                args.build_id,
                restore_receipt=args.restore_receipt,
                authorize_first_prune=bool(args.authorize_first_prune),
            )
            reconciliation = None
        else:
            reconciliation = reconciler.activate(
                args.build_id,
                activation,
                rollback=rollback,
                restore_receipt=args.restore_receipt,
                authorize_first_prune=bool(args.authorize_first_prune),
            )
            result = reconciliation.activation_result
            if result is None:  # pragma: no cover - activate always returns one
                raise CoreError(
                    ErrorCode.PRUNE_BLOCKED,
                    "tombstone reconciliation produced no activation result",
                    field_name="build_id",
                    reason="TOMBSTONE_RECONCILIATION_FAILED",
                )
    except CoreError as exc:
        payload = exc.to_dict()
        if exc.code == ErrorCode.PRUNE_BLOCKED:
            payload["prune_outcome"] = {"status": exc.reason}
        record_result(status="error", error_code=exc.code, build_id=args.build_id)
        _emit(payload)
        return 2
    payload = result.to_dict()
    if reconciliation is not None:
        payload.update(
            {
                "source_build_id": reconciliation.source_build_id,
                "replacement_build_id": reconciliation.replacement_build_id,
                "reconciliation_status": reconciliation.status,
                "direct_activation_refused": (
                    reconciliation.direct_activation_refused
                ),
                "refusal_code": reconciliation.refusal_code,
                "replacement_validated": reconciliation.replacement_validated,
                "original_target_unchanged": reconciliation.original_unchanged,
                "read_query_filtered": True,
                "tombstone_reconciliation": reconciliation.to_dict(),
            }
        )
    record_result(payload, status="ok")
    _emit(payload)
    return 0


def _mcp_service(args: argparse.Namespace):
    from .api import ContextService

    loaded = _load_cli_config(args)
    return ContextService(loaded)


def _search_command(args: argparse.Namespace) -> int:
    from .api import ContextService
    from .mcp.tools import context_search_v1, legacy_search_context
    from .telemetry.writers import record_cli_search_event

    started = time.perf_counter()
    payload: dict[str, object] | None = None
    failed = False
    config: object | None = None
    error_code: str | None = None
    result_count: int | None = None
    try:
        loaded = _load_cli_config(args)
        config = loaded.config
        service = ContextService(loaded)
        if args.json:
            payload = context_search_v1(
                service, args.query, args.limit, verbosity=args.verbosity
            )
            failed = not bool(payload.get("ok", False))
            data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
            hits = data.get("hits") if isinstance(data, Mapping) else None
            result_count = len(hits) if isinstance(hits, list) else 0
            error = payload.get("error")
            if isinstance(error, Mapping) and isinstance(error.get("code"), str):
                error_code = str(error["code"])
            if args.metrics_state:
                _record_search_metrics(
                    args,
                    service=service,
                    payload=payload,
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    failed=failed,
                )
            _emit(payload)
            return 0 if payload.get("ok") else 2
        text = legacy_search_context(
            service, args.query, args.limit, verbosity=args.verbosity
        )
        failed = text.startswith("Error:")
        if failed:
            parts = text.split(":", 2)
            if len(parts) >= 2 and parts[1].strip():
                error_code = parts[1].strip()
        if args.metrics_state:
            _record_search_metrics(
                args,
                service=None,
                payload={"ok": not failed},
                latency_ms=(time.perf_counter() - started) * 1000.0,
                failed=failed,
            )
        sys.stdout.write(text + "\n")
        return 0 if not text.startswith("Error:") else 2
    except CoreError as exc:
        failed = True
        error_code = str(exc.code)
        _emit(exc.to_dict())
        return 2
    except Exception:
        failed = True
        error_code = "INTERNAL"
        _emit(
            {
                "error": {
                    "code": "INTERNAL",
                    "message": "search failed",
                    "retryable": False,
                }
            }
        )
        return 2
    finally:
        if config is not None:
            try:
                record_cli_search_event(
                    config,
                    query=getattr(args, "query", None),
                    payload=payload,
                    failed=failed,
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    verbosity=getattr(args, "verbosity", None),
                    limit=getattr(args, "limit", None),
                    error_code=error_code,
                    result_count=result_count,
                )
            except Exception:
                pass


def _record_search_metrics(
    args: argparse.Namespace,
    *,
    service: object | None,
    payload: Mapping[str, object],
    latency_ms: float,
    failed: bool,
) -> None:
    from .ops.metrics import record_metrics

    degraded = False
    freshness = payload.get("freshness")
    if isinstance(freshness, Mapping) and freshness.get("status") == "DEGRADED":
        degraded = True
    data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
    hits = data.get("hits") if isinstance(data, Mapping) else None
    authority_tier = None
    if isinstance(hits, list) and len(hits) == 1 and isinstance(hits[0], Mapping):
        tier = hits[0].get("authority_tier")
        if isinstance(tier, str) and tier:
            authority_tier = tier
        elif isinstance(tier, int) and not isinstance(tier, bool):
            authority_tier = tier
    grep_fallback = bool(getattr(args, "grep_fallback", False))
    if isinstance(data, Mapping) and data.get("grep_fallback") is True:
        grep_fallback = True
    config = getattr(getattr(service, "core", service), "config", None) if service else None
    silo = getattr(config, "silo", None) if config is not None else None
    record_metrics(
        state_path=args.metrics_state,
        silo=silo,
        search={
            "latency_ms": round(max(0.0, latency_ms), 6),
            "failed": bool(failed),
            "vector_degraded": degraded,
            "grep_fallback": grep_fallback,
            "authority_tier": authority_tier,
        },
    )


def _health_command(args: argparse.Namespace) -> int:
    from .mcp.tools import build_health

    try:
        service = _mcp_service(args)
        payload = build_health(service)
    except CoreError as exc:
        _emit(exc.to_dict())
        return 2
    except Exception:
        _emit(
            {
                "error": {
                    "code": "INTERNAL",
                    "message": "health check failed",
                    "retryable": False,
                }
            }
        )
        return 2
    if args.json:
        _emit(payload)
    else:
        freshness = payload.get("freshness", {})
        status = (
            freshness.get("status", "UNKNOWN")
            if isinstance(freshness, Mapping)
            else "UNKNOWN"
        )
        sys.stdout.write(f"Health: {status}\n")
    return 0 if payload.get("ok") else 1


def _serve_command(args: argparse.Namespace) -> int:
    from .mcp.server import build_server
    from .mcp.transport_security import validate_transport_security

    try:
        service = _mcp_service(args)
        validated = validate_transport_security(
            service.config.runtime.transport
        )
    except CoreError as exc:
        _emit(exc.to_dict())
        return 2
    except Exception:
        _emit(
            {
                "error": {
                    "code": "POLICY_VIOLATION",
                    "message": "transport configuration is invalid",
                    "retryable": False,
                }
            }
        )
        return 2

    server = build_server(service)
    from .mcp import tools as tool_impl

    try:
        if args.json:
            index_build_id = None
            try:
                from .mcp.tools import build_health

                health = build_health(service)
                health_data = health.get("data")
                if isinstance(health_data, dict):
                    index_info = health_data.get("index")
                    if isinstance(index_info, dict):
                        index_build_id = index_info.get("build_id")
            except Exception:
                index_build_id = None
            _emit(
                {
                    "status": "READY",
                    "transport": validated.public_dict(),
                    "pid": os.getpid(),
                    "index_build_id": index_build_id,
                }
            )
            sys.stdout.flush()
        if validated.mode == "stdio":
            server.run(transport="stdio")
            return 0
        if validated.mode == "loopback":
            server.settings.host = validated.bind_address or "127.0.0.1"
            server.run(transport="streamable-http")
            return 0
        # The CLI has no adapter-local authenticator, so this is unreachable
        # after validation; retained as a fail-closed guard.
        _emit(
            {
                "error": {
                    "code": "POLICY_VIOLATION",
                    "message": "transport is not servable",
                    "retryable": False,
                }
            }
        )
        return 2
    finally:
        tool_impl.close_reader(service)


def _sessions_command(args: argparse.Namespace) -> int:
    from .sessions.admin import SessionAdmin

    try:
        loaded = _load_cli_config(args)
        config = loaded.config
        admin = SessionAdmin(
            config,
            work_dir=Path(config.index.path).parent,
        )
        if args.sessions_command == "delete":
            payload = admin.delete(args.silo, args.session_id)
        elif args.sessions_command == "purge":
            payload = admin.purge(retention_days=args.retention_days)
        elif args.sessions_command == "re-export":
            payload = admin.re_export(args.silo)
        else:  # pragma: no cover - argparse enforces the subcommand
            raise ValueError("unsupported sessions command")
    except CoreError as exc:
        _emit(exc.to_dict())
        return 2
    except (TypeError, ValueError):
        _emit(
            {
                "error": {
                    "code": "INVALID_ARGUMENT",
                    "message": "session administration request is invalid",
                    "retryable": False,
                    "details": {"reason": "SESSION_ADMIN_INVALID"},
                }
            }
        )
        return 2
    _emit(payload)
    return 0


def _golden_error_payload(
    code: ErrorCode,
    message: str,
    reason: str,
    **extra: object,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "error": {
            "code": str(code),
            "message": message,
            "retryable": False,
            "details": {"reason": reason},
        }
    }
    payload.update(extra)
    return payload


def _golden_reader(config: object, policy: object, registry_spec: str) -> object:
    registry = load_backend_registry(registry_spec)
    factory = registry.resolve(config.index.backend)  # type: ignore[attr-defined]
    produced = factory(config=config, policy=policy)
    if hasattr(produced, "as_tuple"):
        produced = produced.as_tuple()  # type: ignore[union-attr]
    parts = tuple(produced)
    if len(parts) != 4:
        raise CoreError(
            ErrorCode.INTERNAL,
            "configured backend factory did not return a backend tuple",
            field_name="index.backend",
            reason="BACKEND_FACTORY_INVALID",
        )
    return parts[0]


def _golden_index_info(metadata: object) -> dict[str, object]:
    return {
        "build_id": getattr(metadata, "index_build_id", None),
        "document_count": getattr(metadata, "document_count", None),
        "chunk_count": getattr(metadata, "chunk_count", None),
        "chunker_version": getattr(metadata, "chunker_version", None),
        "tokenizer_id": getattr(metadata, "tokenizer_id", None),
        "policy_fingerprint": getattr(metadata, "policy_fingerprint", None),
    }


def _golden_validate_command(args: argparse.Namespace) -> int:
    from .evaluation.golden import GoldenValidationError, load_golden, validate_golden

    try:
        loaded = load_golden(args.golden)
    except GoldenValidationError as exc:
        _emit(
            {
                "status": "INVALID",
                "schema_version": "1.0.0",
                "errors": list(exc.errors),
            }
        )
        return 1
    except CoreError as exc:
        _emit(exc.to_dict())
        return 2
    summary = loaded.summary()
    summary["golden_status"] = loaded.status
    summary["status"] = "VALID"
    _emit(summary)
    return 0


def _golden_run_command(args: argparse.Namespace) -> int:
    from .evaluation.golden import GoldenValidationError, load_golden
    from .evaluation.harness import run_golden_harness
    from .evaluation.parity import append_dual_run_record
    from .retrieval.pipeline import RetrievalPipeline

    try:
        golden = load_golden(args.golden)
    except GoldenValidationError as exc:
        _emit(
            _golden_error_payload(
                ErrorCode.INVALID_ARGUMENT,
                "golden set is invalid",
                "GOLDEN_INVALID",
                validation_errors=list(exc.errors),
            )
        )
        return 2
    except CoreError as exc:
        _emit(exc.to_dict())
        return 2
    try:
        loaded = _load_cli_config(args)
        config = loaded.config
        policy = _default_policy(config)
        reader = _golden_reader(
            config, policy, getattr(args, "backend_registry", "builtin:sqlite")
        )
        try:
            metadata = reader.metadata()
            info = _golden_index_info(metadata)
            session_count = None
            if args.include_new_capability:
                all_turns = getattr(reader, "all_turns", None)
                if callable(all_turns):
                    session_count = len(tuple(all_turns()))
            lexical_pipeline = RetrievalPipeline(
                policy=policy,
                repository=reader,
                limits=config.limits,
            )
            authority_policy = None
            authority_enabled = False
            scope = config.policy_scopes.get(config.default_policy_ref)
            if getattr(scope, "authority_enabled", False):
                factory = getattr(policy, "authority_policy", None)
                if callable(factory):
                    authority_policy = factory()
                    authority_enabled = True
            if authority_enabled:
                lexical_pipeline = RetrievalPipeline(
                    policy=policy,
                    repository=reader,
                    limits=config.limits,
                    authority_policy=authority_policy,
                    authority_enabled=True,
                )
            hybrid_pipeline = lexical_pipeline
            if args.mode != "lexical":
                optional_vector = True
                embedder = _embedder_for_config(config)
                vector_provider = None
                provider_factory = getattr(reader, "vector_provider", None)
                if callable(provider_factory):
                    try:
                        vector_provider = provider_factory()
                    except Exception:
                        vector_provider = None
                actual_embedder_binding = None
                bindings = tuple(
                    getattr(metadata, "embedder_bindings", ()) or ()
                )
                if bindings:
                    actual_embedder_binding = bindings[0]
                hybrid_pipeline = RetrievalPipeline(
                    policy=policy,
                    repository=reader,
                    limits=config.limits,
                    optional_vector=optional_vector,
                    embedder=embedder,
                    vector_provider=vector_provider,
                    actual_embedder_binding=actual_embedder_binding,
                    degrade_on_binding_mismatch=optional_vector,
                    authority_policy=authority_policy,
                    authority_enabled=authority_enabled,
                )

            def search(query: str, limit: int, route: str):
                if args.mode != "lexical" and route == "hybrid":
                    return hybrid_pipeline.search(query, limit)
                return lexical_pipeline.search(query, limit)

            session_search = None
            if args.include_new_capability:
                session_func = getattr(reader, "session_search", None)
                if callable(session_func):
                    session_search = lambda query, limit: session_func(query, limit)
            report = run_golden_harness(
                golden,
                search=search,
                session_search=session_search,
                mode=args.mode,
                policy=policy,
                index_info=info,
                scale_label=args.scale,
                production_chunks=args.production_chunks,
                include_new_capability=bool(args.include_new_capability),
                limit=args.limit,
                session_corpus_count=session_count,
            )
        finally:
            close = getattr(reader, "close", None)
            if callable(close):
                close()
    except CoreError as exc:
        _emit(exc.to_dict())
        return 2
    except ValueError as exc:
        _emit(
            _golden_error_payload(
                ErrorCode.INVALID_ARGUMENT,
                str(exc) or "golden run arguments are invalid",
                "GOLDEN_RUN_INVALID",
            )
        )
        return 2
    telemetry_error = _persist_golden_telemetry(report, config, policy)
    if telemetry_error is not None:
        return telemetry_error
    if args.output:
        _write_json(args.output, report)
    if args.dual_run_log:
        append_dual_run_record(args.dual_run_log, report)
    if getattr(args, "metrics_state", None):
        from .ops.metrics import record_metrics

        record_metrics(
            state_path=args.metrics_state,
            silo=getattr(config, "silo", None),
            golden=report,
        )
    _emit(report)
    return 0 if report.get("gate", {}).get("status") != "FAIL" else 1


def _persist_golden_telemetry(report: dict[str, object], config: object, policy: object) -> int | None:
    del policy
    from .telemetry.errors import TelemetryError
    from .telemetry.writers import persist_golden_evaluation

    telemetry_config = getattr(config, "telemetry", None)
    if telemetry_config is None or not bool(getattr(telemetry_config, "enabled", False)):
        return None
    try:
        result = persist_golden_evaluation(config, report)
    except TelemetryError as exc:
        _emit(
            _golden_error_payload(
                ErrorCode.INTERNAL,
                "golden evaluation telemetry write failed",
                getattr(exc, "code", "TELEMETRY_WRITE_FAILED"),
            )
        )
        return 2
    except Exception:
        _emit(
            _golden_error_payload(
                ErrorCode.INTERNAL,
                "golden evaluation telemetry write failed",
                "TELEMETRY_WRITE_FAILED",
            )
        )
        return 2
    if not result:
        _emit(
            _golden_error_payload(
                ErrorCode.INTERNAL,
                "golden evaluation telemetry write failed",
                "TELEMETRY_WRITE_FAILED",
            )
        )
        return 2
    report["telemetry"] = result
    return None


def _golden_score_command(args: argparse.Namespace) -> int:
    from .evaluation.golden import GoldenValidationError, load_golden
    from .evaluation.harness import score_recorded_rankings

    try:
        golden = load_golden(args.golden)
        rankings = json.loads(Path(args.rankings).read_text(encoding="utf-8"))
        if not isinstance(rankings, Mapping):
            raise ValueError("rankings must be a JSON object")
        report = score_recorded_rankings(
            golden,
            rankings,
            mode=args.mode,
            scale_label=args.scale,
            production_chunks=args.production_chunks,
        )
    except GoldenValidationError as exc:
        _emit(
            _golden_error_payload(
                ErrorCode.INVALID_ARGUMENT,
                "golden set is invalid",
                "GOLDEN_INVALID",
                validation_errors=list(exc.errors),
            )
        )
        return 2
    except CoreError as exc:
        _emit(exc.to_dict())
        return 2
    except (OSError, ValueError):
        _emit(
            _golden_error_payload(
                ErrorCode.INVALID_ARGUMENT,
                "rankings input is invalid",
                "RANKINGS_INVALID",
            )
        )
        return 2
    if getattr(args, "metrics_state", None):
        from .ops.metrics import record_metrics

        record_metrics(state_path=args.metrics_state, golden=report)
    _emit(report)
    return 0


def _golden_compare_command(args: argparse.Namespace) -> int:
    from .evaluation.golden import load_golden
    from .evaluation.parity import evaluate_parity

    try:
        baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
        candidate = json.loads(Path(args.candidate).read_text(encoding="utf-8"))
        if not isinstance(baseline, Mapping) or not isinstance(candidate, Mapping):
            raise ValueError("reports must be JSON objects")
        if args.golden:
            golden = load_golden(args.golden)
            for label, report in (("baseline", baseline), ("candidate", candidate)):
                if report.get("golden_id") != golden.golden_id:
                    raise ValueError(f"{label} golden_id does not match")
        report = evaluate_parity(baseline, candidate, route=args.route)
    except CoreError as exc:
        _emit(exc.to_dict())
        return 2
    except (OSError, ValueError):
        _emit(
            _golden_error_payload(
                ErrorCode.INVALID_ARGUMENT,
                "comparison input is invalid",
                "COMPARE_INVALID",
            )
        )
        return 2
    _emit(report)
    return 0 if report.get("status") == "PASS" else 1


def _golden_dual_run_command(args: argparse.Namespace) -> int:
    from .evaluation.parity import dual_run_status, load_dual_run_log

    try:
        records = load_dual_run_log(args.log)
    except (OSError, ValueError):
        _emit(
            _golden_error_payload(
                ErrorCode.INVALID_ARGUMENT,
                "dual-run log is invalid",
                "DUAL_RUN_LOG_INVALID",
            )
        )
        return 2
    _emit(dual_run_status(records))
    return 0


def _golden_tool_parity_command(args: argparse.Namespace) -> int:
    from .evaluation.tool_parity import (
        ToolParityError,
        evaluate_tool_parity,
        load_disposition,
        load_inventory,
    )

    try:
        disposition = load_disposition(args.disposition)
        incumbent = (
            load_inventory(args.incumbent_tools) if args.incumbent_tools else None
        )
        core = load_inventory(args.core_tools) if args.core_tools else None
        report = evaluate_tool_parity(
            disposition, incumbent_tools=incumbent, core_tools=core
        )
    except ToolParityError as exc:
        _emit(
            _golden_error_payload(
                ErrorCode.INVALID_ARGUMENT,
                str(exc),
                "TOOL_PARITY_INVALID",
            )
        )
        return 2
    _emit(report)
    return 0 if report.get("status") == "PASS" else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "validate-config":
        try:
            registry = load_backend_registry(args.backend_registry)
            result = load_config(
                args.config,
                backend_registry=registry,
                registry_spec=args.backend_registry,
            )
        except CoreError as exc:
            _emit(exc.to_dict())
            return 2
        except (TypeError, ValueError):
            _emit(
                {
                    "error": {
                        "code": "POLICY_VIOLATION",
                        "message": "configuration is invalid",
                        "retryable": False,
                        "details": {"reason": "CONFIG_INVALID"},
                    }
                }
            )
            return 2
        except NotImplementedError:
            # Resolving a registered backend must never invoke its factory.
            raise
        _emit(result.effective)
        return 0

    if args.command == "conformance" and args.conformance_command == "run":
        if args.suite not in {"retrieval", "backend"}:
            _emit(
                {
                    "error": {
                        "code": "INVALID_ARGUMENT",
                        "message": "unsupported conformance suite",
                        "retryable": False,
                        "details": {"reason": "SUITE_NOT_AVAILABLE"},
                    }
                }
            )
            return 2
        registry = load_backend_registry(args.backend_registry)
        try:
            registry.resolve(args.backend)
        except CoreError as exc:
            _emit(exc.to_dict())
            return 2
        if args.suite == "backend":
            from .storage.conformance import run_backend_suite

            try:
                report = run_backend_suite(
                    args.profile,
                    backend_id=args.backend,
                    fixtures=args.fixtures,
                    registry=registry,
                )
            except CoreError as exc:
                _emit(exc.to_dict())
                return 2
            if args.json_report:
                _write_json(args.json_report, report)
            if args.junit:
                _write_junit(args.junit, report)
            _emit(report)
            return 0 if report.get("status") == "PASS" else 1
        if args.backend != "sqlite":
            _emit(
                {
                    "error": {
                        "code": "POLICY_VIOLATION",
                        "message": "backend conformance is owned by WP-03",
                        "retryable": False,
                        "details": {"reason": "BACKEND_NOT_REGISTERED"},
                    }
                }
            )
            return 2
        from .conformance.runner import run_retrieval_suite

        try:
            report = run_retrieval_suite(
                args.profile,
                fixtures=args.fixtures,
                test_results=args.test_results,
            )
        except CoreError as exc:
            _emit(exc.to_dict())
            return 2
        if args.json_report:
            _write_json(args.json_report, report)
        if args.junit:
            _write_junit(args.junit, report)
        _emit(report)
        return 0 if report.get("status") == "PASS" else 1

    if args.command == "compatibility" and args.compatibility_command == "diff":
        from .conformance.compatibility import build_compatibility_diff

        try:
            report = build_compatibility_diff(
                baseline_path=args.baseline,
                candidate_path=args.candidate,
                classification_path=args.classification,
                profile=args.profile,
            )
        except CoreError as exc:
            _emit(exc.to_dict())
            return 2
        _emit(report)
        return 0

    if args.command == "index" and args.index_command == "plan":
        try:
            return _index_plan(args)
        except CoreError as exc:
            _emit(exc.to_dict())
            return 2

    if args.command == "index" and args.index_command == "build":
        try:
            return _index_build(args)
        except CoreError as exc:
            _emit(exc.to_dict())
            return 2

    if args.command == "index" and args.index_command == "validate":
        try:
            return _index_validate(args)
        except CoreError as exc:
            _emit(exc.to_dict())
            return 2

    if args.command == "index" and args.index_command == "migrate":
        try:
            return _index_migrate(args)
        except CoreError as exc:
            _emit(exc.to_dict())
            return 2

    if args.command == "index" and args.index_command == "prune":
        try:
            return _index_prune(args)
        except CoreError as exc:
            _emit(exc.to_dict())
            return 2

    if args.command == "index" and args.index_command == "activate":
        return _index_activate(args)

    if args.command == "index" and args.index_command == "rollback":
        return _index_activate(args, rollback=True)

    if args.command == "search":
        return _search_command(args)

    if args.command == "health":
        return _health_command(args)

    if args.command == "serve":
        return _serve_command(args)

    if args.command == "sessions":
        return _sessions_command(args)

    if args.command == "golden":
        golden_handlers = {
            "validate": _golden_validate_command,
            "run": _golden_run_command,
            "score": _golden_score_command,
            "compare": _golden_compare_command,
            "dual-run-status": _golden_dual_run_command,
            "tool-parity": _golden_tool_parity_command,
        }
        handler = golden_handlers.get(args.golden_command)
        if handler is None:  # pragma: no cover - argparse enforces subcommands
            parser.error("unsupported golden command")
        return handler(args)

    if args.command == "ops":
        from .ops.commands import run_ops_command

        return run_ops_command(args)

    if args.command == "telemetry":
        from .telemetry.commands import run_telemetry_command

        return run_telemetry_command(args)

    parser.error("unsupported command")
    return 2


if __name__ == "__main__":  # pragma: no cover - exercised via subprocess
    raise SystemExit(main())