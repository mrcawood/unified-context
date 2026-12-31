# Operations

Operational guidance for running Unified Context: building releases, installing
offline, running index cycles, managing backups and restore receipts, policy
reduction, archive projection, session enablement, and telemetry.

All commands below run from a repository checkout with the package installed
(`python -m pip install -e ".[test,quality]"`). Paths such as `$UC_CONFIG`,
`$UC_WORK`, and `$UC_EVIDENCE` are placeholders for operator-owned locations
outside the repository.

## Runtime operation

- Defaults use `sessions.enabled=false`, stdio transport, and the SQLite
  reference backend declared by `builtin:sqlite`.
- `builtin:postgres` implements the same storage/retrieval contract with
  storage schema `3.1.0`. Connection settings live in `index.backend_options`
  (`dsn_env`, `schema`, `embedding_dimensions`) or the environment; no endpoint
  or DSN credential is embedded in code. Only schema `public` is supported.
  Install the optional driver with `pip install ".[postgres]"`.
- When a policy scope lists `vector` in `retrieval_legs.optional` or
  `retrieval_legs.required`, `index build` resolves the embedder from
  `UNIFIED_CONTEXT_OLLAMA_ENDPOINT` and `UNIFIED_CONTEXT_OLLAMA_MODEL`
  (dimensions from `index.backend_options.embedding_dimensions`), embeds chunks
  in batches (`UNIFIED_CONTEXT_EMBED_BATCH_SIZE`, default 64), and records the
  embedder binding in generation metadata. Missing bindings or an unavailable
  embedder degrade visibly to lexical-only with `VECTOR_UNAVAILABLE` /
  `LEXICAL_ONLY` warnings.
- Postgres generations are rows keyed by `generation_id`; `uc_activation` is
  the only cross-generation table and activation/rollback flips its active
  build pointer atomically. Per-generation HNSW indexes are dropped when a
  replaced generation is retired.
- Offline Postgres conformance uses an injectable in-memory tagged-SQL test
  double (`execution_mode=offline-in-memory-fake`); it proves contract
  mechanics, not live PostgreSQL correctness. Live tests skip unless
  `UNIFIED_CONTEXT_POSTGRES_DSN` is configured.
- Read-only commands do not create directories or mutate sources. Index builds
  publish side-by-side generations; activation is an explicit symlink
  operation.
- Tombstones filter ingestion, indexing, export, projections, and read paths.
  Backup erasure reports `UNSUPPORTED`/`UNVERIFIED` unless a local backup
  adapter proves it.
- Snapshot v2 is a retrieval projection, not a canonical archive. Canonical
  archives are a local prerequisite with independent fidelity, retention,
  backup, and deletion design.
- The `builtin.conversation-archive` source kind `session` reads only a
  `conversation-archive-v1` manifest and its `canonical/` JSONL shards; raw
  export directories are refused and `DELTA` mode is rejected. Archive
  citation records use the manifest path, shard SHA-256, and record
  identifier; canonical `ucturn:v1` turn URIs use the `id=<encoded turn_id>`
  form.

## Verified release build

Build release artifacts from a clean committed source tree, outside the
repository. `scripts/build_release_metadata.py` refuses to generate metadata
while tracked or untracked source files differ from the commit.

```bash
git status --porcelain
PYTHONDONTWRITEBYTECODE=1 python -m pytest -q --junitxml="$TMPDIR/uc-junit.xml"
python -m build --wheel --sdist --outdir "$TMPDIR/uc-dist"
python scripts/build_release_metadata.py \
  --dist "$TMPDIR/uc-dist" --output "$TMPDIR/uc-artifacts" \
  --test-report "$TMPDIR/uc-junit.xml"
python scripts/verify_release.py --artifacts "$TMPDIR/uc-artifacts"
```

The metadata script derives the version from
`src/unified_context_core/_version.py`, verifies artifact filenames, records
the source commit/tree, source diff hash, sanitizer report hash, and test
report hash, updates the SBOM for the release version, and writes
`release-manifest.json`, `provenance.json`, and `SHA256SUMS`. It never
publishes and leaves publication gates false. `verify_release.py` checks
artifact hashes and sizes, `SHA256SUMS`, clean-source provenance, publication
gates, and SBOM version/PURL consistency. Built artifacts are not committed to
the repository.

## Offline installation

Build the wheel and sdist on a connected machine, copy them with a local
wheelhouse, and install into a clean virtual environment:

```bash
python -m venv venv
venv/bin/python -m pip install --no-index --find-links "$WHEELHOUSE" \
  unified-context-core
venv/bin/python -m pip check
```

The sdist includes `tests/`, `scripts/`, `docs/`, `conformance/`, `contracts/`,
`examples/`, and `.github/` via `MANIFEST.in`. Release metadata and built
artifacts are repository-level files and are not embedded in the sdist; CI
builds a fresh sdist and runs its test suite standalone.

## Source and tree hygiene

```bash
python scripts/scan_sanitized.py --source-tree .
python scripts/setup_fixtures.py
```

`scan_sanitized.py` is a stdlib-only scanner for private paths, hostnames,
credential shapes, and content-safety metadata. It skips `.git` and build
caches and never writes outside the requested JSON report. The CI quality
workflow runs the source-tree scan.

## MCP adapter and loopback service

The adapter config schema, authentication, tool surface, and client templates
are documented in `docs/MCP-ADAPTER.md`. Validate a config without starting a
listener:

```bash
python -m unified_context_core.adapter --config "$ADAPTER_CONFIG" --check-config
```

`examples/mcp_adapter/uc-mcp.service` is a user-unit template. Substitute the
Python interpreter and adapter config paths at install time; the adapter
validates that the bind address is loopback only and rejects anything except
`127.0.0.1` or `::1`.

## Golden evaluation

Golden set validation, the wall-clock harness, scoring, parity comparison, and
dual-run ledgers are documented in `docs/GOLDEN-HARNESS-RUNBOOK.md`. The
synthetic example is `examples/validation/golden.example.json`.

```bash
unified-context-core golden validate \
  --golden examples/validation/golden.example.json --json
```

## Operations and policy tooling

### Scheduling with systemd

Any scheduler can call `ops index-cycle` and `ops metrics-record`. A minimal
user timer pair:

```ini
# ${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/uc-index.service
[Unit]
Description=Unified Context index cycle

[Service]
Type=oneshot
Environment=UC_CONFIG=%h/.config/unified-context/config.json
ExecStart=%h/.local/bin/unified-context-core ops index-cycle \
  --config %E/UC_CONFIG --work-dir %h/.local/share/unified-context/index --json
```

Pair it with a `uc-index.timer` using `OnCalendar=*:0/15` (or your preferred
cadence) and enable with `systemctl --user enable --now uc-index.timer`.
Set `PYTHONDONTWRITEBYTECODE=1` and keep config, state, and receipts under
operator-owned paths outside source roots.

### Index cycle

```bash
unified-context-core ops index-cycle \
  --config "$UC_CONFIG" --work-dir "$UC_WORK/index" \
  --restore-receipt "$UC_RECEIPT" --authorize-first-prune --json
```

An index cycle builds a generation, validates it, and activates it. Restore
gated pruning requires a valid restore receipt, and the first prune requires
explicit authorization. The order is plan, receipt, authorize, prune, activate.
The last known-good generation is never deleted.

### Metrics

```bash
unified-context-core ops metrics-record \
  --state "$UC_WORK/ops/metrics.json" --config "$UC_CONFIG" \
  --probe-mcp --json
unified-context-core ops metrics-export \
  --state "$UC_WORK/ops/metrics.json" --output "$UC_WORK/ops/metrics.prom"
```

Metrics records are content-free: counts, latencies, freshness, and
retrieval-leg status only.

### Webhook

`ops webhook` runs an HMAC-verified receiver that triggers an index cycle on
allowed repository pushes. Supply the secret from a local file or environment,
never from git. Bind to loopback by default and expose it only through an
explicit reverse proxy or tunnel.

### Dedicated dump, staging, and restic tags

For a Postgres deployment:

```bash
unified-context-core ops dump \
  --output "$UC_WORK/backups/uc.dump" --database unified_context --json
unified-context-core ops stage-dump \
  --dump "$UC_WORK/backups/uc.dump" --staging-dir "$UC_WORK/staging" \
  --tag uc-postgres-main --repository "$RESTIC_REPO" --json
unified-context-core ops tag-snapshot \
  --snapshot-id "$SNAPSHOT_ID" --add uc-postgres-main \
  --repository "$RESTIC_REPO" --json
```

`stage-dump` records the artifact SHA-256, byte size, TOC table count, and
required core tables verified with `pg_restore --list`. The RESTIC
credentials live in the operator's restic environment, never in repository
files.

### Restore drill

`ops restore-drill` restores a dump into a non-production database, checks
required tables, and writes a content-safe report. It refuses to target the
production database name:

```bash
unified-context-core ops restore-drill \
  --dump "$UC_WORK/backups/uc.dump" \
  --production-database unified_context \
  --restore-target uc_restore_drill --json
```

### Restore-receipt producer and validator

```bash
unified-context-core ops restore-receipt produce \
  --drill-report "$UC_EVIDENCE/drill.json" \
  --receipts-dir "$UC_RECEIPT_DIR" --json
unified-context-core ops restore-receipt validate \
  --receipt "$UC_RECEIPT_DIR/receipt.json" --json
unified-context-core ops restore-receipt renew \
  --receipt "$UC_RECEIPT_DIR/receipt.json" --json
```

Create `restore_receipts_dir` outside all source roots with mode `0700`;
receipts are written `0600`. Set `restore_receipt_key_file` to a private HMAC
key file with mode `0600`/`0400`. An HMAC key is optional but is required for adversarial-write protection:
without it, receipts use a deterministic
`sha256:` canonical digest that detects field tampering but does not
authenticate against someone who can rewrite the directory and recompute the
digest. The key file is never committed to git. `restore_receipt_selection:
"latest_valid"` accepts only validated, unexpired receipts.

### Policy pack and reduction

`examples/policy/example-v1.json` is a data-driven `PolicyPack` covering
lexical settings, identifier patterns, redaction additions, authority tiers,
and presentation. `examples/reduction/gmail-default-v1.json` and
`examples/reduction/chatgpt-default-v1.json` are JSON rule packs for relevance
reduction.

Reduction stays disabled by default. Review a dry run before enabling:

```bash
unified-context-core ops reduction-dry-run \
  --policy examples/reduction/gmail-default-v1.json \
  --records "$UC_RECORDS" --max-reason-samples 16 --json
unified-context-core ops reduction-review-record \
  --report "$UC_DRY_RUN_REPORT" --output "$UC_REVIEW_ARTIFACT" \
  --operator "$UC_OPERATOR" --operator-review REVIEWED --json
```

Apply the text-only enablement fragment
`examples/reduction/config.reduction-enable.txt` only after a recorded review.

### Archive projection and session enablement

Archive projection commands are `ops archive preflight|build|rollback|drop|canary`.
They require a recorded archive citation decision
(`examples/archive/citation-decision.example.json`) supplied as `--citation-record`
before preflight/build/canary and session gates, and a private HMAC report
signing key passed with `--key-file`. Projection output belongs in an
operator-chosen private work directory outside the archive root.

```bash
unified-context-core ops archive preflight \
  --config "$UC_CONFIG" --citation-record examples/archive/citation-decision.example.json \
  --key-file "$UC_KEY_FILE" --json
```

Session enablement uses `ops session-enablement gates|approve|apply|rollback`.
The machine-readable settings block is `examples/session/session-enablement.json`;
`examples/session/config.sessions-enable.txt` and
`examples/session/config.sessions-rollback.txt` are text-only fragments. The
current index generation is preserved on rollback and session tools return a
typed `CAPABILITY_DISABLED` response while `sessions.enabled=false`.

### Raw ChatGPT reduced ingest

`ops raw-chatgpt preflight|plan|review-record|ingest|verify-citations` handles
reduced ingest of a ChatGPT export under the ChatGPT reduction rule pack.
Raw zips and excluded paths are never opened or indexed; a signed approved
PII review artifact is required before any write. The runbook is
`docs/RAW-CHATGPT-INGEST.md`; templates are under `examples/raw_chatgpt/`.

### Live gates

Production enablement of archive projection, session tools, and raw ingest is
operator-gated. Do not enable sessions, point a source at a raw export root, or
enable reduction until the corresponding review artifacts exist and the
configuration validates cleanly.

## Telemetry operations

```bash
unified-context-core telemetry status --config "$UC_CONFIG" --json
unified-context-core telemetry summary --config "$UC_CONFIG" --json
unified-context-core telemetry soak-status --config "$UC_CONFIG" --json
unified-context-core telemetry export-prometheus --config "$UC_CONFIG" --json
```

The telemetry store is content-free: identifiers, counts, latencies, and
status codes only. Retention and rollup commands are `telemetry rollup` and
`telemetry prune`; epoch administration uses `telemetry epoch`. See
`docs/TELEMETRY.md` for the event model and configuration.

## Backup and recovery outline

1. Back up the index/metadata store and any Postgres database with `ops dump`
   and the restic flow above; keep restic credentials outside the repository.
2. Back up archive outputs and receipts separately; they are not part of the
   index generation.
3. Periodically run `ops restore-drill` against a fresh dump and record a
   receipt. Pruning requires a valid restore receipt.
4. Keep the repository's synthetic fixtures out of backups; they are
   reproducible with `scripts/setup_fixtures.py`.

## Rollback

- Index generations: activate a previous generation with the storage
  activation command or `ops archive rollback` for archive projections.
- Sessions: write the validated rollback config with
  `ops session-enablement rollback --config "$UC_CONFIG" --output "$UC_NEXT_CONFIG"`
  and install it; session tools return typed disabled responses.
- MCP adapter: stop the service, restore the previous adapter/core config and
  environment, then start it again.
- Reduction: set `reduction.enabled=false` and `dry_run=true` in config.
