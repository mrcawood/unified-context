"""Upstream MCP adapter wrapping the core 9-tool surface and aliases.

The adapter owns adapter-local concerns only: loopback bearer verification,
backend-resolved reader injection, request timeout and bounded errors,
content-free audit, tool disposition aliases, and loopback-only serving.
Ranking, retrieval, contracts, and error sanitization stay in the core.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import sys
from typing import Callable, Sequence

from ..errors import CoreError, ErrorCode
from ..mcp import tools as tool_impl
from ..mcp.schemas import STRUCTURED_TOOL_NAMES, error_envelope
from ..telemetry.sink import NullTelemetrySink, build_telemetry_sink
from ..telemetry.writers import config_fingerprint, policy_fingerprint
from .asgi import BearerAuthMiddleware
from .audit import StructuredAuditLog
from .auth import FileTokenAuthenticator
from .compat import (
    compatibility_index_stats,
    compatibility_session_inventory,
)
from .config import (
    AdapterConfig,
    load_adapter_config,
    validate_loopback_transport,
)
from .dispatch import AdapterToolRunner
from .disposition import (
    adapter_surface,
    alias_map,
    served_tool_names,
)
from .service import AdapterService, create_adapter_service

try:
    from mcp.server.fastmcp import FastMCP
except ImportError:  # pragma: no cover - exercised only without runtime extra
    FastMCP = None  # type: ignore[assignment]

ADAPTER_NAME = "unified-context-adapter"
ADAPTER_INSTRUCTIONS = (
    "Bounded local context retrieval over the configured core corpus. "
    "Core tools expose normalized results, provenance, freshness, and typed "
    "errors. Compatibility aliases preserve incumbent tool names during the "
    "dual-run and do not return content-free audit fields. Sessions remain "
    "disabled unless the core config explicitly enables them."
)


@dataclass
class AdapterRuntime:
    config: AdapterConfig
    service: AdapterService
    authenticator: FileTokenAuthenticator
    audit: StructuredAuditLog

    @classmethod
    def load(
        cls,
        path: str | Path,
        *,
        clock: Callable[[], object] | None = None,
        registry: object = None,
    ) -> "AdapterRuntime":
        config = load_adapter_config(path)
        if config.auth is None:
            raise CoreError(
                ErrorCode.POLICY_VIOLATION,
                "adapter authentication is not configured",
                field_name="auth",
                reason="AUTH_TOKEN_FILE_REQUIRED",
            )
        authenticator = FileTokenAuthenticator.from_file(
            config.token_file,
            realm=config.auth.realm,
            clock=clock,  # type: ignore[arg-type]
        )
        service = create_adapter_service(config, registry=registry)  # type: ignore[arg-type]
        try:
            telemetry_sink = build_telemetry_sink(
                service.config.telemetry, start_worker=True
            )
        except Exception:
            telemetry_sink = NullTelemetrySink("TELEMETRY_STORE_UNAVAILABLE")
        audit = StructuredAuditLog(
            config.audit.path,
            telemetry_sink=telemetry_sink,
            config_fingerprint=config_fingerprint(service.config),
            policy_fingerprint=policy_fingerprint(service.policy),
        )
        return cls(
            config=config,
            service=service,
            authenticator=authenticator,
            audit=audit,
        )

    @property
    def session_enabled(self) -> bool:
        return bool(
            getattr(
                getattr(self.service.config, "sessions", None),
                "enabled",
                False,
            )
        )

    def enabled_tool_names(self) -> tuple[str, ...]:
        if not self.config.tools.aliases:
            from .disposition import CORE_TOOL_NAMES

            return tuple(CORE_TOOL_NAMES)
        return served_tool_names(
            enable_session_inventory=(
                self.config.tools.enable_session_inventory_alias
            )
        )

    def public_status(self) -> dict[str, object]:
        surface = adapter_surface(
            enable_session_inventory=(
                self.config.tools.aliases
                and self.config.tools.enable_session_inventory_alias
            )
        )
        if not self.config.tools.aliases:
            surface["aliases"] = {}
            from .disposition import CORE_TOOL_NAMES

            surface["served_tools"] = list(CORE_TOOL_NAMES)
        return {
            "ok": True,
            "adapter": ADAPTER_NAME,
            "config": self.config.public_dict(),
            "backend": str(self.service.config.index.backend),
            "sessions_enabled": self.session_enabled,
            "tools": surface,
        }

    def close(self) -> None:
        try:
            self.service.close()
        finally:
            close_audit = getattr(self.audit, "close", None)
            if callable(close_audit):
                close_audit()


def _session_disabled_structured() -> dict[str, object]:
    return error_envelope(
        ErrorCode.CAPABILITY_DISABLED,
        "sessions are disabled",
        field="sessions",
        reason="CAPABILITY_DISABLED",
    )


def _sessions_enabled(service: object) -> bool:
    config = getattr(service, "config", None)
    sessions = getattr(config, "sessions", None)
    return bool(getattr(sessions, "enabled", False))


def build_adapter_server(runtime: AdapterRuntime) -> object:
    """Create a FastMCP server with 9 core tools plus disposition aliases."""

    if FastMCP is None:
        raise RuntimeError("mcp is not installed")

    transport = validate_loopback_transport(
        runtime.config.transport.mode,
        runtime.config.transport.bind_address,
        runtime.config.transport.port,
    )
    mcp = FastMCP(
        ADAPTER_NAME,
        instructions=ADAPTER_INSTRUCTIONS,
        host=transport.bind_address,
        port=transport.port,
        streamable_http_path="/mcp",
    )
    service = runtime.service
    runner = AdapterToolRunner(
        service,
        runtime.audit,
        timeout_ms=runtime.config.limits.request_timeout_ms,
    )

    def register(name: str, function: object, doc: str) -> None:
        function.__name__ = name  # type: ignore[attr-defined]
        function.__doc__ = doc  # type: ignore[attr-defined]
        mcp.tool()(function)

    # --- Core legacy tools (4) -------------------------------------------
    def search_context(
        query: str, limit: int = 10, verbosity: int = 2
    ) -> str:
        return runner.invoke(
            "search_context",
            lambda: tool_impl.legacy_search_context(
                service, query, limit, verbosity
            ),
            legacy=True,
        )  # type: ignore[return-value]

    register("search_context", search_context, tool_impl.SEARCH_CONTEXT_DOC)

    def kb_get_page(path: str) -> str:
        return runner.invoke(
            "kb_get_page",
            lambda: tool_impl.legacy_kb_get_page(service, path),
            legacy=True,
        )  # type: ignore[return-value]

    register("kb_get_page", kb_get_page, tool_impl.KB_GET_PAGE_DOC)

    def workstream_get(name: str) -> str:
        return runner.invoke(
            "workstream_get",
            lambda: tool_impl.legacy_workstream_get(service, name),
            legacy=True,
        )  # type: ignore[return-value]

    register("workstream_get", workstream_get, tool_impl.WORKSTREAM_GET_DOC)

    def session_get(session_id: str, turn_index: int | None = None) -> str:
        def call() -> str:
            if not _sessions_enabled(service):
                return "Error: CAPABILITY_DISABLED: sessions are disabled"
            return tool_impl.legacy_session_get(service, session_id, turn_index)

        return runner.invoke("session_get", call, legacy=True)  # type: ignore[return-value]

    register("session_get", session_get, tool_impl.SESSION_GET_DOC)

    # --- Core structured tools (5) ---------------------------------------
    def context_capabilities_v1() -> dict:
        return runner.invoke(  # type: ignore[return-value]
            "context_capabilities_v1",
            lambda: tool_impl.context_capabilities_v1(service),
        )

    register(
        "context_capabilities_v1",
        context_capabilities_v1,
        tool_impl.CAPABILITIES_DOC,
    )

    def context_health_v1() -> dict:
        return runner.invoke(  # type: ignore[return-value]
            "context_health_v1",
            lambda: tool_impl.context_health_v1(service),
        )

    register("context_health_v1", context_health_v1, tool_impl.HEALTH_V1_DOC)

    def context_search_v1(
        query: str,
        limit: int = 10,
        source_kinds: list[str] | None = None,
        include_sessions: bool = True,
        session_silos: list[str] | None = None,
        verbosity: int = 2,
    ) -> dict:
        return runner.invoke(  # type: ignore[return-value]
            "context_search_v1",
            lambda: tool_impl.context_search_v1(
                service,
                query,
                limit,
                source_kinds,
                include_sessions,
                session_silos,
                verbosity,
            ),
        )

    register("context_search_v1", context_search_v1, tool_impl.SEARCH_V1_DOC)

    def context_get_document_v1(uri: str) -> dict:
        return runner.invoke(  # type: ignore[return-value]
            "context_get_document_v1",
            lambda: tool_impl.context_get_document_v1(service, uri),
        )

    register(
        "context_get_document_v1",
        context_get_document_v1,
        tool_impl.GET_DOCUMENT_V1_DOC,
    )

    def context_get_session_v1(
        silo: str,
        session_id: str,
        turn_index: int | None = None,
    ) -> dict:
        def call() -> dict:
            if not _sessions_enabled(service):
                return _session_disabled_structured()
            return tool_impl.context_get_session_v1(
                service, silo, session_id, turn_index
            )

        return runner.invoke("context_get_session_v1", call)  # type: ignore[return-value]

    register(
        "context_get_session_v1",
        context_get_session_v1,
        tool_impl.GET_SESSION_V1_DOC,
    )

    # --- Compatibility aliases per disposition table ---------------------
    if runtime.config.tools.aliases:
        aliases = alias_map(
            enable_session_inventory=(
                runtime.config.tools.enable_session_inventory_alias
            )
        )

        if "search_homelab_kb" in aliases:
            def search_homelab_kb(
                query: str,
                project: str | None = None,
                status: str | None = None,
                limit: int = 8,
                verbosity: int = 2,
            ) -> str:
                del project, status
                return runner.invoke(
                    "search_homelab_kb",
                    lambda: tool_impl.legacy_search_context(
                        service, query, limit, verbosity
                    ),
                    legacy=True,
                )  # type: ignore[return-value]

            register(
                "search_homelab_kb",
                search_homelab_kb,
                "Compatibility alias for search_context returning the string "
                "dossier. Legacy project/status filters are accepted for "
                "signature compatibility and are not applied by the core.",
            )

        if "get_homelab_doc" in aliases:
            def get_homelab_doc(
                source_path: str, source_repo: str = "REDACTED"
            ) -> str:
                del source_repo
                return runner.invoke(
                    "get_homelab_doc",
                    lambda: tool_impl.legacy_kb_get_page(service, source_path),
                    legacy=True,
                )  # type: ignore[return-value]

            register(
                "get_homelab_doc",
                get_homelab_doc,
                "Compatibility alias for kb_get_page. Fetches by stable URI or "
                "unique legacy alias; ambiguous aliases fail closed. The legacy "
                "source_repo argument is accepted for signature compatibility.",
            )

        if "kb_index_stats" in aliases:
            def kb_index_stats() -> str:
                return runner.invoke(
                    "kb_index_stats",
                    lambda: compatibility_index_stats(service),
                    legacy=True,
                )  # type: ignore[return-value]

            register(
                "kb_index_stats",
                kb_index_stats,
                "Compatibility wrapper over context_health_v1 returning JSON "
                "with document/chunk/session counts, build id, last success, "
                "and git lag versus HEAD. Content-free; no paths or bodies.",
            )

        if "session_inventory" in aliases:
            def session_inventory(
                host: str | None = None,
                kind: str | None = None,
                year: int | None = None,
            ) -> str:
                return runner.invoke(
                    "session_inventory",
                    lambda: compatibility_session_inventory(
                        service, host=host, kind=kind, year=year
                    ),
                    legacy=True,
                )  # type: ignore[return-value]

            register(
                "session_inventory",
                session_inventory,
                "Post-WP-H compatibility alias for session discovery. Returns "
                "aggregate content-free session counts only when sessions are "
                "enabled; otherwise returns a typed CAPABILITY_DISABLED error.",
            )

    return mcp


def build_adapter_app(runtime: AdapterRuntime, *, server: object = None) -> object:
    """Return the loopback ASGI app with bearer auth middleware."""

    active_server = server or build_adapter_server(runtime)
    raw_app = active_server.streamable_http_app()  # type: ignore[attr-defined]
    transport = validate_loopback_transport(
        runtime.config.transport.mode,
        runtime.config.transport.bind_address,
        runtime.config.transport.port,
    )
    if active_server.settings.host != transport.bind_address:  # type: ignore[attr-defined]
        active_server.settings.host = transport.bind_address  # type: ignore[attr-defined]
    if active_server.settings.port != transport.port:  # type: ignore[attr-defined]
        active_server.settings.port = transport.port  # type: ignore[attr-defined]
    return BearerAuthMiddleware(
        raw_app,
        runtime.authenticator,
        runtime.audit,
        realm=runtime.config.auth.realm if runtime.config.auth else "unified-context",
        max_request_bytes=runtime.config.limits.max_request_bytes,
    )


def serve_adapter(
    runtime: AdapterRuntime,
    *,
    runner: Callable[..., object] | None = None,
) -> None:
    """Serve the adapter on a validated loopback address only."""

    transport = validate_loopback_transport(
        runtime.config.transport.mode,
        runtime.config.transport.bind_address,
        runtime.config.transport.port,
    )
    server = build_adapter_server(runtime)
    server.settings.host = transport.bind_address  # type: ignore[attr-defined]
    server.settings.port = transport.port  # type: ignore[attr-defined]
    app = build_adapter_app(runtime, server=server)
    if runner is None:
        import uvicorn

        runner = uvicorn.run
    try:
        runner(
            app,
            host=transport.bind_address,
            port=transport.port,
            log_level="info",
        )
    finally:
        runtime.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="unified-context-adapter")
    parser.add_argument(
        "--config", required=True, help="path to adapter config JSON"
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="validate config/token file and print the content-safe surface",
    )
    args = parser.parse_args(argv)
    runtime: AdapterRuntime | None = None
    try:
        runtime = AdapterRuntime.load(args.config)
        if args.check_config:
            sys.stdout.write(
                json.dumps(runtime.public_status(), sort_keys=True) + "\n"
            )
            return 0
        serve_adapter(runtime)
        return 0
    except CoreError as exc:
        sys.stderr.write(
            json.dumps(
                {
                    "ok": False,
                    "error": {
                        "code": str(exc.code),
                        "message": exc.payload.message,
                        "reason": exc.reason,
                    },
                },
                sort_keys=True,
            )
            + "\n"
        )
        return 2
    except Exception:
        sys.stderr.write(
            json.dumps(
                {
                    "ok": False,
                    "error": {
                        "code": "INTERNAL",
                        "message": "adapter operation failed",
                    },
                },
                sort_keys=True,
            )
            + "\n"
        )
        return 2
    finally:
        if runtime is not None:
            runtime.close()


__all__ = [
    "ADAPTER_NAME",
    "AdapterRuntime",
    "build_adapter_app",
    "build_adapter_server",
    "main",
    "serve_adapter",
]

if __name__ == "__main__":  # pragma: no cover - module entry
    raise SystemExit(main())
