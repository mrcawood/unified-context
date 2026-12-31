# MCP adapter

The upstream MCP adapter is `unified_context_core.adapter`. It wraps the core
tool surface behind a loopback-only streamable HTTP listener with per-client
bearer authentication, content-free audit, bounded request handling, and a
backend-resolved reader. The adapter config has no tool-selection section; the
listener always serves the same nine core tools.

## Adapter package and check-config

Launch the adapter with:

```bash
python -m unified_context_core.adapter --config <adapter-config.json>
```

`--check-config` validates the adapter config and token file, prints a
content-safe JSON surface report, and does not open a listener.

The committed `examples/mcp_adapter/adapter-config.example.json` points at
`../config.example.json` and a non-existent placeholder token path, so running
`--check-config` directly against it is expected to fail closed on first run
with `TOKEN_FILE_UNAVAILABLE` (exit 2). Copy the example config and create an
operator-owned token file with mode `0600` outside the repository, then run:

```bash
python -m unified_context_core.adapter \
  --config "$ADAPTER_CONFIG" \
  --check-config
```

The adapter config is strict JSON. It rejects unknown keys, duplicate keys,
non-finite numbers, non-loopback binds, wildcard modes, raw-content audit, and
missing authentication.

## Config schema

| Field | Requirement |
| --- | --- |
| `schema_version` | Must be `"1.0.0"`. |
| `core_config` | Path to the core config JSON, resolved relative to the adapter config file. |
| `backend_registry` | `builtin:sqlite` or `builtin:postgres`. |
| `transport.mode` | Must be `loopback`. |
| `transport.bind_address` | `127.0.0.1` or `::1` only. |
| `transport.port` | Integer in `1..65535`; default `8787`. |
| `auth.token_file` | Path to the operator-owned token file, resolved relative to the adapter config file. |
| `auth.realm` | Non-empty string with no control characters; default `unified-context`. |
| `limits.request_timeout_ms` | Integer in `1..60000`; default `10000`. |
| `limits.max_request_bytes` | Integer in `1..16777216`; default `1048576`. |
| `audit.path` | Optional path for the JSONL audit export. |
| `audit.content` | Must be `false`; `true` is rejected with `AUDIT_CONTENT_FORBIDDEN`. |

The adapter config is bounded in size and must be a regular non-symlink file.

## Tool surface

The adapter exposes the nine core tools: four legacy tools and five structured
tools. No other tool names are registered.

| Tool | Kind | Behavior |
| --- | --- | --- |
| `search_context` | legacy | Search returning a bounded string dossier. Accepts `query`, `limit` (default 10), and `verbosity` (default 2, range 0 through 5). Adds a content-free `Presentation:` line when results are omitted or non-default verbosity is requested. |
| `kb_get_page` | legacy | Fetch a document by path as bounded text. |
| `workstream_get` | legacy | Fetch a workstream by name as bounded text. |
| `session_get` | legacy | Fetch a session or turn. Gated on `sessions.enabled`; when sessions are disabled it returns a bounded `CAPABILITY_DISABLED` error string. |
| `context_capabilities_v1` | structured | Return the capability report in the standard response envelope. |
| `context_health_v1` | structured | Return index and health status in the standard response envelope. |
| `context_search_v1` | structured | Search returning bounded hits in the standard response envelope. Accepts `query`, `limit` (default 10), `source_kinds`, `include_sessions` (default true), `session_silos`, and `verbosity` (default 2, range 0 through 5). |
| `context_get_document_v1` | structured | Fetch a full document by stable URI in the standard response envelope. |
| `context_get_session_v1` | structured | Fetch a session or turn by `silo`, `session_id`, and optional `turn_index`. Gated on `sessions.enabled` with a typed `CAPABILITY_DISABLED` envelope when disabled. |

## Search verbosity and response shape

`search_context` and `context_search_v1` accept `verbosity` in `0..5`, default
2. Effective results are `min(limit, verbosity max hits)` with default level 2
targeting at most 5 hits (level max hits: 0=1, 1=2, 2=5, 3=10, 4=20, 5=50).
At default verbosity, if a strong or tier-1 anchor appears between hit 6 and
the caller limit up to 10, the anchor window expands to include it; weak-only
queries stay at the nominal five-hit default.

Presence and omission accounting is content-free and visible in both surfaces:
the dossier adds a `> Presentation:` line when results are omitted or
non-default verbosity is requested, and structured responses include
`presentation` (`verbosity`, `max_hits`, `caller_limit`, `effective_limit`,
`candidate_count`, `shown`, `omitted`, `suppressed_low_confidence`,
`suppression_applied`, `escalation_hint`, `strength_bands`) plus mirrored
`verbosity`, `effective_limit`, `omitted_count`, and `escalation_hint`.

`context_search_v1` returns one bounded hit list under `hits`. Hit objects carry
bounded `excerpt` and `strength_band` metadata without a full `body` field.
Hits include `updated_at` and `observed_at`; the dossier renders
`updated YYYY-MM-DD` or, when updated is absent, `observed YYYY-MM-DD`. Full
documents are fetched through `context_get_document_v1`, `kb_get_page`,
`workstream_get`, or the session fetch tools. See the repository README for
the strength-band and weak-tail suppression rules.

## Backend-resolved reader injection

Adapter startup loads the configured core config and backend registry and
resolves the configured `index.backend` (`sqlite` or `postgres`) through the
explicit `builtin:sqlite` or `builtin:postgres` registry. The resolved reader
is injected through `AdapterService.reader()`, so the core tool layer never
silently falls back to a different backend.

SQLite readers are thread-safe by construction at the adapter boundary: each
tool call runs with a per-thread `SQLiteIndexReader` that is closed when the
call returns, so sqlite3 thread affinity never crosses `run_with_timeout`
worker threads. The reader detects atomic index replacement (device, inode,
mtime, or size change) and drops its connection and generation-derived caches
before reopening, so rebuilt generations become visible without an adapter
restart. Postgres keeps one shared reader with serialized refresh of the
active generation on each tool call so activation and rollback flips are
visible without restarting the adapter. The service closes all readers and the
backend lease on shutdown.

## Loopback bearer authentication

- Bind is restricted to `127.0.0.1` or `::1`; `0.0.0.0`, `::`, LAN addresses,
  hostnames, and non-loopback modes fail validation before listener
  construction.
- Only the ASGI `lifespan` scope passes unauthenticated. HTTP requests require
  authentication; `websocket` scopes are closed without reaching the inner app
  and unknown ASGI scope types fail closed.
- Every HTTP request must carry `Authorization: Bearer <token>`. The adapter
  verifies the header because core transport authn and authz only activate for
  non-loopback modes.
- Per-client tokens load from one operator-owned token file. The file must be
  a regular non-symlink file owned by the current or trusted UID, strictly mode
  `0600` (for example `0400` and `0700` are rejected), and bounded in size. It
  is opened with `O_NOFOLLOW`, validated with `fstat` on the descriptor, and
  read from that same descriptor to avoid path-swap TOCTOU races.
- The token file is JSON with an optional `schema_version` of `"1.0.0"` and a
  non-empty `tokens` array. Entries require `client_id` and `token` and may
  carry `expires_at` as an RFC3339 timestamp with timezone. Duplicate tokens
  and unknown fields are rejected.
- Token comparison hashes credentials to a fixed-length digest and calls
  `hmac.compare_digest` for every configured entry without short-circuiting.
  Missing, malformed, wrong, and expired tokens share one content-free 401
  response with `WWW-Authenticate: Bearer realm="<auth.realm>"`. The JSON body
  is:

```json
{
  "error": {
    "code": "POLICY_VIOLATION",
    "message": "authentication required",
    "retryable": false
  }
}
```

## Audit, limits, and error envelopes

Audit is content-free. Structured audit accepts only contract fields
(`timestamp`, `client_id`, `tool`, `source_instances`, optional `silo`,
`outcome`, `error_code`, `latency_ms`, optional `index_build_id`). Queries,
bodies, paths, headers, and token values are dropped and never written. When
core telemetry is enabled, the same sanitized record feeds one content-free
telemetry retrieval or tool event; the JSONL audit file remains an optional
export. `audit.content=true` is rejected.

Tool calls run under `limits.request_timeout_ms` in a fixed bounded worker pool
with a capped number of in-flight calls. Stable bounded `TIMEOUT` and
`INTERNAL` errors are returned; raw exception text is never returned. Because
Python worker threads cannot be cancelled cooperatively, a timed-out call
keeps its worker slot until it returns; repeated timeouts shed capacity instead
of accumulating unbounded threads, and new calls return bounded `TIMEOUT` while
all slots are occupied. Request bodies over `limits.max_request_bytes` are
rejected with a bounded 413 enforced over the actual ASGI receive stream;
chunked bodies, missing `Content-Length`, or a smaller or dishonest
`Content-Length` cannot bypass it. Conflicting or invalid `Content-Length`
headers are rejected with a bounded 400.

Structured tools return a response envelope with `contract_version`,
`core_version`, `ok`, `data`, `error`, `warnings`, and `freshness`. On error,
`ok` is false, `data` is null, and `error` contains `code`, `message`,
`retryable`, optional `source_instance` and `silo`, and optional
`details: {field, reason}`. Message text is bounded and stable; raw exception
text is never returned.

Legacy tools return bounded text. An error is rendered as a stable string in
the form `Error: <CODE>: <message>`, for example the session-disabled result or
a `TIMEOUT` or `INTERNAL` dispatch failure.

HTTP middleware errors use the bounded JSON error object with `code`,
`message`, and `retryable` (401 for authentication failures, 400 for invalid
`Content-Length`, 413 for oversized bodies). Startup and config failures write
a content-safe JSON object to stderr with `ok: false` and an `error` object and
exit 2; no token or path material is included.

## Templates

Templates under `examples/mcp_adapter/`:

- `adapter-config.example.json`: `schema_version`, `core_config`,
  `backend_registry`, loopback `transport`, `auth.token_file` and
  `auth.realm`, `limits`, and `audit` with `content: false`.
- `tokens.example.json`: token file shape with placeholder values and two
  client entries. It must be replaced by operator-generated tokens outside the
  repository.
- `hermes-mcp.proposed.yaml`: example MCP client entry for the loopback URL
  with a bearer `Authorization` header and the nine core tools included.
- `cursor-mcp.proposed.json`: example MCP client entry for the same loopback
  URL and bearer header.
- `uc-mcp.service`: user unit template. The unit never sets an interface
  address; the adapter reads the loopback bind from validated config.
  Substitutes `@UC_PYTHON@` and `@UC_ADAPTER_CONFIG@` at install time.

These files are templates only. They contain no live credentials and no host
changes.

## Apply procedure

Use operator-supplied values for the placeholders. Do not paste token values
into chat, shell history, or committed files.

1. Preflight:
   - Confirm the deployed core package and config validate read-only.
   - Create the token file outside the repository with mode `0600` and
     per-client entries; verify with `stat -c '%a' "$TOKEN_FILE"` expecting
     `600`.
   - Copy `adapter-config.example.json` to `$ADAPTER_CONFIG`, set `core_config`,
     `auth.token_file`, and `audit.path`, and keep `transport.mode=loopback`
     with `bind_address` `127.0.0.1` or `::1`.
   - Run `"$UC_PYTHON" -m unified_context_core.adapter --config
     "$ADAPTER_CONFIG" --check-config` and confirm the JSON lists all nine core
     tools, loopback-only transport, and no token or path material.
2. Install and start the user unit:
   - Substitute placeholders in `uc-mcp.service` into
     `$UNIT_DIR/uc-mcp.service`.
   - Run `systemctl --user daemon-reload`, then
     `systemctl --user enable --now uc-mcp.service`.
   - Run `systemctl --user status uc-mcp.service --no-pager` and
     `ss -ltnp | grep -F ':8787'`; require only `127.0.0.1:8787` or
     `[::1]:8787`, never `0.0.0.0` or `:::8787`.
3. Verify authentication negatives against loopback before client cutover:
   - A request without `Authorization` returns HTTP 401.
   - A request with a wrong bearer returns HTTP 401 with the same body.
   - An expired token returns HTTP 401.
   - A valid bearer request lists the nine tools and returns a search result or
     document fetch; read the token from the file in the verification script
     without echoing it.
4. Apply the Hermes and Cursor client config proposals:
   - Back up the current Hermes config and Cursor MCP config to recorded
     rollback paths first.
   - Apply the loopback URL, bearer header, and tool include list,
     substituting the operator token without printing it.
   - Reload or restart the clients and verify a search and a document fetch
     through each client still work.

## Rollback

1. Restore the pre-change Hermes config and Cursor MCP config from the backups
   recorded during apply; reload or restart the clients and verify the prior
   MCP path works.
2. Stop and disable the adapter unit:
   `systemctl --user disable --now uc-mcp.service`, optionally remove
   `$UNIT_DIR/uc-mcp.service`, then `systemctl --user daemon-reload`.
3. Confirm no adapter listener remains on the port with
   `ss -ltnp | grep -F ':8787'`; keep the audit log and token file for review
   unless rotation or removal is directed.
4. Keep the core index and generation untouched; no index rebuild is part of
   rollback.
