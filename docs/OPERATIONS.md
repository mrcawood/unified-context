# Operations

## Verified release build

Build release artifacts only from a clean committed source tree. The
implementation worktree may be dirty during development, but
`build_release_metadata.py` refuses to generate release metadata while
tracked or untracked source files differ from the commit (the `artifacts/`
output directory is excluded because the script writes it).

On the release commit, with the test environment active:

```bash
git status --porcelain
PYTHONDONTWRITEBYTECODE=1 python -m pytest -q --junitxml="$TMPDIR/uc-junit.xml"
python -m build --wheel --sdist --outdir "$TMPDIR/uc-dist"
python scripts/build_release_metadata.py \
  --dist "$TMPDIR/uc-dist" --output artifacts \
  --test-report "$TMPDIR/uc-junit.xml"
python scripts/verify_release.py --artifacts artifacts
```

The metadata script derives the version from
`src/unified_context_core/_version.py`, verifies artifact filenames, records
the source commit/tree, source diff hash, sanitizer report hash and test
report hash, updates `sbom.spdx.json` for the release version, and writes
`release-manifest.json`, `provenance.json` and `SHA256SUMS`. It never
publishes and leaves all publication gates false. `verify_release.py`
checks artifact hashes/sizes, `SHA256SUMS`, the clean-source provenance,
publication gates and SBOM version/purl consistency.

## Offline installation

Use `--no-index --find-links "$WHEELHOUSE"` plus the built `dist`
directory. Clean virtual environments must pass `pip check` and run from
outside the checkout. The Dell adapter wheel is Dell-local and is never
copied into the handover. The handover contains the core wheel/sdist,
contracts, synthetic conformance assets, examples, adapter skeleton,
documentation, and release metadata. The sdist includes the committed `tests/`, `scripts/`, `docs/`, `conformance/`,
`contracts/`, `examples/` and `.github/` trees via `MANIFEST.in`. Release
artifacts and provenance are repository/handover-level files and are not
embedded in the sdist (self-referential); release-only tests skip when run
from an extracted sdist, and CI runs the extracted sdist suite.

## Handover verification

`scripts/scan_sanitized.py --handover <tree>` scans a release or handover
tree for private paths, hostnames, credentials and raw WP-00 baseline
material; `.git` and build caches are skipped. `scripts/verify_release.py`
verifies the committed artifacts and metadata. The backend report command is
`unified-context-core conformance run --suite backend --backend sqlite
--fixtures conformance/fixtures`. It produces `suite=backend`,
`backend=sqlite`, and `contract=storage-retrieval-v1`. The adapter
old-binary sub-check is `NOT_RUN` with `adapter_version_under_test=
NOT_INSTALLED` when the Dell adapter is absent; core contract tests remain
`core_contract.status=PASS` and `adapter_compatibility.status=NOT_RUN`.
The adapter wheel must not be added to the handover to satisfy a sub-check.

## Runtime operation

- Generic defaults use `sessions.enabled=false`, stdio transport, and the
  SQLite reference backend.
- `builtin:postgres` is the homelab Postgres/pgvector backend; it implements
  the same storage/retrieval SPI and the current core storage schema `3.1.0`.
  The proposal's earlier "schema 3.0.0 only" wording is reconciled to `3.1.0`
  after the WP-J chunk layer; legacy v1/v2 migration sources are rejected with
  `LEGACY_MIGRATION_UNSUPPORTED`, and current-schema side-by-side migration is
  typed `SIDE_BY_SIDE_MIGRATION_UNSUPPORTED`. Connection settings live in
  `index.backend_options` (`dsn_env`, `schema`, `embedding_dimensions`) or the
  environment; no endpoint or DSN credential is embedded in core code.
  Only schema `public` is supported (runtime SQL is `public.`-qualified);
  non-public schemas fail with `POSTGRES_SCHEMA_UNSUPPORTED`. Install the
  optional driver with `pip install '.[postgres]'` (`psycopg[binary]==3.3.11`).
- Postgres generations are rows keyed by `generation_id` (the leading key on
  every generation-scoped table). `uc_activation` is the only cross-generation
  data table and activation/rollback flips its active build pointer
  atomically; prune gates match the SQLite SPI. Per-generation partial HNSW
  indexes over `embedding vector_cosine_ops` are created during build; a
  prune-applying activation retires the replaced generation, drops its HNSW
  index, clears `hnsw_index_name`, and records state `RETIRED`.
- Postgres `validate` checks schema/tables, counts and FTS counts, foreign-key
  queries, a real FTS read query, metadata, content hashes, content
  fingerprint, `db_sha256`, and manifest hash/fields. Existing-schema catalog
  or migration-checksum drift fails with `POSTGRES_SCHEMA_CONFIG_MISMATCH`;
  embedding-dimension drift fails with `EMBEDDING_DIMENSIONS_MISMATCH`.
  Index build/validate/prune/activate/rollback/search/health CLI commands
  dispatch on `config.index.backend` (production `builtin:postgres` wiring).
- Production hybrid wiring: when a policy scope lists `vector` in
  `retrieval_legs.optional` or `required`, `index build` resolves
  `OllamaEmbedder` from `UNIFIED_CONTEXT_OLLAMA_ENDPOINT` (model from
  `UNIFIED_CONTEXT_OLLAMA_MODEL`, dimensions from
  `index.backend_options.embedding_dimensions`), embeds chunks in batches
  (`UNIFIED_CONTEXT_EMBED_BATCH_SIZE`, default 64), and stores the embedder
  binding in generation metadata. CLI and adapter search construct the same
  embedder plus a `PgVectorProvider` over the active generation; missing
  bindings or an unavailable embedder degrade visibly to lexical-only with
  `VECTOR_UNAVAILABLE` / `LEXICAL_ONLY` warnings. A build with `vector`
  configured fails closed with `EMBEDDER_ENDPOINT_UNAVAILABLE` when the
  endpoint env var is unset.
- Offline Postgres conformance (31 cases) uses an injectable in-memory
  tagged-SQL test double that models JSONB casts/decoded rows, constraints,
  tsquery AND/fallback, cosine vector ordering, DDL catalog retention, and
  validate counts/FKs; the report labels itself
  `execution_mode=offline-in-memory-fake` with behavioral-model evidence scope,
  not live PostgreSQL correctness. Live connectivity tests skip unless
  `UNIFIED_CONTEXT_POSTGRES_DSN` is configured and assert required
  `vector`/`pg_trgm` extension presence; live build/read/HNSW/EXPLAIN,
  catalog-equality, and 65,000-chunk/production-scale latency measurements
  remain operator-run blocked gates.
- Read-only commands do not create directories or mutate sources.
- Index builds publish side-by-side generations; activation is an explicit
  symlink operation. Never let an older binary open a newer index.
- Tombstones filter ingestion, indexing, export, projections, and read
  paths. Backup erasure is `UNSUPPORTED/UNVERIFIED` unless a local backup
  adapter proves it.
- Snapshot v2 is a retrieval projection, not a canonical archive.
  Canonical archives are a local prerequisite with independent fidelity,
  retention, backup, and deletion design.
- The `builtin.conversation-archive` source kind `session` reads only a
  `conversation-archive-v1` manifest and its `canonical/` JSONL shards;
  raw export directories are refused and `DELTA` mode is rejected. WP-C
  rehearses on synthetic fixtures only, with `sessions.enabled=false` and
  no production archive projection. D7 citations use manifest path plus
  shard sha256 plus record identifier; canonical `ucturn:v1` turn URIs use
  the `id=<encoded turn_id>` form. Manifest/record counts and content hashes
  are reconciled, attachment refs map to turn artifacts, and tombstone-store
  load errors abort collection fail-closed.

## Migration rehearsal and parallel adoption (WP-11)

Migration, cutover, and rollback are rehearsed on synthetic copies before
any production claim. The rehearsal tooling and runbooks live under
`$EVIDENCE/wp11/`; the authoritative procedures are
`migration-runbook.md` and `rollback-runbook.md`.

```bash
export EVIDENCE="$PWD/evidence/wp11"
export UV_PROJECT_ENVIRONMENT="$EVIDENCE/wp11/uv-env"
cd packages/unified-context-core
uv run --offline --extra test pytest -q \
  tests/integration/test_release_rehearsal.py \
  tests/integration/test_parallel_adoption.py \
  tests/integration/test_pruning_rollback_rehearsal.py
cd ../unified-context-mcp
uv run --offline --extra test pytest -q \
  tests/test_cutover_rollback.py tests/test_parallel_adoption.py
uv run --offline --project "$PWD" \
  python "$EVIDENCE/wp11/run_rehearsal.py" \
  --profile dell-v1-synthetic --sessions-enabled \
  --work-dir "$(mktemp -d)" --json \
  > "$EVIDENCE/wp11/rehearsal-result.json"
uv run --offline --project "$PWD" \
  python "$EVIDENCE/wp11/parallel_adoption.py" \
  --profile dell-v1-synthetic --sources kb,git,workstream \
  --sessions-disabled --work-dir "$(mktemp -d)" --json \
  > "$EVIDENCE/wp11/parallel-adoption.json"
```

The rehearsal verifies legacy v1/v2 discovery, side-by-side v3 build,
alias/collision handling, synthetic parity, explicit symlink activation,
direct legacy SQLite open through `CONTEXT_DB`, real legacy health/MCP smoke
before cutover and after rollback, injected build failure, and full
symlink/artifact/config/policy/`current.json` bundle rollback. Per-step state
manifests are captured while each state exists: legacy discovery, candidate
build, activation, injected-failure pointer check, and final rollback. The
legacy v1/v2 hashes must remain unchanged. The old-binary check performs a
real `ContextDB(readonly=False)` write-open against a mode-`0400` copy of the
v3 generation and records SQLite's read-only refusal; it does not claim a
legacy schema guard.

Parallel adoption builds every source comparison from the full synthetic
corpus (5 documents and 2 session turns) and records actual corpus/index
hashes. Source cutover is applied only at the config/authority layer. Earlier
sources remain on candidate while a later source's empty-candidate failure
is injected, and the failed source returns to incumbent while earlier
candidate pointer/index hashes stay unchanged. Rollback then proceeds one
source at a time with the same mixed-state assertions. The incumbent remains
authoritative until each source passes; a source failure never changes
already-migrated or untouched sources. Synthetic evidence proves mechanics
only: it is not a drop-in-replacement, canonical-archive, or
production-cutover claim.

Restore-gated pruning requires a valid restore receipt, and first prune
requires explicit authorization. The documented order is
`plan -> receipt -> authorize -> prune -> activate`. Session rollback uses
`TombstoneReconciler` filtered replacement so a deleted session stays
absent. The last known-good generation is never deleted.

Private-gold production evaluation requires explicit `--gold-set` and
`--session-gold-set` inputs. The gold file must be self-contained with
`documents` (and optional `session_turns`); a query-only legacy gold file
fails closed instead of borrowing the synthetic corpus. The private path
builds actual legacy and candidate indexes from that same gold corpus and
measures recall/latency/index-size deltas, per-source cutover/rollback, and
WP-04 optimization metrics. When `DELL_GOLD_SET` or
`DELL_SESSION_GOLD_SET` is absent, the gate exits 69 with
`BLOCKED — PRIVATE GOLD UNAVAILABLE`; no `private-gold-check.json` or
production-cutover claim is produced. The private path is exercised only
with synthetic gold in scratch, never with real private gold. The optional
production read-only gate remains `NOT_AUTHORIZED / UNVERIFIED` unless
separately approved.

## MCP adapter and loopback cutover (WP-E)

The upstream adapter is launched with:

```bash
python -m unified_context_core.adapter --config <adapter-config.json>
python -m unified_context_core.adapter --config <adapter-config.json> --check-config
```

It loads a strict adapter config (loopback `127.0.0.1` or `::1` only), reads
per-client bearer tokens from an operator-owned mode `0600` token file,
resolves the configured `sqlite`/`postgres` backend reader through the
explicit registry, injects it into the core tool layer, and serves the nine
core tools plus disposition aliases. Session tools return typed
`CAPABILITY_DISABLED` responses while `sessions.enabled=false`. Tool calls
have a bounded timeout and stable errors; audit records are content-free
JSONL. The unit template and client config proposals live in
`examples/homelab/mcp_adapter/`, with operator apply/rollback steps and
pending acceptance gates in `docs/MCP-ADAPTER.md`. WP-E made no live host,
unit, token, Hermes, or Cursor changes.

## Golden evaluation (WP-D)

Golden-set validation, wall-clock harness, incumbent parity scoring, tool
parity, and the production-to-production runbook are documented in
`docs/GOLDEN-HARNESS-RUNBOOK.md`. The committed seed is
`examples/homelab/golden/homelab-golden-v1.json` (50 comparable plus 10
new-capability queries); it claims no production results. `golden run`
reads the configured active index read-only through the backend factory and
writes no source or index state. When telemetry is enabled in the
core config, `golden run` also emits one content-free evaluation event with
per-query detail rows through the synchronous fail-closed telemetry writer.
The CLI reports `telemetry.evaluation_event_id` and `telemetry.run_id` on
success; a telemetry write failure exits nonzero and emits no PASS output or
dual-run export. `golden tool-parity` evaluates the committed
disposition table and reports `PENDING_OPERATOR_ACCEPTANCE` until WP-E
accepts every row.

## Incumbent retirement readiness (WP-G)

WP-G delivers the retirement readiness validator, evidence template, proposed
documentation changes, and operator freeze/removal runbook in
`docs/INCUMBENT-RETIREMENT.md` and `examples/homelab/retirement/`. The
validator is `unified-context-core ops retirement-readiness` (wrapper:
`scripts/retirement_readiness.py`; shell wrapper:
`examples/homelab/scripts/uc-retirement-readiness.sh`). It is read-only and
evidence-only, fails closed when any gate evidence is missing or failed, and
emits a content-safe report (`evidence_only: true`,
`live_actions_performed: false`, `operator_gated: true`). All six gates
(canonical 16-row disposition operator acceptance, two consecutive clean index
cycles with distinct cycle/build ids, recorded restore drill with no failure
reasons and explicit `production_data_mutated: false`, receipt-bound deletion
canary with post-delete absence evidence, 14 distinct shadow days and at least
200 executed queries with no shadow waiver, and no P0 over a valid nonzero
non-future window) must pass before `status=READY`. Live evidence collection,
incumbent write-path freeze, unit removal, client-cutover verification, and
REDACTED/KB/homelab documentation updates are operator-gated and unrun in this
repository; no live host, systemd, database, KB, or wiki state was changed.

## Publication boundary

No publication occurs in WP-08. Before any publication, configuration must
name the operator security-disclosure contact, release signer/trust anchor, and
immutable artifact-store endpoint. One production release is supported at
cutover; the previous generation is rollback-only. Artifact movement between
trust domains requires separate per-artifact operator authorization naming
hashes, source, destination, and purpose.

## Operations and policy (WP-I)

All WP-I assets are repository files; no live host, systemd, Docker, Postgres,
or restic state is changed by the implementation. Live activation, database
dump/restore, and dry-run review are operator-gated.

### Units and timers (`examples/homelab/systemd/`)

- `uc-webhook.service` — HMAC-SHA256 webhook receiver, main-branch filter, and
  ff-only pull; `[Install] WantedBy=default.target` so it is enabled and
  reboot-persistent; reads its configuration from `UC_WEBHOOK_*` in
  `uc-ops.env`; starts `uc-indexer@<branch>`.
- `uc-indexer@.service` — systemd user template; runs one `ops index-cycle`
  with `%i` as the trigger label. Generation build is side-by-side; activation
  remains gated by validation and the restore-receipt prune gate. With
  `restore_receipt_selection: "latest_valid"` in config (the homelab config),
  the cycle selects the newest valid receipt for its build from
  `restore_receipts_dir`; no receipt argument is needed in the unit.
- `uc-index-metrics.service` + `uc-index-metrics.timer` — every five minutes,
  runs `ops metrics-record` (deriving health/lag/source generation from the
  configured index and probing MCP) then `ops metrics-export` to write
  Prometheus text from the content-free metrics state file.
- `uc-reconcile.service` + `uc-reconcile.timer` — nightly reconcile cycle at
  03:15 with `Persistent=true`.

Operator apply (on the index host, in a shell with the repo and
`unified-context-core` on `PATH`):

```bash
mkdir -p "$HOME/.config/systemd/user" "$HOME/.config/unified-context"
install -d -m 700 "$HOME/.local/share/unified-context/restore-receipts"
cp examples/homelab/systemd/uc-*.service examples/homelab/systemd/uc-*.timer \
  "$HOME/.config/systemd/user/"
chmod 600 "$HOME/.config/unified-context/uc-webhook.secret"
# uc-ops.env holds UC_WEBHOOK_* configuration (see below), never the secret.
systemctl --user daemon-reload
systemctl --user enable --now uc-index-metrics.timer uc-reconcile.timer
systemctl --user enable --now uc-webhook.service
```

Restore-receipt gate configuration: the shipped `config.homelab-v1.json` sets
`restore_receipt_selection: "latest_valid"` and a placeholder
`restore_receipts_dir` (`../restore-receipts`). Point `restore_receipts_dir`
at the operator-owned private directory created above (or another path
outside source roots, mode `0700`) so the scheduled cycle reaches the receipt
gate once receipts are populated; with no directory configured, deletions
stay blocked and the cycle reports `CONFIG_INCOMPLETE` /
`RESTORE_RECEIPTS_DIR_UNSET`. Create a private key file (mode `0600`/`0400`,
never in git) and set `restore_receipt_key_file` to its path. HMAC signing is
required for adversarial-write protection; without a key, receipts fall back
to a deterministic `sha256:` canonical digest that detects field tampering
but assumes the receipts directory is operator-private. See
`examples/homelab/README.md`.

`uc-webhook.secret` holds the HMAC secret; `uc-ops.env` may hold non-secret
paths and environment names only. Never put a token in a unit file or git.

Operator rollback:

```bash
systemctl --user disable --now uc-index-metrics.timer uc-reconcile.timer
systemctl --user disable --now uc-webhook.service
systemctl --user stop uc-webhook.service "uc-indexer@main" || true
rm -f "$HOME/.config/systemd/user/uc-webhook.service" \
      "$HOME/.config/systemd/user/uc-indexer@.service" \
      "$HOME/.config/systemd/user/uc-index-metrics.service" \
      "$HOME/.config/systemd/user/uc-index-metrics.timer" \
      "$HOME/.config/systemd/user/uc-reconcile.service" \
      "$HOME/.config/systemd/user/uc-reconcile.timer"
systemctl --user daemon-reload
```

Rollback keeps the incumbent system and the active index generation intact;
no live data is deleted.

Webhook configuration uses `UC_WEBHOOK_SECRET_FILE`,
`UC_WEBHOOK_REPO`, optional `UC_WEBHOOK_BRANCH` (default `main`),
`UC_WEBHOOK_REMOTE` (default `origin`), `UC_WEBHOOK_ALLOWED_REPO`,
`UC_WEBHOOK_BIND` (default `127.0.0.1`), `UC_WEBHOOK_PORT` (default `8788`),
and `UC_WEBHOOK_READ_TIMEOUT` (default `15` seconds). The unit runs
`ops webhook` with no flags, so the documented environment file is honored;
CLI flags override the environment when supplied. Signature verification
happens before JSON parsing; dirty worktrees, detached HEAD, wrong branches,
and non-fast-forward updates are refused; no force/reset/rebase command is
used.

**Forgejo → receiver ingress.** Forgejo runs on REDACTED while the index host
is REDACTED. Two supported paths:

1. *Authenticated LAN bind (incumbent pattern):* set
   `UC_WEBHOOK_BIND` to the index host's LAN IP (for example
   `198.51.100.10`) and point the Forgejo webhook URL at
   `http://<index-host>:<port>/`. The receiver accepts explicit non-wildcard
   IP binds only; every payload is HMAC-SHA256 authenticated with the shared
   secret before JSON parsing, so a non-LAN-access-controlled network
   segment should firewall the port to the Forgejo host only. Wildcard binds
   are refused.
2. *Loopback + SSH tunnel:* keep `UC_WEBHOOK_BIND=127.0.0.1` and make
   REDACTED loopback port `8788` reach the index host loopback `8788`. Either
   run on REDACTED in an operator-managed unit:

   ```bash
   ssh -N -L 127.0.0.1:8788:127.0.0.1:8788 <index-host>
   ```

   or run on the index host:

   ```bash
   ssh -N -R 127.0.0.1:8788:127.0.0.1:8788 REDACTED
   ```

   With `-L` on REDACTED, REDACTED listens on `127.0.0.1:8788` and forwards to
   the index host receiver; with `-R` from the index host, REDACTED listens on
   `127.0.0.1:8788` and forwards to the index host receiver. Forgejo then
   posts to `http://127.0.0.1:8788` on REDACTED and traffic is protected by the
   SSH channel plus HMAC.

Choose one path explicitly; the default loopback bind is not reachable from
REDACTED without the tunnel.

### Dedicated dump, staging, and restic tag

The dump source is the dedicated `unified_context` database. Core reserves
only generic PostgreSQL system databases (`postgres`, `template0`,
`template1`); deployment configuration supplies application/legacy names
(homelab `ops-config.json` records `reserved_database_names` and the wrapper
passes them via `--reserved-database`). Passwords come from PostgreSQL
environment or `PGPASSFILE`, never argv.

Homelab deployment (REDACTED): `unified_context` runs in the standalone
`unified-context-postgres` stack on REDACTED, container
`unified_context_postgres`, loopback `127.0.0.1:5433`, dedicated volume
`unified_context_postgres_data`, compose directory `$UC_COMPOSE_DIR`, dump
staging `$UC_DUMP_OUTPUT`, and restic tag `uc-postgres-REDACTED` (recorded in
`examples/homelab/ops/ops-config.json` and passed by the wrapper). REDACTED
stages that dump and compose directory without sharing legacy `rag_postgres`.
Concrete homelab paths live in `homelab/docs/backup-recovery.md`; the portable
core default tag is `unified-context`.

```bash
unified-context-core ops dump \
  --output "$UC_DUMP_OUTPUT" --manifest "$UC_DUMP_MANIFEST" --json \
  --reserved-database rag --reserved-database rag_homelab \
  --reserved-database rag_personal --reserved-database postgres
# Output manifest records the real artifact sha256, byte size, TOC table count,
# and the required core tables verified with pg_restore --list.

# Supported flow: portable direct-restic wrapper (stages into a private dir
# and runs restic backup with --tag). Existing staging dirs are not chmodded.
unified-context-core ops stage-dump \
  --dump "$UC_DUMP_OUTPUT" --staging-dir "$UC_STAGING_DIR" \
  --tag uc-postgres-REDACTED --json
```

For the incumbent REDACTED REDACTED split, run the same command with
`--stage-only` (the wrapper honors `UC_STAGE_ONLY=1`) to copy the dump plus
sidecar manifest into the staging path without invoking restic; the existing
REDACTED staging/sync script then runs the restic backup. In both flows the
snapshot tag can be updated explicitly with:

```bash
unified-context-core ops tag-snapshot --snapshot-id <snapshot> \
  --add uc-postgres-REDACTED --remove <old-tag> --json
# or wrappers: uc-dump.sh, uc-stage-dump.sh, uc-tag-snapshot.sh
```

No live restic snapshot is created in this repository; the portable direct
flow and the REDACTED staging/sync flow are both documented and tested with
command doubles only.

### Restore drill

`ops restore-drill` restores a dump into a freshly named
`unified_context_drill_<id>` temporary database, runs `pg_restore --list`,
counts/integrity SQL (including `uc_activation.active_build_id`), and a
read-query SQL check using the policy `text_search_config`, then always drops
the temporary database in a `finally` block. Production database names and
non-drill targets are refused before any command runs. `production_touched`
is `false` because the production database itself is never targeted or
modified; the temporary drill database is created and dropped in the same
PostgreSQL cluster (`shared_cluster_target: true`, documented in
`production_touched_semantics`).

```bash
unified-context-core ops restore-drill --dump "$UC_DUMP_OUTPUT" \
  --production-database unified_context --json
```

The drill drops its temporary database, so a receipt must be produced
against a persistent restore target (for example a separately restored
target database) rather than the dropped drill target. A live dump/restore
drill requires an operator-approved Postgres target and is blocked/unrun in
this repository; tests use synthetic dumps and command doubles only.

### Restore-receipt producer and validator

The producer writes every field required by
`contracts/restore-receipt.schema.json` from the real dump bytes
(`dump_artifact_sha256`), `pg_restore --list`, integrity/read-query checks,
and restored counts. It fails closed without emitting a receipt when any check
fails, the restored store is empty (document/chunk counts below the
configurable `--min-documents`/`--min-chunks`, default 1 each), the read-query
returns zero hits, the restored `uc_activation` row is missing or its
`active_build_id` does not equal the claimed `source_build_id`, the TOC lacks
table data, the expected dump hash mismatches, or the receipt cannot be
parsed by the core validator. The `signature_ref` field carries the receipt
authentication token bound to every canonical field:
`hmac-sha256:<hex>` when an operator key file is configured
(`--key-file` / config `restore_receipt_key_file`), otherwise a deterministic
`sha256:<hex>` canonical digest. Receipts are stored in the configured
private `restore_receipts_dir` (mode `0700`, files `0600`); `receipt_id` must
equal the filename stem and duplicate ids anywhere in the directory are
rejected. Trust model: with an operator key, HMAC defeats coherent field
tampering even by someone who can write to the directory; without a key the
digest + private 0700 directory trust model detects field tampering and
filename swaps but assumes the directory is operator-private. Unknown,
renamed, duplicate, expired, wrong-build, uncovered, or tampered receipts are
blocked; replay across builds/expiry is rejected. `--per-store-counts FILE`
supports multi-store receipts from the CLI.

```bash
unified-context-core ops restore-receipt produce \
  --dump "$UC_DUMP_OUTPUT" \
  --source-build-id "$UC_BUILD_ID" \
  --restore-target "$UC_RESTORE_TARGET" \
  --owner "$UC_RECEIPT_OWNER" \
  --store-id context-index --realm-id "$UC_SILO" \
  --receipts-dir "$UC_RECEIPTS_DIR" \
  --ttl-seconds 86400 --json

unified-context-core ops restore-receipt validate \
  --receipt "$UC_RECEIPTS_DIR/<receipt>.json" \
  --receipts-dir "$UC_RECEIPTS_DIR" \
  --store-id context-index --realm-id "$UC_SILO" \
  --source-build-id "$UC_BUILD_ID" --now "$UC_NOW" --json

unified-context-core ops restore-receipt renew \
  --receipt "$UC_RECEIPTS_DIR/<receipt>.json" \
  --receipts-dir "$UC_RECEIPTS_DIR" \
  --dump "$UC_DUMP_OUTPUT" --ttl-seconds 86400 \
  --new-receipt-id "$UC_NEW_RECEIPT_ID" --now "$UC_NOW" --json
```

Renewal re-runs the dump-list and database checks, re-verifies the existing
receipt signature/filename binding, and refuses a changed dump hash; the
original receipt file is preserved. Receipts live in the configured private
`restore_receipts_dir`. The canary prune path is
`plan -> receipt -> authorize -> prune -> activate`; an invalid, expired,
uncovered, or tampered receipt blocks removal. The repository test
`tests/integration/test_ops_canary_prune.py` proves the end-to-end prune with
a produced receipt; live production prune acceptance remains operator-gated.

**Scheduled canary prune procedure.** Set
`restore_receipt_selection: "latest_valid"` in config (homelab config; it
ships with a placeholder `restore_receipts_dir: "../restore-receipts"`) and
configure both `restore_receipts_dir` (operator-owned private directory,
mode `0700`, outside source roots) and the recommended
`restore_receipt_key_file` (mode `0600`, required for HMAC adversarial-write
protection). The scheduled `ops index-cycle` (and webhook-triggered
`uc-indexer@.service`) then selects the newest READY receipt in
`restore_receipts_dir` matching the built `build_id`, required store/realm
coverage, and freshness; if none matches the gate still blocks deletion. The
cycle report includes a typed `restore_receipt_selection` status/reason
(`CONFIG_INCOMPLETE`, `NO_VALID_RECEIPT`, `SELECTED`, etc.) instead of a
silent skip. Operator procedure: run the canary prune stage
with `ops index-cycle --config ... --work-dir ... --trigger canary
--authorize-first-prune --restore-receipt <receipt>` (or produce the receipt
for the canary build into `restore_receipts_dir`), verify the canary
generation and deletion, then let the nightly reconcile/webhook cycle select
the same verified receipt path automatically. First prune always requires
explicit `--authorize-first-prune`.
Managed backup erasure without an adapter is `UNSUPPORTED/UNVERIFIED`; an
operator waiver is required and is not a passed gate. Session delete reports
also surface non-verified backup deletion/verification results as
`backup:*` entries in the top-level `failures` list, in addition to the
nested `backup` report.

### Policy pack and reduction

`examples/homelab/policy/homelab-v1.json` is the homelab `PolicyPack` data:
lexical profile including one `text_search_config` (`english`), identifier
patterns, additional redaction rules, authority tiers 1-7 (tier 7 session
demotion and working/tier-6 warnings), and presentation (`default_verbosity=2`,
`strong_excerpt_chars=400`, `moderate_excerpt_chars=200`; the policy-pack
schema bounds `strong_excerpt_chars` to at most 400). The core loader is
data-driven and portable: `unified_context_core.policy.pack.load_policy_pack`
(or a config `policy_scopes.<scope>.path` pointing at the pack). Every pack
is validated against `contracts/policy-pack.schema.json` (required sections
and nested `connector_options`/`sensitivity`/`description` types) and
additional semantic checks (regex compilation, bounds, tier invariants);
policy fingerprints cover the pack data. Authority tiers are applied in
production retrieval only when the policy scope sets
`"authority_enabled": true` (enabled in `config.homelab-v1.json`), in which
case pack weights and tier-7 session demotion affect `search` scores; without
the flag tiers are data-only and `authority_weight` remains `1.0`.

Gmail and ChatGPT incumbent YAML policies are ported as data in
`examples/homelab/reduction/gmail-default-v1.json` and
`chatgpt-default-v1.json` and load through `JsonRuleReductionPolicy`.
Reduction stays disabled by default (`reduction.enabled=false`,
`dry_run=true`). A dedicated reduction scope points at the rule-pack JSON;
the retrieval policy scope keeps its `policy-pack` document. Dry-run review is
content-safe and operator-gated:

```bash
unified-context-core ops reduction-dry-run \
  --policy examples/homelab/reduction/gmail-default-v1.json \
  --records "$UC_APPROVED_RECORDS" --max-reason-samples 16 --json
```

Review the counts, class/reason tallies, and fingerprint, then apply the text
fragment in `examples/homelab/config.reduction-enable.txt` on the live host.
Dry-run output uses unambiguous fields: `configured_enabled: false`,
`plan_enabled: true` (the plan evaluated the pack as if enabled),
`dry_run: true`, `enforced: false`, and `operator_gate_required: true`.
Provenance fields `synthetic_only` and `live_dry_run` are recorded from the
dry run (`--synthetic-only` marks synthetic fixture input; an approved-sample
run defaults to `synthetic_only: false`, `live_dry_run: "RUN"`).
A review decision can be persisted content-safely with:

```bash
unified-context-core ops reduction-review-record \
  --report "$UC_DRY_RUN_REPORT" --output "$UC_REVIEW_ARTIFACT" \
  --operator "$UC_OPERATOR" --operator-review REVIEWED --json
```

The recorded artifact carries the report's `synthetic_only`/`live_dry_run`
provenance; `--input-provenance synthetic|live` and `--live-dry-run` override
it explicitly when needed. Neither a record nor a review enables reduction.
The committed `dry-run-review.synthetic.json` is synthetic and
`PENDING_OPERATOR_REVIEW`; it is not a production review. Production dry-run
review remains explicitly operator-blocked until an operator records a review
over the real/approved sample. Rollback is restoring
`"enabled": false, "dry_run": true`; no generation is rewritten by a config
rollback.

### Archive projection and session enablement (WP-H)

Repository scope is offline/synthetic only. No production personal archive or
raw ChatGPT export is read, no production projection is built, and no live
session enablement or config/systemd/database change is made by this
repository. The canonical archive projection and session enablement are
operator-gated.

D7 archive citation decision is recorded first in
`examples/homelab/archive/d7-decision.json` (manifest path plus shard sha256
plus record identifier; operator decision 2026-12-25). The record requires a
timezone-aware `recorded_at` that is not in the future, an exact canonical
`citation_format`, known scheme fields, and a non-empty `recorded_by`. The
archive connector emits citations in that form, and every projection build
validates each citation against the manifest and declared shard hashes.
Missing or invalid D7 records fail closed (`D7_RECORD_REQUIRED` /
`D7_RECORD_INVALID`).

Reduction policy for the canonical archive is the data rule pack
`examples/homelab/reduction/chatgpt-default-v1.json`. Projection build
requires explicit `--authorize-reduction`; without it the reduction operator
gate fails closed (`REDUCTION_OPERATOR_GATE_REQUIRED`) before any work
directory is created. Excluded conversations are recorded only as
content-safe record ids/tokens in the projection manifest; reports and
manifests never include conversation text or titles.

Every archive preflight/build/rollback/canary/drop report, projection
manifest, backup-adapter probe, erasure waiver, session enablement gate
report, and operator approval carries an HMAC-SHA256 authenticated
fingerprint (`report_fingerprint`, `manifest_fingerprint`,
`probe_fingerprint`, `waiver_fingerprint`, `gate_fingerprint`,
`approval_fingerprint`) over its canonical JSON body, plus a `generated_at`
or `evaluated_at` timestamp where applicable. Authentication uses an
operator-owned signing key file passed with `--key-file` to every archive
command, `backup-adapter probe`, `erasure-waiver record`, and
`session-enablement gates`/`approve`/`apply`; gates, approval, and apply
fail closed without a valid key (`REPORT_SIGNING_KEY_REQUIRED` or
`REPORT_SIGNING_KEY_*`). Plain unkeyed self-hashes, unsigned/legacy
artifacts, wrong-key artifacts, and coherent hand-authored reports are
rejected.

Trust boundary: the key file is the operator's authentication secret. It
must be a regular, non-symlink file owned by the invoking operator user with
strict mode `0600` or `0400`; create it once under `umask 077` from at least
32 random bytes, keep it outside the repository and source roots, never
commit it, log it, include it in reports, or paste its contents. Store the
path in an operator variable such as `UC_REPORT_KEY_FILE` and pass it
explicitly. Rotating the key invalidates existing reports, manifests, probes,
waivers, gate reports, and approvals; re-run the affected tool after a
rotation. The key authenticates provenance, not the operator's honesty:
whoever holds the key can sign a report, so key custody is the trust anchor.

Session enablement gates verify the keyed fingerprint and the report
internals (status and per-evidence checks such as `expected_match`,
`generation.validation.valid`, citation/archive/D7 consistency, the exact
structured canary check set with boolean true values, rollback
`verified_db_sha256` against the generation hash, and `original_unchanged`),
not only caller-supplied overall flags. `WAIVED` is accepted only for the
`backup_erasure` gate; every other gate must be `PASS`.

#### Operator preflight (read-only, no writes)

```bash
unified-context-core ops archive preflight \
  --config "$UC_CONFIG" \
  --archive-root "$UC_ARCHIVE_ROOT" \
  --reduction-policy "$UC_REDUCTION_POLICY" \
  --d7-record "$UC_D7_RECORD" \
  --key-file "$UC_REPORT_KEY_FILE" \
  --expected-conversations 1733 --expected-turns 18809 \
  --json > "$UC_PREFLIGHT_REPORT"
```

`$UC_REDUCTION_POLICY` is the ChatGPT rule pack path. `$UC_D7_RECORD` is the
recorded D7 decision. `--expected-conversations`/`--expected-turns` are
optional operator-provided checks for the canonical archive target (1,733
conversations, 18,809 turns); a mismatch returns a `BLOCKED` report with
reason `EXPECTED_COUNT_MISMATCH` and no mutation. Preflight validates the
manifest, shards, counts, content hashes, D7 citations, tombstone store, and
reduction dry-run plan without creating directories or files.

#### Operator projection build (side-by-side generation)

```bash
unified-context-core ops archive build \
  --config "$UC_CONFIG" \
  --archive-root "$UC_ARCHIVE_ROOT" \
  --reduction-policy "$UC_REDUCTION_POLICY" \
  --d7-record "$UC_D7_RECORD" \
  --work-dir "$UC_PROJECTION_WORK" \
  --build-id "$UC_BUILD_ID" \
  --authorize-reduction --activate \
  --expected-conversations 1733 --expected-turns 18809 \
  --key-file "$UC_REPORT_KEY_FILE" \
  --json > "$UC_PROJECTION_REPORT"
```

The build is deterministic when `--built-at` is supplied (or defaults to the
canonical manifest `generated_at`): the connector uses a fixed clock, and the
projection manifest records `projection_digest`, `db_sha256`,
`projection_manifest_sha256`, D7 citation records, reduction counts, and
excluded record ids. `--activate` flips the active pointer after validation;
omit it for a build-only dry stage. The projection manifest is written as
`generation/projection.json` inside the generation directory and is itself
authenticated with the operator key (`manifest_fingerprint`).

#### Operator rollback, drop, and tombstone canary

```bash
unified-context-core ops archive rollback \
  --config "$UC_CONFIG" --work-dir "$UC_PROJECTION_WORK" \
  --build-id "$UC_TARGET_BUILD" --key-file "$UC_REPORT_KEY_FILE" \
  --json > "$UC_ROLLBACK_REPORT"

unified-context-core ops archive drop \
  --config "$UC_CONFIG" --work-dir "$UC_PROJECTION_WORK" \
  --build-id "$UC_OLD_BUILD" --confirm-drop \
  --key-file "$UC_REPORT_KEY_FILE" --json

UC_CANARY_WORK="$(mktemp -d)"
unified-context-core ops archive canary \
  --config "$UC_CONFIG" \
  --archive-root "$UC_ARCHIVE_ROOT" \
  --reduction-policy "$UC_REDUCTION_POLICY" \
  --d7-record "$UC_D7_RECORD" \
  --work-dir "$UC_CANARY_WORK" \
  --authorize-reduction \
  --canary-session-id "$UC_CANARY_SESSION" \
  --key-file "$UC_REPORT_KEY_FILE" \
  --json > "$UC_CANARY_REPORT"
```

Rollback activates a retained generation through tombstone reconciliation so
a tombstoned session never reappears; the original target stays unchanged.
Before activation, rollback verifies the keyed projection-manifest
authentication (`manifest_fingerprint`), the `db_sha256` and
`projection_digest` binding, the archive manifest hash and D7 record
fingerprint binding, the generation-local manifest identity/hash, and the
database metadata build identity; a swapped or re-forged generation is
refused (`GENERATION_HASH_MISMATCH`) and tampered projection-manifest metadata
(`projection_digest`, archive manifest hash, D7 fingerprint) is refused
(`PROJECTION_MANIFEST_SIGNATURE_INVALID`). Drop refuses the active generation
and any generation whose manifest authentication, db hash, or metadata
binding is invalid, and requires `--confirm-drop`. The canary must
run in a fresh/empty work directory (it refuses non-isolated paths) and proves
baseline readable -> tombstone removes session -> filtered generation ->
rollback remains tombstone-filtered. `--canary-session-id` is optional when at
least one eligible session exists; the check is `PASS` only when the exact
structured canary check set is present with boolean true values. Synthetic
tests cover this; no production canary is run here.

#### Backup erasure adapter or explicit operator waiver

Managed backup erasure remains `UNSUPPORTED/UNVERIFIED` unless an adapter is
configured (`sessions.backup_adapter` with `backup_adapter_options.root`) and
probed. The built-in adapter token is `local.session-backup`; it operates on
a private (`0700`) per-session backup mirror directory with a `0600`
`backup-index.json`, rewrites the index atomically, and verifies absence.
Full database dump erasure is not claimed by that adapter.

```bash
# Working adapter path: probe the configured adapter.
unified-context-core ops backup-adapter probe \
  --config "$UC_CONFIG" --key-file "$UC_REPORT_KEY_FILE" \
  --json > "$UC_ERASURE_PROBE_REPORT"

# Or record an explicit operator waiver for unsupported backup erasure.
unified-context-core ops erasure-waiver record \
  --output "$UC_WAIVER_RECORD" \
  --operator "$UC_OPERATOR" \
  --decision WAIVE_BACKUP_ERASURE \
  --acknowledge-unsupported --key-file "$UC_REPORT_KEY_FILE" --json
```

The waiver artifact records `erasure_status: UNSUPPORTED`,
`erasure_passed: false`, `waiver_recorded: true`, and residual external
copies, authenticated by the keyed `waiver_fingerprint`; the probe report is
authenticated by the keyed `probe_fingerprint`. Recording a waiver requires
the explicit decision and `--acknowledge-unsupported`; a documented
UNSUPPORTED report alone is never treated as a passed gate, and unkeyed or
wrong-key probes/waivers fail the gate.

#### Session enablement gates, approval, apply, rollback

Sessions remain `sessions.enabled=false` until every gate and an explicit
operator approval pass. Gate evaluation binds the archive evidence to the same
archive manifest sha256 and D7 record fingerprint and requires the configured
adapter probe or waiver:

```bash
unified-context-core ops session-enablement gates \
  --config "$UC_CONFIG" \
  --d7-record "$UC_D7_RECORD" \
  --preflight-report "$UC_PREFLIGHT_REPORT" \
  --projection-report "$UC_PROJECTION_REPORT" \
  --rollback-report "$UC_ROLLBACK_REPORT" \
  --canary-report "$UC_CANARY_REPORT" \
  --waiver "$UC_WAIVER_RECORD" --key-file "$UC_REPORT_KEY_FILE" \
  --json > "$UC_GATES_REPORT"
# use --erasure-probe "$UC_ERASURE_PROBE_REPORT" instead of --waiver when an adapter is working
```

Without erasure-or-waiver the gate is `BLOCKED` with
`BACKUP_ERASURE_OR_WAIVER_REQUIRED`; a waiver gate reports status `WAIVED`
with `erasure_passed: false` and warning
`BACKUP_ERASURE_UNSUPPORTED_OPERATOR_WAIVER`. `WAIVED` is valid only for
`backup_erasure`; every other gate status must be `PASS` or the report is
rejected. A `READY_FOR_OPERATOR_APPROVAL` report can then be approved
explicitly (the operator attests WP-E parity):

```bash
unified-context-core ops session-enablement approve \
  --gate-report "$UC_GATES_REPORT" \
  --output "$UC_APPROVAL_RECORD" \
  --operator "$UC_OPERATOR" \
  --wp-e-parity-verified --key-file "$UC_REPORT_KEY_FILE" --json

unified-context-core ops session-enablement apply \
  --config "$UC_CONFIG" \
  --settings examples/homelab/session-enablement.json \
  --gate-report "$UC_GATES_REPORT" \
  --approval "$UC_APPROVAL_RECORD" \
  --output "$UC_NEXT_CONFIG" --key-file "$UC_REPORT_KEY_FILE" --json
```

`apply` verifies the keyed approval and gate fingerprints (unkeyed legacy,
unsigned, or wrong-key artifacts fail closed), READY status
(derived from every individual gate status and required gate fields),
approval/gate freshness (default 24 hour bounded policy with injectable clock
for tests; stale, future, naive, or invalid timestamps are rejected), explicit
WP-E parity verification, that the gate report `config_fingerprint` matches the
loaded current config, models path stability (output in the same directory as
the config), and the resulting config through `load_config` before atomically
writing the file. It reports `applied_to_live: false`; the
operator installs the validated file and restarts the MCP service. The
`--settings` JSON is the machine-readable equivalent of
`examples/homelab/config.sessions-enable.txt` (`examples/homelab/session-enablement.json`).

Rollback writes a validated config with sessions disabled, or restores a
validated pre-enable config copy:

```bash
unified-context-core ops session-enablement rollback \
  --config "$UC_ENABLED_CONFIG" \
  --output "$UC_ROLLBACK_CONFIG" \
  --previous-config "$UC_PRE_ENABLE_CONFIG" --json
```

Then install the rollback config and restart the MCP service; keep the active
index generation. `examples/homelab/config.sessions-rollback.txt` documents
the corresponding config fragment. No live session enablement is applied by
this repository.

#### WP-H live/operator gates (blocked/unrun)

Production archive projection and session enablement are operator actions and
are reported as blocked/unrun here; no live result is claimed. Remaining
operator gates: WP-E parity verification/acceptance; production D7 record
acknowledgement and archive preflight over the canonical archive; production
projection build/activation, rollback, and tombstone canary; production
backup-adapter probe/erasure or explicit recorded waiver; live reduction
review/enablement; installing validated session config, restarting the MCP
service, and session lookup smoke; and recording non-production/synthetic
provenance honestly in operator evidence.

### OpenRouter ops tool

`examples/homelab/ops/openrouter_ops.py` serves `get_openrouter_balance` and
`get_openrouter_usage` from the homelab ops surface; `ops-tools.json` records
`core_mcp: false`. The core MCP 9-tool surface and `mcp/schemas.py` contain no
OpenRouter tool. Keys come from `OPENROUTER_API_KEY` /
`OPENROUTER_MANAGEMENT_KEY` (or `OPENROUTER_ENV_FILE`) and errors are
sanitized; tests inject a fake HTTP client.

### Metrics

The exporter emits every required 04 section 3.8 metric name in Prometheus
text form:

`uc_index_lag_seconds`, `uc_source_generation`, `uc_documents_total`,
`uc_chunks_total`, `uc_search_latency_p95`, `uc_search_failures_total`,
`uc_vector_degraded_total`, `uc_golden_recall`, `uc_golden_precision`,
`uc_golden_ndcg`, `uc_authority_tier_hits_total`, `uc_mcp_up`,
`uc_grep_fallback_total`.

`unified_context_core.ops.metrics.MetricsStore` records content-free labels,
counters, latency samples (nearest-rank p95), golden scores, tier hits, MCP
probe state, and grep fallback. Real producers write the state atomically
(mode `0600`, directory `0700`) and derive values from actual observations:

- `ops metrics-record --state ... [--config ...] [--probe-mcp]
  [--search-latency-ms ...] [--golden-report FILE|--golden-* ...]` records
  health-derived lag (`age_seconds`), source generation/revision tokens,
  per-source document counts and the health index chunk total (attributed to
  a source when the index has a single source), vector degradation
  transitions (incremented only when entering a degraded state), search
  observations, golden metrics, and the MCP probe state.
- `ops index-cycle ... --metrics-state ...` records health metrics after a
  cycle; `search --metrics-state ...` records latency/failure/degradation,
  the policy-pack authority tier (`tier` label from the pack annotation when
  exposed, not the result pin tier), and `--grep-fallback` when the documented
  grep fallback answered the query. `search --verbosity 0..5` selects the
  strength-based presentation level (default 2, nominal 5 hits with a strong
  anchor window up to the caller limit of 10; `--limit` remains the caller
  maximum); structured JSON responses carry `presentation`
  omission/hint metadata and bounded `excerpt` fields instead of full
  documents, which remain available through the fetch tools. Response
  formatting changes are validated by repository tests only and require no
  index rebuild or live service change.
- `ops golden run|score --metrics-state ...` records golden
  recall/precision/ndcg from the harness `summary.comparable` shape; fields
  the harness does not emit (for example `precision_at_10`) are stored as
  null and exported as `0`, and partial golden state round-trips cleanly.
- `ops metrics-export --state ... --output ...` writes the textfile
  atomically for the five-minute timer. If the state file is absent it emits
  a typed empty exposition (`state_status: MISSING_DEFAULTED_EMPTY`) so the
  timer succeeds before the first producer run; it never invents live values.

No metric contains queries, bodies, prompts, paths, or credentials. The
`uc-index-metrics.service` unit runs `metrics-record` then `metrics-export`
on every timer tick.

### Raw ChatGPT reduced ingest (WP-F)

`unified_context_core.ops.raw_chatgpt` and the `ops raw-chatgpt` CLI group
implement reduced raw ChatGPT export ingest under the reviewed
`examples/homelab/reduction/chatgpt-default-v1.json` pack. Full scope,
signature/approval, D7 citation, and rollback details are in
`docs/RAW-CHATGPT-INGEST.md`; the homelab operator sequence and config text
are in `examples/homelab/raw_chatgpt/`.

```bash
unified-context-core ops raw-chatgpt preflight \
  --root "$UC_RAW_EXPORT_ROOT" \
  --policy examples/homelab/reduction/chatgpt-default-v1.json --json
unified-context-core ops raw-chatgpt plan \
  --root "$UC_RAW_EXPORT_ROOT" \
  --policy examples/homelab/reduction/chatgpt-default-v1.json \
  --max-reason-samples 16 --live-dry-run RUN --json > "$UC_RAW_PLAN"
unified-context-core ops raw-chatgpt review-record \
  --report "$UC_RAW_PLAN" --output "$UC_PII_REVIEW" \
  --operator "$UC_OPERATOR" --approval APPROVED \
  --key-file "$UC_PII_KEY_FILE" --ttl-seconds 86400 --json
unified-context-core ops raw-chatgpt ingest \
  --root "$UC_RAW_EXPORT_ROOT" \
  --policy examples/homelab/reduction/chatgpt-default-v1.json \
  --output "$UC_REDUCED_ARCHIVE" --pii-review "$UC_PII_REVIEW" \
  --key-file "$UC_PII_KEY_FILE" --apply --json
unified-context-core ops raw-chatgpt verify-citations \
  --archive "$UC_REDUCED_ARCHIVE" --json
```

Dry-run plans and review records are content-safe (counts/tokens/hashes only).
Raw zips, `User Online Activity`, `Financial`, and `User Profile` are excluded
without being opened; zip/archive magic bytes fail closed. `--apply` requires
a signed `APPROVED` non-synthetic PII review artifact (synthetic-only or
pending reviews are rejected) and writes a reduced `conversation-archive-v1`
archive containing only eligible records; D7 citations are verified before
success. Synthetic fixtures are `conformance/fixtures/raw_chatgpt/`; no real
raw export is read and live ingest remains operator-blocked.

### Live gates (blocked/unrun)

Unit activation, webhook secret installation, live Postgres dump/restore
drill, production dry-run review, and production canary prune are operator
actions. They are reported as blocked/unrun here; no live result is claimed.
