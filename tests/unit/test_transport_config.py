"""Transport configuration matrix tests."""

from __future__ import annotations

import pytest

from unified_context_core.config import validate_transport_matrix
from unified_context_core.errors import CoreError
from unified_context_core.models import ClientScope, TransportConfig


def _valid_non_loopback() -> TransportConfig:
    return TransportConfig(
        mode="non-loopback",
        bind_address="192.0.2.20",
        named_consumer="consumer-a",
        authn_ref="authn-local",
        client_scopes=(
            ClientScope("client-a", ("kb-main",), ("context_search_v1",)),
        ),
    )


def test_non_loopback_requires_all_controls() -> None:
    validate_transport_matrix(TransportConfig())
    validate_transport_matrix(
        TransportConfig(mode="loopback", bind_address="::1")
    )
    validate_transport_matrix(_valid_non_loopback())
    invalid = (
        TransportConfig(mode="stdio", bind_address="127.0.0.1"),
        TransportConfig(mode="loopback", bind_address="0.0.0.0"),
        TransportConfig(mode="loopback", bind_address="192.0.2.20"),
        TransportConfig(mode="non-loopback"),
        TransportConfig(
            mode="non-loopback",
            bind_address="192.0.2.20",
            named_consumer="consumer-a",
            client_scopes=(ClientScope("client-a", ("kb-main",), ("t",)),),
        ),
        TransportConfig(
            mode="non-loopback",
            bind_address="192.0.2.20",
            named_consumer="consumer-a",
            authn_ref="authn-local",
        ),
        TransportConfig(audit_content=True),
        TransportConfig(allow_wildcard_bind=True),
    )
    for transport in invalid:
        with pytest.raises(CoreError) as excinfo:
            validate_transport_matrix(transport)
        assert excinfo.value.reason == "TRANSPORT_CROSS_FIELD_INVALID"
    wildcard = TransportConfig(
        mode="non-loopback",
        bind_address="0.0.0.0",
        named_consumer="consumer-a",
        authn_ref="authn-local",
        allow_wildcard_bind=True,
        client_scopes=(
            ClientScope("client-a", ("kb-main",), ("context_search_v1",)),
        ),
    )
    validate_transport_matrix(wildcard)
