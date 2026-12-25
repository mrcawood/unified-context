"""Query/limit validation before storage access."""

from __future__ import annotations

from dataclasses import dataclass
import unicodedata

from ..errors import CoreError, ErrorCode
from ..models import LimitsConfig
from .lexical import LexicalQuery, build_lexical_query


@dataclass(frozen=True)
class ValidatedQuery:
    text: str
    limit: int
    lexical: LexicalQuery

    def to_dict(self) -> dict[str, object]:
        return {
            "text": self.text,
            "limit": self.limit,
            "lexical": self.lexical.to_dict(),
        }


def _invalid(message: str, field_name: str, reason: str) -> CoreError:
    return CoreError(
        ErrorCode.INVALID_ARGUMENT,
        message,
        field_name=field_name,
        reason=reason,
    )


def validate_query_text(query: object, limits: LimitsConfig) -> str:
    if not isinstance(query, str):
        raise _invalid("query must be a string", "query", "QUERY_TYPE")
    if len(query) > limits.max_query_chars:
        raise _invalid("query exceeds the contract limit", "query", "QUERY_TOO_LONG")
    for char in query:
        if unicodedata.category(char) in {"Cc", "Cs"}:
            raise _invalid(
                "query contains a control character",
                "query",
                "QUERY_CONTROL_CHARACTER",
            )
    return " ".join(query.split())


def validate_limit(limit: object, limits: LimitsConfig) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise _invalid("limit must be an integer", "limit", "LIMIT_TYPE")
    if limit < 1:
        raise _invalid("limit must be >= 1", "limit", "LIMIT_RANGE")
    if limit > limits.max_limit:
        raise _invalid("limit exceeds the contract maximum", "limit", "LIMIT_RANGE")
    return limit


def validate_query(
    query: object,
    limit: object,
    limits: LimitsConfig,
    policy: object,
) -> ValidatedQuery:
    text = validate_query_text(query, limits)
    validated_limit = validate_limit(limit, limits)
    return ValidatedQuery(
        text=text,
        limit=validated_limit,
        lexical=build_lexical_query(text, policy),
    )


__all__ = [
    "ValidatedQuery",
    "validate_limit",
    "validate_query",
    "validate_query_text",
]