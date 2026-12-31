"""Synthetic server surface description; no listener is started."""

CORE_TOOL_NAMES = (
    "search_context",
    "kb_get_page",
    "workstream_get",
    "session_get",
    "context_capabilities_v1",
    "context_health_v1",
    "context_search_v1",
    "context_get_document_v1",
    "context_get_session_v1",
)


def tool_names() -> tuple[str, ...]:
    return CORE_TOOL_NAMES
