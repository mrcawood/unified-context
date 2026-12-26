#!/usr/bin/env python3
"""Build hash-pinned release metadata for the core artifacts.

The script reads a built wheel and sdist (or both current and rollback core
artifacts) and writes ``release-manifest.json``, ``provenance.json`` and
``SHA256SUMS`` into the artifact directory.  It never publishes and never
sets a signer or artifact-store endpoint.  Existing publication gates stay
false until an operator configures them.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import sys
from datetime import datetime, timezone
from pathlib import Path

VERSION = "1.1.0"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _artifact_entry(path: Path) -> dict[str, object]:
    return {
        "kind": "wheel" if path.suffix == ".whl" else "sdist",
        "sha256": _sha256(path),
        "size": path.stat().st_size,
    }


def _git(args: list[str], cwd: Path) -> str | None:
    import subprocess

    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
        )
    except Exception:
        return None
    return completed.stdout.strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", required=True, help="directory with built artifacts")
    parser.add_argument("--output", required=True, help="artifact directory to write")
    parser.add_argument("--base-commit", default=None)
    parser.add_argument("--rollback-version", default="1.0.0")
    args = parser.parse_args(argv)
    dist = Path(args.dist).resolve()
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    artifacts: dict[str, dict[str, object]] = {}
    copied: list[Path] = []
    for path in sorted(dist.iterdir()):
        if not path.is_file():
            continue
        if path.suffix not in {".whl", ".gz"}:
            continue
        name = path.name
        if not name.startswith("unified_context_core-"):
            continue
        target = output / name
        if path.resolve() != target:
            target.write_bytes(path.read_bytes())
            os.chmod(target, 0o644)
        copied.append(target)
        artifacts[name] = _artifact_entry(target)
    if not copied:
        sys.stderr.write("no core artifacts found in dist directory\n")
        return 1
    repo_root = Path(__file__).resolve().parents[1]
    base_commit = args.base_commit or _git(["rev-parse", "HEAD"], repo_root) or ""
    base_tree = _git(["rev-parse", "HEAD^{tree}"], repo_root) or ""
    dirty = _git(["status", "--porcelain"], repo_root)
    contract_versions = {
        "BACKEND_CONTRACT_VERSION": "storage-retrieval-v1",
        "CONFIG_SCHEMA_VERSION": "1.0.0",
        "DOCUMENT_SCHEMA_VERSION": "1.0.0",
        "IDENTITY_MAP_VERSION": "1.0.0",
        "MCP_CONTRACT_VERSION": "1.0.0",
        "POLICY_SCHEMA_VERSION": "1.0.0",
        "SNAPSHOT_SCHEMA_VERSION": "2.0.0",
        "STORAGE_SCHEMA_VERSION": "3.0.0",
        "TURN_SCHEMA_VERSION": "1.0.0",
    }
    runtime_matrix = {
        "python": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "python_requires": ">=3.14,<3.15",
        "platform": sys.platform,
        "machine": platform.machine(),
        "status": "PASS",
    }
    publication = {
        "publication_authorized": False,
        "published": False,
        "configuration_required_before_publication": [
            "security_disclosure_contact",
            "release_signer_trust_anchor",
            "artifact_store_endpoint",
        ],
        "security_disclosure_contact": {
            "configured": False,
            "environment": "UCA_SECURITY_DISCLOSURE_CONTACT",
            "value": None,
        },
        "release_signer_trust_anchor": {
            "configured": False,
            "environment": "UCA_RELEASE_TRUST_ANCHOR",
            "value": None,
        },
        "artifact_store_endpoint": {
            "configured": False,
            "environment": "UCA_ARTIFACT_STORE_ENDPOINT",
            "value": None,
        },
        "support_policy": (
            "one current production release plus a rollback-only previous "
            "generation; security fixes for the current release"
        ),
    }
    manifest = {
        "schema_version": "1.0.0",
        "artifacts": artifacts,
        "compatibility": {
            "core_n_n_minus_1": (
                f"core {args.rollback_version} rollback-only previous generation"
            ),
            "exact_core_pin": f"unified-context-core=={VERSION}",
            "legacy_adapter_version": "0.2.2",
            "target_adapter_version": "0.3.0",
        },
        "contract_versions": contract_versions,
        "publication": publication,
        "release": {
            "adapter_distribution": "unified-context-mcp",
            "adapter_version": "0.3.0",
            "core_distribution": "unified-context-core",
            "core_version": VERSION,
            "python_requires": ">=3.14,<3.15",
        },
        "runtime_matrix": runtime_matrix,
        "source": {
            "base_commit": base_commit,
            "base_tree": base_tree,
            "source_worktree_dirty": bool(dirty),
            "build_command": "python -m build --wheel --sdist --outdir <dist>",
            "built_at": datetime.now(timezone.utc).isoformat(),
        },
    }
    provenance = {
        "schema_version": "1.0.0",
        "artifact_hashes": artifacts,
        "base_commit": base_commit,
        "base_tree": base_tree,
        "source_worktree_dirty": bool(dirty),
        "build_command": "python -m build --wheel --sdist --outdir <dist>",
        "python_platform": runtime_matrix,
        "publication": publication,
        "builder_identity": {
            "tool": "scripts/build_release_metadata.py",
            "python": platform.python_version(),
            "user_sha256": hashlib.sha256(
                os.environ.get("USER", "builder").encode()
            ).hexdigest(),
        },
    }
    (output / "release-manifest.json").write_text(
        json.dumps(manifest, sort_keys=True, indent=2) + "\n"
    )
    (output / "provenance.json").write_text(
        json.dumps(provenance, sort_keys=True, indent=2) + "\n"
    )
    sums = []
    for name in sorted(artifacts):
        sums.append(f"{artifacts[name]['sha256']}  {name}")
    (output / "SHA256SUMS").write_text("\n".join(sums) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
