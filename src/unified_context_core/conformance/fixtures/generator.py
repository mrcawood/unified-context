"""Deterministic synthetic conformance fixture generators.

All values are synthetic.  Secret-shaped values are assembled at runtime from
fragments; this source file never contains a complete credential literal.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import zipfile
from typing import Mapping

FIXED_ENV = {
    "GIT_AUTHOR_NAME": "Synthetic Author",
    "GIT_AUTHOR_EMAIL": "synthetic@example.test",
    "GIT_COMMITTER_NAME": "Synthetic Committer",
    "GIT_COMMITTER_EMAIL": "synthetic@example.test",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00+00:00",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+00:00",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
}


def _git(repo: Path, *args: str, env: Mapping[str, str]) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=dict(env),
        text=True,
        capture_output=True,
        check=True,
        timeout=20,
    )
    return completed.stdout.strip()


def _env_for(home: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.update(FIXED_ENV)
    env["HOME"] = str(home)
    env["XDG_CONFIG_HOME"] = str(home / ".config")
    return env


def create_two_commit_repo(output: Path) -> dict[str, object]:
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    env = _env_for(output)
    subprocess.run(
        ["git", "init", "-q", str(output)],
        env=env,
        text=True,
        capture_output=True,
        check=True,
        timeout=20,
    )
    _git(output, "config", "user.name", "Synthetic Author", env=env)
    _git(output, "config", "user.email", "synthetic@example.test", env=env)
    tracked = output / "notes" / "alpha.md"
    tracked.parent.mkdir()
    tracked.write_text("first revision\n")
    _git(output, "add", "notes/alpha.md", env=env)
    _git(output, "commit", "-q", "-m", "first synthetic revision", env=env)
    first = _git(output, "rev-parse", "HEAD", env=env)
    tracked.write_text("second revision\n")
    _git(output, "add", "notes/alpha.md", env=env)
    _git(output, "commit", "-q", "-m", "second synthetic revision", env=env)
    second = _git(output, "rev-parse", "HEAD", env=env)
    return {
        "repository": str(output),
        "pinned_path": "notes/alpha.md",
        "first_commit": first,
        "second_commit": second,
        "head": second,
        "commits": [first, second],
        "first_content": "first revision\n",
        "second_content": "second revision\n",
        "working_tree_content": tracked.read_text(),
    }


def create_duplicate_commit_repos(root: Path) -> dict[str, object]:
    """Two repositories sharing full commit SHAs via a local clone."""

    root.mkdir(parents=True, exist_ok=True)
    first = create_two_commit_repo(root / "repo-one")
    env = _env_for(root)
    subprocess.run(
        ["git", "clone", "-q", str(root / "repo-one"), str(root / "repo-two")],
        env=env,
        text=True,
        capture_output=True,
        check=True,
        timeout=30,
    )
    second_head = _git(root / "repo-two", "rev-parse", "HEAD", env=env)
    return {
        "discovery_root": str(root),
        "repositories": [str(root / "repo-one"), str(root / "repo-two")],
        "shared_commits": first["commits"],
        "head": first["head"],
        "clone_head": second_head,
    }


def write_synthetic_corpus(root: Path) -> dict[str, object]:
    root.mkdir(parents=True, exist_ok=True)
    kb = root / "kb"
    (kb / "notes").mkdir(parents=True)
    (kb / "guides").mkdir(parents=True)
    (kb / "notes" / "alpha.md").write_text(
        "---\n"
        "title: Synthetic Retrieval Guide\n"
        "description: Alpha beta retrieval overview for synthetic conformance.\n"
        "status: active\n"
        "temporal_policy: living\n"
        "---\n"
        "# Synthetic Retrieval Guide\n"
        "Alpha beta gamma retrieval. Portable lexical contract phrase appears here.\n"
    )
    (kb / "guides" / "phrase.md").write_text(
        "---\n"
        "title: Phrase Matching Notes\n"
        "summary: Phrase matching uses contiguous meaningful runs.\n"
        "status: resolved\n"
        "temporal_policy: historical\n"
        "---\n"
        "# Phrase Matching Notes\n"
        "Portable lexical contract phrase matching is deterministic.\n"
    )
    # Runtime-assembled synthetic secret shape; never a source literal.
    synthetic_secret = "ghp_" + "A1b2C3d4" * 4
    (kb / "notes" / "redaction.md").write_text(
        "---\n"
        "title: Redaction Fixture\n"
        f"api_token: {synthetic_secret}\n"
        "status: active\n"
        "---\n"
        f"# Redaction Fixture\nToken value {synthetic_secret} must not survive.\n"
    )

    workstreams = root / "workstreams"
    ws = workstreams / "ws-001"
    ws.mkdir(parents=True)
    (ws / "workstream.json").write_text(
        json.dumps(
            {
                "manifest_version": "1.0.0",
                "workstream_id": "ws-001",
                "jira_key": "SYN-001",
                "title": "Synthetic Active Workstream",
                "status": "active",
                "git_branches": ["synthetic-branch"],
            },
            sort_keys=True,
        )
        + "\n"
    )
    (ws / "notes.md").write_text(
        "# Synthetic Active Workstream\n"
        "Active workstream pin and exact identifier SYN-001 are synthetic.\n"
    )

    git_info = create_duplicate_commit_repos(root / "git")
    manifest = {
        "schema_version": "1.0.0",
        "sensitivity": "SYNTHETIC",
        "silo": "silo-a",
        "sources": {
            "kb-main": str(kb),
            "git-main": str(root / "git"),
            "workstreams-main": str(workstreams),
        },
        "git": git_info,
        "secret_fragments": ["ghp_", "A1b2C3d4"],
    }
    manifest_bytes = json.dumps(manifest, sort_keys=True, indent=2).encode()
    (root / "fixture-manifest.json").write_bytes(manifest_bytes + b"\n")
    manifest["fixture_manifest_sha256"] = hashlib.sha256(
        manifest_bytes + b"\n"
    ).hexdigest()
    return manifest


def write_raw_export_zip(root: Path) -> Path:
    """Write a deterministic synthetic raw-export zip for fixture tests."""

    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    target = root / "export.zip"
    members = {
        "conversations.json": json.dumps(
            {
                "marker": "SYNTHETIC_RAW_ZIP_MARKER",
                "note": "synthetic raw export archive placeholder; never indexed",
            },
            sort_keys=True,
        )
        + "\n",
        "User Online Activity/activity.json": json.dumps(
            {
                "marker": "SYNTHETIC_RAW_ZIP_ONLINE_MARKER",
                "note": "synthetic zip member placeholder",
            },
            sort_keys=True,
        )
        + "\n",
    }
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in members.items():
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, content.encode("utf-8"))
    return target


__all__ = [
    "FIXED_ENV",
    "create_duplicate_commit_repos",
    "create_two_commit_repo",
    "write_raw_export_zip",
    "write_synthetic_corpus",
]
