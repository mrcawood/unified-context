#!/usr/bin/env python3
"""Measure client-visible retrieval context efficiency and result shape.

The harness exercises the unified-context search surfaces over the 50
comparable golden queries.  It supports:

* candidate surfaces advertised by an MCP endpoint
  (``search_homelab_kb``, ``search_context`` and ``context_search_v1``), or
  direct invocation of the core ``search_context``/``context_search_v1`` tool
  implementations through a core config file;
* an optional incumbent MCP endpoint for a baseline comparison;
* the planned ``verbosity`` argument (default 2, range 0..5) when a surface
  advertises it.  This branch does not implement WP-1 verbosity.  When the
  argument is unavailable the script fails clearly unless
  ``--allow-unsupported-verbosity`` is supplied, in which case it writes an
  explicit ``verbosity_supported=false`` report and skips non-default levels.

The report contains per-query and aggregate counts, client-visible character
and estimated token sizes (``chars / 4``), result-shape fields (returned hits,
unique documents, omitted count, weak/moderate/strong bands, duplicate payload
detection), latency, and default-verbosity expected-document retention when a
golden file is supplied.  It never prints tokens, DSNs, or config contents.

Usage (endpoint mode; read tokens from a file, never from the command line)::

    python scripts/measure_retrieval_efficiency.py \\
        --golden examples/homelab/golden/homelab-golden-v1.json \\
        --candidate-url http://127.0.0.1:8795/mcp \\
        --candidate-token-file "$ADAPTER_TOKEN_FILE" \\
        --candidate-client-id hermes-gateway \\
        --incumbent-url http://127.0.0.1:8787/mcp \\
        --verbosity 2,5 \\
        --output "$UC_EVIDENCE/efficiency-wp4.json"

Usage (direct core mode; config is passed as a path, DSN via environment or an
environment file)::

    python scripts/measure_retrieval_efficiency.py \\
        --golden examples/homelab/golden/homelab-golden-v1.json \\
        --candidate-config "$UC_CONFIG" \\
        --backend-registry builtin:postgres \\
        --candidate-env-file "$ENV_FILE" \\
        --verbosity 2,5 \\
        --output "$UC_EVIDENCE/efficiency-wp4.json"

Evidence files must stay outside the repository, matching the WP-D runbook.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import inspect
import json
import math
import os
from pathlib import Path
import re
import statistics
import sys
import time
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

REPORT_SCHEMA_VERSION = "1.0.0"
HARNESS_ID = "retrieval-efficiency-v1"
DEFAULT_VERBOSITY = 2
MIN_VERBOSITY = 0
MAX_VERBOSITY = 5
DEFAULT_VERBOSITY_LEVELS = (2, 5)
DEFAULT_GOLDEN = "examples/homelab/golden/homelab-golden-v1.json"
CANDIDATE_SURFACES = ("search_homelab_kb", "search_context", "context_search_v1")
DEFAULT_INCUMBENT_TOOL = "search_homelab_kb"
COMPARABLE_COUNT = 50

ERROR_PREFIX = "Error:"
_BODY_FIELDS = ("body", "snippet", "excerpt", "content", "text")
_OMITTED_COUNT_KEYS = (
    "omitted_count",
    "omitted",
    "suppressed_count",
    "suppressed",
    "weak_omitted_count",
    "weak_omitted",
    "hidden_count",
    "more_count",
)
_OMITTED_NESTED_KEYS = (
    "presentation",
    "metadata",
    "meta",
    "diagnostics",
    "summary",
    "counts",
)
_DOSSIER_DECLARED_HITS_RE = re.compile(r"(?m)^>\s*Freshness:.*\bHits:\s*(\d+)")
_DOSSIER_BULLET_RE = re.compile(r"(?m)^-\s+\*\*(?P<title>.*?)\*\*\s*(?P<rest>.*)$")
_DOSSIER_PATH_RE = re.compile(r"`Path:\s*(?P<path>[^`]*)`")
_DOSSIER_STRENGTH_RE = re.compile(
    r"\[Match:\s*(?P<strength>strong|moderate|weak)\b", re.IGNORECASE
)
_DOSSIER_EXCERPT_RE = re.compile(r"`Path:\s*[^`]*`\s*:\s*(?P<excerpt>.*)$")
_OMITTED_TEXT_PATTERNS = (
    re.compile(
        r"(?i)(\d+)\s+(?:more\s+)?(?:hits?|results?|matches?)\s+"
        r"(?:were\s+)?(?:omitted|suppressed|hidden)\b"
    ),
    re.compile(r"(?i)(?:omitted|suppressed|hidden)\s*[:=]\s*(\d+)\b"),
    re.compile(r"(?i)(\d+)\s+more\s+(?:hits?|results?|matches?)\b"),
    re.compile(r"(?i)\(\s*\+\s*(\d+)\s+more\b\s*\)"),
)
_STRENGTH_ORDER = ("weak", "moderate", "strong")


class VerbosityUnsupportedError(RuntimeError):
    """Raised when a requested verbosity level is not supported."""


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested without services)
# ---------------------------------------------------------------------------


def estimate_tokens_from_chars(chars: int) -> int:
    """Estimate tokens as ``chars / 4``, rounded to the nearest integer."""

    if isinstance(chars, bool) or not isinstance(chars, int):
        raise TypeError("chars must be an integer")
    if chars <= 0:
        return 0
    return int(round(chars / 4.0))


def estimate_tokens(text: str) -> int:
    """Estimate tokens for a client-visible string as ``len(text) / 4``."""

    if not isinstance(text, str):
        raise TypeError("text must be a string")
    return estimate_tokens_from_chars(len(text))


def validate_verbosity_level(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            f"verbosity must be an integer between {MIN_VERBOSITY} and {MAX_VERBOSITY}"
        )
    if not MIN_VERBOSITY <= value <= MAX_VERBOSITY:
        raise ValueError(
            f"verbosity must be between {MIN_VERBOSITY} and {MAX_VERBOSITY}"
        )
    return value


def parse_verbosity_levels(raw: str | Sequence[int] | None) -> tuple[int, ...]:
    """Parse a comma-separated list or sequence of verbosity levels."""

    if raw is None:
        return DEFAULT_VERBOSITY_LEVELS
    values: list[int] = []
    if isinstance(raw, str):
        tokens = [token.strip() for token in raw.split(",") if token.strip()]
        if not tokens:
            raise ValueError("at least one verbosity level is required")
        for token in tokens:
            if not re.fullmatch(r"-?\d+", token):
                raise ValueError(f"invalid verbosity level: {token}")
            values.append(validate_verbosity_level(int(token)))
    else:
        for item in raw:
            values.append(validate_verbosity_level(item))
    if not values:
        raise ValueError("at least one verbosity level is required")
    return tuple(dict.fromkeys(values))


def schema_supports_verbosity(schema: object) -> bool:
    """Return true when an MCP tool input schema advertises ``verbosity``."""

    if not isinstance(schema, Mapping):
        return False
    candidate = schema.get("inputSchema")
    if isinstance(candidate, Mapping):
        schema = candidate
    properties = schema.get("properties")
    if not isinstance(properties, Mapping):
        return False
    return "verbosity" in properties


def callable_accepts_verbosity(function: object) -> bool:
    """Return true when a Python callable accepts a ``verbosity`` argument."""

    try:
        signature = inspect.signature(function)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    for name, parameter in signature.parameters.items():
        if name == "verbosity" and parameter.kind != inspect.Parameter.VAR_POSITIONAL:
            return True
        if parameter.kind == inspect.Parameter.VAR_KEYWORD:
            return True
    return False


def resolve_verbosity_invocation(
    requested: int,
    *,
    supported: bool,
    default: int = DEFAULT_VERBOSITY,
) -> dict[str, object]:
    """Resolve how a surface should be called for a requested verbosity.

    ``mode`` is ``explicit`` when the argument is advertised, ``default_implicit``
    when the default level is requested but the surface does not accept the
    argument, and ``unavailable`` when a non-default level cannot be requested.
    """

    level = validate_verbosity_level(requested)
    validate_verbosity_level(default)
    if supported:
        return {
            "requested": level,
            "supported": True,
            "effective": level,
            "mode": "explicit",
            "status": "SUPPORTED",
            "should_call": True,
        }
    if level == default:
        return {
            "requested": level,
            "supported": False,
            "effective": default,
            "mode": "default_implicit",
            "status": "DEFAULT_IMPLICIT",
            "should_call": True,
        }
    return {
        "requested": level,
        "supported": False,
        "effective": None,
        "mode": "unavailable",
        "status": "SKIPPED_VERBOSITY_UNSUPPORTED",
        "should_call": False,
    }


def build_tool_arguments(
    surface: str | None,
    query: str,
    limit: int,
    invocation: Mapping[str, object],
) -> dict[str, object]:
    """Build MCP tool arguments from a resolved verbosity invocation."""

    del surface  # all current search surfaces use the same base argument names
    if not isinstance(query, str) or not query:
        raise ValueError("query must be a non-empty string")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive integer")
    arguments: dict[str, object] = {"query": query, "limit": limit}
    if invocation.get("mode") == "explicit":
        effective = invocation.get("effective")
        arguments["verbosity"] = validate_verbosity_level(effective)
    return arguments


def summarize_values(values: Iterable[object]) -> dict[str, object]:
    """Return count/mean/p50/p95/min/max/total for numeric samples."""

    clean: list[float] = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if math.isnan(float(value)) or math.isinf(float(value)):
            continue
        clean.append(float(value))
    if not clean:
        return {"count": 0, "total": 0.0}
    ordered = sorted(clean)

    def percentile(percent: float) -> float:
        if len(ordered) == 1:
            return ordered[0]
        index = max(
            0,
            min(len(ordered) - 1, math.ceil((percent / 100.0) * len(ordered)) - 1),
        )
        return ordered[index]

    return {
        "count": len(clean),
        "mean": round(statistics.mean(clean), 3),
        "p50": round(statistics.median(clean), 3),
        "p95": round(percentile(95), 3),
        "p99": round(percentile(99), 3),
        "min": round(min(clean), 3),
        "max": round(max(clean), 3),
        "total": round(sum(clean), 3),
    }


def extract_omitted_count(payload: object) -> int | None:
    """Find an omitted/suppressed result count in a mapping or text payload."""

    if isinstance(payload, Mapping):
        scopes: list[Mapping[str, object]] = [payload]
        data = payload.get("data")
        if isinstance(data, Mapping):
            scopes.append(data)
        for scope in list(scopes):
            for nested_key in _OMITTED_NESTED_KEYS:
                nested = scope.get(nested_key)
                if isinstance(nested, Mapping):
                    scopes.append(nested)
        for scope in scopes:
            for key in _OMITTED_COUNT_KEYS:
                if key not in scope:
                    continue
                value = scope.get(key)
                if isinstance(value, bool):
                    continue
                if isinstance(value, int) and value >= 0:
                    return value
                if isinstance(value, (list, tuple)):
                    return len(value)
        return None
    if isinstance(payload, str):
        for pattern in _OMITTED_TEXT_PATTERNS:
            match = pattern.search(payload)
            if match:
                try:
                    return int(match.group(1))
                except (TypeError, ValueError):
                    continue
    return None


def _hit_identity(hit: Mapping[str, object]) -> str:
    for key in ("uri", "native_id", "display_path", "path", "title"):
        value = hit.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    session_id = hit.get("session_id")
    if isinstance(session_id, str) and session_id.strip():
        return session_id.strip()
    return ""


def _hit_body_values(hit: Mapping[str, object]) -> list[tuple[str, str]]:
    values: list[tuple[str, str]] = []
    for field in _BODY_FIELDS:
        value = hit.get(field)
        if isinstance(value, str) and value:
            values.append((field, value))
    return values


def _normalise_payload_lists(payload: object) -> tuple[list[object], list[object], object]:
    """Return (hits, results, data) from a structured payload or hit list."""

    if isinstance(payload, list):
        return payload, [], None
    if not isinstance(payload, Mapping):
        return [], [], None
    data: object = payload.get("data") if isinstance(payload.get("data"), Mapping) else payload
    if not isinstance(data, Mapping):
        return [], [], data
    hits = data.get("hits")
    results = data.get("results")
    return (
        list(hits) if isinstance(hits, (list, tuple)) else [],
        list(results) if isinstance(results, (list, tuple)) else [],
        data,
    )


def detect_duplicate_payload(payload: object) -> dict[str, object]:
    """Detect duplicated client-visible payload in hits/results or body fields."""

    empty = {
        "both_lists_present": False,
        "hits_count": 0,
        "results_count": 0,
        "hits_results_same_count": False,
        "hits_results_same_identities": False,
        "hits_results_same_bodies": False,
        "hits_results_duplicate": False,
        "duplicate_body_fields": [],
        "duplicate_body_entries": 0,
        "duplicate_body_chars": 0,
        "duplicate_detected": False,
    }
    hits, results, data = _normalise_payload_lists(payload)
    both_lists_present = (
        isinstance(data, Mapping)
        and isinstance(data.get("hits"), (list, tuple))
        and isinstance(data.get("results"), (list, tuple))
    )
    if not hits and not results:
        return empty

    def content_signature(item: object) -> tuple[str, str]:
        if not isinstance(item, Mapping):
            return ("", str(item))
        identities = _hit_identity(item)
        body_values = _hit_body_values(item)
        body = body_values[0][1] if body_values else ""
        return (identities, body)

    hits_signatures = [content_signature(item) for item in hits]
    results_signatures = [content_signature(item) for item in results]
    same_count = bool(hits) and bool(results) and len(hits) == len(results)
    same_identities = (
        same_count
        and all(
            _hit_identity(hit) == _hit_identity(result)
            for hit, result in zip(hits, results)
            if isinstance(hit, Mapping) and isinstance(result, Mapping)
        )
        and any(
            _hit_identity(hit) for hit in hits if isinstance(hit, Mapping)
        )
    )
    same_bodies = same_count and hits_signatures == results_signatures
    hits_results_duplicate = bool(
        both_lists_present and same_bodies and hits
    )

    seen_bodies: dict[str, tuple[str, str]] = {}
    duplicate_fields: set[str] = set()
    duplicate_entries = 0
    duplicate_chars = 0
    for list_name, entries in (("hits", hits), ("results", results)):
        for index, item in enumerate(entries):
            if not isinstance(item, Mapping):
                continue
            origin = f"{list_name}[{index}]"
            for field, value in _hit_body_values(item):
                if value in seen_bodies:
                    previous_field, previous_origin = seen_bodies[value]
                    if previous_origin == origin:
                        continue
                    duplicate_entries += 1
                    duplicate_chars += len(value)
                    duplicate_fields.add(field)
                    duplicate_fields.add(previous_field)
                else:
                    seen_bodies[value] = (field, origin)

    duplicate_detected = bool(hits_results_duplicate or duplicate_entries > 0)
    return {
        "both_lists_present": both_lists_present,
        "hits_count": len(hits),
        "results_count": len(results),
        "hits_results_same_count": same_count,
        "hits_results_same_identities": bool(same_identities),
        "hits_results_same_bodies": bool(same_bodies),
        "hits_results_duplicate": hits_results_duplicate,
        "duplicate_body_fields": sorted(duplicate_fields),
        "duplicate_body_entries": duplicate_entries,
        "duplicate_body_chars": duplicate_chars,
        "duplicate_detected": duplicate_detected,
    }


def _normalise_hit(raw: object) -> dict[str, object]:
    if not isinstance(raw, Mapping):
        return {"title": str(raw)} if raw is not None else {}
    normalised: dict[str, object] = {}
    for key in (
        "uri",
        "native_id",
        "display_path",
        "path",
        "source_kind",
        "title",
        "session_id",
        "body",
        "snippet",
        "excerpt",
        "content",
        "text",
        "match_strength",
    ):
        value = raw.get(key)
        if isinstance(value, str) and value:
            normalised[key] = value
    if "display_path" not in normalised and isinstance(normalised.get("path"), str):
        normalised["display_path"] = normalised["path"]
    return normalised


def _strength_counts(
    hits: Sequence[Mapping[str, object]], explicit_counts: Mapping[str, object] | None = None
) -> tuple[int | None, int | None, int | None]:
    present = [
        str(hit.get("match_strength")).lower()
        for hit in hits
        if isinstance(hit.get("match_strength"), str)
    ]
    if not present and explicit_counts:
        values: list[int | None] = []
        for key in ("weak_count", "moderate_count", "strong_count"):
            value = explicit_counts.get(key)
            values.append(
                int(value)
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0
                else None
            )
        if any(value is not None for value in values):
            return values[0], values[1], values[2]
        return None, None, None
    if not present:
        return None, None, None
    counter = Counter(present)
    return (
        counter.get("weak", 0),
        counter.get("moderate", 0),
        counter.get("strong", 0),
    )


def parse_dossier(text: str) -> dict[str, object]:
    """Parse a legacy context dossier string into result-shape fields."""

    hits: list[dict[str, object]] = []
    for match in _DOSSIER_BULLET_RE.finditer(text or ""):
        rest = match.group("rest")
        if "Path:" not in rest:
            continue
        path_match = _DOSSIER_PATH_RE.search(rest)
        if not path_match:
            continue
        title = match.group("title").strip()
        if title.startswith("Session "):
            continue
        path = path_match.group("path").strip()
        excerpt_match = _DOSSIER_EXCERPT_RE.search(rest)
        excerpt = excerpt_match.group("excerpt").strip() if excerpt_match else ""
        hit: dict[str, object] = {
            "title": title,
            "display_path": path,
            "path": path,
            "snippet": excerpt,
            "excerpt": excerpt,
        }
        strength_match = _DOSSIER_STRENGTH_RE.search(rest)
        if strength_match:
            hit["match_strength"] = strength_match.group("strength").lower()
        source_match = re.search(r"\(([^()]*)\)\s*`Path:", rest)
        if source_match:
            hit["source"] = source_match.group(1).strip()
        hits.append(hit)
    declared = _DOSSIER_DECLARED_HITS_RE.search(text or "")
    declared_hits = int(declared.group(1)) if declared else None
    weak, moderate, strong = _strength_counts(hits)
    identities = {_hit_identity(hit) for hit in hits if _hit_identity(hit)}
    return {
        "hits": hits,
        "returned_hits": len(hits),
        "declared_hits": declared_hits,
        "unique_documents": len(identities),
        "omitted_count": extract_omitted_count(text or ""),
        "weak_count": weak,
        "moderate_count": moderate,
        "strong_count": strong,
        "dossier_chars": len(text or ""),
        "duplicate_payload": detect_duplicate_payload({"hits": hits}),
    }


def parse_structured_payload(payload: object) -> dict[str, object]:
    """Parse a structured search envelope into result-shape fields."""

    hits_raw, results_raw, data = _normalise_payload_lists(payload)
    primary_raw = hits_raw if hits_raw else results_raw
    hits = [_normalise_hit(item) for item in primary_raw if isinstance(item, Mapping)]
    data_mapping = data if isinstance(data, Mapping) else {}
    explicit_counts = {
        key: data_mapping.get(key)
        for key in ("weak_count", "moderate_count", "strong_count")
        if key in data_mapping
    }
    weak, moderate, strong = _strength_counts(hits, explicit_counts)
    identities = {_hit_identity(hit) for hit in hits if _hit_identity(hit)}
    dossier = data_mapping.get("dossier")
    dossier_text = dossier if isinstance(dossier, str) else ""
    omitted = extract_omitted_count(payload)
    if omitted is None and dossier_text:
        omitted = extract_omitted_count(dossier_text)
    return {
        "hits": hits,
        "returned_hits": len(hits),
        "declared_hits": None,
        "unique_documents": len(identities),
        "omitted_count": omitted,
        "weak_count": weak,
        "moderate_count": moderate,
        "strong_count": strong,
        "dossier_chars": len(dossier_text),
        "duplicate_payload": detect_duplicate_payload(payload),
    }


def parse_client_text(text: str) -> dict[str, object]:
    """Parse a client-visible search response as JSON or a dossier string."""

    if not isinstance(text, str):
        text = str(text)
    stripped = text.strip()
    if not stripped:
        return {"kind": "empty", "payload": None, "shape": parse_dossier("")}
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            payload = json.loads(stripped)
        except ValueError:
            payload = None
        if payload is not None:
            shape = parse_structured_payload(payload)
            return {"kind": "structured", "payload": payload, "shape": shape}
    return {"kind": "dossier", "payload": None, "shape": parse_dossier(text)}


def measure_result_shape(text: str) -> dict[str, object]:
    """Return client-visible size and result-shape fields for one response."""

    if not isinstance(text, str):
        text = str(text)
    parsed = parse_client_text(text)
    shape = parsed["shape"]
    chars = len(text)
    payload = parsed.get("payload")
    ok = True
    error_code = None
    if isinstance(payload, Mapping) and payload.get("ok") is False:
        ok = False
        error = payload.get("error")
        if isinstance(error, Mapping) and isinstance(error.get("code"), str):
            error_code = str(error["code"])
        else:
            error_code = "ERROR"
    if text.strip().startswith(ERROR_PREFIX):
        ok = False
        parts = text.strip().split(":", 2)
        error_code = parts[1].strip() if len(parts) >= 2 else "ERROR"
    return {
        "payload_kind": parsed["kind"],
        "parse_ok": bool(ok),
        "error_code": error_code,
        "chars": chars,
        "bytes": len(text.encode("utf-8")),
        "est_tokens": estimate_tokens_from_chars(chars),
        "returned_hits": int(shape.get("returned_hits") or 0),
        "declared_hits": shape.get("declared_hits"),
        "unique_documents": int(shape.get("unique_documents") or 0),
        "omitted_count": shape.get("omitted_count"),
        "weak_count": shape.get("weak_count"),
        "moderate_count": shape.get("moderate_count"),
        "strong_count": shape.get("strong_count"),
        "dossier_chars": shape.get("dossier_chars"),
        "duplicate_payload": shape.get("duplicate_payload"),
        "hits": shape.get("hits") or [],
    }


# ---------------------------------------------------------------------------
# Golden expected-document retention
# ---------------------------------------------------------------------------


def _normalise_path(value: str) -> str:
    normalised = value.replace("\\", "/").strip()
    while normalised.startswith("./"):
        normalised = normalised[2:]
    return normalised.lstrip("/")


def _path_matches(expected: str, hit: Mapping[str, object]) -> bool:
    expected_norm = _normalise_path(expected)
    if not expected_norm:
        return False
    for key in ("display_path", "path", "native_id", "uri"):
        raw = hit.get(key)
        if not isinstance(raw, str) or not raw:
            continue
        candidate = _normalise_path(raw)
        if candidate == expected_norm:
            return True
        if candidate.endswith("/" + expected_norm):
            return True
        if candidate and expected_norm.endswith("/" + candidate):
            return True
    return False


def _hit_matches(family: str, value: str, hit: Mapping[str, object]) -> bool:
    if family in {"uris", "turn_uris"}:
        return str(hit.get("uri", "")) == value
    if family == "native_ids":
        if str(hit.get("native_id", "")) == value:
            return True
        return _path_matches(value, hit)
    if family == "paths":
        return _path_matches(value, hit)
    if family == "source_kinds":
        return str(hit.get("source_kind", "")) == value
    if family == "session_ids":
        return str(hit.get("session_id", "")) == value
    if family == "markers":
        needle = value.lower()
        for key in (
            "title",
            "snippet",
            "excerpt",
            "body",
            "prompt",
            "summary",
            "uri",
            "display_path",
            "native_id",
            "warnings",
        ):
            text = hit.get(key)
            if isinstance(text, Sequence) and not isinstance(text, (str, bytes)):
                texts = [str(item) for item in text]
            elif isinstance(text, str):
                texts = [text]
            else:
                texts = []
            if any(needle in item.lower() for item in texts):
                return True
        return False
    return False


def expected_criteria(query: Mapping[str, object]) -> list[tuple[str, str]]:
    expected = query.get("expected")
    if not isinstance(expected, Mapping):
        return []
    criteria: list[tuple[str, str]] = []
    for key in (
        "uris",
        "native_ids",
        "paths",
        "source_kinds",
        "session_ids",
        "turn_uris",
        "markers",
    ):
        values = expected.get(key)
        if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
            for value in values:
                if isinstance(value, str) and value.strip():
                    criteria.append((key, value))
    return criteria


def evaluate_golden_retention(
    query: Mapping[str, object], hits: Sequence[Mapping[str, object]]
) -> dict[str, object]:
    """Evaluate whether a query's expected criteria survive in returned hits."""

    category = str(query.get("category") or "")
    if category == "negative" or not expected_criteria(query):
        return {
            "expected_criteria_total": 0,
            "expected_criteria_matched": 0,
            "expected_retention": None,
            "expected_retained": None,
            "missing_expected": [],
            "negative_false_positive": bool(hits) if category == "negative" else None,
        }
    criteria = expected_criteria(query)
    matched = 0
    missing: list[str] = []
    for family, value in criteria:
        if any(_hit_matches(family, value, hit) for hit in hits):
            matched += 1
        else:
            missing.append(f"{family}:{value}")
    total = len(criteria)
    return {
        "expected_criteria_total": total,
        "expected_criteria_matched": matched,
        "expected_retention": round(matched / total, 6) if total else None,
        "expected_retained": matched == total,
        "missing_expected": missing,
        "negative_false_positive": None,
    }


def aggregate_records(records: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """Aggregate measurement records grouped by scope, surface and verbosity."""

    grouped: dict[tuple[str, str, int], list[Mapping[str, object]]] = {}
    for record in records:
        key = (
            str(record.get("scope")),
            str(record.get("surface")),
            int(record.get("verbosity_requested", DEFAULT_VERBOSITY)),
        )
        grouped.setdefault(key, []).append(record)

    aggregates: dict[str, object] = {}
    for (scope, surface, verbosity), group in sorted(grouped.items()):
        ok = [record for record in group if record.get("status") == "OK"]
        status_counts = Counter(str(record.get("status")) for record in group)

        def values(field: str) -> list[object]:
            return [record.get(field) for record in ok]

        omitted_values = [
            value for value in values("omitted_count") if isinstance(value, int)
        ]
        band_summary: dict[str, object] = {}
        for field in ("weak_count", "moderate_count", "strong_count"):
            present = [value for value in values(field) if isinstance(value, int)]
            band_summary[field] = {
                "present_queries": len(present),
                "total": sum(present),
                "mean_present": round(sum(present) / len(present), 3)
                if present
                else None,
                "max": max(present) if present else None,
            }

        positive = [record for record in ok if record.get("category") != "negative"]
        negative = [record for record in ok if record.get("category") == "negative"]
        retention_records = [
            record
            for record in positive
            if isinstance(record.get("expected_criteria_total"), int)
            and int(record.get("expected_criteria_total") or 0) > 0
        ]
        criteria_total = sum(
            int(record.get("expected_criteria_total") or 0)
            for record in retention_records
        )
        criteria_matched = sum(
            int(record.get("expected_criteria_matched") or 0)
            for record in retention_records
        )
        query_rates = [
            float(record.get("expected_retention"))
            for record in retention_records
            if isinstance(record.get("expected_retention"), (int, float))
        ]
        failed_queries = [
            str(record.get("query_id"))
            for record in retention_records
            if record.get("expected_retained") is False
        ]
        duplicate_queries = [
            str(record.get("query_id"))
            for record in ok
            if isinstance(record.get("duplicate_payload"), Mapping)
            and record["duplicate_payload"].get("duplicate_detected") is True
        ]
        duplicate_chars = sum(
            int(record["duplicate_payload"].get("duplicate_body_chars") or 0)
            for record in ok
            if isinstance(record.get("duplicate_payload"), Mapping)
        )

        aggregate = {
            "total_records": len(group),
            "executed_count": len(ok),
            "status_counts": dict(sorted(status_counts.items())),
            "chars": summarize_values(values("chars")),
            "bytes": summarize_values(values("bytes")),
            "est_tokens": summarize_values(values("est_tokens")),
            "returned_hits": summarize_values(values("returned_hits")),
            "unique_documents": summarize_values(values("unique_documents")),
            "latency_ms": summarize_values(values("latency_ms")),
            "omitted_count": {
                "present_queries": len(omitted_values),
                "total": sum(omitted_values),
                "mean_present": round(sum(omitted_values) / len(omitted_values), 3)
                if omitted_values
                else None,
                "max": max(omitted_values) if omitted_values else None,
            },
            "weak_count": band_summary["weak_count"],
            "moderate_count": band_summary["moderate_count"],
            "strong_count": band_summary["strong_count"],
            "duplicate_payload": {
                "queries_with_duplicate": len(duplicate_queries),
                "duplicate_query_ids": duplicate_queries,
                "duplicate_body_chars_total": duplicate_chars,
            },
            "retention": {
                "positive_queries_evaluated": len(retention_records),
                "criteria_total": criteria_total,
                "criteria_matched": criteria_matched,
                "retention_rate": round(criteria_matched / criteria_total, 6)
                if criteria_total
                else None,
                "mean_query_retention": round(sum(query_rates) / len(query_rates), 6)
                if query_rates
                else None,
                "full_retention_queries": sum(
                    1 for record in retention_records if record.get("expected_retained") is True
                ),
                "failed_query_ids": failed_queries,
                "negative_queries": len(negative),
                "negative_false_positives": sum(
                    1 for record in negative if record.get("negative_false_positive") is True
                ),
            },
        }
        aggregates.setdefault(scope, {}).setdefault(surface, {})[str(verbosity)] = aggregate
    return aggregates


def build_comparisons(aggregates: Mapping[str, object]) -> list[dict[str, object]]:
    """Build candidate-vs-incumbent mean-size ratios from aggregates."""

    incumbent = aggregates.get("incumbent")
    if not isinstance(incumbent, Mapping):
        return []
    incumbent_summary = None
    incumbent_surface = None
    incumbent_verbosity = None
    for surface, levels in incumbent.items():
        if not isinstance(levels, Mapping):
            continue
        for verbosity, aggregate in levels.items():
            if not isinstance(aggregate, Mapping):
                continue
            summary = aggregate.get("chars")
            if isinstance(summary, Mapping) and summary.get("count"):
                incumbent_summary = aggregate
                incumbent_surface = str(surface)
                incumbent_verbosity = str(verbosity)
                break
        if incumbent_summary is not None:
            break
    if incumbent_summary is None:
        return []
    base = incumbent_summary

    def mean_of(aggregate: object, field: str) -> float | None:
        if not isinstance(aggregate, Mapping):
            return None
        summary = aggregate.get(field)
        if isinstance(summary, Mapping) and isinstance(summary.get("mean"), (int, float)):
            return float(summary["mean"])
        return None

    base_chars = mean_of(base, "chars")
    base_tokens = mean_of(base, "est_tokens")
    base_hits = mean_of(base, "returned_hits")
    comparisons: list[dict[str, object]] = []
    for scope, surfaces in aggregates.items():
        if scope != "candidate" or not isinstance(surfaces, Mapping):
            continue
        for surface, levels in surfaces.items():
            if not isinstance(levels, Mapping):
                continue
            for verbosity, aggregate in levels.items():
                if not isinstance(aggregate, Mapping):
                    continue
                candidate_chars = mean_of(aggregate, "chars")
                candidate_tokens = mean_of(aggregate, "est_tokens")
                candidate_hits = mean_of(aggregate, "returned_hits")
                comparisons.append(
                    {
                        "candidate_surface": str(surface),
                        "candidate_verbosity": str(verbosity),
                        "against_scope": "incumbent",
                        "against_surface": incumbent_surface,
                        "against_verbosity": incumbent_verbosity,
                        "candidate_mean_chars": candidate_chars,
                        "incumbent_mean_chars": base_chars,
                        "mean_chars_ratio": round(candidate_chars / base_chars, 4)
                        if candidate_chars is not None and base_chars
                        else None,
                        "candidate_mean_est_tokens": candidate_tokens,
                        "incumbent_mean_est_tokens": base_tokens,
                        "mean_est_tokens_ratio": round(candidate_tokens / base_tokens, 4)
                        if candidate_tokens is not None and base_tokens
                        else None,
                        "candidate_mean_returned_hits": candidate_hits,
                        "incumbent_mean_returned_hits": base_hits,
                        "mean_returned_hits_ratio": round(candidate_hits / base_hits, 4)
                        if candidate_hits is not None and base_hits
                        else None,
                    }
                )
    return comparisons


def default_verbosity_retention(aggregates: Mapping[str, object]) -> dict[str, object]:
    """Extract retention summaries at the default verbosity level."""

    result: dict[str, object] = {"verbosity": DEFAULT_VERBOSITY, "scopes": {}}
    scopes = result["scopes"]
    assert isinstance(scopes, dict)
    for scope, surfaces in aggregates.items():
        if not isinstance(surfaces, Mapping):
            continue
        for surface, levels in surfaces.items():
            if not isinstance(levels, Mapping):
                continue
            aggregate = levels.get(str(DEFAULT_VERBOSITY))
            if not isinstance(aggregate, Mapping):
                continue
            retention = aggregate.get("retention")
            status_counts = aggregate.get("status_counts")
            scopes.setdefault(str(scope), {})[str(surface)] = {
                "retention": retention,
                "executed_count": aggregate.get("executed_count"),
                "status_counts": status_counts,
            }
    return result


def sanitize_url(url: str | None) -> str | None:
    """Remove credentials, query strings, and fragments from a URL for reports."""

    if not url:
        return None
    try:
        parts = urllib_parse.urlsplit(url)
    except ValueError:
        return "<redacted-url>"
    hostname = parts.hostname or ""
    port = f":{parts.port}" if parts.port else ""
    path = parts.path or ""
    if not parts.scheme or not hostname:
        return "<redacted-url>"
    return f"{parts.scheme}://{hostname}{port}{path}"


# ---------------------------------------------------------------------------
# MCP HTTP client (stdlib only)
# ---------------------------------------------------------------------------


class McpHttpClient:
    """Minimal MCP streamable-HTTP client used by the measurement harness."""

    def __init__(
        self,
        url: str,
        *,
        token: str | None = None,
        timeout: float = 60.0,
        name: str = "uc-efficiency-measurement",
    ) -> None:
        self.url = url
        self._token = token
        self.timeout = timeout
        self.name = name
        self.session_id: str | None = None
        self._next_id = 1

    def _headers(self, *, include_session: bool = True) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if include_session and self.session_id:
            headers["mcp-session-id"] = self.session_id
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _post(
        self, payload: Mapping[str, object], *, include_session: bool = True
    ) -> tuple[int, dict[str, str], str]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib_request.Request(
            self.url,
            data=body,
            headers=self._headers(include_session=include_session),
            method="POST",
        )
        try:
            with urllib_request.urlopen(request, timeout=self.timeout) as response:
                status = int(getattr(response, "status", response.getcode()))
                headers = {key.lower(): value for key, value in response.headers.items()}
                text = response.read().decode("utf-8", "replace")
                return status, headers, text
        except urllib_error.HTTPError as exc:
            headers = {
                key.lower(): value for key, value in (exc.headers or {}).items()
            }
            try:
                text = exc.read().decode("utf-8", "replace")
            except Exception:
                text = ""
            return int(exc.code), headers, text
        except urllib_error.URLError as exc:
            reason = exc.reason if isinstance(exc.reason, str) else type(exc.reason).__name__
            raise RuntimeError(f"request failed: {reason}") from None

    @staticmethod
    def _messages(text: str) -> list[dict[str, object]]:
        messages: list[dict[str, object]] = []
        stripped = text.strip()
        if not stripped:
            return messages
        if stripped.startswith("data:") or "\ndata:" in stripped:
            for line in stripped.splitlines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data:
                    continue
                try:
                    parsed = json.loads(data)
                except ValueError:
                    continue
                if isinstance(parsed, dict):
                    messages.append(parsed)
            return messages
        try:
            parsed = json.loads(stripped)
        except ValueError:
            return messages
        if isinstance(parsed, dict):
            messages.append(parsed)
        elif isinstance(parsed, list):
            messages.extend(item for item in parsed if isinstance(item, dict))
        return messages

    def _rpc(
        self,
        method: str,
        params: Mapping[str, object] | None = None,
        *,
        notification: bool = False,
        include_session: bool = True,
    ) -> dict[str, object]:
        message: dict[str, object] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = dict(params)
        message_id = None
        if not notification:
            message_id = self._next_id
            self._next_id += 1
            message["id"] = message_id
        status, headers, text = self._post(message, include_session=include_session)
        if not notification and "mcp-session-id" in headers:
            self.session_id = headers["mcp-session-id"]
        if status >= 400:
            raise RuntimeError(f"mcp http status {status}")
        for response in self._messages(text):
            if notification:
                continue
            if response.get("id") == message_id:
                error = response.get("error")
                if isinstance(error, Mapping):
                    code = error.get("code")
                    raise RuntimeError(f"mcp rpc error {code}")
                result = response.get("result")
                if isinstance(result, Mapping):
                    return dict(result)
                return {"result": result}
        if notification:
            return {}
        raise RuntimeError("mcp response did not include a matching result")

    def initialize(self) -> None:
        result = self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": self.name, "version": REPORT_SCHEMA_VERSION},
            },
            include_session=self.session_id is None,
        )
        del result
        self._rpc("notifications/initialized", notification=True)

    def list_tools(self) -> list[dict[str, object]]:
        result = self._rpc("tools/list", {})
        tools = result.get("tools")
        if not isinstance(tools, list):
            return []
        return [dict(tool) for tool in tools if isinstance(tool, Mapping)]

    def call_tool(
        self, name: str, arguments: Mapping[str, object]
    ) -> tuple[str, dict[str, object]]:
        result = self._rpc(
            "tools/call",
            {"name": name, "arguments": dict(arguments)},
        )
        text = mcp_result_text(result)
        return text, result


def mcp_result_text(result: Mapping[str, object]) -> str:
    content = result.get("content")
    texts: list[str] = []
    if isinstance(content, list):
        for item in content:
            if (
                isinstance(item, Mapping)
                and item.get("type") == "text"
                and isinstance(item.get("text"), str)
            ):
                texts.append(str(item["text"]))
    if texts:
        return "".join(texts)
    structured = result.get("structuredContent")
    if structured is not None:
        return json.dumps(structured, ensure_ascii=False)
    return json.dumps(dict(result), ensure_ascii=False)


# ---------------------------------------------------------------------------
# Direct core client
# ---------------------------------------------------------------------------


class DirectCoreClient:
    """Call core MCP tool implementations in process for endpoint-less runs."""

    def __init__(self, config_path: str, *, backend_registry: str = "builtin:sqlite") -> None:
        from unified_context_core.api import ContextService
        from unified_context_core.mcp import tools as tool_impl

        self._tool_impl = tool_impl
        self._service = ContextService.from_config(
            config_path, registry_spec=backend_registry
        )
        self._backend_registry = backend_registry
        self._surface_meta: dict[str, dict[str, object]] = {
            "search_context": {
                "available": True,
                "callable": tool_impl.legacy_search_context,
                "tool_name": "search_context",
            },
            "context_search_v1": {
                "available": True,
                "callable": tool_impl.context_search_v1,
                "tool_name": "context_search_v1",
            },
            "search_homelab_kb": {
                "available": False,
                "reason": "DIRECT_MODE_USE_MCP_FOR_COMPATIBILITY_ALIAS",
            },
        }

    @property
    def transport(self) -> dict[str, object]:
        return {
            "kind": "direct-core",
            "backend_registry": self._backend_registry,
        }

    def surfaces(self) -> dict[str, dict[str, object]]:
        result: dict[str, dict[str, object]] = {}
        for name, meta in self._surface_meta.items():
            entry = dict(meta)
            callable_fn = entry.get("callable")
            entry["available"] = bool(entry.get("available"))
            entry["verbosity_supported"] = bool(
                callable_fn and callable_accepts_verbosity(callable_fn)
            )
            entry.pop("callable", None)
            result[name] = entry
        return result

    def call(
        self, surface: str, arguments: Mapping[str, object]
    ) -> str:
        meta = self._surface_meta.get(surface)
        if not meta or not meta.get("available"):
            raise RuntimeError("surface is unavailable")
        function = meta["callable"]
        kwargs = dict(arguments)
        if not callable_accepts_verbosity(function):
            kwargs.pop("verbosity", None)
        result = function(
            self._service,
            query=kwargs.get("query"),
            limit=kwargs.get("limit"),
            **({"verbosity": kwargs["verbosity"]} if "verbosity" in kwargs else {}),
        )
        if isinstance(result, str):
            return result
        return json.dumps(result, ensure_ascii=False)

    def close(self) -> None:
        close = getattr(self._tool_impl, "close_reader", None)
        if callable(close):
            try:
                close(self._service)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Token / environment helpers (values never printed)
# ---------------------------------------------------------------------------


def load_env_file(path: str | Path) -> int:
    """Load KEY=VALUE lines into the environment without logging values."""

    loaded = 0
    target = Path(path)
    for raw_line in target.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        os.environ.setdefault(key, value)
        loaded += 1
    return loaded


def resolve_secret_from_env_name(env_name: str | None) -> str | None:
    if not env_name:
        return None
    value = os.environ.get(env_name)
    return value if isinstance(value, str) and value else None


def resolve_token_from_file(
    path: str | Path, *, client_id: str | None = None
) -> str:
    """Read an MCP bearer token from an operator-owned JSON token file."""

    raw = Path(path).read_text(encoding="utf-8")
    try:
        payload = json.loads(raw)
    except ValueError:
        token = raw.strip()
        if token:
            return token
        raise RuntimeError("token file is empty") from None
    if isinstance(payload, Mapping):
        tokens = payload.get("tokens")
        if isinstance(tokens, list):
            entries = [entry for entry in tokens if isinstance(entry, Mapping)]
            if client_id:
                for entry in entries:
                    if str(entry.get("client_id")) == client_id and isinstance(
                        entry.get("token"), str
                    ):
                        return str(entry["token"])
                raise RuntimeError("requested client_id was not found in token file")
            if len(entries) == 1 and isinstance(entries[0].get("token"), str):
                return str(entries[0]["token"])
            raise RuntimeError(
                "token file has multiple clients; pass a client-id option"
            )
        token = payload.get("token")
        if isinstance(token, str) and token:
            return token
    raise RuntimeError("token file has no usable token")


def resolve_token(
    *,
    token_file: str | None,
    token_env: str | None,
    client_id: str | None,
    label: str,
) -> str | None:
    if token_file:
        try:
            return resolve_token_from_file(token_file, client_id=client_id)
        except OSError as exc:
            raise RuntimeError(f"{label} token file could not be read") from exc
    if token_env:
        return resolve_secret_from_env_name(token_env)
    return None


# ---------------------------------------------------------------------------
# Measurement execution
# ---------------------------------------------------------------------------


def _load_comparable_queries(
    golden_path: str, *, allow_partial: bool = False
) -> tuple[dict[str, object], list[dict[str, object]]]:
    path = Path(golden_path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise RuntimeError("golden file was not found") from None
    except (OSError, ValueError):
        raise RuntimeError("golden file could not be read") from None
    if not isinstance(payload, Mapping):
        raise RuntimeError("golden document must be a JSON object")
    raw_queries = payload.get("queries")
    if not isinstance(raw_queries, list):
        raise RuntimeError("golden queries must be a list")
    queries = [
        dict(query)
        for query in raw_queries
        if isinstance(query, Mapping) and query.get("split") == "comparable"
    ]
    if not allow_partial and len(queries) != COMPARABLE_COUNT:
        raise RuntimeError(
            f"golden file must contain exactly {COMPARABLE_COUNT} comparable queries "
            f"(found {len(queries)})"
        )
    if not queries:
        raise RuntimeError("golden file contains no comparable queries")
    for query in queries:
        if not isinstance(query.get("id"), str) or not query["id"]:
            raise RuntimeError("comparable query is missing id")
        if not isinstance(query.get("query_text"), str) or not query["query_text"].strip():
            raise RuntimeError("comparable query is missing query_text")
    metadata = {
        "golden_id": payload.get("golden_id"),
        "status": payload.get("status"),
        "schema_version": payload.get("schema_version"),
        "comparable_queries": len(queries),
        "golden_file": path.name,
    }
    return metadata, queries


def _measure_one_call(
    *,
    scope: str,
    surface: str,
    query: Mapping[str, object],
    limit: int,
    invocation: Mapping[str, object],
    call: Callable[[Mapping[str, object]], str],
) -> dict[str, object]:
    base: dict[str, object] = {
        "query_id": str(query.get("id")),
        "category": str(query.get("category") or ""),
        "query_chars": len(str(query.get("query_text") or "")),
        "limit_requested": limit,
        "scope": scope,
        "surface": surface,
        "verbosity_requested": invocation.get("requested"),
        "verbosity_supported": invocation.get("supported"),
        "verbosity_effective": invocation.get("effective"),
        "verbosity_mode": invocation.get("mode"),
    }
    if not invocation.get("should_call"):
        base.update(
            {
                "status": str(invocation.get("status")),
                "latency_ms": None,
                "chars": None,
                "bytes": None,
                "est_tokens": None,
                "returned_hits": None,
                "unique_documents": None,
                "omitted_count": None,
                "weak_count": None,
                "moderate_count": None,
                "strong_count": None,
                "duplicate_payload": None,
                "payload_kind": None,
                "error_code": None,
            }
        )
        retention = evaluate_golden_retention(query, [])
        base.update(
            {
                "expected_criteria_total": retention["expected_criteria_total"],
                "expected_criteria_matched": 0,
                "expected_retention": None,
                "expected_retained": None,
                "missing_expected": retention["missing_expected"],
                "negative_false_positive": None,
            }
        )
        return base

    arguments = build_tool_arguments(
        surface, str(query["query_text"]), limit, invocation
    )
    start = time.perf_counter()
    try:
        text = call(arguments)
    except Exception as exc:
        latency_ms = round((time.perf_counter() - start) * 1000.0, 3)
        base.update(
            {
                "status": "ERROR",
                "latency_ms": latency_ms,
                "chars": None,
                "bytes": None,
                "est_tokens": None,
                "returned_hits": None,
                "unique_documents": None,
                "omitted_count": None,
                "weak_count": None,
                "moderate_count": None,
                "strong_count": None,
                "duplicate_payload": None,
                "payload_kind": None,
                "error_code": "TRANSPORT_ERROR",
                "error_detail": type(exc).__name__,
            }
        )
        retention = evaluate_golden_retention(query, [])
        base.update(
            {
                "expected_criteria_total": retention["expected_criteria_total"],
                "expected_criteria_matched": 0,
                "expected_retention": None,
                "expected_retained": None,
                "missing_expected": retention["missing_expected"],
                "negative_false_positive": None,
            }
        )
        return base
    latency_ms = round((time.perf_counter() - start) * 1000.0, 3)
    measured = measure_result_shape(text)
    hits = measured.get("hits") or []
    retention = evaluate_golden_retention(query, hits)
    status = "OK" if measured.get("parse_ok") else "ERROR"
    base.update(
        {
            "status": status,
            "latency_ms": latency_ms,
            "chars": measured["chars"],
            "bytes": measured["bytes"],
            "est_tokens": measured["est_tokens"],
            "returned_hits": measured["returned_hits"],
            "declared_hits": measured.get("declared_hits"),
            "unique_documents": measured["unique_documents"],
            "omitted_count": measured["omitted_count"],
            "weak_count": measured["weak_count"],
            "moderate_count": measured["moderate_count"],
            "strong_count": measured["strong_count"],
            "dossier_chars": measured.get("dossier_chars"),
            "duplicate_payload": measured["duplicate_payload"],
            "payload_kind": measured["payload_kind"],
            "error_code": measured.get("error_code"),
        }
    )
    base.update(
        {
            "expected_criteria_total": retention["expected_criteria_total"],
            "expected_criteria_matched": retention["expected_criteria_matched"],
            "expected_retention": retention["expected_retention"],
            "expected_retained": retention["expected_retained"],
            "missing_expected": retention["missing_expected"],
            "negative_false_positive": retention["negative_false_positive"],
        }
    )
    return base


def _surface_plan(
    scope: str,
    surfaces: Mapping[str, Mapping[str, object]],
    *,
    requested_surfaces: Sequence[str],
    verbosity_levels: Sequence[int],
    strict_verbosity: bool,
    is_incumbent: bool = False,
) -> dict[str, object]:
    """Build per-surface verbosity plans and report unsupported combinations."""

    plan: dict[str, object] = {}
    unsupported: dict[str, list[int]] = {}
    for surface in requested_surfaces:
        meta = surfaces.get(surface)
        entry: dict[str, object] = {
            "available": bool(meta and meta.get("available")),
            "verbosity_supported": bool(meta and meta.get("verbosity_supported")),
            "levels": {},
        }
        if meta and meta.get("reason"):
            entry["reason"] = meta.get("reason")
        if not entry["available"]:
            entry["levels"] = {
                str(level): "UNAVAILABLE_SURFACE" for level in verbosity_levels
            }
            plan[surface] = entry
            continue
        levels: dict[str, object] = {}
        for level in verbosity_levels:
            invocation = resolve_verbosity_invocation(
                level, supported=bool(entry["verbosity_supported"])
            )
            levels[str(level)] = invocation
            if (
                not invocation["should_call"]
                and not is_incumbent
                and strict_verbosity
            ):
                unsupported.setdefault(surface, []).append(level)
        entry["levels"] = levels
        plan[surface] = entry
    return {
        "scope": scope,
        "strict_verbosity": strict_verbosity,
        "surfaces": plan,
        "unsupported": unsupported,
    }


def _write_report(report: Mapping[str, object], output: str | None) -> None:
    text = json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if output:
        target = Path(output)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        summary = {
            "report": str(target),
            "measurement_status": report.get("measurement_status"),
            "verbosity_supported": report.get("verbosity_supported"),
            "queries": (report.get("golden") or {}).get("comparable_queries")
            if isinstance(report.get("golden"), Mapping)
            else None,
            "record_count": len(report.get("measures") or []),
        }
        print(json.dumps(summary, sort_keys=True))
        return
    sys.stdout.write(text)


def run_measurement(args: argparse.Namespace) -> tuple[dict[str, object], int]:
    levels = parse_verbosity_levels(args.verbosity)
    if args.limit is not None and args.limit < 1:
        raise ValueError("--limit must be a positive integer")
    golden_meta, queries = _load_comparable_queries(
        args.golden, allow_partial=bool(args.allow_partial_golden)
    )
    requested_surfaces = [
        surface.strip()
        for surface in str(args.surfaces).split(",")
        if surface.strip()
    ]
    if not requested_surfaces:
        raise ValueError("--surfaces must name at least one surface")
    for surface in requested_surfaces:
        if surface not in CANDIDATE_SURFACES:
            raise ValueError(f"unknown candidate surface: {surface}")

    candidate_kind: str
    candidate_client: McpHttpClient | DirectCoreClient
    candidate_surfaces: dict[str, dict[str, object]]
    if args.candidate_url:
        if args.candidate_config:
            raise ValueError("choose --candidate-url or --candidate-config, not both")
        token = resolve_token(
            token_file=args.candidate_token_file,
            token_env=args.candidate_token_env,
            client_id=args.candidate_client_id,
            label="candidate",
        )
        candidate_client = McpHttpClient(
            args.candidate_url, token=token, timeout=float(args.timeout)
        )
        candidate_client.initialize()
        tools = candidate_client.list_tools()
        schemas = {
            str(tool.get("name")): tool.get("inputSchema")
            for tool in tools
            if isinstance(tool.get("name"), str)
        }
        candidate_surfaces = {}
        for surface in CANDIDATE_SURFACES:
            if surface not in schemas:
                candidate_surfaces[surface] = {
                    "available": False,
                    "reason": "SURFACE_NOT_ADVERTISED",
                    "verbosity_supported": False,
                }
            else:
                candidate_surfaces[surface] = {
                    "available": True,
                    "verbosity_supported": schema_supports_verbosity(
                        schemas.get(surface)
                    ),
                }
        candidate_kind = "mcp-http"
    elif args.candidate_config:
        if args.candidate_env_file:
            load_env_file(args.candidate_env_file)
        if args.candidate_dsn:
            dsn_env = args.candidate_dsn_env or "UNIFIED_CONTEXT_POSTGRES_DSN"
            os.environ[dsn_env] = args.candidate_dsn
        elif args.candidate_dsn_env and not os.environ.get(args.candidate_dsn_env):
            raise RuntimeError(
                f"DSN environment variable {args.candidate_dsn_env} is not set"
            )
        candidate_client = DirectCoreClient(
            args.candidate_config,
            backend_registry=args.backend_registry,
        )
        candidate_surfaces = candidate_client.surfaces()
        candidate_kind = "direct-core"
    else:
        raise ValueError("--candidate-url or --candidate-config is required")

    incumbent_client: McpHttpClient | None = None
    incumbent_surfaces: dict[str, dict[str, object]] = {}
    if args.incumbent_url:
        incumbent_token = resolve_token(
            token_file=args.incumbent_token_file,
            token_env=args.incumbent_token_env,
            client_id=args.incumbent_client_id,
            label="incumbent",
        )
        incumbent_client = McpHttpClient(
            args.incumbent_url, token=incumbent_token, timeout=float(args.timeout)
        )
        incumbent_client.initialize()
        incumbent_tools = incumbent_client.list_tools()
        incumbent_schemas = {
            str(tool.get("name")): tool.get("inputSchema")
            for tool in incumbent_tools
            if isinstance(tool.get("name"), str)
        }
        incumbent_tool = args.incumbent_tool
        if incumbent_tool not in incumbent_schemas:
            raise RuntimeError(
                f"incumbent tool {incumbent_tool} is not advertised by the endpoint"
            )
        incumbent_surfaces = {
            incumbent_tool: {
                "available": True,
                "verbosity_supported": schema_supports_verbosity(
                    incumbent_schemas.get(incumbent_tool)
                ),
            }
        }

    if not any(
        bool(candidate_surfaces.get(surface, {}).get("available"))
        for surface in requested_surfaces
    ):
        raise RuntimeError(
            "none of the requested candidate surfaces are available on the candidate"
        )

    strict_verbosity = not bool(args.allow_unsupported_verbosity)
    candidate_plan = _surface_plan(
        "candidate",
        candidate_surfaces,
        requested_surfaces=requested_surfaces,
        verbosity_levels=levels,
        strict_verbosity=strict_verbosity,
    )
    if candidate_plan["unsupported"] and strict_verbosity:
        surfaces_text = ", ".join(sorted(candidate_plan["unsupported"]))
        raise VerbosityUnsupportedError(
            "verbosity argument is not advertised by candidate surface(s): "
            f"{surfaces_text}; requested levels {list(levels)}. "
            "WP-1 adds the verbosity argument to the core/MCP search surfaces. "
            "Integrate WP-1 (and WP-2 caching) before running this harness, or "
            "re-run with --allow-unsupported-verbosity for an explicit "
            "verbosity_supported=false fallback report."
        )

    incumbent_plan = _surface_plan(
        "incumbent",
        incumbent_surfaces,
        requested_surfaces=[args.incumbent_tool] if incumbent_client else [],
        verbosity_levels=(DEFAULT_VERBOSITY,),
        strict_verbosity=False,
        is_incumbent=True,
    )

    measures: list[dict[str, object]] = []
    try:
        for query in queries:
            if args.limit is not None:
                query_limit = int(args.limit)
            else:
                query_limit = int(query.get("limit", 10) or 10)
            for surface in requested_surfaces:
                surface_plan = candidate_plan["surfaces"].get(surface)  # type: ignore[union-attr]
                if not isinstance(surface_plan, Mapping):
                    continue
                if not surface_plan.get("available"):
                    for level in levels:
                        measures.append(
                            {
                                "query_id": str(query["id"]),
                                "category": str(query.get("category") or ""),
                                "query_chars": len(str(query["query_text"])),
                                "limit_requested": query_limit,
                                "scope": "candidate",
                                "surface": surface,
                                "verbosity_requested": level,
                                "verbosity_supported": False,
                                "verbosity_effective": None,
                                "verbosity_mode": "unavailable",
                                "status": "UNAVAILABLE_SURFACE",
                                "latency_ms": None,
                                "chars": None,
                                "bytes": None,
                                "est_tokens": None,
                                "returned_hits": None,
                                "unique_documents": None,
                                "omitted_count": None,
                                "weak_count": None,
                                "moderate_count": None,
                                "strong_count": None,
                                "duplicate_payload": None,
                                "payload_kind": None,
                                "error_code": str(surface_plan.get("reason") or "SURFACE_NOT_ADVERTISED"),
                                "expected_criteria_total": len(
                                    expected_criteria(query)
                                ),
                                "expected_criteria_matched": 0,
                                "expected_retention": None,
                                "expected_retained": None,
                                "missing_expected": [],
                                "negative_false_positive": None,
                            }
                        )
                    continue
                for level in levels:
                    invocation = surface_plan["levels"].get(str(level))  # type: ignore[index]
                    if not isinstance(invocation, Mapping):
                        continue
                    callable_fn: Callable[[Mapping[str, object]], str]
                    if isinstance(candidate_client, DirectCoreClient):
                        callable_fn = lambda arguments, _surface=surface, _client=candidate_client: _client.call(  # noqa: E731
                            _surface, arguments
                        )
                    else:
                        callable_fn = lambda arguments, _surface=surface, _client=candidate_client: _client.call_tool(  # noqa: E731
                            _surface, arguments
                        )[0]
                    measures.append(
                        _measure_one_call(
                            scope="candidate",
                            surface=surface,
                            query=query,
                            limit=query_limit,
                            invocation=invocation,
                            call=callable_fn,
                        )
                    )
            if incumbent_client is not None:
                incumbent_plan_surface = incumbent_plan["surfaces"].get(  # type: ignore[union-attr]
                    args.incumbent_tool
                )
                if isinstance(incumbent_plan_surface, Mapping):
                    invocation = incumbent_plan_surface["levels"].get(  # type: ignore[index]
                        str(DEFAULT_VERBOSITY)
                    )
                    if isinstance(invocation, Mapping):
                        measures.append(
                            _measure_one_call(
                                scope="incumbent",
                                surface=args.incumbent_tool,
                                query=query,
                                limit=query_limit,
                                invocation=invocation,
                                call=lambda arguments: incumbent_client.call_tool(  # type: ignore[union-attr]
                                    args.incumbent_tool, arguments
                                )[0],
                            )
                        )
    finally:
        if isinstance(candidate_client, DirectCoreClient):
            candidate_client.close()

    aggregates = aggregate_records(measures)
    status_counts = Counter(str(record.get("status")) for record in measures)
    unsupported_surfaces = dict(candidate_plan.get("unsupported") or {})
    verbosity_any_supported = any(
        bool(meta.get("verbosity_supported"))
        for surface in requested_surfaces
        for meta in [candidate_surfaces.get(surface)]
        if isinstance(meta, Mapping) and meta.get("available")
    )
    verbosity_all_supported = all(
        bool(candidate_surfaces.get(surface, {}).get("verbosity_supported"))
        for surface in requested_surfaces
        if candidate_surfaces.get(surface, {}).get("available")
    ) and bool(
        [surface for surface in requested_surfaces if candidate_surfaces.get(surface, {}).get("available")]
    )
    any_error = any(status == "ERROR" for status in status_counts)
    any_partial = any(
        status in {"SKIPPED_VERBOSITY_UNSUPPORTED", "UNAVAILABLE_SURFACE"}
        for status in status_counts
    )
    if any_error:
        measurement_status = "ERROR"
    elif unsupported_surfaces or not verbosity_all_supported:
        measurement_status = "PARTIAL_VERBOSITY_UNSUPPORTED"
    elif any_partial:
        measurement_status = "PARTIAL_SURFACE_UNAVAILABLE"
    else:
        measurement_status = "COMPLETE"

    report: dict[str, object] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "harness": HARNESS_ID,
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "golden": golden_meta,
        "limits": {
            "limit_override": args.limit,
            "limit_mode": "override" if args.limit is not None else "golden_query_limit",
            "limit_default": 10,
            "verbosity_levels": list(levels),
            "verbosity_default": DEFAULT_VERBOSITY,
            "verbosity_range": [MIN_VERBOSITY, MAX_VERBOSITY],
        },
        "candidate": {
            "transport": (
                candidate_client.transport
                if isinstance(candidate_client, DirectCoreClient)
                else {"kind": "mcp-http", "endpoint": sanitize_url(args.candidate_url)}
            ),
            "surfaces": {
                surface: {
                    "available": bool(candidate_surfaces.get(surface, {}).get("available")),
                    "verbosity_supported": bool(
                        candidate_surfaces.get(surface, {}).get("verbosity_supported")
                    ),
                    **(
                        {"reason": candidate_surfaces[surface]["reason"]}
                        if "reason" in candidate_surfaces.get(surface, {})
                        else {}
                    ),
                    "levels": (
                        candidate_plan["surfaces"].get(surface, {}).get("levels", {})  # type: ignore[union-attr]
                    ),
                }
                for surface in requested_surfaces
            },
        },
        "incumbent": (
            {
                "endpoint": sanitize_url(args.incumbent_url),
                "surface": args.incumbent_tool,
                "surfaces": {
                    args.incumbent_tool: {
                        "available": True,
                        "verbosity_supported": bool(
                            incumbent_surfaces.get(args.incumbent_tool, {}).get(
                                "verbosity_supported"
                            )
                        ),
                    }
                },
            }
            if incumbent_client is not None
            else None
        ),
        "verbosity": {
            "requested_levels": list(levels),
            "any_candidate_surface_support": verbosity_any_supported,
            "all_candidate_surfaces_support": verbosity_all_supported,
            "strict_mode": strict_verbosity,
            "fallback_report": bool(
                args.allow_unsupported_verbosity and not verbosity_all_supported
            ),
            "integration_note": (
                "WP-1 adds the planned verbosity parameter (default 2, range 0..5) "
                "to core search and MCP tools. WP-2 adds caching below the candidate "
                "pool key. This harness detects verbosity per surface from the MCP "
                "inputSchema or the direct callable signature; it does not implement "
                "either work package."
                if not verbosity_all_supported
                else None
            ),
        },
        "measurement_status": measurement_status,
        "verbosity_supported": verbosity_all_supported,
        "status_counts": dict(sorted(status_counts.items())),
        "measures": measures,
        "aggregates": aggregates,
        "comparisons": build_comparisons(aggregates),
        "default_verbosity_retention": default_verbosity_retention(aggregates),
        "notes": [
            "Characters and estimated tokens are measured on the client-visible "
            "tool result text; estimated tokens use chars/4 rounded to the nearest integer.",
            "Per-query records omit query text and returned document bodies.",
            "Default-verbosity retention is measured against the golden file's expected criteria.",
        ],
    }
    exit_code = 0 if measurement_status == "COMPLETE" else 1
    return report, exit_code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Measure client-visible retrieval efficiency and result shape over "
            "the 50 comparable golden queries."
        )
    )
    parser.add_argument(
        "--golden",
        default=DEFAULT_GOLDEN,
        help="golden JSON file (default: repo example golden set)",
    )
    parser.add_argument(
        "--allow-partial-golden",
        action="store_true",
        help="allow a golden file without exactly 50 comparable queries (mechanics only)",
    )
    parser.add_argument(
        "--surfaces",
        default=",".join(CANDIDATE_SURFACES),
        help="comma-separated candidate surfaces to measure",
    )
    parser.add_argument(
        "--verbosity",
        default=",".join(str(level) for level in DEFAULT_VERBOSITY_LEVELS),
        help="comma-separated verbosity levels to measure (default: 2,5)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="override the golden query limit passed to search surfaces (default: use golden limit, 10)",
    )
    parser.add_argument(
        "--candidate-url",
        help="candidate MCP streamable-HTTP endpoint",
    )
    parser.add_argument(
        "--candidate-config",
        help="core config JSON for direct in-process candidate measurement",
    )
    parser.add_argument(
        "--backend-registry",
        default="builtin:sqlite",
        help="core backend registry for direct mode (default: builtin:sqlite)",
    )
    parser.add_argument(
        "--candidate-token-file",
        help="operator-owned MCP token JSON file (never printed)",
    )
    parser.add_argument(
        "--candidate-token-env",
        default="UC_CANDIDATE_TOKEN",
        help="environment variable holding the candidate bearer token",
    )
    parser.add_argument(
        "--candidate-client-id",
        help="client_id entry to select from a multi-client token file",
    )
    parser.add_argument(
        "--candidate-env-file",
        help="KEY=VALUE environment file for direct mode (never printed)",
    )
    parser.add_argument(
        "--candidate-dsn-env",
        help="name of the environment variable holding the DSN (never printed)",
    )
    parser.add_argument(
        "--candidate-dsn",
        help="DSN value for direct mode (not printed; prefer env/file)",
    )
    parser.add_argument(
        "--incumbent-url",
        help="optional incumbent MCP streamable-HTTP endpoint",
    )
    parser.add_argument(
        "--incumbent-tool",
        default=DEFAULT_INCUMBENT_TOOL,
        help="incumbent tool to call (default: search_homelab_kb)",
    )
    parser.add_argument(
        "--incumbent-token-file",
        help="operator-owned incumbent MCP token JSON file (never printed)",
    )
    parser.add_argument(
        "--incumbent-token-env",
        default="UC_INCUMBENT_TOKEN",
        help="environment variable holding the incumbent bearer token",
    )
    parser.add_argument(
        "--incumbent-client-id",
        help="client_id entry to select from a multi-client incumbent token file",
    )
    parser.add_argument(
        "--allow-unsupported-verbosity",
        action="store_true",
        help=(
            "write an explicit verbosity_supported=false fallback report instead "
            "of failing when the verbosity argument is absent"
        ),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=60.0,
        help="per-request MCP timeout in seconds (default: 60)",
    )
    parser.add_argument(
        "--output",
        help="write the JSON report to this path (evidence dir, not repository)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        report, exit_code = run_measurement(args)
    except VerbosityUnsupportedError as exc:
        print(
            json.dumps(
                {
                    "status": "VERBOSITY_UNSUPPORTED",
                    "verbosity_supported": False,
                    "error": str(exc),
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 2
    except ValueError as exc:
        print(json.dumps({"status": "INVALID_ARGUMENT", "error": str(exc)}, sort_keys=True), file=sys.stderr)
        return 2
    except RuntimeError as exc:
        message = str(exc)
        print(json.dumps({"status": "ERROR", "error": message}, sort_keys=True), file=sys.stderr)
        return 2
    _write_report(report, args.output)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
