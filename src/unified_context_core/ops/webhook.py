"""HMAC-verified Git webhook receiver with main-branch filter and ff-only pull.

The receiver is deliberately small and stdlib-only:

1. verify the HMAC-SHA256 signature against a secret file before parsing JSON;
2. reject/ignore events that are not pushes to the configured main branch;
3. refuse dirty worktrees, wrong branches, and non-fast-forward updates;
4. only then invoke the configured indexer trigger (for example a systemd
   template unit).

Secrets are never logged, echoed, or included in HTTP responses.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Callable, Mapping, Sequence

MAX_BODY_BYTES = 1_048_576
DEFAULT_BRANCH = "main"
DEFAULT_BIND = "127.0.0.1"
DEFAULT_PORT = 8788
DEFAULT_READ_TIMEOUT_SECONDS = 15.0
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_UNIT_PREFIX_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SIGNATURE_RE = re.compile(r"^sha256=([0-9a-f]{64})$")


class WebhookError(Exception):
    """Typed, content-free webhook failure."""

    def __init__(self, reason: str, message: str = "webhook request failed") -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message

    def to_dict(self) -> dict[str, str]:
        return {"error": self.reason, "message": self.message}


@dataclass(frozen=True)
class WebhookConfig:
    secret: bytes = field(repr=False)
    repo_path: Path
    branch: str = DEFAULT_BRANCH
    remote: str = "origin"
    allowed_repo: str | None = None
    bind_host: str = DEFAULT_BIND
    bind_port: int = DEFAULT_PORT
    indexer_unit: str = "uc-indexer" + "@" + "main.service"
    max_body_bytes: int = MAX_BODY_BYTES
    read_timeout_seconds: float = DEFAULT_READ_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        if not isinstance(self.secret, (bytes, bytearray)) or not bytes(self.secret):
            raise ValueError("webhook secret must be non-empty bytes")
        if len(self.secret) > 4096:
            raise ValueError("webhook secret is too large")
        if not _BRANCH_RE.fullmatch(self.branch) or self.branch.startswith("-"):
            raise ValueError("webhook branch is invalid")
        if not _REMOTE_RE.fullmatch(self.remote) or self.remote.startswith("-"):
            raise ValueError("webhook remote is invalid")
        if not isinstance(self.bind_host, str) or not self.bind_host:
            raise ValueError("webhook bind address is invalid")
        if self.bind_host in {"0.0.0.0", "::", "*"}:
            raise ValueError("webhook receiver refuses wildcard bind")
        try:
            address = ipaddress.ip_address(self.bind_host)
        except ValueError as exc:
            raise ValueError("webhook bind must be an explicit IP address") from exc
        if address.is_unspecified:
            raise ValueError("webhook receiver refuses wildcard bind")
        if (
            isinstance(self.bind_port, bool)
            or not isinstance(self.bind_port, int)
            or not 1 <= self.bind_port <= 65535
        ):
            raise ValueError("webhook port is invalid")
        if not _UNIT_PREFIX_RE.fullmatch(self.indexer_unit.split("@", 1)[0]):
            raise ValueError("indexer unit name is invalid")
        if not 1 <= self.max_body_bytes <= MAX_BODY_BYTES:
            raise ValueError("webhook body limit is invalid")
        if (
            isinstance(self.read_timeout_seconds, bool)
            or not isinstance(self.read_timeout_seconds, (int, float))
            or not 0.1 <= float(self.read_timeout_seconds) <= 120.0
        ):
            raise ValueError("webhook read timeout is invalid")


def load_secret_file(path: str | Path) -> bytes:
    """Load a webhook secret from a private regular file."""

    target = Path(path)
    if not target.exists() or target.is_symlink() or not target.is_file():
        raise WebhookError("SECRET_UNAVAILABLE")
    info = target.stat()
    if info.st_size == 0 or info.st_size > 4096:
        raise WebhookError("SECRET_INVALID")
    if os.name == "posix" and info.st_mode & 0o077:
        raise WebhookError("SECRET_PERMISSIONS_UNSAFE")
    value = target.read_bytes().strip()
    if not value:
        raise WebhookError("SECRET_INVALID")
    return value


def verify_signature(secret: bytes, body: bytes, signature: str | None) -> bool:
    """Constant-time verification of ``sha256=<hex>`` over the raw body."""

    if not isinstance(signature, str):
        return False
    match = _SIGNATURE_RE.fullmatch(signature.strip())
    if match is None:
        return False
    expected = hmac.new(bytes(secret), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, match.group(1))


def _header(headers: Mapping[str, str], name: str) -> str | None:
    lowered = name.lower()
    for key, value in headers.items():
        if str(key).lower() == lowered:
            return str(value)
    return None


def _event(headers: Mapping[str, str]) -> str:
    for name in ("X-GitHub-Event", "X-Forgejo-Event", "X-Gitea-Event"):
        value = _header(headers, name)
        if value:
            return value.strip().lower()
    return ""


@dataclass(frozen=True)
class WebhookDecision:
    action: str
    reason: str
    unit: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {"action": self.action, "reason": self.reason, "unit": self.unit}


def _repo_matches(payload: Mapping[str, object], allowed_repo: str | None) -> bool:
    if allowed_repo is None:
        return True
    expected = allowed_repo.strip().lower().removesuffix(".git")
    repository = payload.get("repository")
    if not isinstance(repository, Mapping):
        return False
    candidates: list[str] = []
    for key in ("full_name", "name", "clone_url", "html_url", "ssh_url"):
        value = repository.get(key)
        if isinstance(value, str) and value:
            candidates.append(value.lower().removesuffix(".git").rstrip("/"))
    if not candidates:
        return False
    for value in candidates:
        if value == expected:
            return True
        if value.endswith("/" + expected) or value.endswith(":" + expected):
            return True
    return False


def evaluate_push(
    payload: object,
    headers: Mapping[str, str],
    *,
    branch: str = DEFAULT_BRANCH,
    allowed_repo: str | None = None,
    indexer_unit: str = "uc-indexer" + "@" + "main.service",
) -> WebhookDecision:
    """Filter a verified push payload to the configured main branch."""

    if not isinstance(payload, Mapping):
        return WebhookDecision("reject", "PAYLOAD_INVALID")
    event = _event(headers)
    if event in {"ping", ""} and "ref" not in payload:
        return WebhookDecision("ignore", "NOT_A_PUSH")
    if event and event != "push":
        return WebhookDecision("ignore", "EVENT_FILTERED")
    if payload.get("deleted") is True:
        return WebhookDecision("ignore", "BRANCH_DELETED")
    ref = payload.get("ref")
    if not isinstance(ref, str) or not ref:
        return WebhookDecision("reject", "REF_MISSING")
    if ref.startswith("refs/tags/"):
        return WebhookDecision("ignore", "TAG_FILTERED")
    if ref != f"refs/heads/{branch}":
        return WebhookDecision("ignore", "BRANCH_FILTERED")
    if not _repo_matches(payload, allowed_repo):
        return WebhookDecision("reject", "REPO_NOT_ALLOWED")
    after = payload.get("after")
    if after is not None and (
        not isinstance(after, str) or (after and not _SHA_RE.fullmatch(after))
    ):
        return WebhookDecision("reject", "COMMIT_INVALID")
    return WebhookDecision("trigger", "MAIN_BRANCH_PUSH", indexer_unit)


CommandRunner = Callable[..., object]


def _default_runner(argv: Sequence[str], *, cwd: Path, timeout: float = 60.0):
    return subprocess.run(
        list(argv),
        cwd=str(cwd),
        capture_output=True,
        text=True,
        shell=False,
        timeout=timeout,
        check=False,
    )


def _run_git(runner: CommandRunner, argv: Sequence[str], cwd: Path) -> tuple[int, str, str]:
    result = runner(list(argv), cwd=cwd, timeout=60.0)
    code = int(getattr(result, "returncode", 1))
    out = str(getattr(result, "stdout", "") or "")
    err = str(getattr(result, "stderr", "") or "")
    return code, out.strip(), err.strip()


@dataclass(frozen=True)
class PullResult:
    updated: bool
    previous_sha: str
    current_sha: str
    branch: str
    remote: str

    def to_dict(self) -> dict[str, object]:
        return {
            "updated": self.updated,
            "previous_sha": self.previous_sha,
            "current_sha": self.current_sha,
            "branch": self.branch,
            "remote": self.remote,
        }


def ff_only_pull(
    repo_path: str | Path,
    *,
    remote: str = "origin",
    branch: str = DEFAULT_BRANCH,
    runner: CommandRunner = _default_runner,
) -> PullResult:
    """Fast-forward only pull; never force, reset, rebase, or checkout."""

    if not _BRANCH_RE.fullmatch(branch) or branch.startswith("-"):
        raise WebhookError("BRANCH_INVALID")
    if not _REMOTE_RE.fullmatch(remote) or remote.startswith("-"):
        raise WebhookError("REMOTE_INVALID")
    path = Path(repo_path)
    if not path.exists() or path.is_symlink() or not path.is_dir():
        raise WebhookError("REPO_UNAVAILABLE")
    code, out, _err = _run_git(runner, ["git", "rev-parse", "--is-inside-work-tree"], path)
    if code != 0 or out.lower() != "true":
        raise WebhookError("REPO_NOT_GIT")
    code, status, _err = _run_git(runner, ["git", "status", "--porcelain"], path)
    if code != 0:
        raise WebhookError("GIT_STATUS_FAILED")
    if status:
        raise WebhookError("WORKTREE_DIRTY")
    code, head_branch, _err = _run_git(runner, ["git", "symbolic-ref", "--quiet", "--short", "HEAD"], path)
    if code != 0 or not head_branch:
        raise WebhookError("DETACHED_HEAD")
    if head_branch != branch:
        raise WebhookError("WRONG_BRANCH")
    code, previous, _err = _run_git(runner, ["git", "rev-parse", "HEAD"], path)
    if code != 0 or not _SHA_RE.fullmatch(previous):
        raise WebhookError("HEAD_UNAVAILABLE")
    code, _out, _err = _run_git(
        runner, ["git", "fetch", "--prune", "--no-tags", remote, branch], path
    )
    if code != 0:
        raise WebhookError("FETCH_FAILED")
    code, target, _err = _run_git(runner, ["git", "rev-parse", "FETCH_HEAD"], path)
    if code != 0 or not _SHA_RE.fullmatch(target):
        raise WebhookError("FETCH_HEAD_UNAVAILABLE")
    if target != previous:
        code, _out, _err = _run_git(
            runner, ["git", "merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD"], path
        )
        if code != 0:
            raise WebhookError("NON_FAST_FORWARD")
        code, _out, _err = _run_git(
            runner, ["git", "merge", "--ff-only", "FETCH_HEAD"], path
        )
        if code != 0:
            raise WebhookError("FF_ONLY_MERGE_FAILED")
    code, current, _err = _run_git(runner, ["git", "rev-parse", "HEAD"], path)
    if code != 0 or not _SHA_RE.fullmatch(current):
        raise WebhookError("HEAD_UNAVAILABLE")
    return PullResult(
        updated=current != previous,
        previous_sha=previous,
        current_sha=current,
        branch=branch,
        remote=remote,
    )


def trigger_indexer(unit: str, *, runner: CommandRunner = _default_runner) -> dict[str, object]:
    """Start the configured systemd user template unit (no shell)."""

    if not unit or not re.fullmatch(r"[a-z0-9][a-z0-9@._-]{0,127}\.service", unit):
        raise WebhookError("UNIT_INVALID")
    result = runner(["systemctl", "--user", "start", unit], cwd=Path("."), timeout=30.0)
    code = int(getattr(result, "returncode", 1))
    if code != 0:
        raise WebhookError("INDEXER_TRIGGER_FAILED")
    return {"triggered": True, "unit": unit}


@dataclass(frozen=True)
class WebhookResponse:
    status: int
    body: Mapping[str, object]

    def to_dict(self) -> dict[str, object]:
        return dict(self.body)


def handle_request(
    method: str,
    headers: Mapping[str, str],
    body: bytes,
    config: WebhookConfig,
    *,
    pull: Callable[[Path, str, str], PullResult] | None = None,
    trigger: Callable[[str], object] | None = None,
) -> WebhookResponse:
    """Process one verified webhook request without touching global state."""

    if method.upper() != "POST":
        return WebhookResponse(405, {"status": "rejected", "reason": "METHOD_NOT_ALLOWED"})
    if len(body) > config.max_body_bytes:
        return WebhookResponse(413, {"status": "rejected", "reason": "BODY_TOO_LARGE"})
    signature = _header(headers, "X-Hub-Signature-256") or _header(
        headers, "X-Forgejo-Signature"
    ) or _header(headers, "X-Gitea-Signature")
    if not verify_signature(config.secret, body, signature):
        return WebhookResponse(401, {"status": "rejected", "reason": "SIGNATURE_INVALID"})
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return WebhookResponse(400, {"status": "rejected", "reason": "PAYLOAD_INVALID"})
    decision = evaluate_push(
        payload,
        headers,
        branch=config.branch,
        allowed_repo=config.allowed_repo,
        indexer_unit=config.indexer_unit,
    )
    if decision.action == "reject":
        return WebhookResponse(403, decision.to_dict())
    if decision.action != "trigger":
        return WebhookResponse(202, decision.to_dict())
    pull_fn = pull or (
        lambda path, remote, branch: ff_only_pull(
            path, remote=remote, branch=branch
        )
    )
    try:
        pull_result = pull_fn(config.repo_path, config.remote, config.branch)
    except WebhookError as exc:
        return WebhookResponse(409, {"status": "error", "reason": exc.reason})
    if not pull_result.updated:
        return WebhookResponse(
            202,
            {
                "status": "ignored",
                "reason": "ALREADY_CURRENT",
                "branch": pull_result.branch,
                "current_sha": pull_result.current_sha,
            },
        )
    trigger_fn = trigger or trigger_indexer
    try:
        trigger_fn(config.indexer_unit)
    except WebhookError as exc:
        return WebhookResponse(500, {"status": "error", "reason": exc.reason})
    return WebhookResponse(
        202,
        {
            "status": "triggered",
            "reason": "MAIN_BRANCH_PUSH",
            "unit": config.indexer_unit,
            "branch": pull_result.branch,
            "current_sha": pull_result.current_sha,
        },
    )


def _build_webhook_config(env: Mapping[str, str], overrides: Mapping[str, object] | None = None) -> WebhookConfig:
    values = dict(overrides or {})
    secret_file = values.get("secret_file") or env.get("UC_WEBHOOK_SECRET_FILE")
    repo_path = values.get("repo") or env.get("UC_WEBHOOK_REPO")
    if not secret_file or not repo_path:
        raise WebhookError("CONFIG_MISSING")
    port_value = values.get("port")
    if port_value is None:
        port_value = env.get("UC_WEBHOOK_PORT", str(DEFAULT_PORT))
    try:
        if isinstance(port_value, bool):
            raise ValueError
        port = int(port_value)
    except (TypeError, ValueError) as exc:
        raise WebhookError("CONFIG_INVALID") from exc
    branch = values.get("branch") or env.get("UC_WEBHOOK_BRANCH", DEFAULT_BRANCH)
    remote = values.get("remote") or env.get("UC_WEBHOOK_REMOTE", "origin")
    unit = values.get("indexer_unit") or env.get(
        "UC_INDEXER_UNIT", f"uc-indexer@{str(branch).replace('/', '-')}.service"
    )
    allowed_repo = values.get("allowed_repo")
    if allowed_repo is None:
        allowed_repo = env.get("UC_WEBHOOK_ALLOWED_REPO") or None
    bind_host = values.get("bind") or env.get("UC_WEBHOOK_BIND", DEFAULT_BIND)
    timeout_raw = env.get("UC_WEBHOOK_READ_TIMEOUT", str(DEFAULT_READ_TIMEOUT_SECONDS))
    try:
        timeout = float(timeout_raw)
    except ValueError as exc:
        raise WebhookError("CONFIG_INVALID") from exc
    try:
        return WebhookConfig(
            secret=load_secret_file(str(secret_file)),
            repo_path=Path(str(repo_path)),
            branch=str(branch),
            remote=str(remote),
            allowed_repo=str(allowed_repo) if allowed_repo else None,
            bind_host=str(bind_host),
            bind_port=port,
            indexer_unit=str(unit),
            read_timeout_seconds=timeout,
        )
    except ValueError as exc:
        raise WebhookError("CONFIG_INVALID") from exc


def config_from_env(environ: Mapping[str, str] | None = None) -> WebhookConfig:
    env = dict(os.environ if environ is None else environ)
    return _build_webhook_config(env)


def config_from_args_and_env(
    args: object, environ: Mapping[str, str] | None = None
) -> WebhookConfig:
    """Build config from explicit CLI flags, then UC_WEBHOOK_* environment.

    Flags override environment values so the systemd unit can run with no
    arguments and honor the documented UC_WEBHOOK_* environment file.
    """

    env = dict(os.environ if environ is None else environ)
    overrides: dict[str, object] = {}
    for attr in ("secret_file", "repo", "branch", "remote", "allowed_repo", "bind", "port", "indexer_unit"):
        value = getattr(args, attr, None)
        if value is not None:
            overrides[attr] = value
    return _build_webhook_config(env, overrides)


def parse_content_length(
    headers: Mapping[str, str], *, max_body_bytes: int
) -> tuple[int | None, str | None]:
    """Validate Content-Length; return ``(length, None)`` or ``(None, reason)``."""

    raw = _header(headers, "Content-Length")
    if raw is None:
        return None, "CONTENT_LENGTH_MISSING"
    text = raw.strip()
    if not text or not text.isdigit() or len(text) > 12:
        return None, "CONTENT_LENGTH_INVALID"
    length = int(text)
    if length <= 0:
        return None, "CONTENT_LENGTH_INVALID"
    if length > max_body_bytes:
        return None, "BODY_TOO_LARGE"
    return length, None


def serve(
    config: WebhookConfig,
    *,
    pull: Callable[[Path, str, str], PullResult] | None = None,
    trigger: Callable[[str], object] | None = None,
) -> None:  # pragma: no cover - live listener is operator-gated
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class _Handler(BaseHTTPRequestHandler):
        server_version = "uc-webhook/1"
        timeout = float(config.read_timeout_seconds)

        def _reject(self, status: int, reason: str) -> None:
            payload = json.dumps({"status": "rejected", "reason": reason}, sort_keys=True).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self) -> None:
            headers = {key: value for key, value in self.headers.items()}
            length, error = parse_content_length(
                headers, max_body_bytes=config.max_body_bytes
            )
            if error is not None:
                status = (
                    413
                    if error == "BODY_TOO_LARGE"
                    else 411
                    if error == "CONTENT_LENGTH_MISSING"
                    else 400
                )
                self._reject(status, error)
                return
            assert length is not None
            try:
                self.connection.settimeout(float(config.read_timeout_seconds))
                body = self.rfile.read(length)
            except (TimeoutError, OSError):
                self._reject(408, "BODY_READ_TIMEOUT")
                return
            if len(body) != length:
                self._reject(400, "BODY_INCOMPLETE")
                return
            response = handle_request(
                "POST", headers, body, config, pull=pull, trigger=trigger
            )
            payload = json.dumps(dict(response.body), sort_keys=True).encode()
            self.send_response(response.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            sys.stderr.write("uc-webhook request handled\n")

    server = ThreadingHTTPServer((config.bind_host, config.bind_port), _Handler)
    server.daemon_threads = True
    try:
        server.serve_forever()
    finally:
        server.server_close()


__all__ = [
    "DEFAULT_BIND",
    "DEFAULT_BRANCH",
    "DEFAULT_PORT",
    "MAX_BODY_BYTES",
    "PullResult",
    "WebhookConfig",
    "WebhookDecision",
    "WebhookError",
    "WebhookResponse",
    "config_from_env",
    "config_from_args_and_env",
    "evaluate_push",
    "ff_only_pull",
    "handle_request",
    "parse_content_length",
    "load_secret_file",
    "serve",
    "trigger_indexer",
    "verify_signature",
]
