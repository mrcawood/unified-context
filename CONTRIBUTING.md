# Contributing to Unified Context

Thank you for considering a contribution. This repository contains the `unified-context-core` runtime distribution, first-party source adapters, shared screening policy, evaluation and validation tooling, examples, and documentation.

Read `README.md`, `docs/ARCHITECTURE.md`, and the relevant guide in `docs/` before changing behavior. For adapter work, read `docs/ADAPTER-AUTHORING.md`.

## Development setup

Use Python `>=3.14,<3.15` in a virtual environment.

```bash
python3.14 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[test,quality]"
pre-commit install
```

`python scripts/setup_fixtures.py` extracts the synthetic Git fixtures needed by the full suite. Install the optional Postgres driver with `python -m pip install -e ".[postgres]"` when working on the Postgres backend.

## Workflow

- Create a focused feature branch for your change.
- Keep changes within the agreed scope. Do not include generated build output, caches, bytecode, personal data, secrets, private paths, or unrelated edits.
- Write commits with concrete, lowercase summaries. Describe destructive or irreversible operations with rollback notes.
- Open a pull request and complete the pull request template. Do not force-push or bypass checks.
- Update relevant documentation when behavior, configuration, contracts, or workflows change. Add an entry under `## [Unreleased]` or the next version heading in `CHANGELOG.md` for notable changes.
- Update `docs/ROADMAP.md` status notes when an item lands or when an open decision changes.

## Validation

Run the checks proportionate to the change before opening a pull request. The full local sequence is:

```bash
ruff check .
python -m compileall -q src scripts
python scripts/scan_sanitized.py --source-tree .
python scripts/setup_fixtures.py
python -m pytest -q
python -m unified_context_core.cli golden validate \
  --golden examples/validation/golden.example.json --json
git diff --check
```

CI runs the committed test suite, adapter contract tests, retrieval and backend conformance, the fresh source distribution standalone suite, ruff, compileall, and the sanitized-source scanner. Pre-commit runs ruff on changed Python files, compileall on changed Python files, and the sanitized-source scan.

## Adapter contributions

Adapters are explicit, closed-registry components under `src/unified_context_adapters`. A new or changed adapter must follow `docs/ADAPTER-AUTHORING.md`, including:

- an explicit `firstparty.<name>` descriptor with `network_access=false` and `mutates_sources=false`;
- read-only contained reads, bounded sizes and counts, cancellation checks, and fixed content-free errors;
- shared screening, schema validation, provenance, deterministic identity, and tombstone handling;
- synthetic fixtures and contract, security, containment, malformed-input, screening, tombstone, and CLI/config build tests;
- documentation of supported layout, options, version support, exclusions, and unsupported inputs.

Implement adapters through the documented contract and register them explicitly in the closed registry table. Do not add speculative parsers or registrations before the source artifact shape and version support are decided and documented.

## Data and security

Use synthetic fixtures only. Never copy a real transcript, export, personal identifier, secret, hostname, private registry reference, or absolute host path into tests, fixtures, docs, issues, or pull requests. Keep source data and credentials out of the repository and out of reports. Test with synthetic data, do not print environment secrets or file contents in diagnostics, and run `python scripts/scan_sanitized.py --source-tree .` before committing. See `SECURITY.md` and `docs/SECURITY.md` for reporting and security design details.

## License

Unified Context is released under the MIT License. Contributions are accepted under the same license unless stated otherwise. See `LICENSE` for the full text.

## Review expectations

Reviewers look for correct scope, fail-closed error handling, content-safe diagnostics, test coverage, documentation accuracy, and a clean diff. Respond to findings with focused fixes and rerun the relevant checks. Keep review discussions concrete and free of real user data.
