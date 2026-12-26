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
from typing import Mapping, Sequence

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
) -> dict[str, object]:
    """Build a new generation and optionally activate it; return a safe report."""

    if trigger is not None and _TRIGGER_RE.fullmatch(trigger) is None:
        raise ValueError("trigger label is invalid")
    if registry == "builtin:sqlite":
        try:
            config_payload = json.loads(Path(config_path).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            config_payload = {}
        index_config = (
            config_payload.get("index") if isinstance(config_payload, Mapping) else None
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
        "started_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "trigger": trigger,
        "activate_requested": bool(activate),
        "build_exit_code": build_code,
        "status": "BUILD_FAILED",
        "build": build_payload,
        "activation": None,
    }
    if build_code != 0 or not isinstance(build_payload, dict) or build_payload.get("error"):
        report["finished_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        return report
    build_id = build_payload.get("build_id")
    if not isinstance(build_id, str) or not build_id:
        report["status"] = "BUILD_INVALID"
        report["finished_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        return report
    report["build_id"] = build_id
    if not activate:
        report["status"] = "BUILD_ONLY"
        report["finished_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        return report
    if build_payload.get("publishable") is False:
        report["status"] = "BUILD_ONLY_NOT_PUBLISHABLE"
        report["finished_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        return report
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
    if restore_receipt is not None:
        argv.extend(["--restore-receipt", str(restore_receipt)])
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
    report["finished_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    return report


__all__ = ["run_index_cycle"]
