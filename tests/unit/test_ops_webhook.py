"""WP-I webhook receiver tests: HMAC, branch filter, ff-only pull safety."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from unified_context_core.ops.webhook import (
    PullResult,
    WebhookConfig,
    WebhookError,
    config_from_env,
    evaluate_push,
    ff_only_pull,
    handle_request,
    load_secret_file,
    verify_signature,
)

SHA_OLD = "1" * 40
SHA_NEW = "2" * 40
SECRET = b"synthetic-webhook-secret"


def _sign(body: bytes) -> str:
    return "sha256=" + hmac.new(SECRET, body, hashlib.sha256).hexdigest()


def _config(tmp_path: Path, **overrides) -> WebhookConfig:
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    values = {
        "secret": SECRET,
        "repo_path": repo,
        "branch": "main",
        "remote": "origin",
        "allowed_repo": "org/project",
        "bind_host": "127.0.0.1",
        "indexer_unit": "uc-indexer" + "@" + "main.service",
    }
    values.update(overrides)
    return WebhookConfig(**values)


def _push_payload(ref: str = "refs/heads/main", **extra) -> dict:
    payload = {
        "ref": ref,
        "before": SHA_OLD,
        "after": SHA_NEW,
        "repository": {
            "full_name": "org/project",
            "clone_url": "https://example.test/org/project.git",
        },
    }
    payload.update(extra)
    return payload


def test_hmac_verification_accepts_valid_and_rejects_wrong_or_missing() -> None:
    body = b'{"ref":"refs/heads/main"}'
    signature = _sign(body)
    assert verify_signature(SECRET, body, signature) is True
    assert verify_signature(SECRET, body, signature.replace("sha256=", "")) is False
    assert verify_signature(SECRET, body, None) is False
    assert verify_signature(SECRET, body + b"x", signature) is False
    other = hmac.new(b"other-secret", body, hashlib.sha256).hexdigest()
    assert verify_signature(SECRET, body, "sha256=" + other) is False
    assert verify_signature(SECRET, body, "sha256=not-hex") is False
    assert verify_signature(SECRET, body, "sha256=" + "0" * 64) is False


def test_secret_file_permissions_and_shape(tmp_path: Path) -> None:
    path = tmp_path / "secret"
    path.write_bytes(b"secret\n")
    path.chmod(0o644)
    with pytest.raises(WebhookError) as excinfo:
        load_secret_file(path)
    assert excinfo.value.reason == "SECRET_PERMISSIONS_UNSAFE"
    path.chmod(0o600)
    assert load_secret_file(path) == b"secret"
    symlink = tmp_path / "link"
    symlink.symlink_to(path)
    with pytest.raises(WebhookError):
        load_secret_file(symlink)


def test_branch_filter_and_repository_filter() -> None:
    headers = {"X-GitHub-Event": "push"}
    main = evaluate_push(_push_payload(), headers, branch="main", allowed_repo="org/project")
    assert main.action == "trigger"
    other_branch = evaluate_push(
        _push_payload(ref="refs/heads/feature/x"),
        headers,
        branch="main",
        allowed_repo="org/project",
    )
    assert other_branch.action == "ignore"
    assert other_branch.reason == "BRANCH_FILTERED"
    tag = evaluate_push(
        _push_payload(ref="refs/tags/v1"),
        headers,
        branch="main",
        allowed_repo="org/project",
    )
    assert tag.action == "ignore"
    assert tag.reason == "TAG_FILTERED"
    wrong_repo = evaluate_push(
        _push_payload(repository={"full_name": "other/project"}),
        headers,
        branch="main",
        allowed_repo="org/project",
    )
    assert wrong_repo.action == "reject"
    assert wrong_repo.reason == "REPO_NOT_ALLOWED"
    deleted = evaluate_push(
        _push_payload(deleted=True, after="0" * 40),
        headers,
        branch="main",
        allowed_repo="org/project",
    )
    assert deleted.action == "ignore"
    assert deleted.reason == "BRANCH_DELETED"
    ping = evaluate_push({}, {"X-GitHub-Event": "ping"}, allowed_repo="org/project")
    assert ping.action == "ignore"


def test_handle_request_verifies_before_parse_and_triggers_after_pull(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    body = json.dumps(_push_payload()).encode()
    headers = {"X-GitHub-Event": "push", "X-Hub-Signature-256": _sign(body)}
    pulls: list[tuple] = []
    triggers: list[str] = []

    def fake_pull(path, remote, branch):
        pulls.append((path, remote, branch))
        return PullResult(True, SHA_OLD, SHA_NEW, branch, remote)

    def fake_trigger(unit):
        triggers.append(unit)

    response = handle_request(
        "POST", headers, body, config, pull=fake_pull, trigger=fake_trigger
    )
    assert response.status == 202
    assert response.body["status"] == "triggered"
    assert pulls == [(config.repo_path, "origin", "main")]
    assert triggers == [config.indexer_unit]

    # Wrong signature is rejected before JSON parsing.
    bad = handle_request(
        "POST",
        {"X-GitHub-Event": "push", "X-Hub-Signature-256": "sha256=" + "0" * 64},
        b"not-json",
        config,
        pull=fake_pull,
        trigger=fake_trigger,
    )
    assert bad.status == 401
    assert bad.body["reason"] == "SIGNATURE_INVALID"
    # Non-main branch is ignored and never triggers.
    ignored_body = json.dumps(_push_payload(ref="refs/heads/dev")).encode()
    ignored = handle_request(
        "POST",
        {"X-GitHub-Event": "push", "X-Hub-Signature-256": _sign(ignored_body)},
        ignored_body,
        config,
        pull=fake_pull,
        trigger=fake_trigger,
    )
    assert ignored.status == 202
    assert ignored.body["action"] == "ignore"
    assert len(triggers) == 1


def test_handle_request_pull_failure_does_not_trigger(tmp_path: Path) -> None:
    config = _config(tmp_path)
    body = json.dumps(_push_payload()).encode()
    headers = {"X-GitHub-Event": "push", "X-Hub-Signature-256": _sign(body)}
    triggered: list[str] = []

    def fake_pull(path, remote, branch):
        raise WebhookError("WORKTREE_DIRTY")

    response = handle_request(
        "POST",
        headers,
        body,
        config,
        pull=fake_pull,
        trigger=lambda unit: triggered.append(unit),
    )
    assert response.status == 409
    assert response.body["reason"] == "WORKTREE_DIRTY"
    assert triggered == []


class _FakeGit:
    def __init__(
        self,
        *,
        status: str = "",
        branch: str = "main",
        old: str = SHA_OLD,
        new: str = SHA_NEW,
        ancestor: int = 0,
        merge_code: int = 0,
        fetch_code: int = 0,
    ) -> None:
        self.status = status
        self.branch = branch
        self.head = old
        self.fetch_head = new
        self.ancestor = ancestor
        self.merge_code = merge_code
        self.fetch_code = fetch_code
        self.commands: list[list[str]] = []

    def __call__(self, argv, *, cwd, timeout=60.0):
        self.commands.append(list(argv))
        joined = " ".join(argv)
        if argv[1:3] == ["rev-parse", "--is-inside-work-tree"]:
            return SimpleNamespace(returncode=0, stdout="true\n", stderr="")
        if argv[1:3] == ["status", "--porcelain"]:
            return SimpleNamespace(returncode=0, stdout=self.status, stderr="")
        if argv[1:3] == ["symbolic-ref", "--quiet"]:
            return SimpleNamespace(returncode=0, stdout=self.branch + "\n", stderr="")
        if joined.startswith("git fetch"):
            return SimpleNamespace(returncode=self.fetch_code, stdout="", stderr="")
        if argv[1:3] == ["rev-parse", "FETCH_HEAD"]:
            return SimpleNamespace(returncode=0, stdout=self.fetch_head + "\n", stderr="")
        if argv[1:3] == ["rev-parse", "HEAD"]:
            return SimpleNamespace(returncode=0, stdout=self.head + "\n", stderr="")
        if joined.startswith("git merge-base --is-ancestor"):
            return SimpleNamespace(returncode=self.ancestor, stdout="", stderr="")
        if joined.startswith("git merge --ff-only"):
            if self.merge_code == 0:
                self.head = self.fetch_head
            return SimpleNamespace(returncode=self.merge_code, stdout="", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="")


def test_ff_only_pull_safety_matrix(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git = _FakeGit()
    result = ff_only_pull(repo, runner=git)
    assert result.updated is True
    assert result.current_sha == SHA_NEW
    flat = " ".join(" ".join(command) for command in git.commands)
    assert "--force" not in flat
    assert "reset" not in flat
    assert "rebase" not in flat
    assert "checkout" not in flat
    assert "merge --ff-only FETCH_HEAD" in flat

    with pytest.raises(WebhookError) as dirty:
        ff_only_pull(repo, runner=_FakeGit(status=" M file\n"))
    assert dirty.value.reason == "WORKTREE_DIRTY"

    with pytest.raises(WebhookError) as wrong_branch:
        ff_only_pull(repo, runner=_FakeGit(branch="dev"))
    assert wrong_branch.value.reason == "WRONG_BRANCH"

    with pytest.raises(WebhookError) as diverged:
        ff_only_pull(repo, runner=_FakeGit(ancestor=1))
    assert diverged.value.reason == "NON_FAST_FORWARD"

    with pytest.raises(WebhookError) as merge_failed:
        ff_only_pull(repo, runner=_FakeGit(merge_code=1))
    assert merge_failed.value.reason == "FF_ONLY_MERGE_FAILED"

    with pytest.raises(WebhookError) as fetch_failed:
        ff_only_pull(repo, runner=_FakeGit(fetch_code=1))
    assert fetch_failed.value.reason == "FETCH_FAILED"

    with pytest.raises(WebhookError) as bad_branch:
        ff_only_pull(repo, branch="--force", runner=git)
    assert bad_branch.value.reason == "BRANCH_INVALID"


def test_webhook_config_rejects_wildcard_and_loads_env(
    tmp_path: Path, monkeypatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(ValueError):
        WebhookConfig(secret=SECRET, repo_path=repo, bind_host="0.0.0.0")
    secret_file = tmp_path / "secret"
    secret_file.write_bytes(b"secret")
    secret_file.chmod(0o600)
    monkeypatch.setenv("UC_WEBHOOK_SECRET_FILE", str(secret_file))
    monkeypatch.setenv("UC_WEBHOOK_REPO", str(repo))
    monkeypatch.setenv("UC_WEBHOOK_BIND", "127.0.0.1")
    config = config_from_env()
    assert config.secret == b"secret"
    assert config.bind_host == "127.0.0.1"
    assert config.branch == "main"
    assert "@main.service" in config.indexer_unit
    # Explicit LAN bind is accepted (documented authenticated ingress path);
    # hostnames/wildcards are refused.
    lan = WebhookConfig(secret=SECRET, repo_path=repo, bind_host="198.51.100.10")
    assert lan.bind_host == "198.51.100.10"
    with pytest.raises(ValueError):
        WebhookConfig(secret=SECRET, repo_path=repo, bind_host="localhost")
    with pytest.raises(ValueError):
        WebhookConfig(secret=SECRET, repo_path=repo, read_timeout_seconds=0)


def test_cli_webhook_config_honors_env_and_flags_override(
    tmp_path: Path, monkeypatch
) -> None:
    from types import SimpleNamespace
    from unified_context_core.ops.webhook import config_from_args_and_env

    repo = tmp_path / "repo"
    repo.mkdir()
    secret_file = tmp_path / "secret"
    secret_file.write_bytes(b"secret")
    secret_file.chmod(0o600)
    monkeypatch.setenv("UC_WEBHOOK_SECRET_FILE", str(secret_file))
    monkeypatch.setenv("UC_WEBHOOK_REPO", str(repo))
    monkeypatch.setenv("UC_WEBHOOK_BIND", "198.51.100.10")
    monkeypatch.setenv("UC_WEBHOOK_PORT", "8799")
    monkeypatch.setenv("UC_WEBHOOK_BRANCH", "main")
    args = SimpleNamespace(
        secret_file=None,
        repo=None,
        branch=None,
        remote=None,
        allowed_repo=None,
        bind=None,
        port=None,
        indexer_unit=None,
    )
    config = config_from_args_and_env(args)
    assert config.bind_host == "198.51.100.10"
    assert config.bind_port == 8799
    args.bind = "127.0.0.1"
    assert config_from_args_and_env(args).bind_host == "127.0.0.1"


def test_content_length_validation_and_timeout() -> None:
    from unified_context_core.ops.webhook import parse_content_length

    assert parse_content_length({"Content-Length": "10"}, max_body_bytes=100) == (10, None)
    assert parse_content_length({}, max_body_bytes=100) == (None, "CONTENT_LENGTH_MISSING")
    assert parse_content_length({"Content-Length": "-1"}, max_body_bytes=100) == (
        None,
        "CONTENT_LENGTH_INVALID",
    )
    assert parse_content_length({"Content-Length": "abc"}, max_body_bytes=100) == (
        None,
        "CONTENT_LENGTH_INVALID",
    )
    assert parse_content_length({"Content-Length": "0"}, max_body_bytes=100) == (
        None,
        "CONTENT_LENGTH_INVALID",
    )
    assert parse_content_length({"Content-Length": "101"}, max_body_bytes=100) == (
        None,
        "BODY_TOO_LARGE",
    )
