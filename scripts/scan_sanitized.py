#!/usr/bin/env python3
"""Sanitized-source and handover scanner.

The scanner is deliberately stdlib-only so it can run before an offline
environment exists.  It never reads a secret store and never writes outside
the requested JSON report.  Raw WP-00 baseline artifacts are *never*
allowlisted: their paths, content hashes, and references are always findings.
Private hostnames (bare ``*.internal``/``*.local``/``*.lan``/``*.home``/``*.corp``
names and ``host=`` assignments), private ``owner=``/``user=`` assignments, and
home-relative paths are findings too.  Documented safe placeholders
``localhost``, ``example.test``, ``example.invalid``, ``synthetic``, and the
home-relative ``project``, ``workspace``, ``handover``, and ``path/to`` forms
are allowlisted; real private identifiers are never allowlisted.
"""

from __future__ import annotations

import argparse
import bz2
import gzip
import hashlib
import io
import ipaddress
import json
import lzma
import os
from pathlib import Path
import re
import stat
import sys
import tarfile
import zipfile

TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
MAX_REASONS = 16
MAX_TEXT_BYTES = 8 * 1024 * 1024
MAX_ARCHIVE_DEPTH = 3
MAX_ARCHIVE_MEMBERS = 4096
MAX_ARCHIVE_MEMBER_BYTES = 16 * 1024 * 1024
MAX_ARCHIVE_TOTAL_BYTES = 64 * 1024 * 1024

# WP-00 sensitive artifacts.  Names and hashes are split so this scanner does
# not match its own source text; the values are joined at runtime.
_RAW_BASELINE_NAME = "dell-" + "baseline.json"
_RAW_MANIFEST_NAME = "raw-baseline-" + "manifest.json"
_FIXTURE_MANIFEST_SUFFIX = "capture/fixtures/" + "manifest.json"
_SENSITIVE_HASH_PARTS = (
    ("54cef0e9c58af292cc2f7cb2", "d1e912e3effd5395c91a6391670b5668e431819b"),
    ("7b4675bb091115fb65031f49d1", "4642f824591a6934547d34f01b32d352e836ad"),
    ("5318c8c30087463917696af4eb2", "7cac387a4dc0859244169ac96ab34b44c3307"),
)
_SENSITIVE_TEXT_PATHS = (
    _RAW_BASELINE_NAME,
    _RAW_MANIFEST_NAME,
    _FIXTURE_MANIFEST_SUFFIX,
    "planning/evidence/" + "wp00",
    "evidence/" + "wp00",
)

_REDUCTION_CLASS_KEYS = frozenset(
    {
        "artifact_class",
        "content_class",
        "risk_class",
        "default_artifact_class",
        "default_content_class",
        "default_risk_class",
    }
)
_REDUCTION_REASON_LIST_KEYS = frozenset(
    {"reasons", "reason_codes", "reason_samples"}
)
_REDUCTION_COUNT_KEYS = frozenset({"class_counts", "reason_counts"})
_RAW_CONTENT_KEYS = frozenset(
    {
        "body",
        "prompt",
        "query",
        "content",
        "text",
        "raw_content",
        "raw_query",
        "raw_prompt",
        "secret",
        "password",
        "credential",
        "api_key",
    }
)
_SYNTHETIC_CONTENT_PREFIXES = (
    "conformance/fixtures/",
    "conformance/profiles/",
)
_SCHEMA_SUFFIXES = (".schema.json",)

# Patterns are assembled from fragments so the scanner source does not contain
# the literal private-path/secret forms it rejects.
_HOME_ROOTS = (
    "home",
    "Users",
    "mnt",
    "root",
    "data",
    "opt",
    "tmp",
    "var",
    "etc",
    "workspace",
    "srv",
    "bin",
    "sbin",
    "lib",
    "lib64",
    "boot",
    "dev",
    "media",
    "run",
    "proc",
    "sys",
    "usr",
    "Volumes",
    "private",
    "secrets",
)
_SAFE_ABSOLUTE_PATHS = frozenset(
    {
        "/usr/bin/env",
        "/bin/sh",
        "/bin/bash",
        "/dev/null",
    }
)
_ABS_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])/(?:" + "|".join(_HOME_ROOTS) + r")/[^\s\"'`<>)]+"
)
_WINDOWS_USER_PATH_RE = re.compile(
    r"[A-Za-z]:\\" + "Users" + r"\\[^\s\"'`<>)]+"
)
_UNC_PATH_RE = re.compile(r"\\\\[A-Za-z0-9_.-]+\\[^\s\"'`<>)]+")
# Private hostnames are matched both as bare dotted names with local/private
# suffixes and in explicit ``host=`` assignments.  ``owner=``/``user=`` style
# assignments are treated as private person identifiers.  Safe documentation
# placeholders are allowlisted below; the patterns are assembled from
# fragments so this scanner does not match its own source text.
_PRIVATE_HOST_SUFFIXES = ("internal", "local", "lan", "home", "corp")
_PRIVATE_HOSTNAME_RE = re.compile(
    r"(?<![A-Za-z0-9.-])(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
    r"(?:" + "|".join(_PRIVATE_HOST_SUFFIXES) + r")(?![A-Za-z0-9.-])"
)
_HOST_ASSIGNMENT_RE = re.compile(
    r"\bhost=[\"']?([A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)"
    r"(?=[\"']?(?:\s|$))",
    re.IGNORECASE,
)
_OWNER_ASSIGNMENT_RE = re.compile(
    r"\b(?:owner|username|user|account)=[\"']?"
    r"([A-Za-z0-9][A-Za-z0-9._-]*)(?=[\"']?(?:\s|$))",
    re.IGNORECASE,
)
_HOME_RELATIVE_PREFIX = "~" + "/"
_HOME_RELATIVE_PATH_RE = re.compile(
    re.escape(_HOME_RELATIVE_PREFIX) + r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]*)*"
)
_SAFE_PRIVATE_HOSTNAMES = frozenset(
    {
        "synthetic.local",
        "synthetic.internal",
        "example.local",
        "example.internal",
        "localhost.localdomain",
    }
)
_SAFE_HOST_ASSIGNMENTS = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "example.test",
        "example.invalid",
        "synthetic",
        "synthetic.test",
        "placeholder",
        "none",
        "local",
    }
)
_SAFE_OWNER_ASSIGNMENTS = frozenset(
    {"synthetic", "example", "operator", "local", "unknown", "none", "placeholder"}
)
_SAFE_HOME_RELATIVE_PATHS = frozenset(
    {"~/project", "~/workspace", "~/handover", "~/path/to"}
)
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])([A-Za-z0-9._%+-]+)@"
    r"([A-Za-z0-9.-]+\.[A-Za-z]{2,})"
)
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN[ A-Z0-9_-]*" + "PRIVATE KEY" + r"-----"
)
_AWS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_GITHUB_TOKEN_RE = re.compile(
    r"\b(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{20,}\b"
    r"|\bgithub_pat_[A-Za-z0-9_]{20,}\b"
)
_GENERIC_SECRET_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")
_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]*\b"
)
_URL_CREDENTIAL_RE = re.compile(
    r"https?://[^/\s:@]+:[^@\s]+@[A-Za-z0-9.-]+"
)
_URL_RE = re.compile(r"https?://([A-Za-z0-9._~:%-]+)")
_IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_ALLOWED_EMAIL_DOMAINS = frozenset({"example.test", "example.invalid"})
_ALLOWED_URL_HOSTS = frozenset(
    {
        "json-schema.org",
        "github.com",
        "raw.githubusercontent.com",
        "www.w3.org",
        "example.test",
        "example.invalid",
        "localhost",
        "127.0.0.1",
        "::1",
        "spdx.org",
        "www.spdx.org",
        "pypi.org",
        "www.pypi.org",
        "python.org",
        "www.python.org",
        "docs.python.org",
        "astral.sh",
        "docs.astral.sh",
        "opensource.org",
        "creativecommons.org",
        "schemas.openxmlformats.org",
        "schemas.microsoft.com",
        "xml.org",
        "www.xml.org",
    }
)
_ALLOWED_IP_NETWORKS = tuple(
    ipaddress.ip_network(value)
    for value in (
        "127.0.0.0/8",
        "192.0.2.0/24",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "0.0.0.0/32",
    )
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sensitive_hashes() -> set[str]:
    hashes = {left + right for left, right in _SENSITIVE_HASH_PARTS}
    candidates: list[Path] = []
    for env_name in ("UCA_WP00_ROOT", "WP00_ROOT"):
        value = os.environ.get(env_name)
        if value:
            candidates.append(Path(value))
    evidence = os.environ.get("EVIDENCE")
    if evidence:
        candidates.append(Path(evidence) / "wp00")
    candidates.append(Path.cwd() / "planning" / "evidence" / "wp00")
    try:
        candidates.append(
            Path(__file__).resolve().parents[4]
            / "planning"
            / "evidence"
            / "wp00"
        )
    except IndexError:
        pass
    for root in candidates:
        try:
            if not root.is_dir():
                continue
            for relative in (
                _RAW_BASELINE_NAME,
                _FIXTURE_MANIFEST_SUFFIX,
                _RAW_MANIFEST_NAME,
            ):
                path = root / relative
                if path.is_file() and not path.is_symlink():
                    hashes.add(_sha256(path.read_bytes()))
            manifest = root / _RAW_MANIFEST_NAME
            if manifest.is_file() and not manifest.is_symlink():
                payload = json.loads(manifest.read_text())
                for item in payload.get("artifacts", []):
                    if isinstance(item, dict):
                        value = item.get("sha256")
                        if isinstance(value, str) and re.fullmatch(
                            r"[0-9a-f]{64}", value
                        ):
                            hashes.add(value)
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            continue
    return hashes


def _is_sensitive_relative(path: str) -> bool:
    normalized = path.replace("\\", "/")
    parts = normalized.split("/")
    name = parts[-1] if parts else normalized
    if name in {_RAW_BASELINE_NAME, _RAW_MANIFEST_NAME}:
        return True
    if normalized.endswith(_FIXTURE_MANIFEST_SUFFIX):
        return True
    return False


def _allowed_email(domain: str) -> bool:
    lowered = domain.lower()
    if lowered in _ALLOWED_EMAIL_DOMAINS:
        return True
    return any(lowered.endswith("." + item) for item in _ALLOWED_EMAIL_DOMAINS)


def _allowed_ip(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return True
    if address.version == 6:
        return address == ipaddress.ip_address("::1")
    return any(address in network for network in _ALLOWED_IP_NETWORKS)


def _allowed_url_host(host: str) -> bool:
    lowered = host.lower().split("@")[-1]
    if lowered.startswith("[") and "]" in lowered:
        return lowered.startswith("[::1]")
    hostname = lowered.split(":", 1)[0]
    if hostname in _ALLOWED_URL_HOSTS:
        return True
    if any(hostname.endswith("." + item) for item in _ALLOWED_EMAIL_DOMAINS):
        return True
    return False


def _finding(path: str, kind: str, detail: str) -> dict[str, str]:
    # Never include the matched secret/path/content in the report.
    return {"path": path, "kind": kind, "detail": detail}


def _scan_text(
    text: str,
    relative: str,
    sensitive_hashes: set[str],
    *,
    check_private_identifiers: bool = True,
) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    lowered = text.lower()
    for sensitive_path in _SENSITIVE_TEXT_PATHS:
        if sensitive_path.lower() in lowered:
            findings.append(
                _finding(relative, "raw_baseline_reference", "WP-00 raw baseline path")
            )
            break
    for digest in sensitive_hashes:
        if digest in lowered:
            findings.append(
                _finding(relative, "raw_baseline_hash", "WP-00 content hash")
            )
            break
    if not check_private_identifiers:
        return findings
    if _PRIVATE_KEY_RE.search(text):
        findings.append(_finding(relative, "private_key", "private key material"))
    if _AWS_KEY_RE.search(text):
        findings.append(_finding(relative, "cloud_credential", "access key shape"))
    if _GITHUB_TOKEN_RE.search(text) or _GENERIC_SECRET_RE.search(text):
        findings.append(_finding(relative, "token", "token shape"))
    if _JWT_RE.search(text):
        findings.append(_finding(relative, "token", "JWT shape"))
    if _URL_CREDENTIAL_RE.search(text):
        findings.append(_finding(relative, "url_credentials", "URL credentials"))
    for match in _EMAIL_RE.finditer(text):
        if not _allowed_email(match.group(2)):
            findings.append(_finding(relative, "email", "email address"))
            break
    if (
        _WINDOWS_USER_PATH_RE.search(text)
        or _UNC_PATH_RE.search(text)
        or any(
            match.group(0).rstrip(".,;:!?") not in _SAFE_ABSOLUTE_PATHS
            for match in _ABS_PATH_RE.finditer(text)
        )
    ):
        findings.append(_finding(relative, "private_path", "absolute personal path"))
    for match in _HOME_RELATIVE_PATH_RE.finditer(text):
        if match.group(0).rstrip(".,;:!?") not in _SAFE_HOME_RELATIVE_PATHS:
            findings.append(
                _finding(relative, "private_path", "home-relative private path")
            )
            break
    for match in _PRIVATE_HOSTNAME_RE.finditer(text):
        if match.group(0).lower() not in _SAFE_PRIVATE_HOSTNAMES:
            findings.append(
                _finding(relative, "private_hostname", "private/local hostname")
            )
            break
    for match in _HOST_ASSIGNMENT_RE.finditer(text):
        if match.group(1).rstrip(".,;:!?").lower() not in _SAFE_HOST_ASSIGNMENTS:
            findings.append(
                _finding(relative, "private_hostname", "private host assignment")
            )
            break
    for match in _OWNER_ASSIGNMENT_RE.finditer(text):
        if match.group(1).rstrip(".,;:!?").lower() not in _SAFE_OWNER_ASSIGNMENTS:
            findings.append(
                _finding(
                    relative,
                    "private_identifier",
                    "private owner/user assignment",
                )
            )
            break
    for match in _URL_RE.finditer(text):
        if not _allowed_url_host(match.group(1)):
            findings.append(_finding(relative, "private_url", "non-allowlisted URL"))
            break
    for match in _IPV4_RE.finditer(text):
        if not _allowed_ip(match.group(0)):
            findings.append(_finding(relative, "private_ip", "IP address"))
            break
    return findings


def _synthetic_content_allowed(relative: str) -> bool:
    normalized = relative.replace("\\", "/")
    if normalized.endswith(_SCHEMA_SUFFIXES):
        return True
    return any(
        normalized.startswith(prefix) or f"/{prefix}" in normalized
        for prefix in _SYNTHETIC_CONTENT_PREFIXES
    )


def _scan_json_value(
    value: object,
    relative: str,
    *,
    sensitive_hashes: set[str],
    key: str | None = None,
    allow_content: bool = False,
) -> tuple[list[dict[str, str]], bool]:
    findings: list[dict[str, str]] = []
    reduction_valid = True
    schema_definition = relative.endswith(_SCHEMA_SUFFIXES)

    def contains_text(item: object) -> bool:
        if isinstance(item, str):
            return bool(item.strip())
        if isinstance(item, dict):
            return any(contains_text(child) for child in item.values())
        if isinstance(item, (list, tuple)):
            return any(contains_text(child) for child in item)
        return False

    if isinstance(value, str):
        # JSON decoding has already resolved escapes such as ``\u002f``.
        # Scan the decoded string so escaped private paths and raw-baseline
        # hashes cannot hide in otherwise valid JSON values.
        findings.extend(
            _scan_text(
                value,
                relative,
                sensitive_hashes,
                check_private_identifiers=True,
            )
        )
    elif isinstance(value, dict):
        for child_key, child in value.items():
            child_name = str(child_key)
            if not schema_definition and child_name in _REDUCTION_CLASS_KEYS:
                if not isinstance(child, str) or TOKEN_RE.fullmatch(child) is None:
                    reduction_valid = False
                    findings.append(
                        _finding(
                            relative,
                            "reduction_class",
                            f"invalid reduction class value in {child_name}",
                        )
                    )
            if not schema_definition and child_name in _REDUCTION_REASON_LIST_KEYS:
                reason_values: tuple[object, ...] | None = None
                if isinstance(child, str):
                    reason_values = (child,)
                elif isinstance(child, (list, tuple)):
                    reason_values = tuple(child)
                    if len(child) > MAX_REASONS:
                        reduction_valid = False
                        findings.append(
                            _finding(
                                relative,
                                "reduction_reasons",
                                "more than 16 reduction reasons",
                            )
                        )
                else:
                    reduction_valid = False
                    findings.append(
                        _finding(
                            relative,
                            "reduction_reason",
                            f"invalid reduction reason value in {child_name}",
                        )
                    )
                if reason_values is not None:
                    for item in reason_values:
                        if (
                            not isinstance(item, str)
                            or TOKEN_RE.fullmatch(item) is None
                        ):
                            reduction_valid = False
                            findings.append(
                                _finding(
                                    relative,
                                    "reduction_reason",
                                    f"invalid reduction reason value in {child_name}",
                                )
                            )
            if (
                not schema_definition
                and child_name in _REDUCTION_COUNT_KEYS
                and isinstance(child, dict)
            ):
                for token in child:
                    if isinstance(token, str) and TOKEN_RE.fullmatch(token) is None:
                        reduction_valid = False
                        findings.append(
                            _finding(
                                relative,
                                "reduction_reason",
                                f"invalid reduction count key in {child_name}",
                            )
                        )
                    elif not isinstance(token, str):
                        reduction_valid = False
                        findings.append(
                            _finding(
                                relative,
                                "reduction_reason",
                                f"invalid reduction count key in {child_name}",
                            )
                        )
            if (
                child_name in _RAW_CONTENT_KEYS
                and not allow_content
                and contains_text(child)
            ):
                findings.append(
                    _finding(
                        relative,
                        "raw_content",
                        f"content-bearing field {child_name}",
                    )
                )
            nested, nested_valid = _scan_json_value(
                child,
                relative,
                sensitive_hashes=sensitive_hashes,
                key=child_name,
                allow_content=allow_content,
            )
            findings.extend(nested)
            reduction_valid = reduction_valid and nested_valid
    elif isinstance(value, (list, tuple)):
        for child in value:
            nested, nested_valid = _scan_json_value(
                child,
                relative,
                sensitive_hashes=sensitive_hashes,
                key=key,
                allow_content=allow_content,
            )
            findings.extend(nested)
            reduction_valid = reduction_valid and nested_valid
    return findings, reduction_valid


def _scan_json_bytes(
    data: bytes,
    relative: str,
    *,
    allow_content: bool,
    sensitive_hashes: set[str],
) -> tuple[list[dict[str, str]], bool]:
    try:
        payload = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return [], True
    return _scan_json_value(
        payload,
        relative,
        sensitive_hashes=sensitive_hashes,
        allow_content=allow_content,
    )


def _archive_kind(data: bytes) -> str | None:
    if data.startswith(b"\x1f\x8b"):
        return "gzip"
    if data.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return "zip"
    if len(data) >= 262 and data[257:262] == b"ustar":
        return "tar"
    if data.startswith(b"BZh"):
        return "bzip2"
    if data.startswith(b"\xfd7zXZ\x00"):
        return "xz"
    return None


def _scan_archive_bytes(
    data: bytes,
    relative: str,
    sensitive_hashes: set[str],
    *,
    depth: int = 0,
    budget: dict[str, int] | None = None,
) -> tuple[list[dict[str, str]], int, int]:
    """Scan archive members by magic bytes, recursively and with bounds."""

    findings: list[dict[str, str]] = []
    members = 0
    archives = 0
    if budget is None:
        budget = {"members": 0, "bytes": 0}
    kind = _archive_kind(data)
    if kind is None:
        return findings, members, archives
    if depth > MAX_ARCHIVE_DEPTH:
        return [
            _finding(relative, "archive_limit", "archive nesting limit exceeded")
        ], members, archives

    def scan_member(member_name: str, member_data: bytes) -> None:
        nonlocal findings, members, archives
        members += 1
        budget["members"] += 1
        budget["bytes"] += len(member_data)
        if (
            budget["members"] > MAX_ARCHIVE_MEMBERS
            or budget["bytes"] > MAX_ARCHIVE_TOTAL_BYTES
        ):
            findings.append(
                _finding(relative, "archive_limit", "archive expansion limit exceeded")
            )
            return
        qualified = f"{relative}!{member_name}"
        if _is_sensitive_relative(member_name):
            findings.append(
                _finding(
                    qualified,
                    "raw_baseline_path",
                    "WP-00 raw baseline archive member",
                )
            )
        if _sha256(member_data) in sensitive_hashes:
            findings.append(
                _finding(
                    qualified,
                    "raw_baseline_hash",
                    "WP-00 content hash in archive member",
                )
            )
        nested_kind = _archive_kind(member_data)
        if nested_kind is not None:
            if len(member_data) > MAX_ARCHIVE_TOTAL_BYTES:
                findings.append(
                    _finding(
                        qualified,
                        "archive_limit",
                        "archive member size limit exceeded",
                    )
                )
                return
            nested_findings, nested_members, nested_archives = _scan_archive_bytes(
                member_data,
                qualified,
                sensitive_hashes,
                depth=depth + 1,
                budget=budget,
            )
            findings.extend(nested_findings)
            members += nested_members
            archives += nested_archives
            return
        if len(member_data) > MAX_TEXT_BYTES:
            findings.append(
                _finding(qualified, "oversized", "text scan size limit exceeded")
            )
            return
        text = member_data.decode("utf-8", errors="ignore")
        findings.extend(
            _scan_text(
                text,
                qualified,
                sensitive_hashes,
                check_private_identifiers=True,
            )
        )
        if member_name.endswith(".json"):
            nested, _ = _scan_json_bytes(
                member_data,
                qualified,
                allow_content=_synthetic_content_allowed(member_name),
                sensitive_hashes=sensitive_hashes,
            )
            findings.extend(nested)

    def scan_compressed_payload(codec: str) -> None:
        nonlocal archives
        try:
            if codec == "gzip":
                with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
                    payload = stream.read(MAX_ARCHIVE_TOTAL_BYTES + 1)
            elif codec == "bzip2":
                with bz2.BZ2File(io.BytesIO(data)) as stream:
                    payload = stream.read(MAX_ARCHIVE_TOTAL_BYTES + 1)
            else:
                with lzma.LZMAFile(io.BytesIO(data)) as stream:
                    payload = stream.read(MAX_ARCHIVE_TOTAL_BYTES + 1)
        except (OSError, EOFError, lzma.LZMAError):
            findings.append(
                _finding(relative, "archive_unreadable", "archive could not be scanned")
            )
            return
        if len(payload) > MAX_ARCHIVE_TOTAL_BYTES:
            findings.append(
                _finding(relative, "archive_limit", "archive expansion limit exceeded")
            )
            return
        archives += 1
        scan_member("payload", payload)

    if kind == "zip":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                archives += 1
                for info in archive.infolist():
                    if info.is_dir():
                        continue
                    mode = (info.external_attr >> 16) & 0xFFFF
                    if stat.S_ISLNK(mode):
                        findings.append(
                            _finding(
                                f"{relative}!{info.filename}",
                                "symlink",
                                "symbolic links are not allowed",
                            )
                        )
                        continue
                    if mode and not stat.S_ISREG(mode):
                        findings.append(
                            _finding(
                                f"{relative}!{info.filename}",
                                "non_regular",
                                "non-regular archive members are not allowed",
                            )
                        )
                        continue
                    if info.file_size > MAX_ARCHIVE_MEMBER_BYTES:
                        findings.append(
                            _finding(
                                f"{relative}!{info.filename}",
                                "archive_limit",
                                "archive member size limit exceeded",
                            )
                        )
                        continue
                    scan_member(info.filename, archive.read(info))
        except (OSError, ValueError, zipfile.BadZipFile):
            return [
                _finding(
                    relative, "archive_unreadable", "archive could not be scanned"
                )
            ], members, archives
        return findings, members, archives

    # gzip/bzip2/xz may be a compressed tar or a single compressed payload.
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as archive:
            archives += 1
            for member in archive.getmembers():
                if member.isdir():
                    continue
                if member.issym() or member.islnk():
                    findings.append(
                        _finding(
                            f"{relative}!{member.name}",
                            "symlink",
                            "symbolic links are not allowed",
                        )
                    )
                    continue
                if not member.isfile():
                    findings.append(
                        _finding(
                            f"{relative}!{member.name}",
                            "non_regular",
                            "non-regular archive members are not allowed",
                        )
                    )
                    continue
                if member.size > MAX_ARCHIVE_MEMBER_BYTES:
                    findings.append(
                        _finding(
                            f"{relative}!{member.name}",
                            "archive_limit",
                            "archive member size limit exceeded",
                        )
                    )
                    continue
                extracted = archive.extractfile(member)
                if extracted is None:
                    continue
                scan_member(member.name, extracted.read())
        return findings, members, archives
    except (OSError, ValueError, tarfile.TarError):
        if kind == "tar":
            return [
                _finding(
                    relative, "archive_unreadable", "archive could not be scanned"
                )
            ], members, archives
    scan_compressed_payload(kind)
    return findings, members, archives


def scan_tree(root: Path, *, mode: str) -> dict[str, object]:
    root = root.resolve()
    sensitive_hashes = _sensitive_hashes()
    findings: list[dict[str, str]] = []
    raw_present: list[str] = []
    files_scanned = 0
    archives_scanned = 0
    reduction_valid = True
    if not root.exists():
        findings.append(_finding(".", "missing_root", "scan root does not exist"))
    elif not root.is_dir():
        findings.append(_finding(".", "invalid_root", "scan root is not a directory"))
    else:
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            kept_dirnames: list[str] = []
            for name in sorted(dirnames):
                if name in {".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}:
                    continue
                directory = Path(dirpath) / name
                relative_dir = directory.relative_to(root).as_posix()
                if directory.is_symlink():
                    findings.append(
                        _finding(
                            relative_dir,
                            "symlink",
                            "symbolic links are not allowed",
                        )
                    )
                    if _is_sensitive_relative(relative_dir):
                        raw_present.append(relative_dir)
                    continue
                if not directory.is_dir():
                    findings.append(
                        _finding(
                            relative_dir,
                            "non_regular",
                            "non-regular files are not allowed",
                        )
                    )
                    continue
                kept_dirnames.append(name)
            dirnames[:] = kept_dirnames
            for filename in sorted(filenames):
                if filename in {".git"} or filename.endswith((".pyc", ".pyo")):
                    continue
                path = Path(dirpath) / filename
                relative = path.relative_to(root).as_posix()
                if path.is_symlink():
                    findings.append(
                        _finding(relative, "symlink", "symbolic links are not allowed")
                    )
                    if _is_sensitive_relative(relative):
                        raw_present.append(relative)
                    continue
                if not path.is_file():
                    findings.append(
                        _finding(
                            relative,
                            "non_regular",
                            "non-regular files are not allowed",
                        )
                    )
                    continue
                files_scanned += 1
                if _is_sensitive_relative(relative):
                    raw_present.append(relative)
                    findings.append(
                        _finding(
                            relative,
                            "raw_baseline_path",
                            "WP-00 raw baseline artifact",
                        )
                    )
                try:
                    data = path.read_bytes()
                except OSError:
                    findings.append(
                        _finding(relative, "unreadable", "file could not be read")
                    )
                    continue
                if _sha256(data) in sensitive_hashes:
                    raw_present.append(relative)
                    findings.append(
                        _finding(
                            relative,
                            "raw_baseline_hash",
                            "WP-00 raw baseline content hash",
                        )
                    )
                suffix = path.suffix.lower()
                if _archive_kind(data) is not None:
                    archive_findings, _members, archive_count = _scan_archive_bytes(
                        data, relative, sensitive_hashes
                    )
                    archives_scanned += archive_count
                    findings.extend(archive_findings)
                    continue
                if len(data) > MAX_TEXT_BYTES:
                    findings.append(
                        _finding(relative, "oversized", "text scan size limit exceeded")
                    )
                    continue
                text = data.decode("utf-8", errors="ignore")
                findings.extend(
                    _scan_text(
                        text,
                        relative,
                        sensitive_hashes,
                        check_private_identifiers=True,
                    )
                )
                if suffix == ".json" or relative.endswith(".json"):
                    nested, nested_valid = _scan_json_bytes(
                        data,
                        relative,
                        allow_content=_synthetic_content_allowed(relative),
                        sensitive_hashes=sensitive_hashes,
                    )
                    findings.extend(nested)
                    reduction_valid = reduction_valid and nested_valid
                elif suffix == ".jsonl":
                    allow_content = _synthetic_content_allowed(relative)
                    for line_number, line in enumerate(
                        text.splitlines(), 1
                    ):
                        if not line.strip():
                            continue
                        nested, nested_valid = _scan_json_bytes(
                            line.encode("utf-8"),
                            f"{relative}:{line_number}",
                            allow_content=allow_content,
                            sensitive_hashes=sensitive_hashes,
                        )
                        findings.extend(nested)
                        reduction_valid = reduction_valid and nested_valid
    unique: dict[tuple[str, str, str], dict[str, str]] = {}
    for item in findings:
        unique[(item["path"], item["kind"], item["detail"])] = item
    ordered = [unique[key] for key in sorted(unique)]
    raw_present = sorted(
        set(raw_present)
        | {
            item["path"]
            for item in ordered
            if item["kind"] in {"raw_baseline_path", "raw_baseline_hash"}
        }
    )
    exclusion_blockers = {
        "raw_baseline_path",
        "raw_baseline_hash",
        "raw_baseline_reference",
        "symlink",
        "non_regular",
        "archive_unreadable",
        "archive_limit",
        "unreadable",
    }
    return {
        "schema_version": "1.0.0",
        "mode": mode,
        "status": "PASS" if not ordered else "FAIL",
        "files_scanned": files_scanned,
        "archives_scanned": archives_scanned,
        "findings": ordered,
        "raw_baseline_files_present": raw_present,
        "dell_raw_baseline_excluded": not raw_present
        and not any(
            item["kind"] in exclusion_blockers for item in ordered
        ),
        "reduction_metadata_values_valid": reduction_valid
        and not any(
            item["kind"].startswith("reduction_") for item in ordered
        ),
        "network_used": False,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--source-tree", help="source tree to scan")
    group.add_argument("--handover", help="handover tree to scan")
    parser.add_argument("--json-report", help="write the JSON report here")
    args = parser.parse_args(argv)
    if args.source_tree:
        report = scan_tree(Path(args.source_tree), mode="source-tree")
    else:
        report = scan_tree(Path(args.handover), mode="handover")
    payload = json.dumps(report, sort_keys=True, indent=2) + "\n"
    if args.json_report:
        target = Path(args.json_report)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(payload)
    sys.stdout.write(payload)
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())