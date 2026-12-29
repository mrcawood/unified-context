# Unified Context

[![ci](https://github.com/mrcawood/unified-context/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/mrcawood/unified-context/actions/workflows/ci.yml)
[![quality](https://github.com/mrcawood/unified-context/actions/workflows/quality.yml/badge.svg?branch=main)](https://github.com/mrcawood/unified-context/actions/workflows/quality.yml)

This repository contains the complete Unified Context project: the
`unified-context-core` installable runtime distribution, first-party source
adapters, shared screening policy, evaluation and performance tooling,
deployment examples and runbooks, and CI. `unified-context-core` (import
package `unified_context_core`, console command `unified-context-core`) is
the runtime distribution to install; "core" names that package, not a
separate project.

Project direction, repository boundary, adapter, screening, CI, and validation
plans are tracked in [`docs/ROADMAP.md`](docs/ROADMAP.md).

## Orientation

- [Agent bootstrap prompt](docs/AGENT-BOOTSTRAP-PROMPT.md) — copy-paste prompt for an agent new to this repository.
- [Architecture](docs/ARCHITECTURE.md) — components, data flow, supported adapters, storage/retrieval/MCP, trust boundaries.
- [Deployment](docs/DEPLOYMENT.md) — clean checkout to running retrieval, including MCP client wiring and rollback.
- [Adapters](docs/ADAPTER-AUTHORING.md): adapter contract, `firstparty.kb`, `firstparty.cursor`, and implemented Hermes, Codex, and omp harness adapters.
- [Screening](docs/SCREENING.md) — shared sensitivity engine and strict/balanced/permissive presets.
- [Deployment validation](docs/DEPLOYMENT-VALIDATION.md) — new-deployment runbook for accuracy, performance, security canaries, and restore checks.
- [Golden harness](docs/GOLDEN-HARNESS-RUNBOOK.md) — golden sets and parity scoring; see also [retrieval efficiency acceptance](docs/RETRIEVAL-EFFICIENCY-ACCEPTANCE.md).
- [Operations](docs/OPERATIONS.md) — release build, runtime operation, backups, restore drills, scheduled indexing, and policy tooling.
- [Security](docs/SECURITY.md) — transport, authentication/authorization, audit, storage controls, and sanitizer scanning.
- [Compatibility](docs/COMPATIBILITY.md) — distribution, runtime, schema, and contract compatibility matrix.
- [Roadmap](docs/ROADMAP.md) — work packages, status notes, and open decisions.
- [Contributing](CONTRIBUTING.md): development setup, validation commands, PR expectations, and adapter/data rules.
- [Changelog](CHANGELOG.md): notable project changes.
- [Security policy](SECURITY.md): how to report a vulnerability and where the security contract lives.

Earlier work packages built the repository around a portable, backend-neutral
contract/config/identity core for the unified-context abstraction. WP-01 was
the first vertical slice: strict JSON config validation, stable URIs and
legacy aliases, an explicit backend registry contract, and the authoritative
JSON Schemas. In that slice alone the core did not import a silo adapter and
did not open or create an index; the project now also ships builtin
connectors and first-party source adapters (`src/unified_context_adapters`),
index build/validate/activate tooling for SQLite and Postgres, and the
CLI/MCP surfaces documented below.

## Runtime contract

- Distribution: `unified-context-core` `1.1.0`
- Import package: `unified_context_core`
- Python: `>=3.14,<3.15`
- Console entry: `unified-context-core = unified_context_core.cli:main`
- Config/policy schema: `1.0.0`
- Document/turn schema: `1.0.0`
- Storage schema: `3.1.0` (SQLite and Postgres backends)
- Snapshot envelope: `2.0.0`
- Backend contract: `storage-retrieval-v1`

## WP-01 CLI

```bash
unified-context-core [--backend-registry builtin:sqlite] \
  validate-config --config /path/to/config.json --json
```

`--backend-registry` is an explicit `module:factory` import.  The default
`builtin:sqlite` registry contains the `sqlite` ID; there is no installed
entry-point discovery.  Resolving a backend during config validation never
calls its factory and never opens a database.

A valid config emits the effective JSON report, including the resolved
`policy` (the policy scope named by `default_policy_ref`), concrete
per-source policy refs, the transport matrix result, and the registered
`index.backend`.  Invalid configs emit a sanitized error envelope and exit
with status 2.

## Identity

The core implements the versioned `ucdoc:v1:`, `ucsession:v1:`, and
`ucturn:v1:` grammar from spec §8.1.  Resolution order is exact URI, then a
unique legacy alias, then fail-closed ambiguity/miss.  Legacy
`session://<silo>/<sid>/<index>` values remain aliases; existing KB, Git,
workstream, and session artifact bytes are never rewritten.  The
`wsl-devin` and `tunas-devin` silo IDs are preserved; `dell` and `homelab`
are trust-domain labels, not silent session-silo renames.

`ucturn:v1` keeps the numeric positional form
`ucturn:v1:<silo>:<encoded session-id>:<turn-index>` and also accepts a
canonical string turn identifier as
`ucturn:v1:<silo>:<encoded session-id>:id=<encoded turn-id>`.  Because `=`
is never emitted by the percent-encoder's unreserved set, the two forms
cannot collide; `Turn.turn_id` carries the decoded canonical identifier when
present.

## Screening presets

Every source family that uses connector normalization (Markdown KB,
workstream, Git, conversation archive) and raw reduced ingest applies the
shared screening engine documented in `docs/SCREENING.md`. Sources default to
`options.screening_preset: "balanced"` (typed placeholder redaction with an
independent residual scan); `strict` excludes restricted records cleanly;
`permissive` skips screening redaction/shape scanning only with an explicit
per-source `screening_permissive_acknowledged: true` opt-in and still fails
closed on known secrets and config validation. Screening runs before relevance
reduction and chunking/embedding.

## Config safety

- Config paths are resolved relative to the config file, not the caller's
  working directory.
- Explicit source roots must exist, be directories, and resolve strictly.
  `UNSET` may select an adapter default; `SET BUT INVALID` never falls back.
- Index/snapshot/restore-receipt output paths must be outside source roots.
- `policy_scopes` is non-empty, `default_policy_ref` must resolve exactly,
  and source/reduction refs resolve only when explicitly present.
- The transport cross-field matrix is enforced before any socket exists:
  stdio rejects a bind, loopback accepts only `127.0.0.1`/`::1`,
  non-loopback requires a named consumer, explicit bind, authn reference,
  and client scopes; wildcard bind additionally requires
  `allow_wildcard_bind=true`.
- Revision pins are full 40-lowercase-hex Git commits and are valid only for
  Git-backed directory kinds (`kb`, `workstream`) or `kind=git`.  `kind=git`
  rejects refs/discovery options that imply additional commits.
- Config, policy, and restore-receipt inputs are regular non-symlink files
  with bounded size and POSIX ownership/mode checks.

## Schemas

`src/unified_context_core/contracts/` contains the package-data JSON Schemas
for config, policy, document, turn, source state, index metadata, connector
descriptor, restore receipt, error envelope, and identity map.  Connector
descriptor schemas require explicit `network_access` and `mutates_sources`
fields even though the Python constructor has safe `False` defaults.

## Chunk layer

Documents are chunked deterministically by the core chunker
(`chunker-v1`): split on markdown headings and fenced code blocks, packed
into 200-400 token windows with roughly 15 percent overlap, and prefixed
with repo, path, title, heading, and commit metadata. Chunk policy lives on
`GenericPolicy` (`chunker_version`, `chunk_min_tokens`, `chunk_max_tokens`,
`chunk_overlap_tokens`) and is included in `policy_fingerprint`.
`IndexWriter.build` accepts an optional `chunks=` sequence or generates
chunks from documents; explicit chunks must cover every eligible document
that produces chunks and stay within the 200-400 token bounds, except
documents whose generated chunks include a short section (whole-document
exemption matching the chunker) and empty-body documents. Sections shorter
than the minimum yield shorter chunks. A single code line longer than the token budget is split at token
boundaries as a last resort and wrapped in balanced fences. Sections that
are shorter than `min_tokens`, or whose size cannot be partitioned into
chunks between `min_tokens` and `max_tokens`, may yield shorter chunks. `IndexMetadata`
records `chunk_count`, `chunker_version`, and `tokenizer_id`. `IndexReader`
exposes `chunks_for_document` and `chunk_candidates`; RRF dedupe remains by
parent document URI. Indexes built with storage schema 3.0.0 lack the chunk
tables and must be rebuilt; readers raise `INDEX_SCHEMA_UNSUPPORTED`.

## Golden harness and tool parity

WP-D adds a committed seed golden set at
`examples/homelab/golden/homelab-golden-v1.json` with an enforced 50
comparable plus 10 new-capability (5 session, 5 archive) split and per-query
provenance. `examples/homelab/golden/tool-disposition-v1.json` records the 7
incumbent and 9 core MCP tool dispositions. The `golden` CLI group exposes
`validate`, `run` (wall-clock harness), `score`, `compare`, `dual-run-status`,
and `tool-parity`; `scripts/run_golden_harness.py` and `scripts/tool_parity.py`
are operator wrappers. The harness records per-query fusion tax, recall@10,
MRR, nDCG@10, latency p95, negative false positives, and prompt-injection
leaks; reports are content-safe. Lexical-first is the default route, hybrid
comparisons follow WP-B, and session/archive queries gate after WP-C/WP-H
against absolute criteria rather than incumbent parity. See
`docs/GOLDEN-HARNESS-RUNBOOK.md` for the production-to-production runbook,
thresholds, and rollback config flip.

## MCP adapter, auth, and cutover (WP-E)

The upstream adapter package is `unified_context_core.adapter`. It wraps the
core nine-tool MCP surface and serves the disposition-approved compatibility
aliases (`search_homelab_kb`, `get_homelab_doc`, `kb_index_stats`), injecting
a backend-resolved reader for SQLite or Postgres. `session_inventory` is
retired by default with an optional post-WP-H alias flag; `search_personal_corpus`
is retired and the two OpenRouter tools move to WP-I and stay absent from the
core MCP surface.

The adapter enforces loopback-only bind (`127.0.0.1` or `::1`), per-client
bearer tokens loaded from a mode `0600` token file with constant-time digest
comparison and expiry checks, content-free JSONL audit, bounded request
timeout/errors, and no raw-content audit. `examples/homelab/mcp_adapter/`
holds the adapter config example, token-file template, `uc-mcp.service` unit
template, and the Hermes and Cursor config change proposals. See
`docs/MCP-ADAPTER.md` for the disposition table, exact operator apply and
rollback steps, and pending acceptance gates. No live host config, unit, or
service was changed by WP-E; every disposition row remains pending operator
acceptance.

### Search verbosity and progressive disclosure

Search surfaces (`search_homelab_kb`, `search_context`, `context_search_v1`,
and the CLI `search --verbosity`) accept a `verbosity` level from 0 to 5
(default 2). The effective result count is `min(caller limit, level max hits)`;
level 2 therefore targets the proposal default of at most 5 hits while `limit`
remains the caller maximum (level max hits: 0=1, 1=2, 2=5, 3=10, 4=20, 5=50).
At default verbosity, if a strong or tier-1 anchor appears between hit 6 and
the caller limit up to 10, the anchor window expands so that anchor is not
silently cut off; weak-only queries stay at the nominal 5-hit default.
`config.limits.default_limit` defaults to 5.

Presentation is strength-based and separate from ranking. Exact/tier-1 and
strong hits get a fuller excerpt (policy `strong_excerpt_chars`, at most 400),
moderate hits a shorter excerpt (`moderate_excerpt_chars`, default 200), and
weak hits metadata only (URI, title, path, score, tier, source) with no body.
At verbosity 0-3 a single strong hit suppresses a weak tail; multiple strong
hits are kept and weak results are suppressed; with no strong hit the normal
bounded candidate set is returned. Verbosity 4-5 relax suppression so the
caller can inspect the bounded weak set. The homelab policy raises the dossier
token budget to 1800 so ten bounded hits at high verbosity are not truncated
before the expected documents appear.

Both the compatibility dossier and `context_search_v1` expose
shown/omitted/presentation metadata, for example
`shown 1 of 5; 4 low-confidence results omitted; use verbosity 5 for more`.
Search hits also carry document time metadata: `updated_at` when the artifact
provides a last-updated timestamp and `observed_at` for index observation. The
dossier shows `updated YYYY-MM-DD` when present and falls back to
`observed YYYY-MM-DD` when the artifact has no updated timestamp; these fields
are presentational only and do not change ranking scores.
`context_search_v1` returns bounded `excerpt` fields in `hits` and no longer
duplicates the hit list under `results` or includes full `body` text; full
documents stay behind `context_get_document_v1` / `kb_get_page` /
`get_homelab_doc` and workstream/session fetch tools. This is repository code,
schema, and test behavior only; no live deployment, restart, or index change
was performed here.

## Conversation archive connector

`builtin.conversation-archive` (`kind=session`) projects a local
`conversation-archive-v1` canonical archive into normalized session turns.
It reads only `manifest.json` and the JSONL shards declared under
`canonical/`; raw export directories, export zips, and unlisted paths are
never opened and raw export layouts fail closed with `RAW_EXPORT_REFUSED`.
The connector declares `network_access=false` and `mutates_sources=false`.

U-02 mapping:

- `ucsession:v1:<silo>:<encoded conversation-id>` binds the silo plus the
  canonical archive `source_id`; `ucturn:v1:<silo>:<encoded session-id>:id=<encoded turn_id>`
  binds that session plus the canonical `turn_id` (while numeric `ucturn:v1`
  remains supported for other producers).  The canonical `turn_id` is also
  preserved as `turn_id` and `archive_turn_id` identifiers.
- `content_sha256` on turns and session source states is the canonical
  record `content_hash`, verified by recomputing the canonical
  `role\0text\0` per-turn digest; a stale or mismatched hash fails closed.
- Canonical conversation-level `attachments[].ref` values map into every
  projected turn's `artifacts` tuple; `asset_pointer` and `scheme` remain
  canonical-archive metadata and are validated but not projected.
- No legacy `session://` alias is emitted; sessions remain
  `sessions.enabled=false` in WP-C.
- The manifest sha256 is the revision pin in `SourceState.watermark` and
  `checkpoint_fingerprint`; session states also record it as
  `source_revision`.
- D7 citations are archive-relative and fielded: manifest path, manifest
  sha256, shard path and sha256, and record identifier (`source_id`, plus
  `turn_id` on turns). Each turn carries an `archive_citation` identifier
  built from `ArchiveCitation`. Citation and identifier fields reject
  control characters, non-NFC values, and the `;`, `=`, and `#` separators.

Manifest and shard validation fails closed on missing or invalid manifests,
unsupported schema versions, shard path traversal or symlink escape, shard
sha256 or record-count mismatch, manifest count mismatch, duplicate
conversation or turn IDs, and invalid content hashes. Manifest metadata is
reconciled against canonical records: `canonical_conversations`,
`turns_total`, `assistant_turns`, `user_turns`, `context_turns`, `roles`,
`duplicate_source_ids` and its top-level list, attachment counts, and each
record's `turn_count`, `user_text_chars`, `assistant_text_chars`, and
`text_chars`; malformed attachment entries fail closed. `DELTA` mode is
rejected with `SOURCE_MODE_UNSUPPORTED`. Tombstone lookup uses
`base.is_tombstoned` and propagates tombstone-store load errors so a
corrupt, bad-mode, or unreadable store aborts collection; tombstoned
sessions are filtered before payload validation and before turns and session
states are emitted.

Committed synthetic fixtures live in `conformance/fixtures/archive/` and
exercise fixture projection, revision pinning, manifest/shard
reconciliation, generation rollback, and the tombstone canary. WP-C is
fixtures-only: no production archive is built and no session is enabled.

## First-party adapter framework (UC-R3a)

First-party adapters live in `src/unified_context_adapters` and register
explicitly through a closed table in `unified_context_adapters.registry`; no
entry-point or module auto-discovery is used. `default_connector_registry()`
adds them to the builtin registry, while kind-based auto-resolution remains
limited to `builtin.*` IDs so first-party adapters must be selected explicitly
with `connector: firstparty.<name>` in config.

UC-R3a ships:

- `firstparty.kb` (`kind: kb`) — reference adapter delegating to the existing
  Markdown KB connector behavior; descriptor declares `network_access=false`
  and `mutates_sources=false`.
- `firstparty.cursor` (`kind: session`) — read-only Cursor agent-transcript
  adapter for `<project>/agent-transcripts/<session-id>/<session-id>.jsonl`.
  Main transcripts are read by default; `subagents/` JSONL traces can be
  included as separate sessions with `options.include_subagents=true` and
  `compaction/` artifacts are never read. Text blocks map to turns; all
  non-text blocks (including unknown or future block types) are counted and
  ignored; malformed JSON or malformed record/block shapes fail closed with
  content-safe errors. Unreadable discovery paths fail closed, dotfiles are
  ignored consistently, parent-session tombstones cascade to synthesized
  subagent sessions, and `options.reduction_policy` is rejected as unsupported.
  Turns use the shared `ucsession:v1`/`ucturn:v1` and `SessionSourceState`
  contracts with shared screening presets and tombstone filtering. Synthetic
  fixtures live under `conformance/fixtures/cursor/`.

First-party session adapters now include Hermes (`firstparty.hermes`),
Codex (`firstparty.codex`), omp (`firstparty.omp`), hx (`firstparty.hx`), and
the opt-in shell-history snapshot adapters bash (`firstparty.bash-history`) and
zsh (`firstparty.zsh-history`), in deployment priority after Cursor. Each uses
the same contract, fixtures, screening, and tombstone rules as
`firstparty.cursor`. The hx adapter reads `hx export --format jsonl --all`
shell-history exports (`schema_version` `1.0.0`), projects each event to one
turn with a screened command prompt and content-safe outcome summary, and
excludes hostnames, working directories, and artifact blobs. The bash-history
and zsh-history adapters are opt in and run only when explicitly listed in
`sources` with a matching connector (`kind: session`); a configured history
source is active by default unless `enabled: false`. Each reads top-level
`*.bash_history` or `*.zsh_history` snapshot files from a configured snapshot
root (never live host history), projects commands as screened turns with
opaque filename-hash session IDs and optional UTC timestamps, and invents no
exit status, duration, working directory, or host. Claude and dsh remain completeness work
(`UC-R3e` and `UC-R3f`) and are not implemented or registered. See
`docs/ROADMAP.md` for work-package status and `docs/ADAPTER-AUTHORING.md` for
the adapter lifecycle, formats, descriptor and read-only rules,
normalization/provenance, screening obligations, fixture requirements,
packaging guidance, and unsupported-input handling.

## Tests and offline use

The committed suite lives under `tests/`; run it with
`PYTHONDONTWRITEBYTECODE=1 python -m pytest -q --junitxml=build/pytest-junit.xml`.
Release artifacts and provenance live in `artifacts/` beside the source tree
and are not embedded in the sdist (which would be self-referential);
release-only tests skip when run from an extracted sdist. CI runs the
extracted sdist suite to verify that the source suite passes standalone.
CI then runs
`unified-context-core conformance run --suite retrieval --test-results
build/pytest-junit.xml` and requires all 41 requirement entries to be PASS
with no NOT_RUN or PENDING entries, plus the 22-case SQLite backend suite
(including the chunk layer, single text-search-config, Postgres BM25 scorer,
and vector contract/degradation cases) and the 31-case offline Postgres
backend suite.

## Postgres/pgvector backend (WP-B)

`builtin_registry()` now registers both `sqlite` and `postgres` (and
`load_backend_registry()` accepts `builtin:sqlite` or `builtin:postgres`).
The Postgres backend implements the same storage/retrieval SPI as SQLite:
`PostgresIndexReader`, `PostgresIndexWriter`, `PostgresIndexAdmin`, and
`PostgresActivation` returned as the standard four-part tuple. Resolution and
construction are side-effect free; no database is opened by config validation
or registry resolution.

Schema reconciliation: the Phase 1A proposal text says "schema 3.0.0 only",
written before the WP-J chunk layer landed. The current core storage schema is
`3.1.0` (`STORAGE_SCHEMA_VERSION`, including `uc_chunk` and chunk text
indexing), so Postgres implements `3.1.0` and rejects all other versions.
Legacy SQLite v1/v2 migration sources are rejected with typed
`INDEX_SCHEMA_UNSUPPORTED` reason `LEGACY_MIGRATION_UNSUPPORTED`; SQLite keeps
its legacy migration path. Current-schema side-by-side Postgres migration is
explicitly typed `SIDE_BY_SIDE_MIGRATION_UNSUPPORTED` (it never fabricates a
successful empty migration). No contract schema was silently changed.

Schema and index contract:

- All runtime SQL is qualified with `public.`; `schema` in
  `index.backend_options` supports only `public`, and a non-public schema is
  rejected with typed `POSTGRES_SCHEMA_UNSUPPORTED`.
- Tables: `uc_generation`, `uc_document`, `uc_document_alias`,
  `uc_identifier`, `uc_chunk`, `uc_source_state`, `uc_identity_map`,
  `uc_tombstone`, `uc_session`, `uc_turn`, `uc_session_conflict`,
  `uc_session_state`, `uc_prune_plan`, `uc_restore_receipt`, `uc_activation`.
- `generation_id` is the leading key on every generation-scoped table;
  `uc_activation` is the only cross-generation data table.
- One generated `tsv` tsvector per indexed text table, built from the single
  policy `text_search_config` (`to_tsvector('<config>'::regconfig, ...)`), one
  GIN index on that column, and queries using the same `%s::regconfig` value.
  Config equality is enforced in the reader (mismatch fails closed with
  `TEXT_SEARCH_CONFIG_MISMATCH`) and covered by the
  `text_search_config_equality` conformance case. Existing-schema DDL catalog
  and migration checksum drift fail closed with typed
  `POSTGRES_SCHEMA_CONFIG_MISMATCH`; embedding-dimension drift fails with
  typed `EMBEDDING_DIMENSIONS_MISMATCH` instead of a raw typmod error.
- Trigram indexes on document `uri`, `native_id`, and `display_path`; btree
  `(generation_id, source_kind, authority_tier)`; per-generation partial HNSW
  `ON uc_chunk USING hnsw (embedding vector_cosine_ops)` created during build.
  A prune-applying activation retires the replaced generation, executes
  `DROP INDEX IF EXISTS public.<hnsw_index>`, clears its `hnsw_index_name`,
  and records state `RETIRED`.
- JSONB insert parameters use explicit `::jsonb` casts and the Postgres row
  mapper accepts decoded psycopg JSONB objects as well as text JSON.
- No database-side lexical rank enters the pipeline: candidates return core
  `LexicalFeatures`; core scorers (`portable-bm25-v1`, `sqlite-bm25-v1`, and
  `postgres-bm25-v1`) own order. The vector leg returns ordered document URIs
  plus an optional diagnostic score only.
- `validate` checks schema/tables, generation and FTS counts, foreign-key
  queries, real FTS read query, metadata structure/counts, document/chunk/turn
  content hashes, content fingerprint, generation `db_sha256`, and the
  generation manifest hash/fields. Tamper cases are covered by the
  `postgres_validate_integrity` conformance case.
- Index build/validate/prune/activate/rollback/search/health CLI commands
  dispatch on `config.index.backend`; `builtin:postgres` is no longer limited
  to direct SPI construction.

Backend configuration is portable and secret-free in core code. Connection
settings live under `index.backend_options`:

```json
{
  "backend": "postgres",
  "backend_options": {
    "dsn_env": "UNIFIED_CONTEXT_POSTGRES_DSN",
    "schema": "public",
    "embedding_dimensions": 1024
  },
  "path": "postgres-index.locator"
}
```

`schema` is validated but only `public` is supported; any other schema fails
with typed `POSTGRES_SCHEMA_UNSUPPORTED` rather than silently querying the
wrong namespace.

The DSN is read from the named environment variable (or an explicit
`dsn` option when provided by an adapter), never hardcoded. `psycopg` is
declared as the optional `postgres` extra (`pip install
'.[postgres]'`, pinned `psycopg[binary]==3.3.11`), imported lazily only when no
client is injected; absence fails closed with `POSTGRES_DRIVER_UNAVAILABLE`.
The `OllamaEmbedder` adapter
(`unified_context_core.retrieval.ollama`, exported from
`unified_context_core.retrieval`) reads its endpoint from
`UNIFIED_CONTEXT_OLLAMA_ENDPOINT` (or explicit configuration) and its model
from configuration/`UNIFIED_CONTEXT_OLLAMA_MODEL` (environment is used when
no explicit model is passed); it validates response shape, dimensions,
finiteness, and normalization, and raises typed `EmbedderUnavailable` on
failure. The `PgVectorProvider`
(`unified_context_core.retrieval.pgvector`, also exported) checks `id`,
`version`, `fingerprint`, `dimensions`, and `normalization` against index
bindings and raises typed `VECTOR_MODEL_MISMATCH`; an unavailable provider or
embedder degrades visibly to `LEXICAL_ONLY` (`VECTOR_UNAVAILABLE` warning,
`DEGRADED` freshness, lexical results preserved). Adapter construction for
production config/CLI selection of a query embedder/provider remains
adapter/WP-I scope; the adapters are importable building blocks now, not
automatically selected by `index.backend_options`.

Retrieval uses process-local, bounded in-memory query-embedding and
candidate-pool caches keyed by embedder/query and by query, limit, filters,
active build, policy, and config fingerprints (presentation verbosity is
excluded). See `docs/CACHING.md` for keys, limits, invalidation, and counters.

Offline verification uses an injectable client and an in-memory tagged-SQL
test double (`storage/postgres_memory.py`):

```bash
unified-context-core conformance run --suite backend --backend sqlite \
  --fixtures conformance/fixtures
unified-context-core conformance run --suite backend --backend postgres \
  --fixtures conformance/fixtures
```

The Postgres report records `execution_mode=offline-in-memory-fake` and
`evidence_scope=behavioral-model...`; the test double now models JSONB cast
enforcement/decoded rows, unique constraints, tsquery AND/fallback matching,
cosine vector ordering, DDL catalog retention, and validate counts/FKs, but
this remains behavioral-model conformance and does not claim live database
correctness. Live connectivity checks are gated by
`UNIFIED_CONTEXT_POSTGRES_DSN`, require the `vector` and `pg_trgm` extensions
to be present (not a zero-extension subset), exercise pgvector/tsquery reads
and closed-reader failures, and skip when absent; live HNSW presence on a live
server and p95 latency at the derived 65,000-chunk and re-measured production
scales remain unrun/blocked until an operator supplies a live
Postgres/pgvector test target and the production character re-measurement.

The workspace root is a virtual uv workspace with exactly
`packages/unified-context-core` and `packages/unified-context-mcp`.  The root
`uv.lock` is the only lock.  WP-01 performs the first offline lock/sync; no
`.venv` is created in the source tree:

```bash
export UV_PROJECT_ENVIRONMENT="$EVIDENCE/wp01/uv-env"
export UV_OFFLINE=1
cd packages/unified-context-core
uv run --offline --extra test pytest -q \
  tests/unit/test_config.py \
  tests/unit/test_identity.py \
  tests/unit/test_contracts.py \
  tests/unit/test_backend_registry.py \
  tests/unit/test_transport_config.py \
  tests/unit/test_revision_pin_validation.py \
  tests/integration/test_read_only_config.py
```

No test performs network access, real SSH/SCP, live-source mutation, or
writes outside its temporary directory.

## Raw ChatGPT reduced ingest (WP-F)

WP-F adds portable raw ChatGPT export tooling under
`unified_context_core.ops.raw_chatgpt` and the `ops raw-chatgpt` CLI group
(`preflight`, `plan`, `review-record`, `ingest`, `verify-citations`). It reads
only manifest-style conversation JSON files from an operator-approved root;
raw zips and `User Online Activity`, `Financial`, and `User Profile` entries
are excluded without being opened, and zip/archive magic bytes fail closed.
The reviewed `chatgpt-default-v1` relevance reduction pack is applied in
content-safe dry runs before shared `strict` screening excludes sensitivity
matches (see `docs/SCREENING.md`); any write requires a signed `APPROVED`
non-synthetic PII review artifact verified with an operator-owned key. Apply writes an atomic reduced
`conversation-archive-v1` archive containing only eligible records and
verifies every D7 citation resolves before returning success. Synthetic
fixtures live in `conformance/fixtures/raw_chatgpt/`; the operator runbook and
exact review/approval/enablement commands are in `docs/RAW-CHATGPT-INGEST.md`
and `examples/homelab/raw_chatgpt/`. Live raw export ingest and production PII
review remain operator-blocked and unrun in this repository.

## Operations and policy (WP-I)

WP-I adds the portable operations surface under `unified_context_core.ops`
(`webhook`, `metrics`, `backup`, `restore`, `index_cycle`,
`reduction_review`) and the `ops` CLI group. Repository assets:
`src/unified_context_core/policy/pack.py` and
`contracts/policy-pack.schema.json` for data-driven policy packs;
`examples/homelab/policy/homelab-v1.json` (lexical profile with
`text_search_config`, identifiers, redaction additions, authority tiers 1-7,
presentation); `examples/homelab/reduction/` Gmail/ChatGPT rule packs and
dry-run review; `examples/homelab/systemd/` unit templates for webhook,
indexer, 5-minute metrics timer, and nightly reconcile timer;
`examples/homelab/ops/openrouter_ops.py` for the moved OpenRouter ops tools;
and `examples/homelab/config.{reduction-enable,sessions-enable}.txt` config
text only. See `docs/OPERATIONS.md` "Operations and policy (WP-I)" for
operator apply/rollback steps, restore-receipt producer/validator, restore
drill, and the 13 required metrics. Live unit activation, Postgres dump/restore
drill, production dry-run review, and production canary prune remain
operator-gated and unrun in this repository.