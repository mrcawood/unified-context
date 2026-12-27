"""Real stdio FastMCP server for the portable core contract."""

from __future__ import annotations

import argparse
import threading
from typing import Callable, Sequence

from ..api import ContextService
from ..config import load_config
from ..errors import CoreError, ErrorCode
from . import tools as tool_impl
from .transport_security import validate_transport_security

try:
    from mcp.server.fastmcp import FastMCP
except ImportError:  # pragma: no cover - exercised only without runtime extra
    FastMCP = None  # type: ignore[assignment]


def build_server(
    service_factory: ContextService | Callable[[], ContextService],
    *,
    name: str = "unified-context-core",
):
    """Create a FastMCP server with the four legacy and five structured tools."""

    if FastMCP is None:
        raise RuntimeError("mcp is not installed")

    resolved_service: ContextService | None
    service_resolved = False
    service_lock = threading.Lock()
    if callable(service_factory):
        resolved_service = None

        def service() -> ContextService:
            nonlocal resolved_service, service_resolved
            with service_lock:
                if not service_resolved:
                    resolved_service = service_factory()
                    service_resolved = True
                return resolved_service
    else:
        resolved_service = service_factory
        service_resolved = True

        def service() -> ContextService:
            return resolved_service  # type: ignore[return-value]

    mcp = FastMCP(name)

    def search_context(
        query: str, limit: int = 10, verbosity: int = 2
    ) -> str:
        """Search the configured local context corpus (KB/Markdown, Git
        history, workstreams, and optional session projections). Use for
        bounded retrieval before drill-down. Returns a string dossier with
        bounded snippets, provenance/freshness labels, and presentation
        metadata; ambiguity is explicit and session history is optional.
        verbosity defaults to 2 (at most 5 hits, allowed 0-5)."""

        return tool_impl.legacy_search_context(
            service(), query, limit, verbosity
        )

    def kb_get_page(path: str) -> str:
        """Fetch one full document from the configured local corpus by stable
        URI or unique legacy alias. Returns a string containing source,
        presentation path, temporal/status/updated metadata, body, and
        provenance/freshness; ambiguous aliases return a stable error instead
        of a first match.
        """

        return tool_impl.legacy_kb_get_page(service(), path)

    def workstream_get(name: str) -> str:
        """Fetch a workstream from the configured local corpus by validated ID,
        directory name, Jira key, or unique title. Returns a string with
        provenance/freshness and notes; missing or ambiguous names return
        stable errors without exposing configured roots.
        """

        return tool_impl.legacy_workstream_get(service(), name)

    def session_get(session_id: str, turn_index: int | None = None) -> str:
        """Fetch optional session history from the configured local corpus
        projection by legacy session ID, or one turn when turn_index is
        supplied. Returns a string of prompt/summary/files/artifacts fields
        with silo provenance/freshness; sessions are optional, failures are
        explicit, and ambiguous silos are never merged.
        """

        return tool_impl.legacy_session_get(service(), session_id, turn_index)

    def context_capabilities_v1() -> dict:
        """Report local MCP contract versions, tools, source instances,
        policy/limits, session capability, transport security flags, and
        health/freshness for the configured corpus. Use this read-only call
        for capability negotiation; output excludes roots, bind addresses,
        credentials, and raw queries.
        """

        return tool_impl.context_capabilities_v1(service())

    def context_health_v1() -> dict:
        """Report local index availability/build identity for the configured
        corpus, per-source and per-silo freshness, safe session conflicts,
        policy/parser/redactor fingerprints, retrieval-leg health, and
        transport flags. Use this read-only call to detect degraded or
        unavailable retrieval; output contains no private paths, hostnames,
        credentials, raw logs, or bind addresses.
        """

        return tool_impl.context_health_v1(service())

    def context_search_v1(
        query: str,
        limit: int = 10,
        source_kinds: list[str] | None = None,
        include_sessions: bool = True,
        session_silos: list[str] | None = None,
        verbosity: int = 2,
    ) -> dict:
        """Run bounded structured retrieval over the configured local corpus
        with optional source-kind and session-silo filters. Returns normalized
        hits with bounded excerpts (no full bodies), presentation/omission
        metadata, a selected text dossier, policy metadata, warnings, and
        freshness; verbosity defaults to 2 (at most 5 hits, allowed 0-5)."""

        return tool_impl.context_search_v1(
            service(),
            query,
            limit,
            source_kinds,
            include_sessions,
            session_silos,
            verbosity,
        )

    def context_get_document_v1(uri: str) -> dict:
        """Fetch one full normalized document from the configured corpus by
        exact stable document URI. Returns structured document data plus
        contract/core versions, warnings, and freshness; misses and ambiguity
        use sanitized stable errors without private paths.
        """

        return tool_impl.context_get_document_v1(service(), uri)

    def context_get_session_v1(
        silo: str,
        session_id: str,
        turn_index: int | None = None,
    ) -> dict:
        """Fetch optional session history from the configured corpus using an
        explicit silo and session ID, optionally one turn. Returns normalized
        turns with provenance/freshness or stable
        CAPABILITY_DISABLED/NOT_FOUND/AMBIGUOUS_SESSION_SOURCE errors; content
        is never merged across silos.
        """

        return tool_impl.context_get_session_v1(
            service(), silo, session_id, turn_index
        )

    for function in (
        search_context,
        kb_get_page,
        workstream_get,
        session_get,
        context_capabilities_v1,
        context_health_v1,
        context_search_v1,
        context_get_document_v1,
        context_get_session_v1,
    ):
        mcp.tool()(function)

    original_run = mcp.run

    def run_with_cleanup(*args, **kwargs):
        try:
            return original_run(*args, **kwargs)
        finally:
            if service_resolved:
                tool_impl.close_reader(resolved_service)

    mcp.run = run_with_cleanup  # type: ignore[method-assign]
    return mcp


create_server = build_server


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="unified-context-core-mcp")
    parser.add_argument("--config", required=True, help="path to core config JSON")
    parser.add_argument(
        "--backend-registry",
        default="builtin:sqlite",
        help="explicit backend registry (default: builtin:sqlite)",
    )
    args = parser.parse_args(argv)
    service = ContextService.from_config(
        args.config,
        registry_spec=args.backend_registry,
    )
    transport = service.config.runtime.transport
    validated = validate_transport_security(transport)
    server = build_server(service)
    try:
        if validated.mode == "stdio":
            server.run(transport="stdio")
            return 0
        if validated.mode == "loopback":
            server.settings.host = validated.bind_address or "127.0.0.1"
            server.run(transport="streamable-http")
            return 0
        raise CoreError(
            ErrorCode.POLICY_VIOLATION,
            "non-loopback serving requires an adapter-local authenticator",
            field_name="runtime.transport",
            reason="AUTHN_UNRESOLVED",
        )
    finally:
        tool_impl.close_reader(service)


if __name__ == "__main__":  # pragma: no cover - exercised via subprocess
    raise SystemExit(main())
