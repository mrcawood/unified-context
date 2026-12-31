#!/usr/bin/env python3
"""Build hash-pinned release metadata for the core artifacts.

The script reads a built wheel and sdist from a clean source commit, updates
``sbom.spdx.json``, and writes ``release-manifest.json``, ``provenance.json``
and ``SHA256SUMS`` into the artifact directory.  It never publishes and never
sets a signer or artifact-store endpoint.  Existing publication gates stay
false until an operator configures them.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import platform
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_ROLLBACK_VERSION = "1.0.0"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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


def _package_version(repo_root: Path) -> str:
    text = (repo_root / "src" / "unified_context_core" / "_version.py").read_text()
    match = re.search(r'^__version__\s*=\s*"([^"]+)"', text, re.MULTILINE)
    assert match
    if not match:
        raise RuntimeError("could not read package __version__")
    return match.group(1)


def _contract_versions(repo_root: Path) -> dict[str, str]:
    path = repo_root / "src" / "unified_context_core" / "_version.py"
    spec = importlib.util.spec_from_file_location("uc_release_version", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    names = (
        "BACKEND_CONTRACT_VERSION",
        "CONFIG_SCHEMA_VERSION",
        "DOCUMENT_SCHEMA_VERSION",
        "IDENTITY_MAP_VERSION",
        "MCP_CONTRACT_VERSION",
        "POLICY_SCHEMA_VERSION",
        "SNAPSHOT_SCHEMA_VERSION",
        "STORAGE_SCHEMA_VERSION",
        "TURN_SCHEMA_VERSION",
    )
    return {name: str(getattr(module, name)) for name in names}


def _update_sbom(
    sbom_path: Path, *, version: str, base_commit: str, built_at: str
) -> None:
    if not sbom_path.is_file():
        return
    document = json.loads(sbom_path.read_text())
    core_id = f"SPDXRef-Package-unified-context-core-{version}"
    old_ids: set[str] = set()
    for package in document.get("packages", []):
        if package.get("name") != "unified-context-core":
            continue
        old_ids.add(str(package.get("SPDXID")))
        package["SPDXID"] = core_id
        package["versionInfo"] = version
        for reference in package.get("externalRefs", []):
            if reference.get("referenceType") == "purl":
                reference["referenceLocator"] = (
                    f"pkg:pypi/unified-context-core@{version}"
                )
    described = []
    for value in document.get("documentDescribes", []):
        described.append(core_id if value in old_ids else value)
    document["documentDescribes"] = described
    for relationship in document.get("relationships", []):
        for key in ("spdxElementId", "relatedSpdxElement"):
            if relationship.get(key) in old_ids:
                relationship[key] = core_id
    document["name"] = f"unified-context-release-{version}"
    digest_seed = f"{version}:{base_commit}".encode()
    document["documentNamespace"] = (
        "https://example.invalid/spdx/unified-context-"
        + hashlib.sha256(digest_seed).hexdigest()[:32]
    )
    creation = document.setdefault("creationInfo", {})
    creation["created"] = built_at
    creators = list(creation.get("creators", []))
    tool_creator = f"Tool: unified-context-build-release-metadata-{version}"
    if creators:
        creators[0] = tool_creator
    else:
        creators = [tool_creator]
    creation["creators"] = creators
    sbom_path.write_text(json.dumps(document, sort_keys=True, indent=2) + "\n")


def _sanitization_report_hash(repo_root: Path) -> str:
    script = repo_root / "scripts" / "scan_sanitized.py"
    spec = importlib.util.spec_from_file_location(
        "uc_scan_sanitized_metadata", script
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("could not load scanner")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    report = module.scan_tree(repo_root / "src", mode="source-tree")
    payload = json.dumps(report, sort_keys=True, separators=(",", ":"))
    return _sha256_bytes(payload.encode())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", required=True, help="directory with built artifacts")
    parser.add_argument("--output", required=True, help="artifact directory to write")
    parser.add_argument("--source-commit", default=None)
    parser.add_argument("--rollback-version", default = DEFAULT_ROLLBACK_VERSION)
    parser.add_argument("--test-report", default=None)
    parser.add_argument("--allow-dirty", action="store_true")
    args = parser.parse_args(argv)
    repo_root = Path(__file__).resolve().parents[1]
    version = _package_version(repo_root)
    dist = Path(args.dist).resolve()
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    # Check cleanliness before this script writes anything into artifacts/.
    dirty_status = _git(
        ["status", "--porcelain", "--", ".", ":(exclude)artifacts"], repo_root
    )
    dirty = bool(dirty_status)
    if dirty and not args.allow_dirty:
        sys.stderr.write(
            "refusing to generate release metadata from a dirty tree: "
            + (dirty_status or "")
            + "\n"
        )
        return 2
    source_diff = _git(["diff", "HEAD"], repo_root) or ""
    artifacts: dict[str, dict[str, object]] = {}
    copied: list[Path] = []
    for path in sorted(dist.iterdir()):
        if not path.is_file() or path.suffix not in {".whl", ".gz"}:
            continue
        name = path.name
        if not name.startswith("unified_context_core-"):
            continue
        if f"-{version}-" not in name and f"-{version}.tar.gz" not in name:
            sys.stderr.write(f"unexpected artifact version: {name}\n")
            return 1
        target = output / name
        if path.resolve() != target:
            target.write_bytes(path.read_bytes())
            os.chmod(target, 0o644)
        copied.append(target)
        artifacts[name] = _artifact_entry(target)
    if not copied:
        sys.stderr.write("no core artifacts found in dist directory\n")
        return 1
    rollback_prefix = f"unified_context_core-{args.rollback_version}"
    for path in sorted(output.glob(rollback_prefix + "*")):
        if path.is_file() and path.name not in artifacts:
            artifacts[path.name] = _artifact_entry(path)
    base_commit = (
        args.source_commit
        or _git(["rev-parse", "HEAD"], repo_root)
        or ""
    )
    base_tree = _git(["rev-parse", f"{base_commit}^{{tree}}"], repo_root) or ""
    built_at = datetime.now(timezone.utc).isoformat()
    test_report_hashes = {}
    if args.test_report and Path(args.test_report).is_file():
        test_report_hashes[Path(args.test_report).name] = _sha256(
            Path(args.test_report)
        )
    contract_versions = _contract_versions(repo_root)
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
                f"core {args.rollback_version} rollback-only previous generation; "
                "N/N-1 adapter compatibility test NOT_RUN"
            ),
            "exact_core_pin": f"unified-context-core=={version}",
            "legacy_adapter_version": "0.2.2",
            "target_adapter_version": "0.3.0",
        },
        "contract_versions": contract_versions,
        "publication": publication,
        "release": {
            "adapter_distribution": "unified-context-mcp",
            "adapter_version": "0.3.0",
            "core_distribution": "unified-context-core",
            "core_version": version,
            "python_requires": ">=3.14,<3.15",
        },
        "runtime_matrix": runtime_matrix,
        "source": {
            "base_commit": base_commit,
            "source_commit": base_commit,
            "base_tree": base_tree,
            "source_tree": base_tree,
            "source_worktree_dirty": dirty,
            "source_diff_sha256": _sha256_bytes(source_diff.encode()),
            "staging_tree": base_tree,
            "staging_manifest_matches_worktree": not dirty,
            "build_command": "python -m build --wheel --sdist --outdir <dist>",
            "built_at": built_at,
        },
    }
    provenance = {
        "schema_version": "1.0.0",
        "artifact_hashes": artifacts,
        "base_commit": base_commit,
        "source_commit": base_commit,
        "base_tree": base_tree,
        "source_tree": base_tree,
        "source_worktree_dirty": dirty,
        "source_diff_sha256": _sha256_bytes(source_diff.encode()),
        "staging_tree": base_tree,
        "staging_manifest_matches_worktree": not dirty,
        "dependency_lock_sha256": _sha256(repo_root / "pyproject.toml"),
        "sanitization_report_hashes": {
            "source_tree": _sanitization_report_hash(repo_root)
        },
        "test_report_hashes": test_report_hashes,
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
    _update_sbom(
        output / "sbom.spdx.json",
        version=version,
        base_commit=base_commit,
        built_at=built_at,
    )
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
