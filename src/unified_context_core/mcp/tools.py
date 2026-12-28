"""Transport-independent MCP tool implementations.

The functions in this module are the single implementation used by the core
stdio server and by the thin Dell adapter facade.  They never open an index in
write mode, never read adapter environment variables, and never construct a
listener.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import threading
from typing import Mapping, Sequence

from .._version import (
    BACKEND_CONTRACT_VERSION,
    CONFIG_SCHEMA_VERSION,
    CORE_VERSION,
    DOCUMENT_SCHEMA_VERSION,
    IDENTITY_MAP_VERSION,
    MCP_CONTRACT_VERSION,
    POLICY_SCHEMA_VERSION,
    SNAPSHOT_SCHEMA_VERSION,
    STORAGE_SCHEMA_VERSION,
    TURN_SCHEMA_VERSION,
)
from ..api import ContextService
from ..conformance.runner import load_profile
from ..errors import AmbiguousAliasError, CoreError, ErrorCode, IdentityError
from ..formatting.dossier import format_dossier
from ..formatting.presentation import (
    DEFAULT_VERBOSITY,
    select_results,
    validate_verbosity,
)
from ..identity import (
    DocumentURI,
    SessionURI,
    parse_uri,
    validate_native_id,
    validate_silo,
    validate_source_kind,
)
from ..models import Document, Turn
from ..retrieval.cache import (
    CandidatePoolCache,
    build_candidate_pool_key,
    compact_candidate_pool,
    hydrate_candidate_pool,
)
from ..retrieval.query import validate_query_text
from ..sessions.models import (
    SessionVisibilityScope,
    filter_session_turns,
)
from ..sessions.tombstones import TombstoneStore
from ..storage.sqlite import SQLiteIndexReader
from .schemas import (
    LEGACY_TOOL_NAMES,
    STRUCTURED_TOOL_NAMES,
    bounded_text,
    error_envelope,
    error_payload,
    exception_envelope,
    stable_error_message,
    success_envelope,
)
from .transport_security import public_transport_report

SEARCH_CONTEXT_DOC = """Search the configured local context corpus (KB/Markdown,
Git history, workstreams, and optional session projections). Use for bounded
retrieval before drilling into a document, workstream, or session. Returns a
string dossier with bounded snippets, URI/path/score/tier metadata, and
provenance/freshness labels; ambiguous identifiers are reported instead of
first-match selected. verbosity defaults to 2 (at most 5 hits); raise it up to
5 for more results and use the fetch tools for full documents. Session history
appears only when enabled and available."""

KB_GET_PAGE_DOC = """Fetch one full document from the configured local corpus by
stable URI or unique legacy alias. Use after search when complete normalized
content is required. Returns a string with source, presentation path,
temporal/status/updated metadata, and body; ambiguous aliases return a
stable error rather than selecting a document."""

WORKSTREAM_GET_DOC = """Fetch a workstream from the configured local corpus by
validated ID, directory name, Jira key, or title. Use for manifest and notes
drill-down. Returns a string with provenance and freshness context; missing
or ambiguous names return stable errors and never expose configured roots."""

SESSION_GET_DOC = """Fetch optional session history from the configured local
projection by legacy session ID, or one turn when turn_index is supplied.
Returns a string of normalized prompt/summary/files/artifacts fields with
silo provenance; sessions are optional, failures are explicit, and ambiguous
silo matches are reported rather than merged."""

CAPABILITIES_DOC = """Report the local MCP contract surface, versions, source
instances, policy/limits, session capability, transport security flags, and
health/freshness. Use this read-only capability negotiation before versioned
or optional calls; output contains no roots, bind addresses, credentials, or
raw queries."""

SEARCH_V1_DOC = """Run bounded structured retrieval over the configured local
corpus with optional source-kind and session-silo filters. Returns normalized
hits with bounded excerpts, URI/path/score/tier metadata and strength bands, a
selected text dossier, presentation/omission metadata, policy/profile metadata,
warnings, and freshness. verbosity defaults to 2 (at most 5 hits, allowed 0-5)
and full document bodies are not included; use context_get_document_v1 or
kb_get_page for full text. Optional vector degradation and session failures are
explicit."""

GET_DOCUMENT_V1_DOC = """Fetch one full normalized document by exact stable document
URI. Returns a structured response containing the normalized document,
contract/core versions, warnings, and freshness; misses and ambiguity use
stable sanitized error codes without private paths."""

GET_SESSION_V1_DOC = """Fetch optional session history using the required explicit
silo and session ID, optionally one turn. Returns normalized turns or stable
CAPABILITY_DISABLED/NOT_FOUND/AMBIGUOUS_SESSION_SOURCE errors; session content
is never merged across silos."""

HEALTH_V1_DOC = """Report local index availability/build identity, per-source and
per-silo freshness, safe session conflicts, policy/parser/redactor
fingerprints, retrieval-leg health, and transport flags. Use this read-only
call to detect degraded or unavailable retrieval; output contains no private
paths, hostnames, credentials, raw logs, or bind addresses."""

_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,511}$")
_MCP_READER_CACHE_LOCK = threading.RLock()
_RLOCK_TYPE = type(threading.RLock())


def _service_cache_lock(service: object) -> object:
    lock = getattr(service, "_mcp_postgres_lock", None)
    if isinstance(lock, _RLOCK_TYPE):
        return lock
    with _MCP_READER_CACHE_LOCK:
        lock = getattr(service, "_mcp_postgres_lock", None)
        if not isinstance(lock, _RLOCK_TYPE):
            lock = threading.RLock()
            try:
                setattr(service, "_mcp_postgres_lock", lock)
            except Exception:
                pass
        return lock


def _core(service: object) -> object:
    core = getattr(service, "core", None)
    if core is not None and hasattr(core, "config"):
        return core
    return service


def _config(service: object) -> object:
    return getattr(_core(service), "config")


def _policy(service: object) -> object:
    policy = getattr(service, "policy", None)
    if policy is not None and callable(getattr(policy, "describe", None)):
        return policy
    cached = getattr(service, "_mcp_policy", None)
    if cached is not None:
        return cached
    config = _config(service)
    policy_config = config.policy_scopes[config.default_policy_ref]
    if policy_config.path is not None:
        policy = load_profile(policy_config.path).policy
    else:
        policy = load_profile(policy_config.builtin or "generic-v1").policy
    try:
        setattr(service, "_mcp_policy", policy)
    except Exception:
        pass
    return policy


def _tombstones(service: object) -> TombstoneStore:
    config = _config(service)
    sessions = getattr(config, "sessions", None)
    return TombstoneStore(getattr(sessions, "tombstones_path", None))


def _close_owned_reader(service: object) -> None:
    lock = getattr(service, "_mcp_postgres_lock", None)
    if isinstance(lock, _RLOCK_TYPE):
        with lock:
            _close_owned_reader_locked(service)
        return
    _close_owned_reader_locked(service)


def _close_owned_reader_locked(service: object) -> None:
    cached = getattr(service, "_mcp_postgres_reader", None)
    if cached is None:
        return
    try:
        if hasattr(service, "_mcp_postgres_reader"):
            setattr(service, "_mcp_postgres_reader", None)
        if hasattr(service, "_mcp_postgres_reader_key"):
            setattr(service, "_mcp_postgres_reader_key", None)
    except Exception:
        pass
    close = getattr(cached, "close", None)
    if callable(close):
        close()


def close_reader(service: object) -> None:
    """Close the shared MCP Postgres reader owned by ``service``, if any."""

    _close_owned_reader(service)


def _reader(service: object, reader: object = None) -> object:
    if reader is not None:
        return reader
    factory = getattr(service, "reader", None)
    if callable(factory):
        return factory()
    config = _config(service)
    if str(getattr(getattr(config, "index", None), "backend", "sqlite")) == "postgres":
        from ..storage.postgres import PostgresIndexReader

        key = (
            id(config),
            str(getattr(getattr(config, "index", None), "path", "")),
            getattr(config, "silo", None),
        )
        with _service_cache_lock(service):
            cached = getattr(service, "_mcp_postgres_reader", None)
            if (
                cached is not None
                and getattr(service, "_mcp_postgres_reader_key", None) == key
                and not getattr(cached, "_closed", False)
            ):
                # Revalidate the active generation per MCP call and refresh
                # generation-derived caches (metadata/tombstones) when the
                # activation pointer changed.  Also refresh the local
                # TombstoneStore view so later deletions are visible.
                cached.tombstones = _tombstones(service)
                refresh = getattr(cached, "refresh_active_generation", None)
                if callable(refresh):
                    refresh()
                return cached
            if cached is not None:
                _close_owned_reader_locked(service)
            created = PostgresIndexReader(
                config.index.path,
                config=config,
                policy=_policy(service),
                silo=getattr(config, "silo", None),
                tombstones=_tombstones(service),
            )
            # Share one reader (and therefore one lazily opened connection)
            # across MCP tool calls so a long-lived stdio server does not leak
            # a connection per call.
            try:
                setattr(service, "_mcp_postgres_reader", created)
                setattr(service, "_mcp_postgres_reader_key", key)
            except Exception:
                pass
            return created
    return SQLiteIndexReader(
        config.index.path,
        policy=_policy(service),
        silo=getattr(config, "silo", None),
        tombstones=_tombstones(service),
    )


def _mapping(value: object) -> dict[str, object]:
    if isinstance(value, Mapping):
        return dict(value)
        # dataclasses and typed records expose to_dict
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        result = to_dict()
        return dict(result) if isinstance(result, Mapping) else {}
    return {}


def _metadata_dict(service: object, reader: object = None) -> dict[str, object]:
    """Read index metadata, surfacing schema/metadata failures.

    Health must never mistake an unreadable/incompatible metadata payload for
    an empty-but-valid index.  ``CoreError`` values (including
    ``INDEX_CORRUPT``) propagate; unexpected decoding/validation failures are
    normalized to ``INDEX_CORRUPT``.
    """

    result: dict[str, object] = {}
    try:
        active_reader = _reader(service, reader)
        result.update(_mapping(active_reader.metadata()))
    except CoreError:
        raise
    except Exception as exc:
        raise CoreError(
            ErrorCode.INDEX_CORRUPT,
            "index metadata is invalid",
            field_name="index",
            reason="INDEX_METADATA_INVALID",
        ) from exc
    metadata_factory = getattr(service, "metadata", None)
    if callable(metadata_factory) and not isinstance(service, ContextService):
        try:
            result.update(_mapping(metadata_factory()))
        except CoreError:
            raise
        except Exception as exc:
            raise CoreError(
                ErrorCode.INDEX_CORRUPT,
                "index metadata is invalid",
                field_name="index",
                reason="INDEX_METADATA_INVALID",
            ) from exc
    return result


def _field(value: object, name: str, default: object = None) -> object:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def _health_source_generation(state: object) -> int:
    """Derive a stable integer generation/revision token from source state."""

    if state is None:
        return 0
    resolved = _field(state, "resolved_revision")
    if isinstance(resolved, Mapping):
        commit = resolved.get("commit")
        if isinstance(commit, str) and len(commit) >= 8:
            try:
                value = int(commit[:8], 16)
            except ValueError:
                value = -1
            if value >= 0:
                return value
    fingerprint = _field(state, "checkpoint_fingerprint")
    if isinstance(fingerprint, str) and len(fingerprint) >= 8:
        try:
            value = int(fingerprint[:8], 16)
        except ValueError:
            value = -1
        if value >= 0:
            return value
    return 0


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _policy_descriptor(policy: object) -> dict[str, object]:
    describe = getattr(policy, "describe", None)
    if callable(describe):
        return _mapping(describe())
    return {}


def _canonical_fingerprint(payload: object) -> str:
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _parser_redactor_fingerprints(
    descriptor: Mapping[str, object],
) -> tuple[str, str]:
    """Deterministic parser/schema and redactor-policy fingerprints."""

    redactor_payload = {
        "redactor_version": str(descriptor.get("redactor_version") or "1.0.0"),
        "denylist_fingerprint": str(
            descriptor.get("denylist_fingerprint")
            or hashlib.sha256(b"").hexdigest()
        ),
    }
    redactor_fingerprint = _canonical_fingerprint(redactor_payload)
    parser_payload = {
        "parser_version": str(descriptor.get("parser_version") or "1.0.0"),
        "document_schema_version": DOCUMENT_SCHEMA_VERSION,
        "turn_schema_version": TURN_SCHEMA_VERSION,
        "storage_schema_version": STORAGE_SCHEMA_VERSION,
        "redactor_fingerprint": redactor_fingerprint,
    }
    return _canonical_fingerprint(parser_payload), redactor_fingerprint


def _connector_capabilities(config: object) -> list[dict[str, object]]:
    """Public connector descriptors for configured sources, without roots."""

    from ..connectors.registry import default_connector_registry

    try:
        registry = default_connector_registry()
        descriptors = [
            getattr(registry.resolve(cid), "describe")()
            for cid in registry.ids()
        ]
    except Exception:
        return []
    public: list[dict[str, object]] = []
    for source in getattr(config, "sources", ()):
        descriptor = None
        configured = getattr(source, "connector", "builtin")
        if configured != "builtin":
            descriptor = next(
                (item for item in descriptors if item.id == configured), None
            )
        if descriptor is None:
            descriptor = next(
                (
                    item
                    for item in descriptors
                    if (
                        (configured == "builtin")
                        and item.id.startswith("builtin.")
                        and getattr(source, "kind", None) in item.source_kinds
                    )
                ),
                None,
            )
        if descriptor is None:
            continue
        public.append(
            {
                "source_instance": source.id,
                "id": descriptor.id,
                "version": descriptor.version,
                "source_kinds": list(descriptor.source_kinds),
                "document_schema_versions": list(
                    descriptor.document_schema_versions
                ),
                "turn_schema_versions": list(descriptor.turn_schema_versions),
                "capabilities": sorted(descriptor.capabilities),
                "network_access": bool(descriptor.network_access),
                "mutates_sources": bool(descriptor.mutates_sources),
            }
        )
    return public


def _presentation(policy: object) -> object:
    presentation = getattr(policy, "presentation", None)
    return presentation() if callable(presentation) else None


def _candidate_pool_cache(service: object) -> CandidatePoolCache:
    """Return the process-local candidate pool cache owned by this service."""

    core = _core(service)
    cache = getattr(core, "candidate_pool_cache", None)
    if isinstance(cache, CandidatePoolCache):
        return cache
    cache = getattr(service, "_mcp_candidate_pool_cache", None)
    if isinstance(cache, CandidatePoolCache):
        return cache
    with _MCP_READER_CACHE_LOCK:
        cache = getattr(core, "candidate_pool_cache", None)
        if not isinstance(cache, CandidatePoolCache):
            cache = getattr(service, "_mcp_candidate_pool_cache", None)
        if not isinstance(cache, CandidatePoolCache):
            cache = CandidatePoolCache()
            try:
                setattr(core, "candidate_pool_cache", cache)
            except Exception:
                try:
                    setattr(service, "_mcp_candidate_pool_cache", cache)
                except Exception:
                    pass
        return cache


def _config_fingerprint(config: object) -> str:
    to_dict = getattr(config, "to_dict", None)
    try:
        payload = to_dict() if callable(to_dict) else {}
    except Exception:
        payload = {}
    if isinstance(payload, Mapping):
        payload = {
            key: value for key, value in payload.items() if key != "telemetry"
        }
    return _canonical_fingerprint(
        {
            "config": payload,
            "silo": getattr(config, "silo", None),
            "default_policy_ref": getattr(config, "default_policy_ref", None),
        }
    )


def _candidate_cache_identity(
    service: object, policy: object, metadata: Mapping[str, object]
) -> tuple[str, str, str] | None:
    build_id = metadata.get("index_build_id")
    if not isinstance(build_id, str) or not build_id.strip():
        return None
    descriptor = _policy_descriptor(policy)
    policy_fingerprint = descriptor.get("fingerprint") or metadata.get(
        "policy_fingerprint"
    )
    if not isinstance(policy_fingerprint, str) or not policy_fingerprint:
        return None
    return build_id, policy_fingerprint, _config_fingerprint(_config(service))


def _candidate_pool_cacheable(
    response: object, metadata: Mapping[str, object]
) -> bool:
    if getattr(response, "degraded", False):
        return False
    if getattr(response, "freshness_status", "CURRENT") != "CURRENT":
        return False
    if tuple(getattr(response, "warnings", ()) or ()):
        return False
    if metadata.get("degraded") is True:
        return False
    if metadata.get("publishable") is False:
        return False
    return True


def _legacy_limit_error(config: object) -> str:
    maximum = int(getattr(getattr(config, "limits", None), "max_limit", 50))
    return f"Error: limit must be between 1 and {maximum}"


def _validate_legacy_limit(config: object, limit: object) -> int:
    maximum = int(getattr(getattr(config, "limits", None), "max_limit", 50))
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= maximum:
        raise ValueError(_legacy_limit_error(config))
    return limit


def _validate_verbosity_arg(verbosity: object) -> int:
    try:
        return validate_verbosity(verbosity)
    except ValueError as exc:
        raise ValueError(f"Error: {exc}") from exc


def _validate_query(config: object, query: object) -> str:
    limits = getattr(config, "limits")
    try:
        return validate_query_text(query, limits)
    except CoreError as exc:
        if exc.reason == "QUERY_TOO_LONG":
            raise ValueError("Error: query exceeds the configured maximum") from exc
        if exc.reason == "QUERY_CONTROL_CHARACTER":
            raise ValueError("Error: query contains a control character") from exc
        raise ValueError("Error: query must be a string") from exc


def _legacy_exception(exc: BaseException) -> str:
    if isinstance(exc, CoreError):
        return f"Error: {exc.code}: {stable_error_message(exc.code)}"
    return "Error: INTERNAL: an internal operation failed"


def _safe_session_id(value: object) -> str:
    if isinstance(value, str) and _SESSION_ID.fullmatch(value):
        return value
    return "<invalid-id>"


def _validate_workstream_name(config: object, value: object) -> object:
    """Reject unbounded/control-bearing caller names before any scan.

    Display shortening remains the job of ``_safe_workstream_name`` after this
    boundary check; the original value is never truncated for processing.
    """

    if not isinstance(value, str):
        return value
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("workstream name is invalid")
    maximum = int(getattr(getattr(config, "limits", None), "max_path_chars", 4096))
    if len(value) > maximum:
        raise ValueError("workstream name is invalid")
    return value


def _safe_workstream_name(value: object) -> str:
    if not isinstance(value, str) or not value:
        return "<invalid-id>"
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return "<invalid-id>"
    if value.startswith("/") or "\x00" in value or ".." in Path(value).parts:
        return "<invalid-id>"
    return bounded_text(value, limit=120)


def _safe_document_reference(service: object, value: object) -> str:
    if not isinstance(value, str) or not value:
        return "<invalid-id>"
    if value.startswith("ucdoc:v1:"):
        try:
            parsed = parse_uri(value)
        except (CoreError, IdentityError):
            return "<invalid-id>"
        return str(parsed) if isinstance(parsed, DocumentURI) else "<invalid-id>"
    if any(ord(char) < 32 or ord(char) == 127 for char in value) or "\x00" in value:
        return "<redacted-path>"
    if ".." in Path(value).parts:
        return "<redacted-path>"
    candidate = Path(value)
    if candidate.is_absolute():
        config = _config(service)
        for source in getattr(config, "sources", ()):
            root = getattr(source, "root", None)
            if root is None:
                continue
            try:
                relative = candidate.resolve(strict=False).relative_to(
                    Path(root).resolve(strict=True)
                )
            except (OSError, ValueError):
                continue
            return bounded_text(relative.as_posix() or ".", limit=300)
        return "<redacted-path>"
    return bounded_text(value, limit=300)


def _document_text(document: Document) -> str:
    return "\n".join(
        [
            f"# {document.title}",
            f"> Source: {document.source_kind} | Path: {document.display_path}",
            f"> Policy: {document.temporal} | Status: {document.status} | "
            f"Updated: {document.updated_at or ''}",
            "",
            document.body,
        ]
    )


def _session_turn_text(turn: Turn) -> str:
    parts = [
        f"# Session: {turn.session_id} (Turn {turn.turn_index})",
        f"> Silo: {turn.silo} | Timestamp: {turn.timestamp} | URI: {turn.uri}",
        f"> Low Value: {turn.low_value} | Interrupted: {turn.interrupted}",
        "",
        "## Prompt",
        turn.prompt,
        "",
    ]
    if turn.summary:
        parts.extend(["## Summary", turn.summary, ""])
    if turn.files:
        parts.extend(["## Files Written", " ".join(turn.files), ""])
    if turn.artifacts:
        parts.extend(["## Artifacts", ", ".join(turn.artifacts), ""])
    return "\n".join(parts).strip()


def _session_text(session_id: str, turns: Sequence[Turn]) -> str:
    if not turns:
        return f"Error: Session '{_safe_session_id(session_id)}' not found"
    lines = [
        f"# Session: {session_id} ({len(turns)} turns)",
        f"> Silo: {turns[0].silo}",
        "",
    ]
    for turn in turns:
        prompt = " ".join(turn.prompt.split())[:80]
        summary = " ".join(turn.summary.split())[:120]
        artifact = f" [Artifacts: {', '.join(turn.artifacts)}]" if turn.artifacts else ""
        summary_text = f" -> {summary}" if summary else ""
        lines.append(
            f"- **Turn {turn.turn_index}** ({turn.timestamp}): "
            f'"{prompt}"{summary_text}{artifact}'
        )
    return "\n".join(lines)


def _session_silos(config: object, requested: object = None) -> tuple[str, ...]:
    sessions = getattr(config, "sessions", None)
    if sessions is None or not getattr(sessions, "enabled", False):
        return ()
    configured = tuple(getattr(sessions, "authorized_silos", ()) or ())
    if not configured:
        configured = (str(getattr(config, "silo", "")),)
    if requested is None:
        return configured
    if not isinstance(requested, (list, tuple)):
        raise ValueError("session_silos must be an array")
    selected: list[str] = []
    for silo in requested:
        validate_silo(silo)
        if silo not in configured:
            raise LookupError("session silo is not available")
        selected.append(str(silo))
    return tuple(dict.fromkeys(selected))


def _session_conflict(reader: object, silo: str, session_id: str) -> bool:
    try:
        conflicts = reader.session_conflicts()
    except Exception:
        return False
    for conflict in conflicts:
        if _field(conflict, "silo") == silo and _field(conflict, "session_id") == session_id:
            return True
    return False


def _source_kind_filter(values: object) -> tuple[str, ...]:
    if values is None:
        return ()
    if not isinstance(values, (list, tuple)):
        raise ValueError("source_kinds must be an array")
    result: list[str] = []
    for value in values:
        validate_source_kind(value)
        result.append(str(value))
    return tuple(dict.fromkeys(result))


def _freshness_from_health(health: Mapping[str, object]) -> dict[str, object]:
    freshness = health.get("freshness")
    return dict(freshness) if isinstance(freshness, Mapping) else {"status": "UNKNOWN"}


def _search_operation(
    service: object,
    query: object,
    limit: object = 10,
    *,
    source_kinds: object = None,
    include_sessions: bool = True,
    session_silos: object = None,
    verbosity: object = DEFAULT_VERBOSITY,
    reader: object = None,
) -> tuple[dict[str, object], list[object], dict[str, object]]:
    config = _config(service)
    try:
        text = _validate_query(config, query)
        validated_limit = _validate_legacy_limit(config, limit)
        validated_verbosity = validate_verbosity(verbosity)
        kinds = _source_kind_filter(source_kinds)
        if not isinstance(include_sessions, bool):
            raise ValueError("include_sessions must be boolean")
        requested_silos = _session_silos(config, session_silos)
        active_reader = _reader(service, reader)
        tombstones = _tombstones(service)
        policy = _policy(service)
        search_limit = (
            int(getattr(config.limits, "max_limit", 50)) if kinds else validated_limit
        )
        metadata: dict[str, object] = {}
        try:
            # Metadata supplies active build id and fingerprints for the
            # candidate cache key; an unreadable metadata payload must not
            # prevent lexical search, so cache use is skipped instead.
            metadata = _metadata_dict(service, active_reader)
        except CoreError:
            metadata = {}
        pool_cache = _candidate_pool_cache(service)
        cache_key = None
        identity = _candidate_cache_identity(service, policy, metadata)
        if identity is not None:
            build_id, policy_fingerprint, config_fingerprint = identity
            # Verbosity/presentation is deliberately not part of this key.
            cache_key = build_candidate_pool_key(
                query=text,
                limit=validated_limit,
                source_kinds=kinds,
                session_silos=requested_silos,
                include_sessions=include_sessions,
                build_id=build_id,
                policy_fingerprint=policy_fingerprint,
                config_fingerprint=config_fingerprint,
                scope=str(getattr(config, "silo", "") or ""),
            )
        response = None
        results: list[object] = []
        session_hits: list[dict[object, object]] = []
        session_failed = False
        cache_hit = False
        if cache_key is not None:
            cached_pool = pool_cache.get(cache_key)
            if cached_pool is not None:
                try:
                    hydrated = hydrate_candidate_pool(cached_pool, active_reader)
                except Exception:
                    hydrated = None
                if hydrated is not None:
                    response, cached_sessions = hydrated
                    results = list(response.results)
                    session_hits = list(cached_sessions)
                    cache_hit = True
                else:
                    # Cached URIs no longer resolve under this generation;
                    # drop the entry and run a fresh retrieval pass.
                    pool_cache.discard(cache_key)
        if not cache_hit:
            response = _core(service).search(
                text, search_limit, reader=active_reader, policy=policy
            )
            results = [
                result
                for result in response.results
                if not kinds or getattr(result, "source", None) in kinds
            ][:validated_limit]
            if include_sessions and getattr(config.sessions, "enabled", False):
                try:
                    ranked_search = getattr(active_reader, "session_search", None)
                    if callable(ranked_search):
                        turns = ranked_search(
                            text, validated_limit, silos=requested_silos
                        )
                    else:
                        turns = filter_session_turns(
                            active_reader.all_turns(), tombstones
                        )
                        terms = tuple(
                            token.lower()
                            for token in re.findall(r"[A-Za-z0-9_./:-]+", text)
                            if len(token) > 1
                        )
                        turns = tuple(
                            turn
                            for turn in turns
                            if turn.silo in requested_silos
                            and (
                                not terms
                                or any(
                                    term in (
                                        f"{turn.session_id}\n{turn.title}\n"
                                        f"{turn.prompt}\n{turn.summary}"
                                    ).lower()
                                    for term in terms
                                )
                            )
                        )[:validated_limit]
                    for turn in turns:
                        session_hits.append(turn.to_dict())
                except Exception:
                    session_failed = True
            if session_failed and not results:
                return (
                    error_envelope(
                        ErrorCode.SOURCE_UNAVAILABLE,
                        "session source is unavailable",
                        warnings=tuple(
                            dict.fromkeys([*response.warnings, "SESSION_QUERY_FAILED"])
                        ),
                    ),
                    [],
                    {},
                )
            if (
                cache_key is not None
                and not session_failed
                and _candidate_pool_cacheable(response, metadata)
            ):
                pool = compact_candidate_pool(
                    results,
                    session_hits,
                    warnings=response.warnings,
                    required_legs=response.required_legs,
                    optional_legs=response.optional_legs,
                    degraded=response.degraded,
                    partial=session_failed,
                )
                pool_cache.put(cache_key, pool)
    except LookupError:
        return (
            error_envelope(
                ErrorCode.NOT_FOUND,
                "session silo was not found",
                field="session_silos",
                reason="NOT_FOUND",
            ),
            [],
            {},
        )
    except ValueError as exc:
        message = str(exc)
        if message.startswith("Error: "):
            message = message[7:]
        return (
            error_envelope(ErrorCode.INVALID_ARGUMENT, message),
            [],
            {},
        )
    except CoreError as exc:
        return exception_envelope(exc), [], {}
    except Exception:
        return exception_envelope(RuntimeError("search failed")), [], {}

    warnings = list(response.warnings)
    session_failed = bool(session_failed)
    if session_failed:
        warnings.append("SESSION_QUERY_FAILED")
    health = build_health(service, reader=active_reader)
    freshness = _freshness_from_health(health)
    if response.degraded:
        freshness["status"] = "DEGRADED"
    elif session_failed and freshness.get("status") in {"CURRENT", "UNKNOWN"}:
        freshness["status"] = "DEGRADED"
    freshness["warnings"] = list(
        dict.fromkeys([*freshness.get("warnings", []), *warnings])
    )
    descriptor = _policy_descriptor(policy)
    presentation_policy = _presentation(policy)
    selection = select_results(
        results,
        verbosity=validated_verbosity,
        caller_limit=validated_limit,
        presentation=presentation_policy,
    )
    hits = [dict(item) for item in selection.items]
    meta = dict(metadata)
    meta["session_results"] = [
        {
            "silo": turn.get("silo"),
            "session_id": turn.get("session_id"),
            "turn_index": turn.get("turn_index"),
            "ts": turn.get("timestamp"),
            "prompt": turn.get("prompt"),
            "summary": turn.get("summary"),
            "files": " ".join(turn.get("files", []) or []),
            "artifacts": ", ".join(turn.get("artifacts", []) or []),
        }
        for turn in session_hits
    ]
    dossier = format_dossier(
        results,
        meta=meta,
        max_tokens=presentation_policy.dossier_max_tokens,
        presentation=presentation_policy,
        verbosity=validated_verbosity,
        caller_limit=validated_limit,
        selection=selection,
    )
    if session_failed:
        dossier = f"{dossier}\n> Warning: SESSION_QUERY_FAILED"
    presentation_summary = selection.summary()
    data = {
        "hits": hits,
        "session_hits": session_hits,
        "dossier": dossier,
        "verbosity": validated_verbosity,
        "effective_limit": selection.effective_limit,
        "omitted_count": selection.omitted,
        "escalation_hint": selection.escalation_hint,
        "presentation": presentation_summary,
        "profile": {
            "policy_id": descriptor.get("policy_id"),
            "version": descriptor.get("version"),
            "fingerprint": descriptor.get("fingerprint"),
        },
        "retrieval_legs": {
            "required": list(response.required_legs),
            "optional": list(response.optional_legs),
        },
    }
    return (
        success_envelope(data, warnings=tuple(warnings), freshness=freshness),
        results,
        meta,
    )


def context_search_v1(
    service: object,
    query: str,
    limit: int = 10,
    source_kinds: list[str] | None = None,
    include_sessions: bool = True,
    session_silos: list[str] | None = None,
    verbosity: int = DEFAULT_VERBOSITY,
) -> dict[str, object]:
    """Structured bounded search; see ``SEARCH_V1_DOC``."""

    envelope, _results, _meta = _search_operation(
        service,
        query,
        limit,
        source_kinds=source_kinds,
        include_sessions=include_sessions,
        session_silos=session_silos,
        verbosity=verbosity,
    )
    return envelope


def legacy_search_context(
    service: object,
    query: str,
    limit: int = 10,
    verbosity: int = DEFAULT_VERBOSITY,
) -> str:
    """Legacy string search; see ``SEARCH_CONTEXT_DOC``."""

    config = _config(service)
    try:
        _validate_legacy_limit(config, limit)
        _validate_verbosity_arg(verbosity)
        _validate_query(config, query)
    except ValueError as exc:
        return str(exc)
    envelope, _results, _meta = _search_operation(
        service, query, limit, verbosity=verbosity
    )
    if not envelope.get("ok"):
        error = envelope.get("error") or {}
        if isinstance(error, Mapping):
            return f"Error: {error.get('code', 'INTERNAL')}: {error.get('message', 'operation failed')}"
        return "Error: INTERNAL: operation failed"
    data = envelope.get("data") or {}
    if isinstance(data, Mapping):
        return str(data.get("dossier", ""))
    return "Error: INTERNAL: operation failed"


def context_get_document_v1(service: object, uri: str) -> dict[str, object]:
    """Return one normalized document by exact stable URI."""

    if not isinstance(uri, str) or not uri:
        return error_envelope(
            ErrorCode.INVALID_ARGUMENT, "document URI is invalid", field="uri"
        )
    try:
        parsed = parse_uri(uri)
        if not isinstance(parsed, DocumentURI):
            raise IdentityError("document URI must identify a document")
        document = _reader(service).get_document_by_uri(uri)
    except (CoreError, IdentityError) as exc:
        return exception_envelope(exc)
    except Exception:
        return exception_envelope(RuntimeError("document lookup failed"))
    if document is None:
        return error_envelope(
            ErrorCode.NOT_FOUND, "document was not found", field="uri", reason="NOT_FOUND"
        )
    health = build_health(service)
    return success_envelope(
        {"document": document.to_dict()},
        freshness=_freshness_from_health(health),
    )


def legacy_kb_get_page(service: object, path: str) -> str:
    """Legacy full-document drill-down; see ``KB_GET_PAGE_DOC``."""

    config = _config(service)
    maximum = int(getattr(getattr(config, "limits", None), "max_path_chars", 4096))
    if not isinstance(path, str) or not path or len(path) > maximum:
        return "Error: Document not found"
    safe_reference = _safe_document_reference(service, path)
    if safe_reference in {"<redacted-path>", "<invalid-id>"}:
        return "Error: Document not found"
    try:
        reader = _reader(service)
        document = reader.get_document_by_uri(path)
        if document is None:
            try:
                document = reader.get_document_by_alias(path)
            except AmbiguousAliasError:
                return (
                    f"Error: Document '{safe_reference}' matches multiple documents; "
                    "use context_get_document_v1"
                )
    except CoreError as exc:
        return _legacy_exception(exc)
    except Exception:
        return "Error: INTERNAL: document lookup failed"
    if document is None:
        if path.startswith("ucdoc:v1:"):
            return f"Error: Document not found at '{safe_reference}'"
        candidate = Path(path)
        if not candidate.is_absolute() and ".." not in candidate.parts:
            return f"Error: Document not found at '{safe_reference}'"
        if candidate.is_absolute() and safe_reference != "<redacted-path>":
            return f"Error: Document not found at '{safe_reference}'"
        return "Error: Document not found"
    return _document_text(document)


def _workstream_matches(
    service: object, name: object
) -> tuple[str, list[Document], list[Document]]:
    _validate_workstream_name(_config(service), name)
    safe_name = _safe_workstream_name(name)
    if safe_name == "<invalid-id>" or not isinstance(name, str):
        return safe_name, [], []
    exact: list[Document] = []
    aliases: list[Document] = []
    for document in _reader(service).all_documents():
        if document.source_kind != "workstream":
            continue
        metadata = dict(document.metadata)
        exact_ids = {
            document.uri,
            document.native_id,
            str(metadata.get("workstream_id", "")),
        }
        alias_ids = {
            *document.legacy_aliases,
            str(metadata.get("jira_key", "")),
            str(metadata.get("title", "")),
            document.title,
            Path(document.display_path).name,
        }
        if name in exact_ids:
            exact.append(document)
        elif name in alias_ids:
            aliases.append(document)
    return safe_name, exact, aliases


def _workstream_document(service: object, name: object) -> tuple[str, Document | None, str | None]:
    safe_name, exact, aliases = _workstream_matches(service, name)
    matches = exact or aliases
    if not matches:
        return safe_name, None, None
    unique = {document.uri: document for document in matches}
    if len(unique) > 1:
        ids = sorted(
            {
                _safe_workstream_name(
                    document.metadata.get("workstream_id") or document.native_id
                )
                for document in unique.values()
            }
        )
        return safe_name, None, ", ".join(ids)
    return safe_name, next(iter(unique.values())), None


def context_workstream_v1(service: object, name: str) -> dict[str, object]:
    """Compatibility-only direct structured workstream lookup.

    This is intentionally **not** part of the §10.2 structured tool set and is
    not registered or advertised.  It remains as a direct API shim so callers
    that used the pre-revision helper get the same validated boundary and
    stable errors as ``legacy_workstream_get``.
    """

    try:
        _validate_workstream_name(_config(service), name)
        safe_name, document, ambiguous = _workstream_document(service, name)
    except ValueError:
        return error_envelope(
            ErrorCode.INVALID_ARGUMENT,
            "workstream name is invalid",
            field="name",
            reason="INVALID_ARGUMENT",
        )
    except CoreError as exc:
        return exception_envelope(exc)
    except Exception:
        return exception_envelope(RuntimeError("workstream lookup failed"))
    if ambiguous is not None:
        return error_envelope(
            ErrorCode.AMBIGUOUS_WORKSTREAM,
            f"workstream '{safe_name}' is ambiguous",
            field="name",
            reason="AMBIGUOUS_WORKSTREAM",
        )
    if document is None:
        return error_envelope(
            ErrorCode.NOT_FOUND,
            "workstream was not found",
            field="name",
            reason="NOT_FOUND",
        )
    health = build_health(service)
    return success_envelope(
        {
            "workstream_id": document.metadata.get("workstream_id")
            or document.native_id,
            "title": document.title,
            "source_instance": document.source_instance,
            "document": document.to_dict(),
        },
        freshness=_freshness_from_health(health),
    )


def legacy_workstream_get(service: object, name: str) -> str:
    """Legacy workstream drill-down; see ``WORKSTREAM_GET_DOC``."""

    try:
        safe_name, document, ambiguous = _workstream_document(service, name)
    except ValueError:
        return "Error: INVALID_ARGUMENT: workstream name is invalid"
    if ambiguous is not None:
        return (
            f"Error: Workstream '{safe_name}' is ambiguous ({ambiguous}); "
            "use a unique workstream id"
        )
    if document is None:
        return f"Error: Workstream '{safe_name}' not found"
    return "\n\n".join(
        [
            f"# Workstream: {document.metadata.get('workstream_id') or document.native_id}",
            f"> Path: {document.display_path}",
            f"## Manifest ({document.source_instance})\n\n{document.body}",
        ]
    )


def _validate_session_request(
    service: object, silo: object, session_id: object, turn_index: object
) -> tuple[str, str, int | None]:
    config = _config(service)
    if not getattr(config.sessions, "enabled", False):
        raise PermissionError("sessions are disabled")
    try:
        validated_silo = validate_silo(silo)
        validated_session = validate_native_id(
            session_id,
            field_name="session_id",
            max_chars=int(getattr(config.limits, "max_session_id_chars", 512)),
        )
    except (CoreError, IdentityError) as exc:
        raise ValueError("session identifier is invalid") from exc
    if turn_index is None:
        validated_turn = None
    else:
        maximum = int(getattr(config.limits, "max_turn_index", 1_000_000))
        if (
            isinstance(turn_index, bool)
            or not isinstance(turn_index, int)
            or not 0 <= turn_index <= maximum
        ):
            raise ValueError("turn index is invalid")
        validated_turn = turn_index
    authorized = _session_silos(config)
    if validated_silo not in authorized:
        raise LookupError("session was not found")
    return validated_silo, validated_session, validated_turn


def context_get_session_v1(
    service: object,
    silo: str,
    session_id: str,
    turn_index: int | None = None,
) -> dict[str, object]:
    """Structured explicit-silo session lookup; see ``GET_SESSION_V1_DOC``."""

    try:
        validated_silo, validated_session, validated_turn = _validate_session_request(
            service, silo, session_id, turn_index
        )
    except PermissionError:
        return error_envelope(
            ErrorCode.CAPABILITY_DISABLED,
            "sessions are disabled",
            field="sessions",
            reason="CAPABILITY_DISABLED",
        )
    except LookupError:
        return error_envelope(
            ErrorCode.NOT_FOUND,
            "session was not found",
            silo=str(silo) if isinstance(silo, str) else None,
            reason="NOT_FOUND",
        )
    except ValueError:
        return error_envelope(
            ErrorCode.INVALID_ARGUMENT,
            "session identifier is invalid",
            field="session",
            reason="INVALID_ARGUMENT",
        )
    try:
        reader = _reader(service)
        tombstones = _tombstones(service)
        if tombstones.contains(validated_silo, validated_session):
            return error_envelope(
                ErrorCode.NOT_FOUND,
                "session was not found",
                silo=validated_silo,
                reason="NOT_FOUND",
            )
        if _session_conflict(reader, validated_silo, validated_session):
            return error_envelope(
                ErrorCode.AMBIGUOUS_SESSION_SOURCE,
                "session source is ambiguous",
                silo=validated_silo,
                reason="AMBIGUOUS_SESSION_SOURCE",
            )
        turns = reader.get_session(
            validated_silo, validated_session, validated_turn
        )
    except CoreError as exc:
        return exception_envelope(exc)
    except Exception:
        return exception_envelope(RuntimeError("session lookup failed"))
    if not turns:
        return error_envelope(
            ErrorCode.NOT_FOUND,
            "session was not found",
            silo=validated_silo,
            reason="NOT_FOUND",
        )
    health = build_health(service)
    return success_envelope(
        {
            "silo": validated_silo,
            "session_id": validated_session,
            "session_uri": str(turns[0].session_uri),
            "turns": [turn.to_dict() for turn in turns],
        },
        freshness=_freshness_from_health(health),
    )


def legacy_session_get(
    service: object, session_id: str, turn_index: int | None = None
) -> str:
    """Legacy session drill-down; see ``SESSION_GET_DOC``."""

    config = _config(service)
    if not getattr(config.sessions, "enabled", False):
        return "Error: CAPABILITY_DISABLED: sessions are disabled"
    is_uri = isinstance(session_id, str) and session_id.startswith("ucsession:v1:")
    if not isinstance(session_id, str) or not session_id:
        return "Error: Session '<invalid-id>' not found"
    if len(session_id) > (8192 if is_uri else int(config.limits.max_session_id_chars)):
        return "Error: Session '<invalid-id>' not found"
    if is_uri:
        try:
            parsed_reference = parse_uri(session_id)
        except (CoreError, IdentityError):
            return "Error: Session '<invalid-id>' not found"
        if not isinstance(parsed_reference, SessionURI):
            return "Error: Session '<invalid-id>' not found"
        safe_reference = str(parsed_reference)
    else:
        safe_reference = _safe_session_id(session_id)
    if safe_reference == "<invalid-id>":
        return "Error: Session '<invalid-id>' not found"
    if turn_index is not None and (
        isinstance(turn_index, bool)
        or not isinstance(turn_index, int)
        or not 0 <= turn_index <= int(config.limits.max_turn_index)
    ):
        return "Error: Turn not found"
    try:
        reader = _reader(service)
        tombstones = _tombstones(service)
        if is_uri:
            parsed = parse_uri(session_id)
            if not isinstance(parsed, SessionURI):
                return f"Error: Session '{safe_reference}' not found"
            if parsed.silo not in _session_silos(config) or tombstones.contains(
                parsed.silo, parsed.session_id
            ):
                return f"Error: Session '{safe_reference}' not found"
            turns = reader.get_session(parsed.silo, parsed.session_id, turn_index)
            if not turns:
                if turn_index is not None:
                    return (
                        f"Error: Turn {turn_index} not found for session "
                        f"'{safe_reference}'"
                    )
                return f"Error: Session '{safe_reference}' not found"
            if turn_index is not None:
                return _session_turn_text(turns[0])
            return _session_text(parsed.session_id, turns)

        native_id = _safe_session_id(session_id)
        if native_id == "<invalid-id>":
            return "Error: Session '<invalid-id>' not found"
        if getattr(config.sessions, "allow_unqualified_legacy_lookup", False):
            authorized = _session_silos(config)
            scope = SessionVisibilityScope(
                authorized_silos=authorized,
                legacy_default_silo=getattr(
                    config.sessions, "legacy_default_silo", None
                ),
                allow_unqualified_legacy_lookup=True,
            )
            present: dict[str, tuple[Turn, ...]] = {}
            for silo in scope.visible(authorized):
                if tombstones.contains(silo, native_id):
                    continue
                turns = reader.get_session(silo, native_id, turn_index)
                if turns:
                    present[silo] = turns
            selected = scope.select_legacy(tuple(present))
            if not selected:
                if turn_index is not None:
                    return (
                        f"Error: Turn {turn_index} not found for session "
                        f"'{safe_reference}'"
                    )
                return f"Error: Session '{safe_reference}' not found"
            if len(selected) > 1:
                return (
                    f"Error: Session '{safe_reference}' exists in multiple silos "
                    f"({', '.join(sorted(selected))}); use context_get_session_v1"
                )
            turns = present[selected[0]]
        else:
            silo = str(config.silo)
            if tombstones.contains(silo, native_id):
                return f"Error: Session '{safe_reference}' not found"
            turns = reader.get_session(silo, native_id, turn_index)
            if not turns:
                if turn_index is not None:
                    return (
                        f"Error: Turn {turn_index} not found for session "
                        f"'{safe_reference}'"
                    )
                return f"Error: Session '{safe_reference}' not found"
        if turn_index is not None:
            return _session_turn_text(turns[0])
        return _session_text(native_id, turns)
    except CoreError as exc:
        return _legacy_exception(exc)
    except Exception:
        return "Error: INTERNAL: session lookup failed"


def _safe_conflict(conflict: object) -> dict[str, object]:
    return {
        "silo": _field(conflict, "silo"),
        "session_id": _field(conflict, "session_id"),
        "source_instances": list(_field(conflict, "source_instances", ()) or ()),
        "producer_ids": list(_field(conflict, "producer_ids", ()) or ()),
        "content_sha256_values": list(
            _field(conflict, "content_sha256_values", ()) or ()
        ),
        "reason": _field(conflict, "reason", "AMBIGUOUS_SESSION_SOURCE"),
        "detected_at": _field(conflict, "detected_at"),
    }


def _aggregate_retrieval_legs(config: object) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Union every enabled source's effective policy retrieval legs.

    A source-specific ``policy_ref`` may add an optional vector leg even when
    the default policy is lexical-only, so health must not inspect only the
    default policy.
    """

    required: list[str] = []
    optional: list[str] = []
    default_ref = getattr(config, "default_policy_ref", None)
    policy_scopes = getattr(config, "policy_scopes", {}) or {}
    enabled_sources = [
        source
        for source in getattr(config, "sources", ())
        if getattr(source, "enabled", True)
    ]
    if enabled_sources:
        policy_refs = tuple(
            dict.fromkeys(
                getattr(source, "policy_ref", None) or default_ref
                for source in enabled_sources
            )
        )
    else:
        policy_refs = (default_ref,)
    for policy_ref in policy_refs:
        policy = policy_scopes.get(policy_ref)
        legs = getattr(policy, "retrieval_legs", None) if policy is not None else None
        if legs is None:
            continue
        required.extend(getattr(legs, "required", ()) or ())
        optional.extend(getattr(legs, "optional", ()) or ())
    if "lexical" not in required:
        required.insert(0, "lexical")
    required_tuple = tuple(dict.fromkeys(required))
    optional_tuple = tuple(
        leg for leg in dict.fromkeys(optional) if leg not in required_tuple
    )
    return required_tuple, optional_tuple


def _binding_dict(value: object) -> dict[str, object] | None:
    if value is None:
        return None
    if isinstance(value, Mapping):
        return {
            "id": value.get("id"),
            "version": value.get("version"),
            "fingerprint": value.get("fingerprint"),
            "dimensions": value.get("dimensions"),
            "normalization": value.get("normalization"),
        }
    return _mapping(value) or None


def _binding_mismatch(
    expected: Mapping[str, object] | None,
    actual: Mapping[str, object] | None,
) -> bool:
    if expected is None or actual is None:
        return expected is not actual
    return any(expected.get(key) != actual.get(key) for key in (
        "id",
        "version",
        "fingerprint",
        "dimensions",
        "normalization",
    ))


def build_health(
    service: object,
    *,
    reader: object = None,
    expected_embedder_binding: object = None,
    vector_probe: object = None,
    required_leg_failures: Sequence[str] = (),
    policy_lexical_only: bool = True,
    now: datetime | None = None,
) -> dict[str, object]:
    """Build content-safe health and deterministic freshness."""

    config = _config(service)
    now = now or datetime.now(timezone.utc)
    metadata: dict[str, object] = {}
    metadata_error: CoreError | None = None
    try:
        active_reader = _reader(service, reader)
        metadata = _metadata_dict(service, active_reader)
    except CoreError as exc:
        metadata_error = exc
        active_reader = None
    except Exception:
        metadata_error = CoreError(
            ErrorCode.INDEX_UNAVAILABLE, "index is unavailable"
        )
        active_reader = None

    states = metadata.get("source_states", ()) if metadata else ()
    state_by_id = {
        str(_field(state, "source_instance")): state for state in states or ()
    }
    source_entries: list[dict[str, object]] = []
    required_failure = False
    required_degraded = False
    optional_degraded = False
    non_current = False
    stale = False
    unknown = False
    for source in getattr(config, "sources", ()):
        if not getattr(source, "enabled", True):
            continue
        state = state_by_id.get(source.id)
        status = str(_field(state, "status", "UNKNOWN")) if state is not None else "UNKNOWN"
        completeness = _field(state, "completeness", {}) if state is not None else {}
        complete = bool(_field(completeness, "complete", False))
        owner = _field(state, "refresh_owner") if state is not None else None
        expected = (
            _field(state, "expected_refresh_seconds")
            if state is not None
            else None
        )
        if expected is None:
            expected = getattr(source, "expected_refresh_seconds", None)
        if expected is None:
            expected = getattr(config.runtime, "expected_refresh_seconds", None)
        completed_at = _field(state, "completed_at") if state is not None else None
        deadline_value = _field(state, "freshness_deadline") if state is not None else None
        deadline = _parse_time(deadline_value)
        if deadline is None and expected is not None:
            base = _parse_time(completed_at) or _parse_time(metadata.get("built_at"))
            if base is not None:
                deadline = base + timedelta(seconds=int(expected))
        built_at = _parse_time(metadata.get("built_at"))
        age_seconds = (
            max(0, int((now - built_at).total_seconds()))
            if built_at is not None
            else None
        )
        if deadline is not None and now > deadline:
            stale = True
        if status == "STALE":
            stale = True
        if state is None:
            unknown = True
        elif not owner or (expected is None and deadline is None):
            unknown = True
        if status == "NON_CURRENT":
            non_current = True
        resolved = _field(state, "resolved_revision") if state is not None else None
        if resolved is not None and bool(_field(resolved, "dirty", False)):
            non_current = True
        failed = (
            True
            if state is None and source.required
            else False
            if state is None
            else status in {"FAILED", "UNAVAILABLE"} or not complete
        )
        if source.required and failed:
            required_failure = True
        elif source.required and status == "DEGRADED":
            required_degraded = True
        if not source.required and (
            failed or status in {"DEGRADED", "STALE", "NON_CURRENT"}
        ):
            optional_degraded = True
        source_entries.append(
            {
                "source_instance": source.id,
                "kind": source.kind,
                "required": bool(source.required),
                "status": status,
                "record_count": _field(state, "record_count") if state is not None else None,
                "error_codes": list(_field(state, "error_codes", ()) or ()),
                "complete": complete,
                "coverage": _field(completeness, "coverage", "unknown"),
                "refresh_owner_present": bool(owner),
                "expected_refresh_seconds": expected,
                "freshness_deadline": deadline.isoformat() if deadline else None,
                "age_seconds": age_seconds,
                "source_generation": _health_source_generation(state),
            }
        )

    required_legs, optional_legs = _aggregate_retrieval_legs(config)
    metadata_legs = _field(metadata.get("retrieval_legs"), "configured", None)
    if metadata:
        metadata_required = _field(metadata.get("retrieval_legs"), "required", ()) or ()
        metadata_optional = _field(metadata.get("retrieval_legs"), "optional", ()) or ()
        required_legs = tuple(dict.fromkeys([*required_legs, *metadata_required]))
        optional_legs = tuple(
            leg for leg in dict.fromkeys([*optional_legs, *metadata_optional])
            if leg not in required_legs
        )
    configured_legs = tuple(
        dict.fromkeys(
            [
                *required_legs,
                *optional_legs,
                *(
                    metadata_legs
                    if isinstance(metadata_legs, (list, tuple))
                    else ()
                ),
            ]
        )
    )
    expected_binding = _binding_dict(expected_embedder_binding)
    actual_binding = None
    raw_bindings = metadata.get("embedder_bindings", ()) if metadata else ()
    if raw_bindings:
        actual_binding = _binding_dict(raw_bindings[0])

    vector_configured = "vector" in required_legs or "vector" in optional_legs
    vector_required = "vector" in required_legs
    vector_status = "DISABLED"
    vector_warnings: list[str] = []
    vector_problem: str | None = None
    if vector_configured:
        probe_result = None
        probe_failed = False
        if callable(vector_probe):
            try:
                probe_result = vector_probe()
            except Exception:
                probe_failed = True
        elif vector_probe is not None:
            probe_result = vector_probe
        if probe_result is not None:
            probed_binding = _binding_dict(probe_result)
            if probed_binding is not None:
                actual_binding = probed_binding
        if "vector" in required_leg_failures or probe_failed:
            vector_problem = "VECTOR_UNAVAILABLE"
        elif expected_binding is not None:
            if actual_binding is None:
                vector_problem = "VECTOR_UNAVAILABLE"
            elif _binding_mismatch(expected_binding, actual_binding):
                vector_problem = "VECTOR_MODEL_MISMATCH"
        elif actual_binding is None:
            vector_problem = "VECTOR_UNAVAILABLE"
        if vector_problem is None:
            vector_status = "AVAILABLE"
        elif vector_required:
            vector_status = "UNAVAILABLE"
            vector_warnings = [vector_problem]
        elif vector_problem == "VECTOR_MODEL_MISMATCH" and not policy_lexical_only:
            vector_status = "MISMATCH"
            vector_warnings = [vector_problem]
        else:
            vector_status = "DEGRADED"
            vector_warnings = [vector_problem, "LEXICAL_ONLY"]
    if "lexical" in required_leg_failures:
        lexical_status = "UNAVAILABLE"
    elif metadata_error is not None:
        lexical_status = "UNAVAILABLE"
    else:
        lexical_status = "AVAILABLE"

    if metadata_error is not None:
        status = "UNAVAILABLE"
    elif required_failure or "lexical" in required_leg_failures or (
        vector_required and vector_status == "UNAVAILABLE"
    ):
        status = "UNAVAILABLE"
    elif non_current:
        status = "NON_CURRENT"
    elif stale:
        status = "STALE"
    elif required_degraded or optional_degraded or vector_status in {"DEGRADED", "MISMATCH"}:
        status = "DEGRADED"
    elif unknown:
        status = "UNKNOWN"
    else:
        status = "CURRENT"

    warnings: list[str] = []
    for warning in metadata.get("warnings", ()) if metadata else ():
        if isinstance(warning, str):
            warnings.append(warning)
    for warning in vector_warnings:
        if warning not in warnings:
            warnings.append(warning)

    conflicts: list[dict[str, object]] = []
    session_states: list[dict[str, object]] = []
    if active_reader is not None:
        try:
            conflicts = [
                _safe_conflict(conflict)
                for conflict in active_reader.session_conflicts()
            ]
        except Exception:
            conflicts = []
        try:
            for state in active_reader.session_source_states():
                session_states.append(
                    {
                        "silo": _field(state, "silo"),
                        "session_id": _field(state, "session_id"),
                        "source_instance": _field(state, "source_instance"),
                        "producer_id": _field(state, "producer_id"),
                        "complete": bool(_field(state, "complete", False)),
                        "turn_count": _field(state, "turn_count", 0),
                        "observed_at": _field(state, "observed_at"),
                    }
                )
        except Exception:
            session_states = []
    if conflicts and status in {"CURRENT", "UNKNOWN"}:
        status = "DEGRADED"

    transport = public_transport_report(config.runtime.transport)
    retrieval = {
        "required": list(required_legs),
        "optional": list(optional_legs),
        "configured": list(configured_legs),
        "lexical": {"status": lexical_status},
        "vector": {
            "status": vector_status,
            "expected_embedder_binding": expected_binding,
            "actual_embedder_binding": actual_binding,
        },
        "expected_embedder_binding": expected_binding,
        "actual_embedder_binding": actual_binding,
        "warnings": list(vector_warnings),
        "error": (
            error_payload(
                ErrorCode.VECTOR_MODEL_MISMATCH,
                "vector model binding does not match",
                field="embedder_binding",
                reason="VECTOR_MODEL_MISMATCH",
            )
            if vector_problem == "VECTOR_MODEL_MISMATCH"
            else None
        ),
    }
    freshness = {
        "index_build_id": metadata.get("index_build_id") if metadata else None,
        "built_at": metadata.get("built_at") if metadata else None,
        "status": status,
        "source_states": source_entries,
        "session_states": session_states,
        "expected_refresh_seconds": getattr(
            config.runtime, "expected_refresh_seconds", None
        ),
        "retrieval_legs": {
            "required": list(required_legs),
            "optional": list(optional_legs),
            "configured": list(configured_legs),
        },
        "embedder_bindings": [actual_binding] if actual_binding else [],
        "warnings": list(dict.fromkeys(warnings)),
    }
    try:
        health_policy_descriptor = _policy_descriptor(_policy(service))
    except Exception:
        health_policy_descriptor = {}
    parser_fingerprint, redactor_fingerprint = _parser_redactor_fingerprints(
        health_policy_descriptor
    )
    data = {
        "status": status,
        "index": {
            "available": metadata_error is None and bool(metadata),
            "build_id": metadata.get("index_build_id") if metadata else None,
            "built_at": metadata.get("built_at") if metadata else None,
            "backend": getattr(config.index, "backend", "sqlite"),
            "document_count": metadata.get("document_count") if metadata else None,
            "chunk_count": metadata.get("chunk_count") if metadata else None,
            "session_turn_count": (
                metadata.get("session_turn_count") if metadata else None
            ),
        },
        "sources": source_entries,
        "sessions": {
            "enabled": bool(getattr(config.sessions, "enabled", False)),
            "authorized_silos": list(
                getattr(config.sessions, "authorized_silos", ()) or ()
            ),
            "states": session_states,
        },
        "session_conflicts": conflicts,
        "retrieval_legs": retrieval,
        "transport": transport,
        "policy": {
            "default_policy_ref": getattr(config, "default_policy_ref", None),
            "policy_fingerprint": (
                metadata.get("policy_fingerprint")
                if metadata and metadata.get("policy_fingerprint")
                else health_policy_descriptor.get("fingerprint")
            ),
            "parser_fingerprint": parser_fingerprint,
            "redactor_fingerprint": redactor_fingerprint,
            "parser_redactor_fingerprint": parser_fingerprint,
        },
        "read_only": bool(getattr(config.runtime, "read_only", True)),
        "degraded": status == "DEGRADED",
    }
    envelope = success_envelope(data, warnings=warnings, freshness=freshness)
    if status == "UNAVAILABLE":
        error_code = (
            metadata_error.code
            if metadata_error is not None
            else ErrorCode.INDEX_UNAVAILABLE
        )
        envelope["ok"] = False
        envelope["error"] = error_payload(
            error_code,
            stable_error_message(error_code),
            retryable=True,
        )
    return envelope


def build_capabilities(service: object) -> dict[str, object]:
    """Build content-safe capability and transport negotiation data."""

    config = _config(service)
    policy = _policy(service)
    descriptor = _policy_descriptor(policy)
    presentation = _presentation(policy)
    presentation_dict = _mapping(presentation) if presentation is not None else {}
    health = build_health(service)
    connector_capabilities = _connector_capabilities(config)
    capabilities_by_source = {
        str(entry["source_instance"]): {
            key: value for key, value in entry.items() if key != "source_instance"
        }
        for entry in connector_capabilities
    }
    sources = [
        {
            "id": source.id,
            "kind": source.kind,
            "connector": source.connector,
            "enabled": bool(source.enabled),
            "required": bool(source.required),
            "connector_capabilities": capabilities_by_source.get(source.id),
        }
        for source in getattr(config, "sources", ())
    ]
    unique_connectors: dict[str, dict[str, object]] = {}
    for entry in connector_capabilities:
        connector_id = str(entry["id"])
        unique_connectors.setdefault(
            connector_id,
            {key: value for key, value in entry.items() if key != "source_instance"},
        )
    profile_ids = sorted(
        {
            str(getattr(policy_config, "builtin", "") or "custom")
            for policy_config in getattr(config, "policy_scopes", {}).values()
        }
    )
    data = {
        "contract_version": MCP_CONTRACT_VERSION,
        "core_version": CORE_VERSION,
        "config_schema_version": CONFIG_SCHEMA_VERSION,
        "document_schema_version": DOCUMENT_SCHEMA_VERSION,
        "turn_schema_version": TURN_SCHEMA_VERSION,
        "storage_schema_version": STORAGE_SCHEMA_VERSION,
        "snapshot_schema_versions": ["1.0.0", SNAPSHOT_SCHEMA_VERSION],
        "identity_map_version": IDENTITY_MAP_VERSION,
        "backend_contract_version": BACKEND_CONTRACT_VERSION,
        "tools": {
            "legacy": list(LEGACY_TOOL_NAMES),
            "structured": list(STRUCTURED_TOOL_NAMES),
        },
        "compatibility_profiles": profile_ids,
        "sources": sources,
        "connectors": list(unique_connectors.values()),
        "sessions": {
            "enabled": bool(getattr(config.sessions, "enabled", False)),
            "authorized_silos": list(
                getattr(config.sessions, "authorized_silos", ()) or ()
            ),
            "snapshot_schema_support": ["1.0.0", SNAPSHOT_SCHEMA_VERSION],
        },
        "policy": {
            "id": descriptor.get("policy_id"),
            "version": descriptor.get("version"),
            "schema_version": descriptor.get("schema_version", POLICY_SCHEMA_VERSION),
            "fingerprint": descriptor.get("fingerprint"),
            "presentation": presentation_dict,
        },
        "limits": config.limits.to_dict(),
        "features": {
            "stable_uri": True,
            "structured_errors": True,
            "freshness": True,
            "side_by_side_migration": True,
            "snapshot_integrity": True,
            "snapshot_signatures": False,
        },
        "transport": public_transport_report(config.runtime.transport),
        "health": health,
    }
    return success_envelope(
        data,
        freshness=_freshness_from_health(health),
    )


def context_capabilities_v1(service: object) -> dict[str, object]:
    """Structured capability negotiation; see ``CAPABILITIES_DOC``."""

    return build_capabilities(service)


def context_health_v1(service: object) -> dict[str, object]:
    """Structured retrieval health/freshness; see ``HEALTH_V1_DOC``."""

    return build_health(service)


__all__ = [
    "CAPABILITIES_DOC",
    "GET_DOCUMENT_V1_DOC",
    "GET_SESSION_V1_DOC",
    "HEALTH_V1_DOC",
    "KB_GET_PAGE_DOC",
    "SEARCH_CONTEXT_DOC",
    "SEARCH_V1_DOC",
    "SESSION_GET_DOC",
    "WORKSTREAM_GET_DOC",
    "build_capabilities",
    "build_health",
    "context_capabilities_v1",
    "context_get_document_v1",
    "context_get_session_v1",
    "context_health_v1",
    "context_search_v1",
    "legacy_kb_get_page",
    "legacy_search_context",
    "legacy_session_get",
    "legacy_workstream_get",
]
