# Changelog

All notable changes to this project are documented in this file. The format follows Keep a Changelog, and versions follow the distribution version in `src/unified_context_core/_version.py`.

## [1.2.0] - 2026-12-31

### Added

- MIT license at `LICENSE`.
- Portable example layout under `examples/`, including `examples/README.md`, `examples/config.full.example.json`, policy packs, reduction rule packs, raw ChatGPT templates, archive citation decision example, session enablement fragments, MCP adapter templates, an installable adapter skeleton (`example_context_adapter`), and synthetic validation golden and query examples.
- Deployment validation and performance kit with `docs/DEPLOYMENT-VALIDATION.md`, `scripts/search_smoke.py`, `scripts/benchmark_deployment.py`, and a portable synthetic golden set with 50 comparable and 10 new-capability queries.
- Shared screening engine with strict, balanced, and acknowledged permissive presets, applied across connectors, first-party adapters, and archive paths.
- Repository quality surface: ruff configuration, `quality` workflow, fresh source distribution CI verification, adapter contract CI job, pre-commit hooks, contributing guide, changelog, security policy, and GitHub issue and pull request templates.

### Changed

- Made the distribution portable and self-contained for public release: removed deployment-specific compatibility aliases, trust-domain labels, tool disposition records, and operational scaffolding from the core, adapter, examples, tests, and documentation.
- Generic example layout replaces deployment-shaped paths and names; examples and fixtures are synthetic only.
- Adapter configuration no longer includes a `tools` section. The adapter exposes the nine core MCP tools only: four legacy tools and five structured tools.
- Added the packaged `synthetic-v1` conformance profile for the synthetic fixture suite; `generic-v1` remains the default and exported profile. Standardized golden `gate_after` tokens on `session-fixtures` and `archive-projection`.
- First-party adapters are `firstparty.kb`, `firstparty.cursor`, `firstparty.hermes`, `firstparty.codex`, `firstparty.omp`, `firstparty.hx`, and the opt-in shell-history snapshot adapters `firstparty.bash-history` and `firstparty.zsh-history`. The `firstparty.hx` adapter reads `hx export --format jsonl --all` shell-history exports and remains in the public tool surface as History_eXtended.
- README rewritten for the public repository with runtime contract, quickstart, CLI overview, MCP surfaces, adapter list, config safety, screening presets, examples layout, and documentation links.
- CI runs tests, conformance suites, and a fresh source distribution build.

### Fixed

- Lint defects, including a missing `Sequence` import in retrieval vector code.
- Documentation statements about screening fingerprint coverage, stale scope wording, and example configuration path resolution.
- Deployment validation evidence content-safety and benchmark edge cases.

## [1.1.0]

First consolidated runtime distribution of Unified Context: strict configuration and identity contracts, SQLite and Postgres storage backends, lexical and hybrid retrieval, chunking, presentation, legacy and structured MCP tools, telemetry, archive and restore operations, and evaluation tooling.
