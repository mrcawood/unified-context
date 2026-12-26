"""Transport authn/authz/audit/content-safety tests."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from unified_context_core.conformance.runner import load_profile
from unified_context_core.errors import CoreError
from unified_context_core.mcp import tools
from unified_context_core.mcp.transport_security import (
    AuthorizationPolicy,
    FakeCallerAuthenticator,
    assert_content_free_audit,
    build_audit_record,
    non_disclosure_error,
    public_transport_report,
    validate_transport_security,
)
from unified_context_core.models import ClientScope, TransportConfig


def _non_loopback() -> TransportConfig:
    return TransportConfig(
        mode="non-loopback",
        bind_address="192.0.2.20",
        named_consumer="consumer-a",
        authn_ref="authn-local",
        client_scopes=(
            ClientScope(
                "client-a",
                ("kb-main",),
                ("context_search_v1",),
                session_silos=("silo-a",),
            ),
        ),
    )


def test_transport_matrix_and_pre_socket_failure() -> None:
    calls = []

    def socket_factory(*args, **kwargs):  # pragma: no cover - must not run
        calls.append((args, kwargs))
        raise AssertionError("listener created before validation")

    validated = validate_transport_security(
        _non_loopback(),
        authn_resolver=lambda ref: FakeCallerAuthenticator(
            {"synthetic-token": "client-a"}
        ),
        socket_factory=socket_factory,
    )
    assert validated.mode == "non-loopback"
    assert validated.authn_enabled and validated.authz_enabled
    assert calls == []
    for invalid in (
        TransportConfig(mode="loopback", bind_address="0.0.0.0"),
        TransportConfig(mode="non-loopback"),
        TransportConfig(audit_content=True),
        TransportConfig(mode="loopback", bind_address="127.0.0.1", audit_content=True),
    ):
        with pytest.raises(CoreError):
            validate_transport_security(
                invalid,
                authn_resolver=lambda ref: FakeCallerAuthenticator({}),
                socket_factory=socket_factory,
            )
    with pytest.raises(CoreError) as excinfo:
        validate_transport_security(_non_loopback(), socket_factory=socket_factory)
    assert excinfo.value.reason == "AUTHN_UNRESOLVED"
    assert calls == []
    loopback = validate_transport_security(
        TransportConfig(mode="loopback", bind_address="127.0.0.1")
    )
    assert loopback.listener_required is True
    assert loopback.bind_address == "127.0.0.1"
    stdio = validate_transport_security(TransportConfig())
    assert stdio.listener_required is False
    assert stdio.bind_address is None
    assert public_transport_report(_non_loopback()) == {
        "mode": "non-loopback",
        "authn_enabled": True,
        "authz_enabled": True,
        "audit_content": False,
        "scoped_client_count": 1,
    }


def test_authz_scope_intersection_and_non_disclosure() -> None:
    policy = AuthorizationPolicy(_non_loopback())
    allowed = policy.authorize(
        "client-a",
        "context_search_v1",
        requested_sources=("kb-main", "private-source"),
        requested_silos=("silo-a", "silo-b"),
        available_sources=("kb-main", "private-source"),
        available_silos=("silo-a", "silo-b"),
    )
    assert allowed.allowed
    assert allowed.source_instances == ("kb-main",)
    assert allowed.session_silos == ("silo-a",)
    denied = policy.authorize(
        "client-a",
        "context_search_v1",
        requested_sources=("private-source",),
        available_sources=("private-source",),
    )
    missing = policy.authorize(
        "unknown-client",
        "context_search_v1",
        requested_sources=("private-source",),
        available_sources=("private-source",),
    )
    assert not denied.allowed and not missing.allowed
    assert denied.error == missing.error == non_disclosure_error()
    assert "private-source" not in json.dumps(denied.error)
    ungranted_tool = policy.authorize(
        "client-a", "context_get_document_v1", available_sources=("kb-main",)
    )
    assert not ungranted_tool.allowed


def test_audit_is_content_free_and_capabilities_hide_private_transport(
    tmp_path: Path,
) -> None:
    record = build_audit_record(
        {
            "timestamp": "2026-12-21T00:00:00+00:00",
            "client_id": "client-a",
            "tool": "context_search_v1",
            "source_instances": ["kb-main"],
            "silo": "silo-a",
            "outcome": "OK",
            "latency_ms": 1,
            "index_build_id": "build-synthetic",
            "query": "raw private query",
            "body": "private body",
            "path": "/synthetic/private/root",
            "secret": "credential-value",
            "host": "private-host",
        }
    )
    assert not any(
        key in record for key in ("query", "body", "path", "secret", "host")
    )
    assert_content_free_audit(record)
    with pytest.raises(ValueError):
        assert_content_free_audit({**record, "query": "raw private query"})

    config = SimpleNamespace(
        config_version="1.0.0",
        silo="silo-a",
        index=SimpleNamespace(path=tmp_path / "missing.db", backend="sqlite"),
        sources=(SimpleNamespace(id="kb-main", kind="kb", connector="builtin", enabled=True, required=True),),
        policy_scopes={"default": SimpleNamespace(builtin="generic-v1", path=None, retrieval_legs=SimpleNamespace(required=("lexical",), optional=()))},
        default_policy_ref="default",
        limits=SimpleNamespace(to_dict=lambda: {"max_limit": 50}),
        runtime=SimpleNamespace(transport=_non_loopback(), expected_refresh_seconds=None),
        sessions=SimpleNamespace(enabled=False, authorized_silos=()),
    )
    service = SimpleNamespace(
        core=SimpleNamespace(config=config),
        policy=load_profile("generic-v1").policy,
        reader=lambda: (_ for _ in ()).throw(CoreError(__import__("unified_context_core.errors", fromlist=["ErrorCode"]).ErrorCode.INDEX_UNAVAILABLE, "index is unavailable")),
    )
    envelope = tools.context_capabilities_v1(service)
    assert envelope["ok"] is True
    serialized = json.dumps(envelope)
    assert "192.0.2.20" not in serialized
    assert "authn-local" not in serialized
    assert "consumer-a" not in serialized
    assert envelope["data"]["transport"]["mode"] == "non-loopback"


def test_health_freshness_conflicts_and_retrieval_legs(tmp_path: Path) -> None:
    from unified_context_core.mcp.tools import build_health

    config = SimpleNamespace(
        config_version="1.0.0",
        silo="silo-a",
        index=SimpleNamespace(path=tmp_path / "missing.db", backend="sqlite"),
        sources=(
            SimpleNamespace(
                id="kb-main",
                kind="kb",
                connector="builtin",
                enabled=True,
                required=True,
                expected_refresh_seconds=None,
            ),
        ),
        policy_scopes={
            "default": SimpleNamespace(
                builtin="generic-v1",
                path=None,
                retrieval_legs=SimpleNamespace(required=("lexical",), optional=()),
            )
        },
        default_policy_ref="default",
        limits=SimpleNamespace(to_dict=lambda: {"max_limit": 50}),
        runtime=SimpleNamespace(transport=TransportConfig(), expected_refresh_seconds=None),
        sessions=SimpleNamespace(enabled=False, authorized_silos=()),
    )
    metadata = {
        "index_build_id": "build-synthetic",
        "built_at": "2026-01-01T00:00:00+00:00",
        "source_states": [
            {
                "source_instance": "kb-main",
                "status": "OK",
                "record_count": 1,
                "error_codes": [],
                "refresh_owner": None,
                "expected_refresh_seconds": None,
                "freshness_deadline": None,
                "completed_at": "2026-01-01T00:00:00+00:00",
                "completeness": {"complete": True, "coverage": "full"},
                "counters": {"scanned": 1, "indexed": 1},
            }
        ],
        "retrieval_legs": {
            "required": ["lexical"],
            "optional": [],
            "configured": ["lexical"],
        },
        "embedder_bindings": [],
        "document_count": 1,
        "session_turn_count": 0,
        "degraded": False,
        "warnings": [],
    }
    conflict = SimpleNamespace(
        silo="silo-a",
        session_id="session-conflict",
        source_instances=("source-a", "source-b"),
        producer_ids=("producer-a", "producer-b"),
        content_sha256_values=("a" * 64, "b" * 64),
        reason="AMBIGUOUS_SESSION_SOURCE",
        detected_at="2026-01-01T00:00:00+00:00",
    )
    reader = SimpleNamespace(
        metadata=lambda: metadata,
        session_source_states=lambda: (),
        session_conflicts=lambda: (conflict,),
        all_documents=lambda: (),
    )
    service = SimpleNamespace(
        core=SimpleNamespace(config=config),
        policy=load_profile("generic-v1").policy,
        reader=lambda: reader,
        metadata=lambda: metadata,
    )
    health = build_health(service)
    assert health["freshness"]["status"] == "DEGRADED"
    assert health["data"]["session_conflicts"] == [
        {
            "silo": "silo-a",
            "session_id": "session-conflict",
            "source_instances": ["source-a", "source-b"],
            "producer_ids": ["producer-a", "producer-b"],
            "content_sha256_values": ["a" * 64, "b" * 64],
            "reason": "AMBIGUOUS_SESSION_SOURCE",
            "detected_at": "2026-01-01T00:00:00+00:00",
        }
    ]
    assert health["data"]["retrieval_legs"]["required"] == ["lexical"]
