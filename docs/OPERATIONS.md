# Operations

## Verified release build

The implementation worktree may be dirty; the release may not be built
directly from it. Use the verified staging export:

```bash
export WHEELHOUSE=/path/to/approved/wheelhouse
export REDACTED
python scripts/check_wheelhouse.py --lock uv.lock --wheelhouse "$WHEELHOUSE" --json
python scripts/stage_release.py \
  --base-commit BASE_COMMIT \
  --source "$PWD" \
  --plan /path/to/planning/03-implementation-plan.md \
  --output "$STAGING" --json > staging-report.json
```

`stage_release.py` exports the base commit, applies the reviewed binary
diff, copies only plan-allowlisted untracked files, and compares the full
result to the reviewed worktree manifest. Extra, missing, changed, or
unallowlisted files fail. `staging_tree_dirty=false` describes only the
verified export; it never claims the source worktree was clean.

Build and validate only inside that staging export:

```bash
cd "$STAGING/packages/unified-context-core"
uv build --offline --out-dir "$EVIDENCE/wp08/dist"
cd "$STAGING/packages/unified-context-mcp"
uv build --offline --out-dir "$EVIDENCE/wp08/dist"
uv run --offline --project "$STAGING/packages/unified-context-core" \
  python "$STAGING/packages/unified-context-core/scripts/build_release_metadata.py" \
  --dist "$EVIDENCE/wp08/dist" --source "$AT" --staging "$STAGING" \
  --base-commit BASE_COMMIT --output "$EVIDENCE/wp08" --json
```

`build_release_metadata.py` refuses to run without the verified staging
report, rejects a changed source diff or staging tree, checks archive
members and package data, scans archives for private data, and writes
`provenance.json`, `sbom.spdx.json`, `release-manifest.json`,
`SHA256SUMS`, and the version/runtime gates. A direct build from an
unverified dirty tree is not a release.

## Offline installation

Use `--no-index --find-links "$WHEELHOUSE"` plus the built `dist`
directory. Clean virtual environments must pass `pip check` and run from
outside the checkout. The Dell adapter wheel is Dell-local and is never
copied into the handover. The handover contains only the core wheel/sdist,
contracts, synthetic conformance assets, examples, adapter skeleton,
documentation, and release metadata.

## Handover generation

`export_handover.py` writes the allowlisted tree and marks
`conformance/backend-conformance.json` as generated after export. It does
not fabricate that report. WP-10 generates the SQLite report from the
core-only handover install, copies it to evidence, and runs:

```bash
python scripts/export_handover.py --output "$HANDOVER" \
  --finalize-generated conformance/backend-conformance.json --json
```

The backend report command is
`unified-context-core conformance run --suite backend --backend sqlite
--fixtures "$HANDOVER/conformance/fixtures"`. It
produces `suite=backend`, `backend=sqlite`, and
`contract=storage-retrieval-v1`. Core activation/rollback runs in the
core-only install; the legacy adapter old-binary sub-check is `NOT_RUN` with
`adapter_status=NOT_INSTALLED` when the Dell adapter is absent, and the
suite remains `PASS`. The adapter wheel must not be added to the handover
to satisfy that sub-check.

Finalization rejects any non-allowlisted file and refreshes
`manifest.json` and `SHA256SUMS`. Documented smoke output belongs in a
temporary/evidence directory, never inside the finalized handover.

## Runtime operation

- Generic defaults use `sessions.enabled=false`, stdio transport, and the
  SQLite reference backend.
- Read-only commands do not create directories or mutate sources.
- Index builds publish side-by-side generations; activation is an explicit
  symlink operation. Never let an older binary open a newer index.
- Tombstones filter ingestion, indexing, export, projections, and read
  paths. Backup erasure is `UNSUPPORTED/UNVERIFIED` unless a local backup
  adapter proves it.
- Snapshot v2 is a retrieval projection, not a canonical archive.
  Canonical archives are a local prerequisite with independent fidelity,
  retention, backup, and deletion design.

## Migration rehearsal and parallel adoption (WP-11)

Migration, cutover, and rollback are rehearsed on synthetic copies before
any production claim. The rehearsal tooling and runbooks live under
`$EVIDENCE/wp11/`; the authoritative procedures are
`migration-runbook.md` and `rollback-runbook.md`.

```bash
export EVIDENCE=/path/to/planning/evidence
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

## Publication boundary

No publication occurs in WP-08. Before any publication, configuration must
name the operator security-disclosure contact, release signer/trust
anchor, and immutable artifact-store endpoint. One production release is
supported at cutover; the previous generation is rollback-only. Artifact
movement between trust domains requires separate per-artifact operator
authorization naming hashes, source, destination, and purpose.