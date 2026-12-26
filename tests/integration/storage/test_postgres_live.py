"""Live Postgres/pgvector connectivity check (skipped without explicit env).

Core tests never create databases or require a live Postgres server.  Set
``UNIFIED_CONTEXT_POSTGRES_DSN`` (or the configured ``dsn_env``) to enable
this read-only connectivity/extensions probe.
"""

from __future__ import annotations

import os

import pytest

DSN_ENV = "UNIFIED_CONTEXT_POSTGRES_DSN"


def test_live_postgres_connectivity_read_only() -> None:
    if not os.environ.get(DSN_ENV):
        pytest.skip("UNIFIED_CONTEXT_POSTGRES_DSN is not configured")
    from unified_context_core.storage.postgres import DBAPIClient

    client = DBAPIClient(os.environ[DSN_ENV])
    try:
        row = client.fetchone("/* uc:live_ping */ SELECT 1 AS ok", ())
        assert row is not None and int(row["ok"]) == 1
        extensions = client.fetchall(
            "/* uc:live_ext */ SELECT extname FROM pg_extension "
            "WHERE extname IN ('vector', 'pg_trgm') ORDER BY extname",
            (),
        )
        assert {str(item["extname"]) for item in extensions} <= {"vector", "pg_trgm"}
    finally:
        client.close()
