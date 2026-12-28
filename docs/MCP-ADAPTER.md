# MCP adapter, auth, and cutover (WP-E)

This document describes the upstream adapter in this repository, its
loopback authentication and audit contract, the tool disposition surface, and
the operator-only apply/rollback procedure. WP-E commits code, tests,
templates, and this runbook only; no live host config, unit, or service is
changed by the repository work.

## Adapter package

The adapter is `unified_context_core.adapter` and is launched with:

```bash
python -m unified_context_core.adapter --config <adapter-config.json>
```

`--check-config` validates the adapter config and token file, prints a
content-safe JSON surface report, and does not open a listener.

The committed example config points at `../config.example.json` and a
non-existent placeholder token path, so running `--check-config` directly
against it is expected to fail closed on first run with
`TOKEN_FILE_UNAVAILABLE` (exit 2). After copying the example config and
creating an operator-owned token file with mode `0600` outside the repository:

```bash
python -m unified_context_core.adapter \
  --config "$ADAPTER_CONFIG" \
  --check-config
```

The adapter config is strict JSON and rejects unknown keys, non-loopback
binds, wildcard modes, raw-content audit, and missing auth.

## Tool surface and disposition

The adapter always exposes the nine core tools and serves the compatibility
aliases that the disposition table marks as aliases. `session_inventory` is
retired by default and may only be enabled as a post-WP-H alias with
`tools.enable_session_inventory_alias=true`; `search_personal_corpus` is
retired, and the two OpenRouter tools move to the WP-I homelab ops surface and
are absent from the adapter/core MCP surface.

| Name | Surface | Adapter behavior | Acceptance status |
| --- | --- | --- | --- |
| `search_homelab_kb` | incumbent | alias to `search_context`; returns string dossier with `verbosity` (default 2, 0-5) | replaced/aliased in code; operator acceptance pending |
| `get_homelab_doc` | incumbent | alias to `kb_get_page`; ambiguity fails closed | replaced/aliased in code; operator acceptance pending |
| `kb_index_stats` | incumbent | compatibility JSON wrapper over `context_health_v1` with counts, build id, last success, git lag | replaced/aliased in code; operator acceptance pending |
| `session_inventory` | incumbent | retired by default; optional alias to content-free session counts after WP-H flag | operator acceptance pending |
| `search_personal_corpus` | incumbent | retired for v1; personal corpus remains outside core | operator acceptance pending |
| `get_openrouter_balance` | incumbent | moved to WP-I ops surface; absent from MCP | operator acceptance pending |
| `get_openrouter_usage` | incumbent | moved to WP-I ops surface; absent from MCP | operator acceptance pending |
| `search_context` | core | retained legacy tool; alias target; accepts `verbosity` (default 2, 0-5) | contract tested; operator acceptance pending |
| `kb_get_page` | core | retained legacy tool; alias target | contract tested; operator acceptance pending |
| `workstream_get` | core | retained legacy tool | contract tested; operator acceptance pending |
| `session_get` | core | retained legacy tool; gated on `sessions.enabled` with typed disabled error | contract tested; operator acceptance pending |
| `context_capabilities_v1` | core | retained structured tool | contract tested; operator acceptance pending |
| `context_health_v1` | core | retained structured tool; alias target for `kb_index_stats` | contract tested; operator acceptance pending |
| `context_search_v1` | core | retained structured tool; accepts `verbosity` (default 2, 0-5); bounded excerpts, no duplicate `results`, no full bodies | contract tested; operator acceptance pending |
| `context_get_document_v1` | core | retained structured tool | contract tested; operator acceptance pending |
| `context_get_session_v1` | core | retained structured tool; gated on `sessions.enabled` | contract tested; operator acceptance pending |

Every row remains `operator_accepted=false` in
`examples/homelab/golden/tool-disposition-v1.json` until the operator records
acceptance. WP-G retirement is blocked on that acceptance.

## Search verbosity and response shape

`search_context`, `search_homelab_kb`, and `context_search_v1` (and the
adapter wrapper for `context_search_v1`) accept `verbosity` in `0..5`, default
2. Effective results are `min(limit, verbosity max hits)` with default level 2
targeting at most 5 hits (level max hits: 0=1, 1=2, 2=5, 3=10, 4=20, 5=50).
At default verbosity, if a strong or tier-1 anchor appears between hit 6 and
the caller limit up to 10, the anchor window expands to include it; weak-only
queries stay at the nominal five-hit default.
Presence/omission accounting is content-free and visible in both surfaces:
the dossier adds a `> Presentation:` line when results are omitted or
non-default verbosity is requested, and structured responses include
`presentation` (`verbosity`, `max_hits`, `caller_limit`, `effective_limit`,
`candidate_count`, `shown`, `omitted`, `suppressed_low_confidence`,
`suppression_applied`, `escalation_hint`, `strength_bands`) plus mirrored
`verbosity`, `effective_limit`, `omitted_count`, and `escalation_hint`.

`context_search_v1` returns one bounded hit list under `hits`. It no longer
serializes the same list again under `results`, and hit objects carry bounded
`excerpt`/`strength_band` metadata without a `body` field. Hits include
`updated_at` and `observed_at`; the dossier renders `updated YYYY-MM-DD` or,
when updated is absent, `observed YYYY-MM-DD`. Full documents are
fetched through `context_get_document_v1`, `kb_get_page`, `get_homelab_doc`,
`workstream_get`, or the session fetch tools. See the repository README for
the strength-band and weak-tail suppression rules; these are code and
contract tests only, not a live adapter deployment.

## Backend-resolved reader injection

Adapter startup loads the configured core config and backend registry and
resolves the configured `index.backend` (`sqlite` or `postgres`) through the
explicit `builtin:sqlite` / `builtin:postgres` registry. The resolved reader
is injected through `AdapterService.reader()`, so the core tool layer never
silently falls back to a different backend.

SQLite readers are thread-safe by construction at the adapter boundary: each
tool call runs with a per-thread `SQLiteIndexReader` that is closed when the
call returns, so sqlite3's thread affinity never crosses `run_with_timeout`
worker threads. The reader also detects atomic index replacement (device,
inode, mtime, or size change) and drops its connection and generation-derived
caches before reopening, so rebuilt generations become visible without an
adapter restart. Postgres keeps one shared reader with serialized refresh of
the active generation on each tool call so activation/rollback flips are
visible without restarting the adapter. The service closes all readers and
the backend lease on shutdown.

## Loopback auth, audit, and bounded requests

- Bind is restricted to `127.0.0.1` or `::1`; `0.0.0.0`, `::`, LAN addresses,
  and non-loopback modes fail validation before listener construction.
- Only the ASGI `lifespan` scope passes unauthenticated. HTTP requests require
  auth; `websocket` scopes are closed without reaching the inner app and
  unknown ASGI scope types fail closed.
- The adapter verifies `Authorization: Bearer <token>` on every HTTP request
  because core transport authn/authz only activates for non-loopback modes.
- Per-client tokens load from one operator-owned token file (regular
  non-symlink, owned by the current/trusted UID, strictly mode `0600` — modes
  such as `0400` or `0700` are rejected — and bounded size). The file is
  opened with `O_NOFOLLOW`, validated with `fstat` on the descriptor, and
  read from that same descriptor to avoid path-swap TOCTOU races. The file is
  JSON with a `tokens` array; entries require `client_id` and `token` and may
  carry `expires_at` as an RFC3339 timestamp with timezone.
- Token comparison hashes credentials to a fixed-length digest and calls
  `hmac.compare_digest` for every configured entry without short-circuiting.
  Missing, malformed, wrong, and expired tokens share one content-free 401
  response and are covered by negative tests.
- Structured audit accepts only contract fields (`timestamp`, `client_id`,
  `tool`, `source_instances`, optional `silo`, `outcome`, `error_code`,
  `latency_ms`, optional `index_build_id`). Queries, bodies, paths, headers,
  and token values are dropped and never written. When core telemetry is
  enabled, the same sanitized audit record is the single source for one
  content-free telemetry retrieval/tool event; the JSONL audit file remains
  an optional export.
- Tool calls run under `limits.request_timeout_ms` in a fixed bounded worker
  pool with a capped number of in-flight calls; stable bounded
  `TIMEOUT`/`INTERNAL` errors are returned and raw exception text is never
  returned. Because Python worker threads cannot be cancelled cooperatively,
  a timed-out call keeps its worker slot until it returns; repeated timeouts
  shed capacity instead of accumulating unbounded threads, and new calls
  return bounded `TIMEOUT` while all slots are occupied. Request bodies over
  `limits.max_request_bytes` are rejected with a bounded 413 enforced over
  the actual ASGI receive stream (chunked bodies, missing Content-Length, or a
  smaller/lying Content-Length cannot bypass it); conflicting or invalid
  Content-Length headers are rejected with a bounded 400.

## Unit and client config proposal

- Unit template: `examples/homelab/mcp_adapter/uc-mcp.service`. It never sets
  an interface address; the adapter reads the loopback bind from validated
  config. Operator substitutes `@UC_PYTHON@` and `@UC_ADAPTER_CONFIG@`.
- Hermes snippet proposal: `examples/homelab/mcp_adapter/hermes-mcp.proposed.yaml`
  changes the `homelab-kb` server URL to `http://127.0.0.1:8787/mcp`, adds a
  bearer `Authorization` header, and includes the core tools plus aliases.
- Cursor snippet proposal: `examples/homelab/mcp_adapter/cursor-mcp.proposed.json`
  uses the same loopback URL and bearer header.
- Token template: `examples/homelab/mcp_adapter/tokens.example.json` contains
  placeholders only and must be replaced by operator-generated tokens outside
  the repository.

These are proposals only; the live Hermes config, Cursor config, and user
systemd units were not edited by WP-E.

## Operator apply procedure (not executed by this work package)

Use operator-supplied values for the placeholders below. Do not paste token
values into chat, shell history, or committed files.

1. Preflight on the target host:
   - Confirm the deployed core package and config validate read-only.
   - Create the token file outside the repository with mode `0600` and
     per-client entries; verify with `stat -c '%a' "$TOKEN_FILE"` expecting
     `600`.
   - Copy `adapter-config.example.json` to `$ADAPTER_CONFIG`, set
     `core_config`, `auth.token_file`, and `audit.path`, and keep
     `transport.mode=loopback` with `bind_address` `127.0.0.1`.
   - Run `"$UC_PYTHON" -m unified_context_core.adapter --config
     "$ADAPTER_CONFIG" --check-config` and confirm the JSON lists all nine
     core tools and the three served aliases, loopback-only transport, and no
     token/path material.
2. Install and start the user unit:
   - Substitute placeholders in `uc-mcp.service` into `$UNIT_DIR/uc-mcp.service`.
   - Run `systemctl --user daemon-reload` then
     `systemctl --user enable --now uc-mcp.service`.
   - Run `systemctl --user status uc-mcp.service --no-pager` and
     `ss -ltnp | grep -F ':8787'`; require only `127.0.0.1:8787` (or `[::1]`),
     never `0.0.0.0` or `:::8787`.
3. Verify auth negatives against loopback before client cutover:
   - Request without `Authorization` must return HTTP 401.
   - Request with a wrong bearer must return HTTP 401 with the same body.
   - An expired token (if present) must return HTTP 401.
   - A valid bearer request must list the adapter tool surface and return a
     dossier/search result; read the token from the file in the verification
     script without echoing it.
4. Apply the Hermes and Cursor config proposals:
   - Back up the current Hermes config and Cursor MCP config to operator
     rollback paths first; record paths.
   - Apply the proposed loopback URL, bearer header, and tool include list,
     substituting the operator token without printing it.
   - Reload/restart the Hermes gateway and reload Cursor; verify a search and
     document fetch through each client still work.
5. Leave the incumbent running until WP-G acceptance; cutover is this client
   config change, not a deletion of incumbent units or indexes.

## Rollback procedure (not executed by this work package)

1. Restore the pre-change Hermes config and Cursor MCP config from the backups
   recorded in apply step 4; reload/restart the clients and verify the prior
   MCP path works. This is the config-flip rollback.
2. Stop and disable the adapter unit:
   `systemctl --user disable --now uc-mcp.service`, optionally remove
   `$UNIT_DIR/uc-mcp.service`, then `systemctl --user daemon-reload`.
3. Confirm no adapter listener remains on the port with
   `ss -ltnp | grep -F ':8787'`; keep the audit log and token file for review
   unless the operator directs rotation/removal.
4. Keep the core index/generation and incumbent index untouched; no index
   rebuild is part of rollback.

## WP-E acceptance status

Passed in repository tests:

- Adapter config rejects non-loopback/wildcard binds and missing auth.
- Missing, wrong, malformed, and expired bearer tokens are rejected; token
  comparison covers every entry with constant-time digest comparisons; token
  file loading rejects symlinks, non-regular files, untrusted owners, non-0600
  modes, and oversized files without path-swap TOCTOU races.
- Content-free audit drops queries, bodies, headers, and tokens.
- Tool timeout and unexpected exceptions return bounded stable errors from a
  bounded worker pool; repeated timeouts do not accumulate unbounded threads.
- SQLite and Postgres backend reader dispatch is injected and tested; SQLite
  concurrent MCP calls, foreign-thread holders, and rebuild freshness are
  covered, and unused generations are not cached across atomic replacement.
- Request body limits are enforced over the actual ASGI receive stream
  (chunked, missing, and dishonest Content-Length cases) and invalid or
  conflicting Content-Length headers are rejected; non-lifespan non-HTTP ASGI
  scopes fail closed.
- All nine core tools and served compatibility aliases are listed; retired
  and moved incumbent tools are absent; session tools return typed disabled
  errors while sessions are disabled.
- Unit template, config example, and Hermes/Cursor proposal contain no live
  host changes and no real credentials.

Pending and not claimed:

- Operator acceptance for every disposition row (all rows remain
  `operator_accepted=false`).
- Live host apply of the user unit, token file, Hermes config, and Cursor
  config; no live listener or service state was observed or changed by WP-E.
- WP-G retirement and production parity/dual-run gates.
