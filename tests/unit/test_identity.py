"""Identity grammar and alias resolution tests."""

from __future__ import annotations

import pytest

from unified_context_core.errors import AmbiguousAliasError
from unified_context_core.identity import (
    DocumentURI,
    IdentityMap,
    SessionURI,
    TurnURI,
    document_uri,
    parse_uri,
    session_uri,
    turn_uri,
)


def test_versioned_uri_grammar_round_trip() -> None:
    document = document_uri(
        "silo-a", "kb", "kb-main", "notes/alpha beta.md"
    )
    session = session_uri("silo-a", "session/one")
    turn = turn_uri("silo-a", "session/one", 3)
    assert document == "ucdoc:v1:silo-a:kb:kb-main:notes%2Falpha%20beta.md"
    assert session == "ucsession:v1:silo-a:session%2Fone"
    assert turn == "ucturn:v1:silo-a:session%2Fone:3"
    for value, expected in (
        (document, DocumentURI),
        (session, SessionURI),
        (turn, TurnURI),
    ):
        parsed = parse_uri(value)
        assert isinstance(parsed, expected)
        round_trip = getattr(parsed, "to_uri", None)
        if callable(round_trip):
            assert round_trip() == value
    with pytest.raises(Exception):
        parse_uri("ucdoc:v1:silo-a:kb:kb-main:bad%2")
    with pytest.raises(Exception):
        turn_uri("silo-a", "session/one", -1)


def test_ambiguous_alias_fails_closed() -> None:
    mapping = IdentityMap()
    first = document_uri("silo-a", "kb", "kb-main", "a")
    second = document_uri("silo-a", "kb", "kb-main", "b")
    mapping.register_uri(first)
    mapping.register_uri(second)
    mapping.register_alias("shared-alias", first)
    mapping.register_alias("shared-alias", second)
    with pytest.raises(AmbiguousAliasError) as excinfo:
        mapping.resolve("shared-alias")
    payload = excinfo.value.to_dict()
    assert payload["error"]["code"] == "AMBIGUOUS_DOCUMENT"
    assert "shared-alias" not in str(payload)
    assert mapping.resolve(first) == parse_uri(first)
