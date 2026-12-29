# Changelog

All notable changes to this project are documented in this file. The format follows Keep a Changelog, and versions follow the distribution version in `src/unified_context_core/_version.py`.

## [Unreleased]

### Added

- Deployment validation and performance kit: `docs/DEPLOYMENT-VALIDATION.md`, portable synthetic golden and query examples under `examples/validation/`, `scripts/search_smoke.py`, `scripts/benchmark_deployment.py`, the content-safe benchmark module, and integration tests.
- First-party adapter framework documentation, explicit closed registry, `firstparty.kb`, `firstparty.cursor`, synthetic fixtures, and contract tests.
- Shared screening engine with strict, balanced, and acknowledged permissive presets, enforcement across connectors and archive paths, and screening documentation.
- Repository quality surface: ruff configuration and fixes, quality workflow, fresh-sdist CI verification, adapter contract CI job, pre-commit hooks, contributing guide, changelog, security pointer, and GitHub issue and pull request templates.
- Architecture, deployment, and agent bootstrap prompt documentation, plus README orientation links and badges.
- Analytics and observability documentation and tooling for telemetry, caching, retrieval efficiency, and deployment validation.

### Changed

- README now presents the complete Unified Context project and explains the `unified-context-core` runtime distribution boundary.
- Roadmap records planned first-party session adapters for Hermes, omp, Codex, Claude, and dsh as open work (UC-R3b through UC-R3f) with source-artifact decisions required before implementation.
- CI builds and tests a fresh source distribution from the current checkout while keeping pinned historical release artifact verification separate.
- Setup-python actions updated to the current pinned release; checkout action remains pinned for SHA-256 repository support.

### Fixed

- Lint defects, including the missing `Sequence` import in retrieval vector code.
- Documentation statements about screening fingerprint coverage, stale README scope wording, and example configuration path resolution.
- Deployment validation evidence content-safety and benchmark edge cases found during review.

## [1.1.0]

Initial public baseline of the portable Unified Context runtime distribution: strict configuration and identity contracts, SQLite and Postgres storage backends, hybrid retrieval, chunking, presentation, MCP surfaces, telemetry, archive and restore operations, and evaluation tooling.
