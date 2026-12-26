#!/usr/bin/env python3
"""Verify committed release artifacts against the manifest and policies."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def verify_manifest(artifacts_dir: Path) -> dict[str, object]:
    artifacts_dir = Path(artifacts_dir)
    errors: list[str] = []
    manifest_path = artifacts_dir / "release-manifest.json"
    provenance_path = artifacts_dir / "provenance.json"
    if not manifest_path.is_file() or not provenance_path.is_file():
        return {"status": "FAIL", "errors": ["missing release metadata"]}
    manifest = json.loads(manifest_path.read_text())
    provenance = json.loads(provenance_path.read_text())
    release = manifest.get("release", {})
    version = str(release.get("core_version", ""))
    if not version:
        errors.append("manifest release.core_version missing")
    artifacts = manifest.get("artifacts", {})
    if not artifacts:
        errors.append("manifest has no artifacts")
    for name, entry in artifacts.items():
        path = artifacts_dir / name
        if not path.is_file():
            errors.append(f"missing artifact: {name}")
            continue
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != entry.get("sha256"):
            errors.append(f"sha256 mismatch: {name}")
        if len(data) != entry.get("size"):
            errors.append(f"size mismatch: {name}")
    sums_path = artifacts_dir / "SHA256SUMS"
    if not sums_path.is_file():
        errors.append("missing SHA256SUMS")
    else:
        sums = {}
        for line in sums_path.read_text().splitlines():
            if not line.strip():
                continue
            digest, name = line.split("  ", 1)
            sums[name] = digest
        expected = {name: entry.get("sha256") for name, entry in artifacts.items()}
        if sums != expected:
            errors.append("SHA256SUMS does not match manifest")
    publication = manifest.get("publication", {})
    if publication.get("publication_authorized") is not False:
        errors.append("publication gate must stay false")
    if publication.get("published") is not False:
        errors.append("published gate must stay false")
    for key in (
        "security_disclosure_contact",
        "release_signer_trust_anchor",
        "artifact_store_endpoint",
    ):
        item = publication.get(key, {})
        if item.get("configured") is not False or item.get("value") is not None:
            errors.append(f"publication configuration not fail-closed: {key}")
    if provenance.get("publication", {}).get("published") is not False:
        errors.append("provenance published gate must stay false")
    if provenance.get("source_worktree_dirty") is not False:
        errors.append("release provenance must record a clean worktree")
    if provenance.get("source_commit") != provenance.get("base_commit"):
        errors.append("source commit and base commit disagree")
    if not provenance.get("source_commit"):
        errors.append("source commit missing")
    if provenance.get("base_tree") != provenance.get("source_tree"):
        errors.append("source tree and base tree disagree")
    if provenance.get("artifact_hashes") != artifacts:
        errors.append("provenance artifact hashes differ from manifest")
    if provenance.get("test_report_hashes") in (None, {}):
        errors.append("provenance test report hashes missing")
    sbom_path = artifacts_dir / "sbom.spdx.json"
    if sbom_path.is_file():
        sbom = json.loads(sbom_path.read_text())
        core_packages = [
            package
            for package in sbom.get("packages", [])
            if package.get("name") == "unified-context-core"
        ]
        if not core_packages:
            errors.append("SBOM missing core package")
        for package in core_packages:
            if package.get("versionInfo") != version:
                errors.append("SBOM core version mismatch")
            locators = [
                ref.get("referenceLocator")
                for ref in package.get("externalRefs", [])
                if ref.get("referenceType") == "purl"
            ]
            if f"pkg:pypi/unified-context-core@{version}" not in locators:
                errors.append("SBOM core purl version mismatch")
        creators = sbom.get("creationInfo", {}).get("creators", [])
        if creators and version not in creators[0]:
            errors.append("SBOM creator tool version mismatch")
    else:
        errors.append("missing SBOM")
    return {
        "status": "PASS" if not errors else "FAIL",
        "version": version,
        "artifact_count": len(artifacts),
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts", default="artifacts")
    args = parser.parse_args(argv)
    report = verify_manifest(Path(args.artifacts))
    sys.stdout.write(json.dumps(report, sort_keys=True, indent=2) + "\n")
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
