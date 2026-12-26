"""Policy text search configuration grammar tests."""

from __future__ import annotations

import pytest

from unified_context_core.policy.base import validate_text_search_config


def test_text_search_config_accepts_dotted_and_hyphenated_names() -> None:
    assert validate_text_search_config("english") == "english"
    assert validate_text_search_config("pg_catalog.english") == "pg_catalog.english"
    assert validate_text_search_config("my-cfg") == "my-cfg"
    assert validate_text_search_config("pg_catalog.english_v2") == "pg_catalog.english_v2"


@pytest.mark.parametrize(
    "value",
    ("", "ENGLISH", "1abc", "a.b.c", "bad config!", "english;drop", "pg..english"),
)
def test_text_search_config_rejects_invalid_names(value: str) -> None:
    with pytest.raises(ValueError):
        validate_text_search_config(value)
