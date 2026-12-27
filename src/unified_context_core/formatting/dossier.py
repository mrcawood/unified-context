"""Core dossier formatter.

The adapter may re-export this formatter; ranking/formatting semantics live in
core.  Output structure is deterministic and token-bounded.
"""

from __future__ import annotations

import re
from typing import Mapping, Sequence

from ..policy.base import PresentationPolicy
from .presentation import (
    DEFAULT_VERBOSITY,
    PresentationSelection,
    select_results,
)

MAX_TOKENS = 1400
TRUNCATION_MARKER = "\n... [TRUNCATED_TO_TOKEN_BUDGET]"


def estimate_tokens(text: str) -> int:
    return len(re.findall(r"\w+|[^\w\s]", text, re.UNICODE))


def truncate_to_token_budget(
    text: str,
    max_tokens: int = MAX_TOKENS,
    *,
    marker: str = TRUNCATION_MARKER,
) -> str:
    if max_tokens <= 0:
        return ""
    matches = list(re.finditer(r"\w+|[^\w\s]", text, re.UNICODE))
    if len(matches) <= max_tokens:
        return text
    if estimate_tokens(marker) > max_tokens:
        return ""
    marker_tokens = estimate_tokens(marker)
    cutoff_index = max(1, max_tokens - marker_tokens)
    cutoff_pos = matches[cutoff_index - 1].end()
    truncated = text[:cutoff_pos] + marker
    if estimate_tokens(truncated) > max_tokens:
        return ""
    return truncated


_MISSING = object()


def _field(item: object, name: str, default: object = "") -> object:
    if isinstance(item, Mapping):
        return item.get(name, default)
    value = getattr(item, name, _MISSING)
    if value is not _MISSING:
        return value
    document = getattr(item, "document", _MISSING)
    if document is not _MISSING:
        return getattr(document, name, default)
    return default


def _format_age(created_at_str: str, ref_str: str | None = None) -> str:
    from datetime import datetime, timezone

    try:
        dt = datetime.fromisoformat(created_at_str.replace("Z", "+00:00"))
        if ref_str == "unknown":
            return "unknown"
        ref = (
            datetime.fromisoformat(ref_str.replace("Z", "+00:00"))
            if ref_str and ref_str != "live"
            else datetime.now(timezone.utc)
        )
        delta_sec = max(0, int((ref - dt).total_seconds()))
        if delta_sec < 60:
            return "< 1m old"
        if delta_sec < 3600:
            return f"{delta_sec // 60}m old"
        if delta_sec < 86400:
            return f"{delta_sec // 3600}h old"
        return f"{delta_sec // 86400}d old"
    except Exception:
        return "recent"


def _session_lines(meta: Mapping[str, object]) -> list[str]:
    session_results = meta.get("session_results") or []
    if not session_results:
        return []
    lines = ["## Prior Sessions (Unverified History)"]
    by_session: dict[str, list[object]] = {}
    for item in session_results:  # type: ignore[union-attr]
        by_session.setdefault(str(_field(item, "session_id", "")), []).append(item)
    for session_id, turns in by_session.items():
        for turn in turns:
            silo = _field(turn, "silo", "unknown")
            turn_index = _field(turn, "turn_index", 0)
            timestamp = _field(turn, "ts", "")
            prompt = " ".join(str(_field(turn, "prompt", "")).split())[:120]
            summary = " ".join(str(_field(turn, "summary", "")).split())[:160]
            files = str(_field(turn, "files", ""))
            artifacts = str(_field(turn, "artifacts", ""))
            lines.append(
                f"- **Session `{session_id}` [{silo}] ({timestamp}, Turn {turn_index})**:"
            )
            lines.append(f'  Prompt: "{prompt}"')
            if summary:
                lines.append(f"  Summary: {summary}")
            if files:
                display = files[:120] + "..." if len(files) > 120 else files
                lines.append(f"  Files: `{display}`")
            if artifacts:
                display = (
                    artifacts[:120] + "..." if len(artifacts) > 120 else artifacts
                )
                lines.append(f"  Artifacts: `{display}`")
    lines.append("")
    return lines


def _format_legacy_dossier(
    results: Sequence[object],
    meta: Mapping[str, object] | None = None,
    max_tokens: int = MAX_TOKENS,
    *,
    presentation: PresentationPolicy | None = None,
) -> str:
    presentation = presentation or PresentationPolicy()
    meta = meta or {}
    # Missing freshness metadata must never assert a healthy live/in-sync
    # state.  Explicit healthy values remain byte-identical.
    built_at = str(meta.get("built_at") or "unknown")
    kb_commit = str(meta.get("kb_commit") or "unknown")
    kb_sync = str(meta.get("kb_sync") or "unknown")
    doc_count = str(meta.get("document_count", len(results)))

    lines = [
        "# Context Dossier",
        f"> Freshness: Index Built {built_at} | KB Commit: {kb_commit[:7]} ({kb_sync}) | Corpus: {doc_count} docs | Hits: {len(results)}",
    ]
    if meta.get("session_silos"):
        silos = [s for s in str(meta.get("session_silos", "")).split(",") if s]
        silo_parts: list[str] = []
        for silo in silos:
            status = meta.get(f"session_silo_{silo}_status", "OK")
            created_at = str(meta.get(f"session_silo_{silo}_created_at", ""))
            message = str(meta.get(f"session_silo_{silo}_message", ""))
            if status == "OK" and created_at:
                silo_parts.append(f"{silo} {_format_age(created_at, built_at)}")
            elif status == "STALE":
                silo_parts.append(f"{silo} STALE ({message or 'using last_good'})")
            else:
                silo_parts.append(
                    f"{silo} FAILED ({message or 'validation failed'})"
                )
        if silo_parts:
            lines.append(f"> Sessions: {', '.join(silo_parts)}")
    lines.append("")

    tier1 = [
        item
        for item in results
        if _field(item, "tier", 2) == 1
        or _field(item, "is_identifier_hit", False)
        or _field(item, "source", "") in ("identifier", "workstream")
    ]
    tier2 = [item for item in results if item not in tier1]
    tier1.sort(
        key=lambda item: (
            0
            if _field(item, "pinned_tier1", False)
            else (1 if _field(item, "source", "") == "workstream" else 2)
        )
    )

    if tier1:
        lines.append("## Tier 1: Exact Matches")
        for item in tier1:
            matched_id = _field(item, "matched_identifier", "")
            prefix = (
                f"[Exact: {matched_id}] "
                if isinstance(matched_id, str) and matched_id
                else ""
            )
            body = " ".join(str(_field(item, "body", "")).split())
            excerpt = body[: presentation.excerpt_chars]
            path_info = _field(item, "display_path", _field(item, "path", ""))
            source = _field(item, "source", "")
            title = _field(item, "title", "")
            lines.append(
                f"- **{prefix}{title}** ({source}) `Path: {path_info}`: {excerpt}"
            )
        lines.append("")

    if tier2:
        lines.append("## Tier 2: Search Matches")
        for item in tier2:
            body = " ".join(str(_field(item, "body", "")).split())
            excerpt = body[: presentation.excerpt_chars]
            temporal = str(_field(item, "temporal", ""))
            status = str(_field(item, "status", ""))
            tag = f"[{temporal}/{status}] " if temporal or status else ""
            strength = _field(item, "match_strength", None)
            matched_terms = _field(item, "matched_terms", None)
            total_terms = _field(item, "total_query_terms", None)
            if strength and matched_terms is not None and total_terms:
                strength_tag = (
                    f"[Match: {str(strength).capitalize()} "
                    f"({matched_terms}/{total_terms} terms)] "
                )
            else:
                strength_tag = ""
            path_info = _field(item, "display_path", _field(item, "path", ""))
            source = _field(item, "source", "")
            title = _field(item, "title", "")
            lines.append(
                f"- **{title}** {strength_tag}{tag}({source}) "
                f"`Path: {path_info}`: {excerpt}"
            )
        lines.append("")

    session_lines = _session_lines(meta)
    tier_text = "\n".join(lines).strip()
    if session_lines:
        tier_budget = max(
            1,
            min(
                presentation.tier_token_budget,
                max_tokens - presentation.session_token_budget,
            ),
        )
        tier_truncated = truncate_to_token_budget(
            tier_text,
            max_tokens=tier_budget,
            marker=presentation.truncation_marker,
        )
        session_text = "\n".join(session_lines).strip()
        session_truncated = truncate_to_token_budget(
            session_text,
            max_tokens=presentation.session_token_budget,
            marker=presentation.truncation_marker,
        )
        return f"{tier_truncated}\n\n{session_truncated}"
    return truncate_to_token_budget(
        tier_text,
        max_tokens=max_tokens,
        marker=presentation.truncation_marker,
    )


def _score_text(item: object) -> str:
    value = _field(item, "score", None)
    if value is None:
        value = _field(item, "rrf_score", None)
    if isinstance(value, bool) or value is None:
        return "n/a"
    try:
        return f"{float(value):.4f}"
    except (TypeError, ValueError):
        return "n/a"


def _time_text(item: object) -> str:
    """Return a compact artifact-time label, preferring updated over observed."""

    updated = _field(item, "updated_at", None)
    if isinstance(updated, str) and updated.strip():
        return f"updated {updated.strip()[:10]}"
    observed = _field(item, "observed_at", None)
    if isinstance(observed, str) and observed.strip():
        return f"observed {observed.strip()[:10]}"
    return ""


def _dossier_item_lines(items: Sequence[object], *, tier1: bool) -> list[str]:
    lines: list[str] = []
    for item in items:
        excerpt = _field(item, "excerpt", None)
        if excerpt is None:
            excerpt = ""
        excerpt_text = str(excerpt)
        uri = str(_field(item, "uri", "") or "")
        path_info = _field(item, "display_path", _field(item, "path", ""))
        source = _field(item, "source", "")
        title = _field(item, "title", "")
        tier = _field(item, "tier", 1 if tier1 else 2)
        score_text = _score_text(item)
        time_text = _time_text(item)
        location = ""
        if uri:
            location += f"`URI: {uri}` "
        location += f"`Path: {path_info}`"
        metadata_parts = [f"tier {tier}", f"score {score_text}"]
        if time_text:
            metadata_parts.append(time_text)
        metadata = f"[{', '.join(metadata_parts)}]"
        if tier1:
            matched_id = _field(item, "matched_identifier", "")
            prefix = (
                f"[Exact: {matched_id}] "
                if isinstance(matched_id, str) and matched_id
                else ""
            )
            base = (
                f"- **{prefix}{title}** ({source}) {location} {metadata}"
            )
        else:
            temporal = str(_field(item, "temporal", ""))
            status = str(_field(item, "status", ""))
            tag = f"[{temporal}/{status}] " if temporal or status else ""
            strength = _field(item, "match_strength", None)
            matched_terms = _field(item, "matched_terms", None)
            total_terms = _field(item, "total_query_terms", None)
            if strength and matched_terms is not None and total_terms:
                strength_tag = (
                    f"[Match: {str(strength).capitalize()} "
                    f"({matched_terms}/{total_terms} terms)] "
                )
            else:
                strength_tag = ""
            base = (
                f"- **{title}** {strength_tag}{tag}({source}) "
                f"{location} {metadata}"
            )
        if excerpt_text:
            lines.append(f"{base}: {excerpt_text}")
        else:
            lines.append(f"{base} (metadata only; fetch full document by URI)")
    return lines


def format_dossier(
    results: Sequence[object],
    meta: Mapping[str, object] | None = None,
    max_tokens: int = MAX_TOKENS,
    *,
    presentation: PresentationPolicy | None = None,
    verbosity: int | None = None,
    caller_limit: int | None = None,
    selection: PresentationSelection | None = None,
) -> str:
    """Format a deterministic token-bounded dossier.

    ``verbosity=None`` preserves the legacy formatter shape used by frozen
    conformance goldens.  Search surfaces pass an explicit level (default 2),
    which applies bounded excerpts, weak-tail suppression and omission hints.
    """

    if verbosity is None and selection is None:
        return _format_legacy_dossier(
            results,
            meta=meta,
            max_tokens=max_tokens,
            presentation=presentation,
        )
    active_presentation = presentation or PresentationPolicy()
    active_meta = meta or {}
    if selection is None:
        selection = select_results(
            results,
            verbosity=(
                DEFAULT_VERBOSITY if verbosity is None else verbosity
            ),
            caller_limit=(
                caller_limit if caller_limit is not None else len(results)
            ),
            presentation=active_presentation,
        )
    items = list(selection.items)
    built_at = str(active_meta.get("built_at") or "unknown")
    kb_commit = str(active_meta.get("kb_commit") or "unknown")
    kb_sync = str(active_meta.get("kb_sync") or "unknown")
    doc_count = str(active_meta.get("document_count", len(items)))

    lines = [
        "# Context Dossier",
        f"> Freshness: Index Built {built_at} | KB Commit: {kb_commit[:7]} ({kb_sync}) | Corpus: {doc_count} docs | Hits: {selection.shown}",
    ]
    if active_meta.get("session_silos"):
        silos = [
            s
            for s in str(active_meta.get("session_silos", "")).split(",")
            if s
        ]
        silo_parts: list[str] = []
        for silo in silos:
            status = active_meta.get(f"session_silo_{silo}_status", "OK")
            created_at = str(
                active_meta.get(f"session_silo_{silo}_created_at", "")
            )
            message = str(active_meta.get(f"session_silo_{silo}_message", ""))
            if status == "OK" and created_at:
                silo_parts.append(f"{silo} {_format_age(created_at, built_at)}")
            elif status == "STALE":
                silo_parts.append(f"{silo} STALE ({message or 'using last_good'})")
            else:
                silo_parts.append(
                    f"{silo} FAILED ({message or 'validation failed'})"
                )
        if silo_parts:
            lines.append(f"> Sessions: {', '.join(silo_parts)}")
    if selection.escalation_hint or selection.verbosity != DEFAULT_VERBOSITY:
        detail = f"verbosity {selection.verbosity}"
        if selection.escalation_hint:
            detail += f" | {selection.escalation_hint}"
        else:
            detail += (
                f" | shown {selection.shown} of {selection.candidate_count}"
            )
        lines.append(f"> Presentation: {detail}")
    lines.append("")

    tier1 = [
        item
        for item in items
        if _field(item, "tier", 2) == 1
        or _field(item, "is_identifier_hit", False)
        or _field(item, "source", "") in ("identifier", "workstream")
    ]
    tier2 = [item for item in items if item not in tier1]
    tier1.sort(
        key=lambda item: (
            0
            if _field(item, "pinned_tier1", False)
            else (1 if _field(item, "source", "") == "workstream" else 2)
        )
    )

    if tier1:
        lines.append("## Tier 1: Exact Matches")
        lines.extend(_dossier_item_lines(tier1, tier1=True))
        lines.append("")

    if tier2:
        lines.append("## Tier 2: Search Matches")
        lines.extend(_dossier_item_lines(tier2, tier1=False))
        lines.append("")

    session_lines = _session_lines(active_meta)
    tier_text = "\n".join(lines).strip()
    if session_lines:
        tier_budget = max(
            1,
            min(
                active_presentation.tier_token_budget,
                max_tokens - active_presentation.session_token_budget,
            ),
        )
        tier_truncated = truncate_to_token_budget(
            tier_text,
            max_tokens=tier_budget,
            marker=active_presentation.truncation_marker,
        )
        session_text = "\n".join(session_lines).strip()
        session_truncated = truncate_to_token_budget(
            session_text,
            max_tokens=active_presentation.session_token_budget,
            marker=active_presentation.truncation_marker,
        )
        return f"{tier_truncated}\n\n{session_truncated}"
    return truncate_to_token_budget(
        tier_text,
        max_tokens=max_tokens,
        marker=active_presentation.truncation_marker,
    )


__all__ = [
    "MAX_TOKENS",
    "TRUNCATION_MARKER",
    "estimate_tokens",
    "format_dossier",
    "truncate_to_token_budget",
]
