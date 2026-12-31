# Deployment

This guide walks from a clean source tree or extracted source distribution to
a running retrieval service on a Linux/POSIX host. Commands use relative
placeholder paths such as `config/context.json`, `state/generations`, and
`state/reports`; substitute your own layout. The repository never reads your
secrets, mutates source data, or changes live services as part of these
steps. All live actions are operator-run.

Related documents:

- `docs/SCREENING.md`: shared screening engine, presets, detector categories, and guardrails.
- `docs/ADAPTER-AUTHORING.md`: adapter contract, first-party adapters, unsupported inputs.
- `docs/DEPLOYMENT-VALIDATION.md`: consolidated validation and performance runbook for a new deployment.
- `docs/OPERATIONS.md`: runtime operation, releases, backups, restore drills, scheduled indexing, policy tooling.
- `docs/MCP-ADAPTER.md`: MCP adapter package, tool surface, authentication and audit, operator apply and rollback.
- `docs/INSTALL_OFFLINE.md`: offline wheelhouse and source installation.

## 1. Prerequisites

- Linux/POSIX host with CPython `>=3.14,<3.15` and `pip`.
- Git, if you clone the repository or use the `builtin.git` connector.
- SQLite is bundled with Python and is the default backend.
- Optional: PostgreSQL with the `vector` (pgvector) and `pg_trgm` extensions
  for `builtin:postgres`.
- Optional: an Ollama-compatible embedding endpoint for the vector retrieval
  leg (`UNIFIED_CONTEXT_OLLAMA_ENDPOINT`, `UNIFIED_CONTEXT_OLLAMA_MODEL`).
- Operator-owned, read-only source roots (KB Markdown tree, workstream notes,
  Git checkouts, conversation archive, Cursor transcript projects, or other
  supported export and snapshot roots).
- Writable directories owned by the service user for config, policy, index
  generations, reports, audit logs, and optional telemetry state. Index,
  snapshot, and restore-receipt outputs must be outside every source root.
- For the loopback MCP adapter: an operator-owned token file with mode `0600`
  outside the repository, and a client identity for each MCP client.
- Disk space for the active generation plus at least one retained rollback
  generation (`index.retain_previous`).

No secrets belong in the repository or in config files. Database DSNs,
embedding endpoints, and bearer tokens are supplied through named environment
variables or operator-owned files.

## 2. Install from source or sdist

From a git clone:

```bash
git clone <repository-url> unified-context
cd unified-context
python -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e ".[test]"
.venv/bin/unified-context-core --help
```

From an extracted source distribution (sdist), create a virtual environment
and install the extracted directory:

```bash
cd unified-context-core-1.2.0
python -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/unified-context-core --help
```

Notes:

- Install the optional Postgres driver with
  `.venv/bin/python -m pip install -e ".[postgres]"` (or the sdist equivalent).
- Install lint and build tooling with
  `.venv/bin/python -m pip install -e ".[test,quality]"` if you want to run
  `ruff` and `python -m build` locally.
- `python -m unified_context_core.cli ...` is equivalent to the
  `unified-context-core` console command.
- For an offline wheelhouse or disconnected install, follow
  `docs/INSTALL_OFFLINE.md`.

## 3. Configuration and policy

Start from the committed example and keep the config outside source roots:

```bash
mkdir -p config state/reports state/generations
cp examples/config.example.json config/context.json
```

The example's `sources[].root` values (`../conformance/fixtures/kb`,
`../conformance/fixtures/git`, and
`../conformance/fixtures/workstreams`) are relative to the config file
directory. Both `examples/` and `config/` are one level below the repository
root, so copying `examples/config.example.json` to `config/context.json`
resolves them without edits. Pass `--work-dir state/generations` to index
commands so `index.path` stays beneath the work directory. Replace the roots
only when pointing at your real source directories. An unresolved relative root
fails `validate-config` with `CONFIG_PATH_INVALID`.

Edit `config/context.json`:

- `config_version`: `1.0.0`.
- `silo`: the silo identifier for this deployment.
- `policy_scopes` and `default_policy_ref`: at least one named scope and an
  exact `default_policy_ref`. A scope uses either `"builtin": "generic-v1"`
  or a policy-pack file such as `"builtin": null, "path":
  "policy/context-v1.json"` (relative to the config file). Policy packs are
  validated against `contracts/policy-pack.schema.json`; see
  `examples/policy/example-v1.json` and `examples/config.full.example.json`
  for a complete example.
- `sources[]`: see step 4.
- `index`: `backend` (`sqlite` or `postgres`), `path` (SQLite database or
  Postgres locator, outside source roots), `retain_previous`, and optional
  `backend_options` (`dsn_env`, `schema: "public"`,
  `embedding_dimensions` for Postgres).
- `runtime.transport.mode`: `stdio` (default, no listener) or `loopback`;
  non-loopback requires the full transport matrix controls documented in
  `docs/SECURITY.md`.
- `sessions.enabled`: `false` by default; leave it disabled unless session
  enablement gates are separately approved.
- `reduction.enabled`: `false` by default; see step 5.
- `limits.default_limit` (default 5) and `limits.max_limit` (default 50).
- Optional `restore_receipt_selection` and `restore_receipts_dir` for
  restore-gated pruning; see `examples/README.md` and `docs/OPERATIONS.md`.

All relative config, policy, source, and index paths resolve against the
config file's directory, not the caller's working directory. Explicit source
roots must exist, be directories, and resolve strictly; `SET BUT INVALID`
never falls back to a default.

Validate before building:

```bash
CONFIG=config/context.json
.venv/bin/unified-context-core validate-config --config "$CONFIG" --json
```

A valid config emits the effective JSON report (resolved policy scope,
transport matrix result, registered backend). Invalid configs emit a sanitized
error envelope and exit with status 2. Validation never calls a backend
factory and never opens a database.

## 4. Source adapter configuration

Each entry in `sources[]` names an `id`, `kind`, `root`, `enabled`,
`required`, and optional `connector` and `options`. Omitting `connector`
resolves builtin connectors by kind; first-party adapters must be named
explicitly.

| Connector | Kind | Notes |
| --- | --- | --- |
| `builtin.markdown-kb` | `kb` | Markdown KB documents. |
| `builtin.git` | `git` | Git-backed source with revision pinning. |
| `builtin.workstream` | `workstream` | Workstream notes. |
| `builtin.conversation-archive` | `session` | Reads only a `conversation-archive-v1` manifest and declared `canonical/` JSONL shards; raw export layouts fail closed. |
| `firstparty.kb` | `kb` | Reference adapter delegating to Markdown KB behavior. |
| `firstparty.cursor` | `session` | Read-only Cursor agent transcripts from `<root>/<project>/agent-transcripts/<session-id>/<session-id>.jsonl`; subagents excluded unless `options.include_subagents=true`; compaction artifacts never read. |
| `firstparty.hermes` | `session` | Read-only Hermes JSONL session exports from top-level `<root>/*.jsonl` produced by `hermes sessions export --format jsonl`; excludes inactive/rewound rows and non-conversation roles. |
| `firstparty.codex` | `session` | Read-only Codex rollout JSONL files from `<root>/sessions/**/*.jsonl`; supports CLI prefixes `0.177.` through `0.179.`; excludes other Codex stores. |
| `firstparty.omp` | `session` | Read-only omp session JSONL files from `<root>/agent/sessions/<project>/*.jsonl`; supports session format version 3; excludes blobs and other stores. |
| `firstparty.hx` | `session` | Read-only hx shell-history JSONL exports from top-level `<root>/*.jsonl` produced by `hx export --format jsonl --all`; supports schema version `1.0.0`; excludes hostnames, working directories, artifact blobs, and live hx stores. |
| `firstparty.bash-history` | `session` | Opt-in read-only bash-history snapshots from top-level `<root>/*.bash_history`; one session per file, `#<epoch>` UTC timestamps when present, no invented exit status/duration/cwd/host; never reads live host history. |
| `firstparty.zsh-history` | `session` | Opt-in read-only zsh-history snapshots from top-level `<root>/*.zsh_history`; extended and plain records, multiline escaped newlines, metafied-byte decoding; never reads live host history. |
| Planning only: `firstparty.claude`, `firstparty.dsh` | `session` | Planned completeness work, not implemented or registered. See `docs/ROADMAP.md` and `docs/ADAPTER-AUTHORING.md`. |

`firstparty.bash-history` and `firstparty.zsh-history` are opt in and run only
when explicitly listed in `sources` with a matching connector
(`kind: session`). Registration makes them available only; it does not add them
to any default source configuration. A configured history source is active by
default; set `enabled: false` to keep it inactive. Point each configured `root`
at a snapshot directory, never a live host shell-history location.

Examples (replace each placeholder `root` with a real directory, relative to
the config file or absolute, before running `validate-config`):

```json
{
  "sources": [
    {
      "id": "kb-main",
      "kind": "kb",
      "connector": "firstparty.kb",
      "root": "path/to/kb",
      "enabled": true,
      "required": true,
      "options": {}
    },
    {
      "id": "cursor-main",
      "kind": "session",
      "connector": "firstparty.cursor",
      "root": "path/to/cursor-projects",
      "enabled": true,
      "required": true,
      "options": {"include_subagents": false, "screening_preset": "balanced"}
    },
    {
      "id": "archive-main",
      "kind": "session",
      "connector": "builtin.conversation-archive",
      "root": "path/to/conversation-archive",
      "enabled": true,
      "required": false,
      "options": {}
    }
  ]
}
```

All connectors and adapters are read-only: descriptors declare
`network_access=false` and `mutates_sources=false`, and malformed, oversized,
symlinked, or out-of-root inputs fail closed with content-safe errors. See
`docs/ADAPTER-AUTHORING.md` for the adapter lifecycle, fixtures, and
unsupported-input handling, and `docs/SCREENING.md` for preset behavior.

## 5. Screening preset selection

Screening is configured per source under `options.screening_preset`. Omitted
means `balanced`.

- **Balanced (default, recommended):** redacts exact detected spans with typed
  placeholders, preserves surrounding text, and requires a clean independent
  residual scan. Example: `"options": {}`.
- **Strict:** excludes any document or conversation matching a restricted
  rule. Example: `"options": {"screening_preset": "strict"}`. Expect
  whole-record loss on format-only matches.
- **Permissive:** skips screening redaction and shape scanning for that source
  only with explicit acknowledgement:
  `"options": {"screening_preset": "permissive",
  "screening_permissive_acknowledged": true}`. This is an operator-visible
  privacy decision, is never selected by fallback, and still fails closed on
  known secrets, invalid config, provenance, tombstone, and integrity checks.

Screening runs before relevance reduction and before chunking/embedding.
Changing a preset or acknowledgement changes the source checkpoint
fingerprint (both values are carried in source options) and invalidates resume
bindings for that source; it does not change the policy fingerprint, which
hashes policy-pack redaction rules. Details and detector categories are in
`docs/SCREENING.md`.

Relevance reduction is separate from screening and is off by default
(`reduction.enabled: false`). Source-specific rule packs, when enabled, are
configured independently; the shared screening engine always owns sensitivity
handling.

## 6. Index build, validate, and activate

Index builds create a private generation without activating it. Validate
before activation; activation is an explicit step. Keep the work directory
outside source roots and separate from the active index path. The example
config sets `index.path` to `../state/generations/active/context_index.db`,
which is beneath `WORK_DIR=state/generations`; activation requires `index.path`
to resolve beneath the configured work directory.

```bash
CONFIG=config/context.json
WORK_DIR=state/generations

# Content-safe connector/reduction/prune dry run.
.venv/bin/unified-context-core index plan --config "$CONFIG" --json

# Build a generation. Capture the build_id from the JSON report.
.venv/bin/unified-context-core index build \
  --config "$CONFIG" --work-dir "$WORK_DIR" --json

# Validate the generation read-only.
.venv/bin/unified-context-core index validate \
  --config "$CONFIG" --work-dir "$WORK_DIR" --build-id "$BUILD_ID" --json

# Activate the validated generation explicitly.
.venv/bin/unified-context-core index activate \
  --config "$CONFIG" --work-dir "$WORK_DIR" --build-id "$BUILD_ID" --json

# Confirm active index health/freshness.
.venv/bin/unified-context-core health --config "$CONFIG" --json
```

Notes:

- SQLite activation switches the configured index path to the selected
  generation; Postgres updates the active generation pointer in
  `uc_activation`. The previous generation stays available according to
  `retain_previous`.
- A prune-applying activation requires a restore receipt
  (`--restore-receipt`) or explicit `--authorize-first-prune`. Never prune
  without one of those gates.
- Legacy storage schema `3.0.0` indexes must be rebuilt; `3.1.0` is the
  current schema. Running `index validate --active` verifies the active index.
- `ops index-cycle --config "$CONFIG" --work-dir "$WORK_DIR"` combines build
  and safe activation for scheduled runs; see `docs/OPERATIONS.md`.
- For hybrid retrieval, set `UNIFIED_CONTEXT_OLLAMA_ENDPOINT`,
  `UNIFIED_CONTEXT_OLLAMA_MODEL`, and `index.backend_options.embedding_dimensions`
  before building. Missing embedder/provider bindings degrade visibly to
  `LEXICAL_ONLY`.

## 7. MCP server and client wiring

MCP client configuration is how a client reaches the MCP server. It is not a
source adapter and does not import content; content enters only through the
`sources[]` configuration and index build above.

Two server options are supported:

**A. Core MCP over stdio (default).** The client launches the process; no
listener is created.

```json
{
  "mcpServers": {
    "unified-context": {
      "command": "path/to/unified-context/.venv/bin/unified-context-core",
      "args": ["serve", "--config", "path/to/unified-context/config/context.json"]
    }
  }
}
```

**B. Authenticated loopback adapter (HTTP on `/mcp`).** Only loopback binds
(`127.0.0.1` or `::1`) are accepted. Copy
`examples/mcp_adapter/adapter-config.example.json` to an operator path, point
`core_config` at the validated config, and point `auth.token_file` at an
operator-owned token file with mode `0600` outside the repository. Relative
paths in the adapter config resolve against the adapter config file. The
token template is `examples/mcp_adapter/tokens.example.json`; token-file
entries carry `client_id`, `token`, and an optional RFC3339 `expires_at`.
Never commit tokens or paste them into issue trackers.

```json
{
  "schema_version": "1.0.0",
  "core_config": "context.json",
  "backend_registry": "builtin:sqlite",
  "transport": {"mode": "loopback", "bind_address": "127.0.0.1", "port": 8787},
  "auth": {"token_file": "../operator-tokens/mcp-tokens.json", "realm": "unified-context"},
  "limits": {"request_timeout_ms": 10000, "max_request_bytes": 1048576},
  "audit": {"path": "../logs/uc-mcp-audit.jsonl", "content": false}
}
```

Validate and run the adapter:

```bash
ADAPTER_CONFIG="config/adapter.json"
PYTHONPATH=src .venv/bin/python -m unified_context_core.adapter \
  --config "$ADAPTER_CONFIG" --check-config
PYTHONPATH=src .venv/bin/python -m unified_context_core.adapter \
  --config "$ADAPTER_CONFIG"
```

Clients then use `http://127.0.0.1:8787/mcp` with
`Authorization: Bearer <token>` supplied from the operator token file. The
adapter exposes the nine core tools; session tools return a typed
`CAPABILITY_DISABLED` response while `sessions.enabled=false`.

### Systemd user unit example

`examples/mcp_adapter/uc-mcp.service` is a service unit template for the
loopback adapter. Substitute `@UC_PYTHON@` and `@UC_ADAPTER_CONFIG@` with the
virtual environment Python path and the operator-owned adapter config path,
then install it as a user unit:

```bash
cp examples/mcp_adapter/uc-mcp.service "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/uc-mcp.service"
# Edit the two @...@ placeholders in the copied unit file.
systemctl --user daemon-reload
systemctl --user enable --now uc-mcp.service
systemctl --user status uc-mcp.service
```

The unit runs with `UMask=0077`, `NoNewPrivileges=true`, `PrivateTmp=true`,
and restarts on failure. It sets no bind address; the adapter config enforces
loopback-only binding. Apply, verification, and rollback procedures for client
and unit configuration are in `docs/MCP-ADAPTER.md`; transport and audit
controls are in `docs/SECURITY.md`.

## 8. Validation and performance checks

Run the sequence below on a new deployment and record content-safe reports
under `state/reports/` outside the repository. CI runs the synthetic portions
automatically. The complete runbook is `docs/DEPLOYMENT-VALIDATION.md`.

1. **Config and policy:** `validate-config --config "$CONFIG" --json`;
   confirm exit 0 and the effective policy scope.
2. **Conformance smoke:** run the core, SQLite backend, and (if selected)
   offline Postgres fake-backend suites:

   ```bash
   .venv/bin/unified-context-core conformance run --profile synthetic-v1 \
     --json-report state/reports/core-smoke.json
   .venv/bin/unified-context-core conformance run --profile synthetic-v1 \
     --suite backend --backend sqlite --fixtures conformance/fixtures \
     --json-report state/reports/backend-sqlite.json
   .venv/bin/unified-context-core conformance run --profile synthetic-v1 \
     --suite backend --backend postgres --fixtures conformance/fixtures \
     --json-report state/reports/backend-postgres-fake.json
   ```

3. **Build, validate, activate:** complete step 6 and confirm `health` and a
   read-only search succeed.
4. **Search smoke:** use the content-safe helper rather than redirecting raw
   search output, which contains document text:

   ```bash
   .venv/bin/python scripts/search_smoke.py \
     --config "$CONFIG" --query "alpha beta gamma retrieval" \
     --output state/reports/search-smoke.json --json
   ```

5. **MCP surface:** call a small authenticated search through each configured
   MCP client and run `--check-config` for the adapter.
6. **Validation examples and golden set:** validate the committed example,
   then replace it with an operator-owned deployment golden set outside git
   (see `examples/validation/README.md`):

   ```bash
   .venv/bin/unified-context-core golden validate \
     --golden examples/validation/golden.example.json --json
   .venv/bin/unified-context-core golden run \
     --golden examples/validation/golden.example.json \
     --config "$CONFIG" --mode lexical --scale synthetic \
     --output state/reports/golden.json --json
   ```

   Reports are content-safe. The committed example is status `SEED` and
   claims no production results; thresholds and comparison rules are in
   `docs/GOLDEN-HARNESS-RUNBOOK.md`.
7. **Performance:** run the deployment benchmark with the example query set
   and record build metadata and latency percentiles:

   ```bash
   .venv/bin/python scripts/benchmark_deployment.py \
     --config "$CONFIG" --queries examples/validation/queries.example.json \
     --output state/reports/benchmark-lexical.json \
     --mode lexical --limit 10 --repetitions 3 --concurrency 1 --warmup 1 --json
   ```

   Use `--mode hybrid` when the vector leg is configured; a degraded run is
   not a hybrid pass. Additional efficiency checks are described in
   `docs/RETRIEVAL-EFFICIENCY-ACCEPTANCE.md`.
8. **Security canary:** exercise a synthetic secret canary through every
   enabled adapter/source into a temporary index and confirm the raw marker
   appears nowhere in the index, reports, logs, or telemetry. Scan the
   repository tree:

   ```bash
   .venv/bin/python scripts/scan_sanitized.py --source-tree .
   ```

9. **Restore and rollback checks:** run the non-destructive restore drill
   (`ops restore-drill`, see `docs/OPERATIONS.md`) and record results.

## 9. Backup, restore, and rollback

Back up the configuration, policy pack, operator token files, and the active
index generation. Keep backups outside source roots and outside the
repository, and keep restic or database credentials in operator-owned
environment files only.

- **SQLite index:** back up the active index database and the generation work
  directory together, including any retained rollback generation.
- **Postgres index:** use `ops dump` and the staged backup flow in
  `docs/OPERATIONS.md`:

  ```bash
  .venv/bin/unified-context-core ops dump \
    --output state/backups/uc.dump --json
  ```

- **Restore drill:** verify a fresh dump without touching production data:

  ```bash
  .venv/bin/unified-context-core ops restore-drill \
    --dump state/backups/uc.dump \
    --production-database unified_context \
    --restore-target uc_restore_drill --json
  ```

  Produce and validate a restore receipt when prune gating is enabled; see
  `docs/OPERATIONS.md` for `ops restore-receipt produce|validate|renew` and
  the private `restore_receipts_dir` and optional HMAC key requirements.
- **Restore:** restore the database or generation to a new target first,
  validate it read-only with `index validate`, then activate explicitly.
  Never restore over the only good copy.

Rollback procedures:

- **Index generation:** switch back to the previous retained generation:

  ```bash
  .venv/bin/unified-context-core index rollback \
    --config "$CONFIG" --work-dir "$WORK_DIR" --build-id "$PREVIOUS_BUILD_ID" --json
  ```

  Verify with `health --config "$CONFIG" --json` and a read-only smoke search.
  Prune and rollback gates match activation gates (restore receipt or explicit
  first-prune authorization). Never delete the rollback generation before the
  new generation is accepted.
- **Config or policy:** restore the previous validated config/policy file,
  re-run `validate-config`, and rebuild/activate if the policy fingerprint
  changed.
- **MCP adapter or client:** stop the adapter service, restore the previous
  adapter and client configuration, then start the service again. The exact
  rollback steps and verification commands are in `docs/MCP-ADAPTER.md`.
- **Operations assets:** backup, restore, unit, and scheduling rollback
  procedures are in `docs/OPERATIONS.md`.

Record the rollback evidence (content-safe reports, build IDs, commands) with
the deployment record.
