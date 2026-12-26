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
writes no source or index state. `golden tool-parity` evaluates the committed
disposition table and reports `PENDING_OPERATOR_ACCEPTANCE` until WP-E
accepts every row.

## Publication boundary

No publication occurs in WP-08. Before any publication, configuration must
name the operator security-disclosure contact, release signer/trust
anchor, and immutable artifact-store endpoint. One production release is
supported at cutover; the previous generation is rollback-only. Artifact
movement between trust domains requires separate per-artifact operator
authorization naming hashes, source, destination, and purpose.