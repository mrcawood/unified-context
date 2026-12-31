# Unified Context roadmap

Status: living roadmap for the public Unified Context project. It summarizes
the current `1.2.0` baseline and the directions planned next. Items listed
under planned directions are not implemented unless the current status clearly
states otherwise.

## Purpose

Unified Context is a portable retrieval and context runtime. It reads
operator-approved source material without modifying it, normalizes content
into documents and conversation turns, screens sensitive data with one shared
engine, optionally applies relevance reduction, stores content in
generation-scoped indexes, and serves it through a CLI and an MCP surface.

The repository contains the complete project: the `unified-context-core`
runtime distribution, first-party source adapters, shared screening and policy
code, evaluation and validation tooling, portable examples, and project
documentation.

## Goals

- Import context from multiple source families through documented, read-only
  connectors and adapters.
- Apply one security screening model across every imported source type.
- Keep sensitivity handling separate from relevance reduction so each can be
  configured independently.
- Provide strict, balanced, and permissive screening presets, with balanced as
  the default.
- Support first-party adapters for knowledge base, Cursor, Hermes, Codex, omp,
  hx, and shell-history snapshots, with additional harness adapters planned
  only after their input formats and fixtures are verified.
- Let a new source adapter be added without changing the core retrieval
  engine.
- Ship an accuracy and performance validation kit that a new deployment can
  run with synthetic or operator-approved data.
- Maintain CI, lint, packaging checks, release verification, and documentation
  expected of a publicly shareable project.

## Current status (1.2.0)

| Area | Current implementation |
| --- | --- |
| Distribution | `unified-context-core` `1.2.0`, import package `unified_context_core`, console command `unified-context-core`, MIT license, Python `>=3.14,<3.15`, Linux/POSIX. Single repository layout with no `packages/` directory and no workspace lock file. |
| Contracts and schemas | Config, policy, document, and turn schema `1.0.0`; storage schema `3.1.0` for SQLite and Postgres; snapshot envelope `2.0.0`; backend contract `storage-retrieval-v1`; identity map `1.0.0`. |
| Core runtime | Strict JSON config and policy validation, stable document/session/turn identity, deterministic chunking (`chunker-v1`), lexical and optional hybrid retrieval, result presentation, SQLite and Postgres/pgvector storage backends, generation-scoped builds, validation, activation, pruning gates, and rollback. |
| Builtin connectors | `builtin.markdown-kb`, `builtin.git`, `builtin.workstream`, and `builtin.conversation-archive`. |
| First-party adapters | `firstparty.kb`, `firstparty.cursor`, `firstparty.hermes`, `firstparty.codex`, `firstparty.omp`, `firstparty.hx`, and opt-in `firstparty.bash-history` and `firstparty.zsh-history`. |
| Security screening | Shared detector, redactor, and independent residual scan in `src/unified_context_core/screening.py` with `strict`, `balanced` (default), and acknowledged `permissive` presets. Policy-pack redaction rules are hashed in the policy fingerprint; the screening preset and acknowledgment are carried in source options. |
| Relevance reduction | Separate optional phase with data-driven rule packs under `examples/reduction/`; `reduction.enabled` defaults to `false`; conversation archive and raw ChatGPT ingest are the current reduction consumers. |
| MCP surface | Nine core MCP tools over stdio or an authenticated loopback adapter with bearer authentication, bounded requests, and content-free audit records. |
| Operations CLI | `index-cycle`, webhook receiver, metrics export/record, dump/stage-dump/tag-snapshot, restore receipt and restore drill, reduction dry-run and review record, raw ChatGPT ingest, archive projection, session enablement gates, backup adapter, and erasure waiver. |
| Validation and performance | `examples/validation/` contains a portable synthetic golden set and query example. `scripts/search_smoke.py` provides content-safe search smoke output, `scripts/benchmark_deployment.py` runs lexical or hybrid benchmarks with latency percentiles, and `docs/DEPLOYMENT-VALIDATION.md` describes the full validation sequence. |
| Quality and release | GitHub workflows run tests, adapter contract tests, conformance suites, lint, compile checks, sanitized-source scanning, fresh-sdist checks, and release artifact verification. `scripts/build_release_metadata.py` and `scripts/verify_release.py` support clean-tree release metadata and verification; release artifacts are built from source and are not part of the public source tree. |
| Examples and docs | Portable examples for configuration, policy, reduction, raw ChatGPT ingest, archive decisions, session enablement, MCP adapter configuration, an installable adapter skeleton (`example_context_adapter`), and validation golden/query files. Documentation covers architecture, adapters, screening, deployment, operations, telemetry, caching, security, compatibility, and validation. |

Known gaps in the current baseline:

- Claude Code transcripts and DeepSeek Harness (dsh) sessions are not yet
  implemented as first-party adapters.
- Type checking, documentation checks, and dependency freshness automation
  remain open quality work.
- Production-scale hybrid and Postgres performance measurements remain
  operator-run validation tasks rather than committed claims.
- Committed golden validation assets are synthetic examples; deployments
  replace them with operator-owned sets kept outside the repository.

## Planned directions

### Additional first-party adapters

The adapter contract, explicit closed registry, synthetic fixtures, shared
screening, tombstone handling, and authoring documentation are in place.
Planned adapter work is limited to formats whose input contract can be
verified from documented artifacts and synthetic fixtures:

- **Claude Code transcripts** (`firstparty.claude`, planned): project
  transcript JSONL input under a verified root/export layout. Not implemented
  or registered yet. The supported root, export form, and record schema must
  be confirmed before implementation, and the adapter must exclude settings,
  credentials, tool caches, and non-transcript artifacts.
- **DeepSeek Harness sessions** (`firstparty.dsh`, planned): session snapshots
  from a pinned pre-release release and session format. Not implemented or
  registered yet. The adapter must require an operator-provided read-only
  export or snapshot and exclude settings, credentials, telemetry, and
  runtime/image state.
- **Additional harness exports**: new harness formats will be added only after
  their source artifact, version support, and record schema are documented,
  with synthetic fixtures and contract tests added at the same time.

No speculative parser or registration entry is added before a format decision
is recorded.

### Documentation

- Expand adapter authoring guidance as new formats are added.
- Add documentation link and consistency checks to CI.
- Keep deployment, operations, screening, and validation runbooks aligned with
  the shipped CLI and example layout.
- Document optional dependency extras, release building, and upgrade steps
  for operators.

### Performance

- Extend deployment performance evidence to production-scale Postgres and
  hybrid retrieval runs on representative hardware.
- Track index build duration, document/chunk/turn counts, storage size, and
  query latency percentiles across releases.
- Evaluate growth-aware build reuse, embedding reuse, and pruning metrics
  while preserving restore-receipt and validation gates.
- Publish scheduling recipes for webhook-triggered indexing, reconcile runs,
  and freshness metrics using the existing `ops` commands and operator-owned
  service definitions.

### Packaging

- Keep the single repository layout and a stable `unified-context-core` 1.x
  distribution name, with compatible import and console entry points.
- Continue building wheels and sdists from clean source trees and verifying
  release metadata and hashes with `scripts/build_release_metadata.py` and
  `scripts/verify_release.py`.
- Improve optional dependency hygiene and document offline installation from
  a wheelhouse or an extracted source distribution.
- Evaluate repository automation for dependency updates and release
  checklists without weakening fail-closed validation.

### Community

- Maintain contributing guidance, issue and pull request templates, and a
  security reporting path.
- Provide clear proposals for new adapter formats and accepted fixture
  contributions that never include personal data or secrets.
- Grow portable synthetic validation sets and document example deployments.
- Publish compatibility guarantees for distribution, schema, contract, and
  artifact versions as the 1.x line evolves.

## Open questions

1. Which documented Claude Code transcript root and record schema should
   `firstparty.claude` target first?
2. Which pinned dsh release and snapshot format should `firstparty.dsh`
   support?
3. What production-scale accuracy and latency thresholds should be required
   for a hybrid deployment?
4. Which quality checks (type checking, documentation checks, dependency
   freshness) should become required CI gates?
5. Which scheduling and service unit templates belong in the public examples
   directory, and which remain operator-owned?
