# Unified Context

[![ci](https://github.com/mrcawood/unified-context/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/mrcawood/unified-context/actions/workflows/ci.yml)
[![quality](https://github.com/mrcawood/unified-context/actions/workflows/quality.yml/badge.svg?branch=main)](https://github.com/mrcawood/unified-context/actions/workflows/quality.yml)

Local, read-only search for your notes, documents, and exported conversations.

Unified Context lets you point at folders and repositories you own, build a
searchable index, and query it from the command line or from an AI agent through
MCP (Model Context Protocol). It never changes your source files, and each index
build is kept as its own version, so you can validate it, switch to it, or roll
back.

![Unified Context flow: read-only sources screened and redacted into a validated versioned index with rollback, queried via CLI or MCP with source links](docs/assets/unified-context-flow-light.svg#gh-light-mode-only)
![Unified Context flow: read-only sources screened and redacted into a validated versioned index with rollback, queried via CLI or MCP with source links](docs/assets/unified-context-flow-dark.svg#gh-dark-mode-only)

## What you can do

- Search your Markdown notes and docs without copying them into another app.
- Search Markdown and text files in local Git repositories.
- Search exported conversations from tools such as Cursor, Codex, Hermes, and
  omp, plus hx shell-history exports and bash/zsh history snapshots.
- Let an AI agent query the same index through MCP using a small, bounded set
  of tools.
- Rebuild and switch index versions without touching the originals.

## How it works

1. Point Unified Context at a source folder or repository.
2. It reads each source through a built-in connector or included first-party
   adapter (a reader for a specific file or export format), turns the files
   into documents or conversation turns, and applies screening rules that
   redact or exclude sensitive text.
3. It writes a versioned index that you validate and activate explicitly.
4. You search the index from the `unified-context-core` command line or serve
   it to an MCP client.

Under the hood, the project supplies the runtime package, storage backends,
retrieval, schemas, conformance fixtures, and examples described below.

## What's in the box

- The `unified-context-core` command line tool and Python package
  (`unified_context_core`).
- Built-in connectors for Markdown knowledge bases, Git repositories,
  workstream notes, and conversation archives.
- First-party adapters that read exported agent sessions and shell history,
  selected explicitly in a `sources` entry. See
  [First-party adapters](#first-party-adapters) and
  [Examples layout](#examples-layout) for the concrete formats and example
  configs.
- SQLite by default, with optional Postgres/pgvector storage behind the same
  interface.
- Lexical search by default, with optional hybrid vector search when a vector
  backend is configured.
- Synthetic fixtures, JSON Schemas, example configs, and conformance tests so
  you can try the core indexing, search, and conformance flow without real
  data. Optional backends, restore receipts, and authenticated transports need
  their own setup.

## What it is not

- Not a hosted service, managed database, or general-purpose vector
  database. It runs where you operate it, with SQLite or Postgres you
  provide; the optional vector leg degrades visibly to lexical retrieval.
- Not a source-of-truth store. Source collection is read-only and never
  rewrites your knowledge base, repositories, workstream notes, or exports.
- Not a plugin marketplace or auto-discovery system. Available connectors and
  first-party adapters are included and selected explicitly in your config.

## Who it is for

- People and small teams who want local, read-only search across their own
  Markdown knowledge bases, Git repositories, workstream notes (structured
  project notes), and exported agent sessions.
- Anyone who wants a repeatable, versioned retrieval setup with explicit
  schemas, validation, and a local CLI and MCP server rather than a hosted
  service.
- Projects that need to switch storage (SQLite or Postgres/pgvector) or add a
  first-party adapter without changing the query surface.

When not to use it: it is not a managed search service or a general-purpose
vector store, and it should not be pointed at data you are not authorized to
read. For one small folder of plain text with no schemas, screening, or
generation rollback needs, `rg` or a static-site search index is simpler.

## Quickstart

Run from a clean clone with Python 3.14 available:

```bash
python3.14 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e '.[test,quality]'
python scripts/setup_fixtures.py
```

`scripts/setup_fixtures.py` generates two ignored synthetic Git fixture
repositories under `conformance/fixtures/git/` and the synthetic raw-export zip
at `conformance/fixtures/raw_chatgpt/export.zip`, then prints
`Synthetic fixtures generated successfully.`. Nothing generated by the script
is tracked.

Install the optional Postgres driver with
`python -m pip install -e '.[postgres]'` when you need `builtin:postgres`.

Build a temporary demo directory outside the repository so the clone stays
clean, then copy the synthetic fixtures and example config into it. The example
config's three `sources[].root` values (`../conformance/fixtures/kb`,
`../conformance/fixtures/git`, and `../conformance/fixtures/workstreams`)
resolve relative to the config file directory; under `$DEMO/config/` they point
at the copied `$DEMO/conformance/` fixtures without edits. Leave them in place
for the synthetic corpus and change them only for real source directories:

```bash
DEMO="$(mktemp -d)"
mkdir -p "$DEMO/config" "$DEMO/state/generations" "$DEMO/examples"
cp -r conformance "$DEMO/conformance"
cp -r examples/validation "$DEMO/examples/validation"
cp examples/config.example.json "$DEMO/config/context.json"
cd "$DEMO"
```

The example sets `index.path` to
`../state/generations/active/context_index.db`, which is beneath the
`--work-dir state/generations` passed to the index commands below.

Validate the config, validate the example golden set, then build, validate,
activate, and query a real synthetic index:

```bash
python -m unified_context_core.cli validate-config \
  --config config/context.json --json
python -m unified_context_core.cli golden validate \
  --golden examples/validation/golden.example.json --json

python -m unified_context_core.cli index plan \
  --config config/context.json --json
python -m unified_context_core.cli index build \
  --config config/context.json --work-dir state/generations --json
```

Expected highlights: `validate-config` returns `"ok": true` with resolved
policy and source roots, `golden validate` returns `"status": "VALID"`, and
`index build` prints a JSON report with a `build_id` (a UTC timestamp and short
hex suffix prefixed with `build-`), `"document_count": 5`, and
`"activated": false`. Set `BUILD_ID` to the value from your build output:

```bash
export BUILD_ID=<build_id from index build output>
python -m unified_context_core.cli index validate \
  --config config/context.json --work-dir state/generations \
  --build-id "$BUILD_ID" --json
python -m unified_context_core.cli index activate \
  --config config/context.json --work-dir state/generations \
  --build-id "$BUILD_ID" --json
python -m unified_context_core.cli search \
  --config config/context.json --query "portable lexical contract" \
  --limit 2 --verbosity 2 --json
python -m unified_context_core.cli health \
  --config config/context.json --json
```

Expected highlights: validation reports `"status": "PASS"` and
`"valid": true`; activation reports `"status": "ACTIVATED"` and a symlink at
`state/generations/active/context_index.db`; search returns `"ok": true` with a
presented dossier and matching hits from the synthetic KB; health reports
`index.available: true`, `document_count: 5`, and the activated `build_id`.

To serve the MCP surface over stdio for a client, run
`python -m unified_context_core.cli serve --config config/context.json`
(use `--json` to emit a content-safe `READY` line first). The process blocks
reading MCP messages from stdin.

Return to the repository root before running the test and conformance commands.
`$DEMO` can be deleted when finished; nothing in it is tracked.

```bash
cd -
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

`python -m unified_context_core.cli` is equivalent to the
`unified-context-core` console command.

## Key concepts

- **Silo**: An isolation boundary for identities, indexes, and session data.
  Every config sets one `silo` id; document, turn, and session URIs include it
  (`ucdoc:v1:<silo>:...`), and session access names authorized silos explicitly.
- **Source, connector, adapter**: Each `sources[]` entry declares a source
  instance (`id`, `kind`, `root`, `connector`). `kind` selects normalized
  identity and behavior (for example `kb`, `git`, `workstream`, `session`);
  `connector` selects the implementation. Omitting `connector` or setting
  `connector: "builtin"` resolves a built-in connector by kind; explicit
  built-in IDs are `builtin.markdown-kb`, `builtin.git`, `builtin.workstream`,
  and `builtin.conversation-archive`. First-party adapters use
  `firstparty.<name>` IDs. There is no plugin autodiscovery.
- **MCP**: Model Context Protocol, the JSON-RPC tool surface served over stdio
  or an authenticated loopback streamable HTTP adapter. Clients configure the
  core as an MCP server; it exposes four legacy and five structured tools.
- **Screening, reduction, policy pack, `policy_scopes`**: Screening runs on
  every normalized record and redacts or excludes sensitive spans using a
  per-source preset. Relevance reduction is a separate optional phase driven by
  data-driven rule packs. A policy pack is a validated JSON file (or the
  builtin `generic-v1`) that supplies authority and redaction rules;
  `policy_scopes` maps named scope keys to policy configurations and
  `default_policy_ref` selects the default scope.
- **Generation and tombstone**: An index build writes a private generation
  identified by `build_id`; it is validated and activated explicitly, while the
  previous generation is retained for rollback. A tombstone durably marks a
  session as deleted so later builds filter it from managed stores.
- **Golden set, golden harness, dual-run ledger**: A golden set is a validated
  query file split into comparable and new-capability queries. The golden
  harness runs it against a configured index and records scored reports. The
  dual-run ledger appends baseline and candidate runs used for parity
  comparison and soak checks.
- **Soak epoch**: A named interval in the content-free telemetry store used to
  judge steady-state and soak eligibility from recorded events.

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
| `ops` | Leaves: `index-cycle`, `metrics-export`, `metrics-record`, `restore-drill`, `dump`, `stage-dump`, `tag-snapshot`, `webhook`, `reduction-dry-run`, `reduction-review-record`; nested groups: `restore-receipt {produce,validate,renew}`, `raw-chatgpt {preflight,plan,review-record,ingest,verify-citations}`, `archive {preflight,build,rollback,drop,canary}`, `session-enablement {gates,approve,apply,rollback}`, `backup-adapter {probe}`, `erasure-waiver {record}` | Operations, policy, backup/restore, archive projection, raw ingest, and enablement tooling. Nested groups require one of the listed subcommands. |
| `telemetry` | `status`, `summary`, `rollup`, `prune`, `import-legacy` (alias `backfill-legacy`), `soak-status`, `export-prometheus`, and nested group `epoch {start,close,list,import-legacy}` | Content-free telemetry store queries, retention, soak epochs, and Prometheus export. `epoch` requires one of the listed subcommands. |

`--backend-registry` is an explicit `module:factory` import and defaults to
`builtin:sqlite`. Both `builtin:sqlite` and `builtin:postgres` resolve to the
builtin registry, which provides the `sqlite` and `postgres` backends; `sqlite`
is the default `index.backend`. Resolving a backend during config validation
never calls its factory and never opens a database.

Some commands overlap in wording but operate at different layers:

- `validate-config` validates a config file; `golden validate` validates a
  golden set file.
- `index build`, `index validate`, and `index activate` are the explicit
  single-step workflow; `ops index-cycle` combines build and safe activation
  for scheduled runs.
- `sessions re-export` writes new v2 envelopes for legacy session snapshots;
  `ops archive preflight|build` projects conversation-archive sources into the
  index.
- `ops dump` dumps the dedicated database; `ops stage-dump` stages a dump and
  tags the restic backup; `ops tag-snapshot` only adds or removes snapshot tags.
- `golden compare` scores parity between golden reports; `golden dual-run-status`
  summarizes the dual-run ledger; `compatibility diff` compares frozen contract
  captures.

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

Adapters are small read-only readers for a specific file or export format.
They are included in the package and selected explicitly with
`connector: "firstparty.<name>"` in a `sources` entry; nothing is downloaded
or auto-discovered. Built-in `builtin.*` connectors cover Markdown knowledge
bases, Git repositories, workstream notes, and conversation archives.

| Adapter | Source kind | What it reads |
| --- | --- | --- |
| `firstparty.kb` | `kb` | Markdown notes through the reference KB adapter. |
| `firstparty.cursor` | `session` | Cursor agent transcripts under `<root>/<project>/agent-transcripts/<session-id>/<session-id>.jsonl`; optional subagent traces, never compaction artifacts. |
| `firstparty.hermes` | `session` | Top-level `<root>/*.jsonl` files from `hermes sessions export --format jsonl`, with user and assistant turns. |
| `firstparty.codex` | `session` | Codex rollout JSONL files under `<root>/sessions/<YYYY>/<MM>/<DD>/rollout-*.jsonl` for supported CLI versions. |
| `firstparty.omp` | `session` | omp session JSONL files under `<root>/agent/sessions/<project>/<session>.jsonl` for session format version 3. |
| `firstparty.hx` | `session` | Top-level `<root>/*.jsonl` files from `hx export --format jsonl --all` (`schema_version` `1.0.0`), one screened turn per event with a content-safe outcome summary. |
| `firstparty.bash-history` | `session` | Opt-in bash history snapshots from top-level `<root>/*.bash_history` files. |
| `firstparty.zsh-history` | `session` | Opt-in zsh history snapshots from top-level `<root>/*.zsh_history` files. |

All adapters are read-only, contained, bounded, fail closed on malformed input,
apply shared screening and tombstones, and ship synthetic fixtures. The bash
and zsh history adapters are opt in: they run only when explicitly listed in
`sources` with a matching connector, read snapshot directories rather than live
host history, use opaque filename-hash session IDs, and invent no exit status,
duration, working directory, or host.

For example, add a Cursor source to the `sources` array in your config. Paths
resolve relative to the config file:

```json
{
  "id": "cursor-main",
  "kind": "session",
  "connector": "firstparty.cursor",
  "root": "../exports/cursor-projects",
  "options": {
    "include_subagents": false,
    "screening_preset": "balanced"
  }
}
```

Concrete starting points:

- `examples/config.example.json`: smallest working config, using the built-in
  Markdown KB, Git, and workstream connectors over the synthetic fixtures.
- `examples/config.full.example.json`: fuller config with a policy pack and
  restore-receipt selection.
- `examples/adapter_skeleton/`: starting point for writing your own adapter.
- `examples/mcp_adapter/`: loopback MCP client configuration and snippets.
- The full [Examples layout](#examples-layout) table lists the policy,
  reduction, raw ChatGPT, archive, session, and validation examples.

See `docs/ADAPTER-AUTHORING.md` for the adapter lifecycle, options, descriptor
rules, and additional configuration examples.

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

## Status and support

- Maturity: `1.2.0` is a source-distributed, single-node runtime for
  Linux/POSIX with Python `>=3.14,<3.15`; there is no hosted service or
  managed SLA.
- Scale and limits: bounded defaults cover 100,000 documents per source,
  10 MiB per file, 4,096-character queries, and 10-second tool timeouts. SQLite
  is the default single-file backend; Postgres/pgvector is available behind the
  same contract. Hybrid vector retrieval degrades visibly to lexical when the
  embedder or provider is unavailable.
- Support: use GitHub Issues at
  <https://github.com/mrcawood/unified-context/issues> for bugs and usage
  questions, and follow [SECURITY.md](SECURITY.md) for vulnerability reports.
  The [roadmap](docs/ROADMAP.md) and [changelog](CHANGELOG.md) track planned
  and shipped changes.

## License

MIT. See [LICENSE](LICENSE).
