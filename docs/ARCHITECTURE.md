# Architecture

Unified Context is a portable retrieval and context system. It reads
operator-approved source material without modifying it, normalizes the
content into documents and conversation turns, screens it with one shared
sensitivity engine, optionally applies source-specific relevance reduction,
stores it in generation-scoped indexes, and serves it through a CLI and an
MCP surface.

This repository is the complete project repository. `unified-context-core`
(package `unified_context_core`, console command `unified-context-core`) is
the installable runtime distribution; first-party adapters live in
`src/unified_context_adapters` in the same repository and distribution.

## Components

| Area | Location | Responsibility |
| --- | --- | --- |
| Contracts, identity, config | `src/unified_context_core/identity.py`, `models.py`, `config.py`, `contracts/` | Stable `ucdoc:v1`/`ucsession:v1`/`ucturn:v1` identity and legacy aliases, frozen record models, strict JSON config and policy validation, authoritative JSON Schemas. |
| Builtin connectors | `src/unified_context_core/connectors/` | Read-only source connectors (`builtin.markdown-kb`, `builtin.git`, `builtin.workstream`, `builtin.conversation-archive`), connector registry, collection and checkpoint contracts. |
| First-party adapters | `src/unified_context_adapters/` | Explicit closed registration table, `FirstPartyAdapter` contract helpers, `firstparty.kb`, `firstparty.cursor`, `firstparty.hermes`, `firstparty.codex`, `firstparty.omp`, `firstparty.hx`, and opt-in `firstparty.bash-history` and `firstparty.zsh-history`; planned completeness work for `firstparty.claude` and `firstparty.dsh`. |
| Shared screening | `src/unified_context_core/screening.py` | One detector, redactor, and independent residual scan used by every connector and adapter and by raw-import tooling. |
| Policy and reduction | `src/unified_context_core/policy/` | Generic policy, data-driven policy packs, authority tiers, optional source-specific relevance reduction. |
| Chunking | `src/unified_context_core/chunking.py` | Deterministic `chunker-v1` chunk generation with metadata prefixes and bounded token windows. |
| Storage | `src/unified_context_core/storage/` | Storage/retrieval SPI for SQLite (`builtin:sqlite`) and Postgres/pgvector (`builtin:postgres`), generations, activation, pruning, migrations, build planning, conformance suites, and the offline Postgres test double. |
| Retrieval | `src/unified_context_core/retrieval/` | Lexical scorers, optional vector leg (`OllamaEmbedder`, `PgVectorProvider`), temporal status, reciprocal rank fusion, bounded query caches, presentation. |
| MCP surface | `src/unified_context_core/mcp/`, `adapter/` | Core MCP tool layer and transport validation; authenticated loopback adapter (`unified_context_core.adapter`) with compatibility aliases and content-free audit. |
| Telemetry | `src/unified_context_core/telemetry/` | Content-free event log, HMAC query fingerprints, retention/rollups, Prometheus export, soak queries. |
| Operations | `src/unified_context_core/ops/` | Index cycle, webhook receiver, metrics, backup/restore tooling, raw ChatGPT ingest, archive projection, session enablement gates, retirement readiness. |
| Evaluation and scripts | `src/unified_context_core/evaluation/`, `scripts/` | Golden-set validation and scoring, wall-clock harness, tool parity, release metadata, sanitized-source scanner, operator wrappers. |
| Assets | `conformance/`, `contracts/`, `examples/`, `docs/` | Synthetic fixtures and profiles, schema files, generic and deployment examples, runbooks. |

## Data flow

```text
read-only source material (KB, workstream files, Git repositories,
conversation archive, Cursor transcripts, Hermes exports, Codex rollouts,
omp sessions, hx exports)
  -> source adapter / builtin connector
     (read-only, contained, no network, fail closed)
  -> normalized documents and turns
     (stable URIs, provenance, content hashes)
  -> shared screening engine
     (strict | balanced (default) | permissive with explicit acknowledgement)
  -> optional source-specific relevance reduction
  -> deterministic chunking (chunker-v1)
  -> optional embeddings (OllamaEmbedder / PgVectorProvider)
  -> generation-scoped index build
     (SQLite or Postgres/pgvector, side-by-side generations)
  -> validate -> explicit activate (previous generation retained for rollback)
  -> CLI search/health and MCP surface
     (stdio or authenticated loopback adapter)
  -> content-free telemetry, audit, metrics, and validation reports
```

Key invariants in the flow:

- Every stage is explicit about read-only versus write scope. Source
  collection never writes to the source tree; index builds write only under
  the configured index/work directories, which must be outside source roots.
- Screening runs before relevance reduction and before chunking/embedding, so
  downstream artifacts only ever see the screened copy.
- Index builds create a private generation and never activate it. Activation
  is a separate, explicit operation after validation.
- All reports, telemetry, audit records, and error envelopes are content-free:
  they carry counts, identifiers, rule codes, and fingerprints, never raw
  document text, queries, secrets, or detected values.

## Supported source adapters

Source families enter through either a builtin connector or a first-party
adapter. Both emit the same normalized document/turn contracts.

| Connector ID | Kind | Notes |
| --- | --- | --- |
| `builtin.markdown-kb` | `kb` | Markdown knowledge-base documents. |
| `builtin.git` | `git` | Git-backed directory sources with revision pinning. |
| `builtin.workstream` | `workstream` | Workstream notes. |
| `builtin.conversation-archive` | `session` | Reads only a `conversation-archive-v1` manifest and its declared `canonical/` JSONL shards; raw export layouts are refused. |
| `firstparty.kb` | `kb` | Reference adapter delegating to the Markdown KB connector behavior. |
| `firstparty.cursor` | `session` | Read-only Cursor agent-transcript projection from `<project>/agent-transcripts/<session-id>/<session-id>.jsonl`. Main transcripts by default; `subagents/` opt-in as separate sessions; `compaction/` artifacts are never read. |
| `firstparty.hermes` | `session` | Read-only Hermes JSONL session-export projection from top-level `<root>/*.jsonl`. Includes active/compacted user and assistant text rows, excludes inactive/rewound rows and non-conversation roles, and never reads live Hermes state. |
| `firstparty.codex` | `session` | Read-only Codex rollout projection from `<root>/sessions/**/*.jsonl`; supports CLI prefixes `0.177.` through `0.179.`, projects user/assistant message text, and ignores tool/reasoning/event metadata and other stores. |
| `firstparty.omp` | `session` | Read-only omp session projection from `<root>/agent/sessions/<project>/*.jsonl`; supports session format version 3, projects user/assistant text blocks, and ignores tool/thinking/non-message records and blob sidecars. |
| `firstparty.hx` | `session` | Read-only hx shell-history projection from top-level `<root>/*.jsonl` (`schema_version` `1.0.0`); projects each event to a screened command prompt and content-safe exit/duration summary, and ignores hostnames, working directories, artifact blobs, and live hx stores. |
| `firstparty.bash-history` | `session` | Opt-in read-only bash-history snapshot projection from top-level `<root>/*.bash_history`; one session per file, commands as screened prompts, optional `#<epoch>` UTC timestamps, no invented exit status/duration/cwd/host, and never reads live host history. |
| `firstparty.zsh-history` | `session` | Opt-in read-only zsh-history snapshot projection from top-level `<root>/*.zsh_history`; parses extended `: <epoch>:<elapsed>;<command>` and plain records, zsh escaped-newline multiline entries, and metafied bytes before screening, and never reads live host history. |
| Planning only: `firstparty.claude`, `firstparty.dsh` | `session` | Completeness work, not implemented or registered. Candidate harness inputs, decisions, and exclusions are listed in `docs/ROADMAP.md` and `docs/ADAPTER-AUTHORING.md`. |

First-party adapters are registered in one closed table in
`src/unified_context_adapters/registry.py`; there is no entry-point or module
auto-discovery. Kind-based auto-resolution by omitting `connector` remains
limited to `builtin.*` IDs, so first-party adapters are selected explicitly
with `connector: "firstparty.<name>"`. Adapter descriptors declare
`network_access=false` and `mutates_sources=false`, and descriptor validation
rejects any other value. `firstparty.bash-history` and `firstparty.zsh-history`
are opt in: registering them does not add them to any default source
configuration, so they run only when explicitly listed in `sources` with a
matching connector (`kind: session`). A configured history source is active by
default; set `enabled: false` to keep it inactive. See
`docs/ADAPTER-AUTHORING.md` for the lifecycle,
read-only rules, normalization/provenance, screening obligations, fixture
requirements, and unsupported-input behavior.

## Screening presets and relevance reduction

Screening controls what happens to sensitive material detected by the shared
engine. It is configured per source under `source.options.screening_preset`.

| Preset | Behavior |
| --- | --- |
| `strict` | A record/conversation matching a restricted rule is excluded from the imported/searchable copy; exclusion counts are reported cleanly. |
| `balanced` (default) | Detected spans are replaced with typed placeholders, surrounding text is preserved, and an independent residual scan must be clean. |
| `permissive` | Skips screening redaction and shape scanning for that source only with explicit per-source acknowledgement; known-secret handling, config validation, provenance, tombstone, and integrity checks still fail closed. |

Invalid preset values fail config validation, `permissive` is never selected
by fallback, and `permissive` without
`options.screening_permissive_acknowledged: true` fails with
`SCREENING_PERMISSIVE_ACK_REQUIRED`. The preset and permissive acknowledgement
are carried in source options and therefore in the source checkpoint
fingerprint, so changing them invalidates resume bindings for that source.
Policy-pack redaction rules are hashed in the policy fingerprint; the screening
preset and the shared detector/preset version are not currently included in
the policy fingerprint. Full categories, placeholders, and guardrails are in
`docs/SCREENING.md`.

Relevance reduction is a separate phase and separate configuration.
`reduction.enabled` defaults to `false` and source-specific rule packs (for
example the committed ChatGPT rule pack under `examples/homelab/reduction/`)
carry relevance rules only; sensitive categories have moved into the shared
screening engine. A source can use balanced screening with its own reduction
policy or with no reduction at all.

## Storage and retrieval

- **Storage SPI.** `unified_context_core.storage` defines the
  storage/retrieval contract (`storage-retrieval-v1`) with reader, writer,
  admin, and activation parts. `builtin:sqlite` is the default reference
  backend; `builtin:postgres` implements the same SPI on PostgreSQL with
  pgvector. Both use storage schema `3.1.0`; schema drift fails closed with
  typed errors. The Postgres backend supports only the `public.` schema and
  requires the `vector` and `pg_trgm` extensions.
- **Generations and activation.** Generations are isolated builds. SQLite
  activation is an explicit symlink operation; Postgres keeps the active
  generation pointer in `uc_activation`, the only cross-generation data
  table. Previous generations are retained according to `retain_previous`;
  pruning is gated by a restore receipt or explicit first-prune
  authorization. Tombstones filter ingestion, indexing, export, projections,
  and reads; restore receipts and snapshot envelopes (`2.0.0`) are
  projections, not canonical archives.
- **Chunking.** `chunker-v1` splits on markdown headings and fenced code
  blocks, packs 200-400 token windows with roughly 15 percent overlap, and
  prefixes repo, path, title, heading, and commit metadata. Indexes built
  with storage schema `3.0.0` lack the chunk tables and must be rebuilt.
- **Retrieval.** Lexical-first retrieval is the default route. Hybrid
  retrieval adds an optional vector leg through `OllamaEmbedder` and
  `PgVectorProvider`; an unavailable model or provider degrades visibly to
  `LEXICAL_ONLY` with `VECTOR_UNAVAILABLE` rather than failing silently.
  Reciprocal rank fusion dedupes by parent document URI. Core scorers own
  lexical order; no database-side rank enters the pipeline. Temporal status
  and authority tiers are applied per policy.
- **Presentation and caches.** Result presentation is strength-based and
  separate from ranking; search surfaces accept `verbosity` 0-5. Bounded
  process-local query-embedding and candidate-pool caches are documented in
  `docs/CACHING.md` and keyed by policy, config, query, and active-build
  fingerprints.

Postgres details (schema objects, FTS configuration equality, HNSW lifecycle,
validate checks, offline fake-backend scope) are in `docs/OPERATIONS.md`,
`docs/COMPATIBILITY.md`, and `README.md`.

## MCP surface and clients

The core MCP surface exposes nine tools: `context_capabilities_v1`,
`context_health_v1`, `context_search_v1`, `context_get_document_v1`,
`context_get_session_v1`, `search_context`, `kb_get_page`, `workstream_get`,
and `session_get`. Session tools are gated on `sessions.enabled` and return a
typed disabled response by default.

- **Core transport.** `unified-context-core serve --config <config>` serves
  the configured transport. The default is `stdio`, which creates no listener
  and rejects any bind address. `loopback` is limited to `127.0.0.1` or
  `::1`; non-loopback transports require a named consumer, an adapter-local
  authenticator reference, non-empty client scopes, an explicit bind
  address, and `allow_wildcard_bind=true` for wildcard binds.
- **Loopback adapter.** `python -m unified_context_core.adapter --config
  <adapter-config.json>` serves streamable HTTP on `/mcp` at a loopback
  address only. It verifies `Authorization: Bearer <token>` against an
  operator-owned mode `0600` token file using constant-time digest
  comparison and expiry checks, injects the configured SQLite or Postgres
  reader, exposes the nine core tools plus disposition-approved compatibility
  aliases (`search_homelab_kb`, `get_homelab_doc`, `kb_index_stats`), bounds
  request size/timeout, and writes content-free JSONL audit records.
  `--check-config` validates the adapter config and token file without
  opening a listener.
- **Client versus source configuration.** MCP client configuration only tells
  a client how to launch or connect to a server (`stdio` command or loopback
  URL plus bearer token). It does not import content. Content enters the
  index only through source connectors/adapters configured under
  `sources[]` and an index build. Files under `examples/homelab/mcp_adapter/`
  are client and unit configuration examples; they are not import adapters.

Operator apply/rollback details and the tool disposition table are in
`docs/MCP-ADAPTER.md`; transport, authorization, and audit contracts are in
`docs/SECURITY.md`.

## Telemetry and operations

- **Telemetry.** `unified_context_core.telemetry` writes a content-free event
  log (SQLite WAL sink with bounded async queue). Retrieval events fail open
  and are non-blocking; evaluation events are synchronous and fail closed.
  Query text is recorded only as an HMAC fingerprint from an operator key
  ring. Retention, rollups, Prometheus export, soak eligibility, and
  retirement-readiness inputs are documented in `docs/TELEMETRY.md`.
- **Operations.** The `unified_context-core ops` CLI group covers scheduled
  and operator workflows: `index-cycle` (single-flight build-and-activate),
  `webhook` (HMAC receiver), `metrics-export`/`metrics-record`, `dump`,
  `stage-dump`, `tag-snapshot`, `restore-receipt`, `restore-drill`,
  `reduction-dry-run`/`reduction-review-record`, `raw-chatgpt`, `archive`,
  `session-enablement`, `backup-adapter`, `erasure-waiver`, and
  `retirement-readiness`. Unit templates live under `examples/homelab/systemd/`
  and `examples/homelab/mcp_adapter/`. All live activation, backup, restore,
  and cutover steps are operator-gated; the repository contains no live host
  state.

## Trust boundaries

1. **Source input boundary.** Connectors and adapters read only contained,
   regular, non-symlink files beneath configured roots with bounded sizes and
   counts. Adapters declare `network_access=false` and `mutates_sources=false`;
   collection is read-only and fails closed with content-free errors. Only
   synthetic fixtures are committed; real personal data, secrets, private
   hostnames, and absolute host paths never belong in the repository.
2. **Screening boundary.** Screening happens before reduction and storage,
   with an independent residual scan; reports and errors carry rule IDs and
   counts, never matched values. Permissive mode is an explicit operator
   decision that is never a fallback.
3. **Configuration boundary.** Config, policy, and restore-receipt inputs are
   strict JSON, regular non-symlink files with bounded size and ownership/mode
   checks. Paths resolve relative to the config file; outputs must live
   outside source roots. The transport matrix is validated before any socket
   exists. Backend and adapter registries are explicit; there is no automatic
   entry-point discovery.
4. **Storage and activation boundary.** Builds write generation-scoped output
   only; validation is read-only; activation and pruning are explicit and
   gated; schema versions, fingerprints, and content hashes fail closed on
   drift or tampering.
5. **Serving boundary.** `stdio` is the default with no listener; loopback
   adapters require bearer authentication, constant-time comparison, bounded
   requests, content-free audit, and server-side scope authorization.
6. **Secret boundary.** Secrets never live in the repository. Database DSNs
   and embedding endpoints come from named environment variables
   (`UNIFIED_CONTEXT_POSTGRES_DSN`, `UNIFIED_CONTEXT_OLLAMA_ENDPOINT`), MCP
   client tokens from mode `0600` operator token files, and PII review
   approvals from operator-owned signing keys.
7. **Release boundary.** `scripts/scan_sanitized.py` scans source and handover
   trees for private identifiers, credentials, and raw baseline material.
   Pinned release artifact hashes are verified separately from the fresh-sdist
   packaging check in CI.

## Document map

| Document | Purpose |
| --- | --- |
| `README.md` | Project overview, runtime contract, feature summaries, orientation links. |
| `docs/ARCHITECTURE.md` | This document: components, data flow, adapters, storage/retrieval/MCP, trust boundaries. |
| `docs/DEPLOYMENT.md` | Clean checkout to running retrieval deployment steps. |
| `docs/AGENT-BOOTSTRAP-PROMPT.md` | Copy-paste prompt for an agent new to the repository. |
| `docs/ADAPTER-AUTHORING.md` | Adapter contract, lifecycle, `firstparty.kb`/`firstparty.cursor`, planned harness adapters, fixtures. |
| `docs/SCREENING.md` | Shared screening engine, presets, detector categories, guardrails. |
| `docs/GOLDEN-HARNESS-RUNBOOK.md` | Golden-set schema, harness, parity scoring, thresholds, runbook. |
| `docs/RETRIEVAL-EFFICIENCY-ACCEPTANCE.md` | Retrieval efficiency and result-shape acceptance checks. |
| `docs/DEPLOYMENT-VALIDATION.md` | Consolidated deployment validation and performance runbook. |
| `docs/OPERATIONS.md` | Release build, runtime operation, backups, restore drills, scheduled indexing, policy tooling. |
| `docs/MCP-ADAPTER.md` | MCP adapter package, tool disposition, auth/audit, apply and rollback. |
| `docs/SECURITY.md` | Transport, authentication/authorization, audit, snapshot/storage, scanning controls. |
| `docs/COMPATIBILITY.md` | Distribution, runtime, schema, and contract compatibility matrix. |
| `docs/TELEMETRY.md` | Telemetry event model, fingerprints, retention, Prometheus, soak status. |
| `docs/CACHING.md` | Retrieval cache keys, bounds, invalidation, counters. |
| `docs/RAW-CHATGPT-INGEST.md` | Raw ChatGPT reduced-ingest flow, PII review, operator runbook. |
| `docs/INCUMBENT-RETIREMENT.md` | Retirement readiness gates and operator freeze/removal runbook. |
| `docs/INSTALL_OFFLINE.md` | Offline wheelhouse installation and smoke checks. |
| `docs/ROADMAP.md` | Work packages, status notes, open decisions. |
