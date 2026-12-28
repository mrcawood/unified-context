"""One index cycle: build a private generation, then activate when safe.

A cycle is one nightly reconcile run or one webhook-triggered indexer run.
If a build contains source-driven removals, activation remains gated on a
valid restore receipt; a blocked activation leaves the built generation in
place and reports the typed reason instead of forcing activation.
"""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import re
import time
from typing import Mapping, Sequence
import uuid

_TRIGGER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")


def _invoke(argv: Sequence[str]) -> tuple[int, object]:
    from ..cli import main as cli_main

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli_main(list(argv))
    text = out.getvalue().strip()
    payload: object = None
    if text:
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = {"unparsed": True}
    return code, payload


def _selected_restore_receipt(
    *,
    config_path: str | Path,
    restore_receipt: str | Path | None,
    build_payload: Mapping[str, object],
) -> tuple[str | None, dict[str, object] | None, dict[str, object]]:
    """Resolve a restore receipt for activation and report a typed outcome."""

    if restore_receipt is not None:
        return (
            str(restore_receipt),
            None,
            {"status": "EXPLICIT", "reason": None},
        )
    try:
        from ..config import load_config

        config = load_config(config_path).config
    except Exception as exc:
        reason = getattr(exc, "reason", None)
        if not isinstance(reason, str) or not reason:
            reason = "CONFIG_LOAD_FAILED"
        return None, None, {"status": "CONFIG_INVALID", "reason": reason}
    if getattr(config, "restore_receipt_selection", "explicit") != "latest_valid":
        return None, None, {
            "status": "SELECTION_DISABLED",
            "reason": "SELECTION_NOT_LATEST_VALID",
        }
    if getattr(config, "restore_receipts_dir", None) is None:
        return None, None, {
            "status": "CONFIG_INCOMPLETE",
            "reason": "RESTORE_RECEIPTS_DIR_UNSET",
        }
    build_id = build_payload.get("build_id")
    plan = build_payload.get("prune_plan")
    if not isinstance(build_id, str) or not isinstance(plan, Mapping):
        return None, None, {
            "status": "BUILD_INVALID",
            "reason": "BUILD_ID_OR_PRUNE_PLAN_MISSING",
        }
    try:
        removals = int(plan.get("absence_candidates") or 0) + int(
            plan.get("explicit_deletions") or 0
        )
    except (TypeError, ValueError):
        return None, None, {
            "status": "BUILD_INVALID",
            "reason": "PRUNE_PLAN_INVALID",
        }
    if removals <= 0:
        return None, None, {
            "status": "NOT_REQUIRED",
            "reason": "NO_SOURCE_REMOVALS",
        }
    stores = tuple(str(item) for item in plan.get("required_store_ids", ()) or ())
    realms = tuple(str(item) for item in plan.get("required_realm_ids", ()) or ())
    try:
        from ..storage.receipts import (
            load_receipt_signing_key,
            select_latest_valid_receipt,
        )

        key_file = getattr(config, "restore_receipt_key_file", None)
        signing_key = load_receipt_signing_key(key_file) if key_file else None
        selected = select_latest_valid_receipt(
            restore_receipts_dir=config.restore_receipts_dir,
            required_store_ids=stores,
            required_realm_ids=realms,
            source_build_id=build_id,
            now=datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            signing_key=signing_key,
        )
    except Exception as exc:
        reason = getattr(exc, "reason", None)
        if not isinstance(reason, str) or not reason:
            reason = "RECEIPT_SELECTION_FAILED"
        return None, None, {
            "status": "SELECTION_ERROR",
            "reason": reason,
        }
    if selected is None:
        return None, None, {
            "status": "NO_VALID_RECEIPT",
            "reason": "NO_MATCHING_READY_RECEIPT",
        }
    return (
        str(selected["path"]),
        selected,
        {"status": "SELECTED", "reason": None},
    )


def run_index_cycle(
    *,
    config_path: str | Path,
    work_dir: str | Path,
    activate: bool = True,
    restore_receipt: str | Path | None = None,
    authorize_first_prune: bool = False,
    trigger: str | None = None,
    registry: str = "builtin:sqlite",
    backend: str = "sqlite",
    metrics_state: str | Path | None = None,
    metrics_silo: str | None = None,
) -> dict[str, object]:
    """Build a new generation and optionally activate it; return a safe report."""

    if trigger is not None and _TRIGGER_RE.fullmatch(trigger) is None:
        raise ValueError("trigger label is invalid")
    started = time.monotonic()
    cycle_id = f"cycle-{uuid.uuid4().hex[:12]}"
    try:
        parsed_config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        parsed_config = {}
    if registry == "builtin:sqlite":
        index_config = (
            parsed_config.get("index")
            if isinstance(parsed_config, Mapping)
            else None
        )
        if (
            isinstance(index_config, Mapping)
            and str(index_config.get("backend", "sqlite")) == "postgres"
        ):
            registry = "builtin:postgres"
    base = [
        "--backend-registry",
        registry,
        "index",
        "build",
        "--config",
        str(config_path),
        "--work-dir",
        str(work_dir),
        "--json",
    ]
    build_code, build_payload = _invoke(base)
    report: dict[str, object] = {
        "schema_version": "1.0.0",
        "kind": "index-cycle",
        "cycle_id": cycle_id,
        "started_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "trigger": trigger,
        "activate_requested": bool(activate),
        "build_exit_code": build_code,
        "status": "BUILD_FAILED",
        "build": build_payload,
        "activation": None,
    }

    def finalize(current: dict[str, object]) -> dict[str, object]:
        from ..telemetry.writers import emit_index_event_for_config_path

        current["finished_at"] = datetime.now(timezone.utc).replace(
            microsecond=0
        ).isoformat()
        status = str(current.get("status") or "BUILD_FAILED")
        ok = status in {"ACTIVATED", "BUILD_ONLY"}
        build_info = current.get("build") if isinstance(current.get("build"), Mapping) else {}
        sources = (
            parsed_config.get("sources")
            if isinstance(parsed_config, Mapping)
            else None
        )
        source_count = len(sources) if isinstance(sources, (list, tuple)) else 0
        emit_index_event_for_config_path(
            config_path,
            "index_cycle",
            status="ok" if ok else "error",
            error_code=None
            if ok
            else (current.get("reason") if isinstance(current.get("reason"), str) else "INTERNAL"),
            build_id=current.get("build_id"),
            cycle_id=cycle_id,
            duration_ms=(time.monotonic() - started) * 1000.0,
            document_count=int(build_info.get("document_count") or 0)
            if isinstance(build_info, Mapping)
            else 0,
            chunk_count=0,
            source_count=source_count,
            activated=status == "ACTIVATED",
        )
        return current

    if build_code != 0 or not isinstance(build_payload, dict) or build_payload.get("error"):
        return finalize(report)
    build_id = build_payload.get("build_id")
    if not isinstance(build_id, str) or not build_id:
        report["status"] = "BUILD_INVALID"
        return finalize(report)
    report["build_id"] = build_id
    if not activate:
        report["status"] = "BUILD_ONLY"
        return finalize(report)
    if build_payload.get("publishable") is False:
        report["status"] = "BUILD_ONLY_NOT_PUBLISHABLE"
        return finalize(report)
    argv = [
        "--backend-registry",
        registry,
        "index",
        "activate",
        "--config",
        str(config_path),
        "--work-dir",
        str(work_dir),
        "--build-id",
        build_id,
        "--json",
    ]
    resolved_receipt, receipt_selection, receipt_status = _selected_restore_receipt(
        config_path=config_path,
        restore_receipt=restore_receipt,
        build_payload=build_payload,
    )
    report["restore_receipt_selection"] = receipt_status
    if receipt_selection is not None:
        report["selected_restore_receipt"] = receipt_selection
    if resolved_receipt is not None:
        argv.extend(["--restore-receipt", str(resolved_receipt)])
    if authorize_first_prune:
        argv.append("--authorize-first-prune")
    act_code, act_payload = _invoke(argv)
    report["activation_exit_code"] = act_code
    report["activation"] = act_payload
    if act_code == 0 and isinstance(act_payload, dict) and act_payload.get("status") == "ACTIVATED":
        report["status"] = "ACTIVATED"
    elif isinstance(act_payload, dict) and act_payload.get("error"):
        error = act_payload.get("error")
        reason = error.get("details", {}).get("reason") if isinstance(error, dict) else None
        report["status"] = "ACTIVATION_BLOCKED"
        if isinstance(reason, str):
            report["reason"] = reason
    else:
        report["status"] = "ACTIVATION_FAILED"
    if metrics_state is not None:
        try:
            from .metrics import record_metrics

            report["metrics"] = record_metrics(
                config_path=config_path,
                state_path=metrics_state,
                silo=metrics_silo,
            )
        except Exception as exc:
            report["metrics_error"] = getattr(exc, "reason", None) or "METRICS_RECORD_FAILED"
    report["finished_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    return finalize(report)


__all__ = ["run_index_cycle"]
