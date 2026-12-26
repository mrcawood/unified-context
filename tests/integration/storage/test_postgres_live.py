"""Live Postgres/pgvector connectivity checks (skipped without explicit env).

Core tests never create databases or require a live Postgres server.  Set
``UNIFIED_CONTEXT_POSTGRES_DSN`` (or the configured ``dsn_env``) to enable
these read-only probes against an operator-provided target.  No schema,
database, or role is created here.

The offline suite covers control flow only; these live probes assert the
required extensions are present, that pgvector/tsquery expressions execute,
and that a missing generation fails closed through the backend reader.
"""

from __future__ import annotations

import os

import pytest

DSN_ENV = "UNIFIED_CONTEXT_POSTGRES_DSN"


def _require_live_dsn() -> str:
    dsn = os.environ.get(DSN_ENV)
    if not dsn:
        pytest.skip("UNIFIED_CONTEXT_POSTGRES_DSN is not configured")
    pytest.importorskip("psycopg")
    return dsn


def test_live_postgres_connectivity_read_only() -> None:
    dsn = _require_live_dsn()
    from unified_context_core.storage.postgres import DBAPIClient

    client = DBAPIClient(dsn)
    try:
        row = client.fetchone("/* uc:live_ping */ SELECT 1 AS ok", ())
        assert row is not None and int(row["ok"]) == 1
        extensions = client.fetchall(
            "/* uc:live_ext */ SELECT extname, extversion FROM pg_extension "
            "WHERE extname IN ('vector', 'pg_trgm') ORDER BY extname",
            (),
        )
        found = {str(item["extname"]): str(item["extversion"]) for item in extensions}
        # Required extensions must be present, not merely a subset check.
        assert {"vector", "pg_trgm"} <= set(found), found
        assert found["vector"]
        vector_row = client.fetchone(
            "/* uc:live_vector */ SELECT '[1,0,0]'::vector <=> '[1,0,0]'::vector AS distance",
            (),
        )
        assert vector_row is not None and float(vector_row["distance"]) == pytest.approx(0.0)
        fts_row = client.fetchone(
            "/* uc:live_fts */ SELECT to_tsvector('english'::regconfig, 'synthetic retrieval') "
            "@@ plainto_tsquery('english'::regconfig, 'synthetic retrieval') AS ok",
            (),
        )
        assert fts_row is not None and bool(fts_row["ok"])
    finally:
        client.close()
        with pytest.raises(Exception):
            client.fetchone("/* uc:live_ping */ SELECT 1 AS ok", ())


def test_live_postgres_reader_missing_generation_read_only() -> None:
    dsn = _require_live_dsn()
    from types import SimpleNamespace

    from unified_context_core.errors import CoreError, ErrorCode
    from unified_context_core.storage.postgres import (
        PostgresIndexReader,
        generation_locator,
    )

    config = SimpleNamespace(
        index=SimpleNamespace(
            path=None,
            backend="postgres",
            backend_options={
                "schema": "public",
                "dsn": dsn,
            },
        ),
        silo="silo-a",
        restore_receipts_dir=None,
    )
    reader = PostgresIndexReader(
        generation_locator("live-missing-generation-probe"),
        config=config,
    )
    try:
        with pytest.raises(CoreError) as excinfo:
            reader.metadata()
        assert excinfo.value.code == ErrorCode.INDEX_UNAVAILABLE
    finally:
        reader.close()
    with pytest.raises(CoreError) as excinfo:
        reader.metadata()
    assert excinfo.value.reason == "CLIENT_CLOSED"
