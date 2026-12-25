"""Core formatting package."""

from .dossier import (
    MAX_TOKENS,
    TRUNCATION_MARKER,
    estimate_tokens,
    format_dossier,
    truncate_to_token_budget,
)

__all__ = [
    "MAX_TOKENS",
    "TRUNCATION_MARKER",
    "estimate_tokens",
    "format_dossier",
    "truncate_to_token_budget",
]
