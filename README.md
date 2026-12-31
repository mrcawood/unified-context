# Unified Context

[![ci](https://github.com/mrcawood/unified-context/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/mrcawood/unified-context/actions/workflows/ci.yml)
[![quality](https://github.com/mrcawood/unified-context/actions/workflows/quality.yml/badge.svg?branch=main)](https://github.com/mrcawood/unified-context/actions/workflows/quality.yml)

Unified Context is a portable, backend-neutral context retrieval runtime: it
reads operator-approved source material without modifying it, normalizes it
into documents and conversation turns, screens it, stores it in
generation-scoped indexes, and serves search and document retrieval through a
CLI and MCP surfaces. The project is released under the MIT License.

## What it is

- The `unified-context-core` installable runtime distribution, import package
  `unified_context_core`, and console command `unified-context-core`.
- First-party source adapters in the same distribution
  (`src/unified_context_adapters`), an explicit closed registry, and shared
  screening, normalization, and tombstone contracts.
- SQLite (`builtin:sqlite`) and Postgres/pgvector (`builtin:postgres`)
  storage backends behind one storage/retrieval contract.
- Lexical and hybrid retrieval, deterministic chunking, presentation, MCP
  tools, content-free telemetry, operations tooling, and an evaluation
  harness, with synthetic conformance fixtures, schemas, and examples in one
  repository.

## What it is not

- Not a hosted service, managed database, or general-purpose vector
  database. It runs where you operate it, with SQLite or Postgres you
  provide; the optional vector leg degrades visibly to lexical retrieval.
- Not a source-of-truth store. Source collection is read-only and never
  rewrites your knowledge base, repositories, workstream notes, or exports.
- Not a plugin loader. Builtin connectors and first-party adapters come from
  explicit closed registries, with no entry-point or module auto-discovery.

## Runtime contract

| Component | Value |
| --- | --- |
| Distribution | `unified-context-core` `1.2.0` |
| Import package | `unified_context_core` |
| Python | `>=3.14,<3.15` (Linux/POSIX) |
| Console command | `unified-context-core = unified_context_core.cli:main` |
| Config/policy schema | `1.0.0` |
| Document/turn schema | `1.0.0` |
| Snapshot envelope | `2.0.0` |
| Storage schema | `3.1.0` |
| Backend contract | `storage-retrieval-v1` |
| Identity map | `1.0.0` |
| MCP contract | `1.0.0` |

JSON Schemas for config, policy, policy packs, document, turn, source state,
index metadata, connector descriptor, restore receipt, error envelope, and
identity map live in `src/unified_context_core/contracts/` and are mirrored
under `contracts/`.

## Quickstart

Run from a clean clone with Python 3.14 available:

```bash
python3.14 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e '.[test,quality]'
python scripts/setup_fixtures.py
```

Install the optional Postgres driver with `python -m pip install -e '.[postgres]'`
when you need `builtin:postgres`.

The example config uses the builtin `generic-v1` policy and the synthetic
conformance fixtures:

```bash
mkdir -p config
cp examples/config.example.json config/context.json
```

The example source roots are written relative to the `examples/` directory.
When the config lives under `config/`, set the three `sources[].root` values
to `../conformance/fixtures/kb`, `../conformance/fixtures/git`, and
`../conformance/fixtures/workstreams`; all relative paths resolve against the
config file directory (both `examples/` and `config/` are one level below the
repository root, so the same values work in either location).

Validate the config and the example golden set:

```bash
python -m unified_context_core.cli validate-config \
  --config config/context.json --json
python -m unified_context_core.cli golden validate \
  --golden examples/validation/golden.example.json --json
```

Run the committed test suite and conformance examples:

```bash
python -m pytest -q --junitxml=build/pytest-junit.xml
python -m unified_context_core.cli conformance run \
  --profile synthetic-v1 --suite retrieval \
  --fixtures conformance/fixtures \
  --test-results build/pytest-junit.xml \
  --json-report build/retrieval-report.json
python -m unified_context_core.cli conformance run \
  --profile synthetic-v1 --suite backend --backend sqlite \
  --fixtures conformance/fixtures \
  --json-report build/backend-report.json
```

The Postgres backend suite also runs offline against a behavioral test double:
`--backend postgres` with `--json-report build/postgres-backend-report.json`.

`python -m unified_context_core.cli` is equivalent to the
`unified-context-core` console command.

## CLI overview

| Command | Subcommands | Purpose |
| --- | --- | --- |
| `validate-config` | | Validate a JSON config and emit effective values or a sanitized error envelope. |
| `conformance` | `run` | Run retrieval or backend conformance suites with optional JUnit and JSON reports. |
| `compatibility` | `diff` | Classify differences between frozen baseline and candidate captures. |
| `index` | `plan`, `build`, `validate`, `migrate`, `prune`, `activate`, `rollback` | Content-safe planning, private generation builds, validation, legacy migration, restore-gated pruning, activation, and rollback. |
| `search` | | Read-only search with `--limit` and `--verbosity` (0 to 5, default 2). |
| `health` | | Read-only active index health and freshness report. |
| `serve` | | Serve the MCP surface over the validated stdio or loopback transport. |
| `sessions` | `delete`, `purge`, `re-export` | Silo-isolated session tombstoning, retention purge, and legacy snapshot re-export. |
| `golden` | `validate`, `run`, `score`, `compare`, `dual-run-status` | Golden set validation, wall-clock harness, scoring, parity comparison, and dual-run ledger summary. |
| `ops` | `index-cycle`, `metrics-export`, `metrics-record`, `restore-receipt`, `restore-drill`, `reduction-dry-run`, `reduction-review-record`, `dump`, `stage-dump`, `tag-snapshot`, `webhook`, `raw-chatgpt`, `archive`, `session-enablement`, `backup-adapter`, `erasure-waiver` | Operations, policy, backup/restore, archive projection, raw ingest, and enablement tooling. |
| `telemetry` | `status`, `summary`, `rollup`, `prune`, `epoch`, `import-legacy`, `soak-status`, `export-prometheus` | Content-free telemetry store queries, retention, soak epochs, and Prometheus export. |

`--backend-registry` is an explicit `module:factory` import and defaults to
`builtin:sqlite`, which registers the `sqlite` backend; `builtin:postgres`
registers `sqlite` and `postgres`. Resolving a backend during config
validation never calls its factory and never opens a database.

## MCP surfaces

The core exposes nine tools in two groups.

Legacy tools:

- `search_context`: bounded search returning a presentation-aware text dossier.
- `kb_get_page`: fetch a full knowledge-base document by path.
- `workstream_get`: fetch a workstream note by name.
- `session_get`: fetch a session or turn, gated on `sessions.enabled`.

Structured tools:

- `context_capabilities_v1`: contract and capability discovery.
- `context_health_v1`: index health, freshness, and build metadata.
- `context_search_v1`: bounded structured hits with excerpts and presentation metadata.
- `context_get_document_v1`: fetch a full document by stable URI.
- `context_get_session_v1`: fetch session turns, gated on `sessions.enabled`.

The MCP adapter package `unified_context_core.adapter` wraps the same nine
core tools. It enforces loopback-only bind (`127.0.0.1` or `::1`), per-client
bearer tokens from a mode `0600` token file with constant-time digest
comparison and expiry checks, bounded request size and timeout, and a
content-free JSONL audit log. Adapter config is strict JSON with
`schema_version`, `core_config`, `backend_registry`, `transport`, `auth`,
`limits`, and `audit` sections; see `examples/mcp_adapter/` and
`docs/MCP-ADAPTER.md`.

## First-party adapters

First-party adapters live in `src/unified_context_adapters` and register
explicitly through a closed table. Kind-based auto-resolution remains limited
to `builtin.*` IDs, so a first-party adapter is selected with
`connector: "firstparty.<name>"` in config. All adapters are read-only,
contained, bounded, fail closed on malformed input, apply shared screening
and tombstones, and ship synthetic fixtures.

- `firstparty.kb` (`kind: kb`): reference adapter delegating to builtin Markdown KB behavior.
- `firstparty.cursor` (`kind: session`): Cursor agent transcripts under `<project>/agent-transcripts/<session-id>/<session-id>.jsonl`; optional subagent traces, never compaction artifacts.
- `firstparty.hermes` (`kind: session`): Hermes JSONL session exports for user and assistant turns.
- `firstparty.codex` (`kind: session`): Codex rollout JSONL files under `<root>/sessions` for supported CLI versions.
- `firstparty.omp` (`kind: session`): omp session JSONL files under `<root>/agent/sessions/<project>/` for session format version 3.
- `firstparty.hx` (`kind: session`): hx shell-history JSONL exports read from `hx export --format jsonl --all` (`schema_version` `1.0.0`), one screened turn per event with content-safe outcome summary.
- `firstparty.bash-history` (`kind: session`): opt-in bash history snapshot adapter reading top-level `*.bash_history` files from a snapshot root.
- `firstparty.zsh-history` (`kind: session`): opt-in zsh history snapshot adapter reading top-level `*.zsh_history` files from a snapshot root.

The bash and zsh history adapters are opt in: they run only when explicitly
listed in `sources` with a matching connector, read snapshot directories
rather than live host history, use opaque filename-hash session IDs, and
invent no exit status, duration, working directory, or host. See
`docs/ADAPTER-AUTHORING.md` and `examples/adapter_skeleton/`.

## Config safety

- Paths resolve relative to the config file, not the caller working directory.
- Explicit source roots must exist, be directories, and resolve strictly.
- Index, snapshot, and restore-receipt output paths must be outside source roots.
- `policy_scopes` is non-empty, `default_policy_ref` must resolve exactly, and
  source and reduction references resolve only when explicitly present.
- The transport cross-field matrix is enforced before any socket exists:
  stdio rejects a bind, loopback accepts only `127.0.0.1` or `::1`,
  non-loopback requires a named consumer, explicit bind, authn reference, and
  client scopes, and wildcard bind also requires `allow_wildcard_bind=true`.
- Revision pins are full 40-character lowercase hex Git commits and apply
  only to Git-backed kinds or `kind: git`.
- Config, policy, and restore-receipt inputs are regular non-symlink files
  with bounded size and POSIX ownership and mode checks.
- Config error envelopes are content-safe and never echo secrets or source text.

## Screening presets

Screening runs before relevance reduction and before chunking or embedding.
Every connector-normalized source family and first-party adapter uses the
shared screening engine documented in `docs/SCREENING.md`.

- `balanced` (default): exact detected spans become typed placeholders, with
  an independent residual scan and fail-closed known-secret handling.
- `strict`: records or conversations matching a restricted rule are excluded
  cleanly and counted.
- `permissive`: skips screening redaction and shape scanning only with an
  explicit per-source `screening_permissive_acknowledged: true` opt-in; known
  secrets, config validation, provenance, tombstone boundaries, and index
  integrity still fail closed.

## Retrieval, chunking, and presentation

- Lexical retrieval is the default route. Hybrid retrieval combines lexical
  and optional vector legs with reciprocal rank fusion and per-document
  dedupe.
- The optional vector leg uses `OllamaEmbedder` and `PgVectorProvider` and
  degrades visibly to `LEXICAL_ONLY` with a warning and degraded freshness
  when unavailable.
- Documents are chunked deterministically by `chunker-v1`: markdown heading
  and fenced-code splitting, bounded token windows with overlap, and metadata
  prefixes. Index metadata records the chunker version and tokenizer id.
- Search surfaces accept `verbosity` from 0 to 5 (default 2). Effective result
  count is the minimum of the caller limit and the verbosity maximum hits.
  Strong hits receive fuller excerpts, moderate hits shorter excerpts, and
  weak hits metadata only at lower verbosity levels.
- Index generations are built privately and activated explicitly. The
  previous generation is retained for rollback.

## Examples layout

All examples are portable and synthetic, with no credentials, real data, or
host-specific paths. See `examples/README.md` for details.

| Path | Contents |
| --- | --- |
| `examples/config.example.json` | Minimal SQLite config with the builtin `generic-v1` policy and conformance fixtures. |
| `examples/config.full.example.json` | Config with a data policy pack, restore-receipt selection, and one Markdown KB source. |
| `examples/policy/` | Example policy pack (`example-v1.json`) and policy descriptor. |
| `examples/reduction/` | ChatGPT and Gmail reduction rule packs, synthetic review artifact, and enablement fragment. |
| `examples/raw_chatgpt/` | Runbook and templates for reduced raw ChatGPT ingest. |
| `examples/archive/` | Synthetic archive citation decision record. |
| `examples/session/` | Session enablement settings and enable/rollback config fragments. |
| `examples/mcp_adapter/` | Loopback adapter config, token template, client snippets, and service unit template. |
| `examples/adapter_skeleton/` | Installable synthetic adapter wiring example (`example_context_adapter`). |
| `examples/validation/` | Golden example with 50 comparable and 10 new-capability queries, plus benchmark query examples. |

## Documentation

- [Architecture](docs/ARCHITECTURE.md): components, data flow, adapters, storage, retrieval, MCP, and trust boundaries.
- [Adapter authoring](docs/ADAPTER-AUTHORING.md): adapter lifecycle, formats, descriptor rules, screening, fixtures, and packaging.
- [MCP adapter](docs/MCP-ADAPTER.md): adapter authentication, audit, tool surface, and apply/rollback procedures.
- [Screening](docs/SCREENING.md): shared sensitivity engine, presets, categories, and guardrails.
- [Operations](docs/OPERATIONS.md): index cycles, webhook, metrics, backup and restore drills, raw ingest, and policy tooling.
- [Telemetry](docs/TELEMETRY.md): content-free event log, fingerprints, retention, rollups, and Prometheus export.
- [Caching](docs/CACHING.md): query-embedding and candidate-pool cache keys, limits, invalidation, and counters.
- [Security](docs/SECURITY.md): transport, authentication, authorization, audit, storage controls, and sanitizer scanning.
- [Compatibility](docs/COMPATIBILITY.md): distribution, runtime, schema, and contract compatibility matrix.
- [Deployment](docs/DEPLOYMENT.md): clean checkout to running retrieval, MCP client wiring, and rollback.
- [Deployment validation](docs/DEPLOYMENT-VALIDATION.md): accuracy, performance, security canaries, and restore checks.
- [Offline install](docs/INSTALL_OFFLINE.md): offline wheelhouse install and clean-environment smoke test.
- [Golden harness runbook](docs/GOLDEN-HARNESS-RUNBOOK.md): golden sets, harness runs, thresholds, and rollback.
- [Retrieval efficiency acceptance](docs/RETRIEVAL-EFFICIENCY-ACCEPTANCE.md): measurement method and acceptance criteria.
- [Raw ChatGPT ingest](docs/RAW-CHATGPT-INGEST.md): reduced raw export preflight, review, ingest, and citation verification.
- [Agent bootstrap prompt](docs/AGENT-BOOTSTRAP-PROMPT.md): copy-paste prompt for an agent new to this repository.
- [Roadmap](docs/ROADMAP.md): project direction, open decisions, and status notes.

## Testing

Run the committed suite under `tests/`:

```bash
python scripts/setup_fixtures.py
PYTHONDONTWRITEBYTECODE=1 python -m pytest -q --junitxml=build/pytest-junit.xml
python -m unified_context_core.cli conformance run \
  --profile synthetic-v1 --suite retrieval \
  --fixtures conformance/fixtures \
  --test-results build/pytest-junit.xml \
  --json-report build/retrieval-report.json
```

Quality checks:

```bash
ruff check .
python -m compileall -q src scripts
python scripts/scan_sanitized.py --source-tree .
python -m unified_context_core.cli golden validate \
  --golden examples/validation/golden.example.json --json
git diff --check
```

The `ci` workflow runs the committed tests, adapter contract tests, retrieval
and backend conformance, and a fresh source distribution build with the
standalone extracted suite. The `quality` workflow runs ruff, compileall, and
the sanitized-source scan. Pre-commit runs ruff and compileall on changed
Python files plus the sanitized-source scan.

## Contributing and security

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup, validation
commands, pull request expectations, and adapter and data rules. Report
vulnerabilities as described in [SECURITY.md](SECURITY.md) and
[docs/SECURITY.md](docs/SECURITY.md). Do not commit real transcripts, personal
data, secrets, or host-specific paths; use synthetic fixtures only.

## License

MIT. See [LICENSE](LICENSE).
