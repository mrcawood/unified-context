# Changelog

All notable changes to this project are documented in this file. The format follows Keep a Changelog, and versions follow the distribution version in `src/unified_context_core/_version.py`.

## [Unreleased]

### Added

- Deployment validation and performance kit: `docs/DEPLOYMENT-VALIDATION.md`, portable synthetic golden and query examples under `examples/validation/`, `scripts/search_smoke.py`, `scripts/benchmark_deployment.py`, the content-safe benchmark module, and integration tests.
- First-party adapter framework documentation, explicit closed registry, `firstparty.kb`, `firstparty.cursor`, synthetic fixtures, and contract tests.
- First-party harness adapters `firstparty.hermes`, `firstparty.codex`, `firstparty.omp`, and `firstparty.hx`, in deployment priority order after Cursor, with synthetic fixtures, integration tests, and security tests. Hermes reads JSONL session exports; Codex supports rollout CLI prefixes `0.177.` through `0.179.`; omp supports session format version 3; hx reads shell-history JSONL exports with schema version `1.0.0`.
- Opt-in shell-history snapshot adapters `firstparty.bash-history` and `firstparty.zsh-history`, with synthetic fixtures, integration tests, security tests, and docs. They run only when explicitly listed in `sources` with a matching connector (`kind: session`), and a configured history source is active by default unless `enabled: false`; they read snapshot directories only (never live host history), use opaque filename-hash session IDs, decode mixed raw UTF-8 and zsh metafied bytes and escaped-newline multiline records, and emit no invented exit status, duration, cwd, or host.
- Shared screening engine with strict, balanced, and acknowledged permissive presets, enforcement across connectors and archive paths, and screening documentation.
- Repository quality surface: ruff configuration and fixes, quality workflow, fresh-sdist CI verification, adapter contract CI job, pre-commit hooks, contributing guide, changelog, security pointer, and GitHub issue and pull request templates.
- Architecture, deployment, and agent bootstrap prompt documentation, plus README orientation links and badges.
- Analytics and observability documentation and tooling for telemetry, caching, retrieval efficiency, and deployment validation.

### Changed

- README now presents the complete Unified Context project and explains the `unified-context-core` runtime distribution boundary.
- Roadmap records first-party Hermes, Codex, omp, hx, bash-history, and zsh-history adapters as implemented (the shell-history snapshot adapters are opt in); Claude and dsh remain completeness work (UC-R3e and UC-R3f).
- CI builds and tests a fresh source distribution from the current checkout while keeping pinned historical release artifact verification separate.
- Setup-python actions updated to the current pinned release; checkout action remains pinned for SHA-256 repository support.

### Fixed

- Lint defects, including the missing `Sequence` import in retrieval vector code.
- Documentation statements about screening fingerprint coverage, stale README scope wording, and example configuration path resolution.
- Deployment validation evidence content-safety and benchmark edge cases found during review.

## [1.1.0]

Initial public baseline of the portable Unified Context runtime distribution: strict configuration and identity contracts, SQLite and Postgres storage backends, hybrid retrieval, chunking, presentation, MCP surfaces, telemetry, archive and restore operations, and evaluation tooling.
