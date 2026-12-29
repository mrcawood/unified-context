# Unified Context project roadmap

Status: living roadmap. Implementation follows approved work packages; open decisions stay listed at the end.

## Purpose

Unified Context is a portable retrieval and context system. This roadmap turns the current implementation into a shareable project with first-party source adapters, consistent security screening across inputs, repeatable accuracy and performance validation, and a professional repository surface.

The current repository is already the project repository. The word "core" describes an installable package inside it, not a separate project.

## Goals

- Import external context from multiple source families through documented adapters.
- Apply one security screening model across every imported source type.
- Separate sensitivity handling from relevance reduction so each can be configured without changing the other.
- Provide strict, balanced, and permissive screening presets, with balanced as the default.
- Support first-party adapters for knowledge base, Cursor, Hermes, Codex, omp, Claude, and dsh inputs (priority order for homelab deployment: Hermes, Cursor, Codex, omp; Claude and dsh are completeness work).
- Provide documentation and tests that let a new source adapter be added without changing the core retrieval engine.
- Include an accuracy and performance validation kit that runs on a new deployment with synthetic or operator-approved private data.
- Add CI, lint, type checks, packaging checks, and repository documentation expected of a shareable project.

## Current state

| Area | Existing implementation | Gap |
|---|---|---|
| Repository | `mrcawood/unified-context` on GitHub | Repository description is populated and README presents Unified Context; distribution rename and license decisions remain open |
| Distribution | `unified-context-core` 1.1.0, package `unified_context_core`, console entry `unified-context-core` | Product naming and package boundary are clearer in documentation; distribution rename still needs an ADR |
| Core runtime | Config and identity contracts, SQLite and Postgres backends, hybrid retrieval, chunking, presentation, MCP adapter, telemetry, archive and restore operations | Mostly feature-complete for the current deployment; still contains deployment-shaped assumptions and example assets |
| Connectors | `builtin.markdown-kb`, `builtin.git`, `builtin.workstream`, `builtin.conversation-archive`, plus first-party `firstparty.kb`, `firstparty.cursor`, `firstparty.hermes`, `firstparty.codex`, `firstparty.omp`, `firstparty.hx`, and opt-in `firstparty.bash-history` and `firstparty.zsh-history` | First-party adapters for Claude and dsh are planned completeness work (UC-R3e and UC-R3f); adapter authoring is documented |
| Security screening | Shared screening engine in `src/unified_context_core/screening.py` with strict, balanced, and acknowledged permissive presets; policy-pack redaction rules and independent residual scan | Contact and personal-data detector categories and policy-fingerprint integration for screening settings remain open; preset and acknowledgement are currently in source checkpoint fingerprints |
| Relevance reduction | Separate reduction phase with `chatgpt-default-v1` relevance rules attached to `archive-main`; `reduction.enabled` is off globally; only conversation archive implements reduction options | Other adapters reject `reduction_policy` until implemented; no shared reduction model for other source families |
| Evaluation | Golden harness, metrics, parity and tool-parity tooling, telemetry | Golden data and runbooks are deployment-specific; no general accuracy or performance kit for a new deployment |
| CI | `ci.yml` on Python 3.14 with pytest, adapter contract tests, conformance, pinned release artifact checks, and a fresh-sdist standalone suite; `quality.yml` with ruff, compileall, and sanitized-source scan | No type checking, dependency hygiene, or docs checks |
| Repository polish | `docs/SECURITY.md`, `docs/OPERATIONS.md`, contributing guide, changelog, security pointer, issue and PR templates, pre-commit hooks, substantial feature documentation | No top-level license decision; type checks and docs checks remain open |
| Deployment assets | `examples/homelab` contains configs, scripts, systemd units, and MCP client proposals for Hermes and Cursor | These are client and deployment examples, not source import adapters; generic and deployment-specific material are mixed |
| Scheduling and freshness | Incumbent has an active Forgejo webhook receiver, nightly `agent-kb-sync` timer with post-pull indexing, Gmail sync timer, and five-minute index metrics | Incumbent nightly sync currently exits at foundation consumption drift before its index step; UC has `ops/index_cycle.py` and webhook, indexer, reconcile, and metrics unit templates that are not installed on the index host |

## Status notes

Repository state beyond the gaps listed above (see the linked code and docs for detail):

- **UC-R2 (shared screening engine and presets) is implemented.** One shared detector, redactor, and independent residual scan lives in `src/unified_context_core/screening.py`, with `strict`, `balanced` (default), and acknowledged `permissive` presets, source checkpoint fingerprint coverage (the preset and acknowledgement are carried in source options; policy-pack redaction rules remain in the policy fingerprint), and documented categories and guardrails in `docs/SCREENING.md`.
- **UC-R3a (first-party adapter framework) is implemented.** `src/unified_context_adapters` provides the explicit closed registry, contract helpers, `firstparty.kb` (KB reference adapter), and `firstparty.cursor`, with synthetic fixtures, contract tests, and `docs/ADAPTER-AUTHORING.md`.
- **UC-R3b (Hermes adapter) is implemented.** `firstparty.hermes` reads top-level Hermes JSONL session export files under its configured root, excludes inactive/rewound rows and non-user/assistant roles, applies shared screening and tombstones, and uses synthetic fixtures and integration/security tests. It does not read live Hermes state.
- **UC-R3c (Codex adapter) is implemented.** `firstparty.codex` reads Codex rollout JSONL files under `<root>/sessions`, supports observed CLI versions `0.177.` through `0.179.`, projects user/assistant message text, excludes other stores, and fails closed on unsupported versions or malformed records.
- **UC-R3d (omp adapter) is implemented.** `firstparty.omp` reads omp session JSONL files under `<root>/agent/sessions/<project>/`, supports session format version 3, projects user/assistant text blocks, excludes tool/thinking payloads and other stores, and fails closed on malformed records or unsupported versions.
- **hx shell-history adapter is implemented.** `firstparty.hx` reads top-level hx JSONL export files under its configured root (`schema_version` `1.0.0`), projects each shell event to one turn with screened command prompt and content-safe exit/duration summary, excludes hostnames, working directories, and artifact blobs, applies shared screening and tombstones, and fails closed on malformed records or unsupported versions.
- **Shell-history snapshot adapters are implemented.** `firstparty.bash-history` and `firstparty.zsh-history` are opt in: they run only when explicitly listed in `sources` with a matching connector (`kind: session`), and a configured history source is active by default unless `enabled: false`. They read top-level `*.bash_history` / `*.zsh_history` snapshot files under a configured snapshot root (never live host history), emit one synthetic session per file with opaque filename-hash session IDs, command prompts, and optional UTC timestamps, apply shared screening and tombstones, and fail closed on malformed or symlinked snapshots. Bash handles `#<epoch>` timestamp lines and physical-line commands; zsh handles extended and plain records, escaped-newline multiline entries, and metafied bytes before screening.
- **Remaining harness adapters.** Claude (`firstparty.claude`) and dsh (`firstparty.dsh`) are planned completeness work as UC-R3e and UC-R3f; neither is implemented or registered yet.
- **UC-R5 progress.** `pyproject.toml` declares the initial ruff rule set (`E4`, `E7`, `E9`, `F`; `target-version = "py314"`) and a `quality` extra (`build==1.6.1`, `pre-commit==4.7.0`, `ruff==0.17.8`). `.github/workflows/quality.yml` runs `ruff check .`, `python -m compileall -q src scripts`, and `python scripts/scan_sanitized.py --source-tree .` on pushes to main and pull requests. CI includes an adapter contract job, builds and tests a fresh sdist from the current checkout while keeping the pinned historical release artifact hash check separate, and uses `actions/checkout@v7.0.1` and `actions/setup-python@v7.1.0`. `.pre-commit-config.yaml`, `CONTRIBUTING.md`, `CHANGELOG.md`, `SECURITY.md`, and GitHub issue and pull request templates are present. Type checking, dependency hygiene, docs checks, and the license decision remain open.
- **UC-R4 (deployment validation and performance kit) is implemented.** `docs/DEPLOYMENT-VALIDATION.md` documents config/policy preflight, synthetic smoke and index lifecycle, authenticated MCP smoke, golden accuracy metrics and gates, content-safe performance benchmarking, security canaries aligned with shared detectors, restore checks, and evidence review. `examples/validation` provides a portable synthetic golden set and query example; `scripts/search_smoke.py` and `scripts/benchmark_deployment.py` provide content-safe smoke and benchmark outputs; tests cover the validation paths.
- **Repository documentation.** The README presents Unified Context with CI and quality badges and an orientation section; `docs/ARCHITECTURE.md`, `docs/DEPLOYMENT.md`, `docs/DEPLOYMENT-VALIDATION.md`, and `docs/AGENT-BOOTSTRAP-PROMPT.md` are available.

## Repository and naming boundary

The names currently in use are:

- Repository: `mrcawood/unified-context`
- Python distribution: `unified-context-core`
- Python import package: `unified_context_core`
- Console command: `unified-context-core`
- Deployment examples: `examples/homelab`
- Documentation: `docs/`

The intended outcome is one repository that contains the whole Unified Context project:

- The runtime distribution and package.
- First-party source adapters.
- Shared screening and reduction policy code.
- Evaluation and performance tooling.
- Deployment runbooks and reference configurations.
- CI, release, and contributor documentation.

Before renaming a distribution or import package, the roadmap requires a compatibility design. The safe direction is to keep the repository `mrcawood/unified-context`, present the product as Unified Context, keep `unified-context-core` installable during the 1.x line, and add an ADR for the distribution and import package name transition. Any rename must preserve a console alias and an import shim for existing deployments.

## Target architecture

```text
source adapter
  -> normalized documents and turns
  -> shared sensitivity detector and screening preset
  -> optional source-specific relevance reduction
  -> chunking and embedding
  -> index storage
  -> retrieval and MCP surface
  -> content-free telemetry and validation reports
```

### Components

- `src/unified_context_core`: core contracts, identity, config, storage, retrieval, chunking, presentation, MCP adapter, telemetry, and operational validation.
- `src/unified_context_adapters` or an equivalent adapter package in the same repository: first-party adapters and adapter contract helpers. The exact package name is an open decision; the adapters stay in the same repository and release history.
- Shared screening engine: one detector and redaction implementation used by every source adapter and by the independent residual scan.
- Policy and reduction layer: named screening presets plus optional per-source relevance rules.
- Evaluation and validation package: golden-set schema, scoring, comparison, performance runs, and report validation that works without deployment-specific code.
- `docs/`: project-level architecture, adapter authoring, screening, validation, deployment, and contributor documentation.
- `examples/`: generic reference configurations and explicitly named deployment examples. Deployment-specific scripts stay clearly separated from reusable project assets.

## Screening and reduction model

The roadmap separates two decisions that are currently mixed in the ChatGPT rule pack.

### Screening presets

Screening controls what happens to sensitive material detected by the shared detector.

| Preset | Behavior | Searchable content | Default |
|---|---|---|---|
| Strict | Exclude a document, conversation, or record when a restricted detector rule matches | Not included | Optional per source or realm |
| Balanced | Redact the exact detected spans with typed placeholders, preserve the surrounding text, and include the record only if the post-redaction residual scan is clean | Included with placeholders | Yes |
| Permissive | Import the record without redaction; requires explicit opt-in, an acknowledgement, and a trusted deployment policy | Included unredacted | No |

The balanced preset is the intelligent default. It should detect and redact spans such as credentials, API keys, private key blocks, authorization headers, URL credentials, payment card formats, government identifiers, and other configured sensitive categories. Each replacement uses a typed placeholder such as `[REDACTED_PRIVATE_KEY]`, `[REDACTED_API_KEY]`, or `[REDACTED_ID]` so readers know what was removed without seeing the value.

Screening must run before relevance reduction and before chunking or embedding. A detector match that survives redaction fails closed for that record. The residual scan remains independent of the redactor so a missed replacement is not hidden by the same code that produced it.

Screening metadata is content-free. Reports may contain rule identifiers, counts, policy fingerprints, source identifiers, and record identifiers, but never raw detected values. The target design puts the detector rules and preset version in the policy fingerprint so existing indexes are invalidated when screening changes. In the current implementation, policy-pack redaction rules are hashed in the policy fingerprint and the preset and acknowledgement are carried in source options (source checkpoint fingerprint); adding screening detection settings to the policy fingerprint remains open.

Permissive mode is not a convenience setting for shared deployments. It requires an explicit source-level opt-in and acknowledgement, must never be selected by fallback, and must be recorded in the build metadata. The operator owns the privacy consequence of importing unredacted data.

### Relevance reduction

Relevance reduction is separate from sensitivity screening. The current ChatGPT pack combines relevance rules such as `short_exchange` and `stub` with restriction rules. The roadmap moves the sensitive-material patterns into the shared screening engine and leaves source-specific relevance rules in optional reduction packs.

Strict, balanced, and permissive describe how detected sensitive content is handled. They do not silently change which short or low-value conversations a source imports. A source can use balanced screening and still apply its own relevance policy, or use no relevance filtering at all. Cursor coding sessions would not automatically inherit ChatGPT relevance thresholds.

## Source adapters

First-party adapters should live in the repository and use the same normalized document and turn contracts as the built-in connectors.

### Adapter families

- Knowledge base adapter: markdown documents, workstream notes, and git-backed knowledge sources. The existing `builtin.markdown-kb`, `builtin.workstream`, and `builtin.git` connectors are the implementation reference. `firstparty.kb` delegates to that behavior.
- Cursor adapter: `firstparty.cursor` imports Cursor agent transcripts. Storage is organized as per-session JSONL under a project transcript tree with separate subagent traces and compaction artifacts. Main transcripts are imported by default; subagent traces are opt-in as separate sessions; compaction artifacts are excluded. Terminal logs, screenshots, and repository assets are excluded.
- Hermes adapter (implemented, UC-R3b): `firstparty.hermes` reads top-level Hermes JSONL session export files produced by `hermes sessions export --format jsonl`. It parses one session object per line, imports active/compacted user and assistant messages, excludes tool/system/session metadata roles, timestamps epoch seconds as UTC ISO, applies shared screening, and excludes memories, skills, cron state, gateway configuration, telemetry, credentials, and live `state.db` reads. Inactive/rewound rows are skipped.
- Codex adapter (implemented, UC-R3c): `firstparty.codex` reads read-only Codex rollout transcripts under `<root>/sessions/<YYYY>/<MM>/<DD>/*.jsonl`. It gates supported `cli_version` prefixes `0.177.` through `0.179.`, projects `response_item` message records with user/assistant roles and text blocks, ignores tool calls, reasoning, encrypted payloads, event metadata, and other rollout record types, and excludes auth, configuration, plugins, SQLite state/log/memory stores, caches, and history indexes.
- omp adapter (implemented, UC-R3d): `firstparty.omp` reads read-only omp session files under `<root>/agent/sessions/<encoded-project>/*.jsonl`. It supports session format version 3, projects user/assistant message text blocks, ignores thinking/tool call/tool result blocks and non-message records, and excludes logs, terminal sessions, state databases, caches, config, and blob sidecars.
- hx adapter (implemented): `firstparty.hx` reads read-only hx JSONL shell-history exports from top-level `<root>/*.jsonl` produced by `hx export --format jsonl --all` (`schema_version` `1.0.0`). It projects each event to one turn with screened command prompt and content-safe exit/duration summary, ignores hostnames, working directories, and artifact blobs, and excludes live databases, WAL/state paths, and configuration.
- Bash history adapter (implemented, opt-in): `firstparty.bash-history` reads read-only bash-history snapshots from top-level `<root>/*.bash_history`. It emits one synthetic session per snapshot file with an opaque filename-hash session ID, projects `#<epoch>` timestamp lines and physical-line commands to turns with screened prompts and UTC timestamps, invents no exit status/duration/cwd/host, applies shared screening and tombstones, and excludes live host history paths.
- zsh history adapter (implemented, opt-in): `firstparty.zsh-history` reads read-only zsh-history snapshots from top-level `<root>/*.zsh_history`. It supports extended `: <start_epoch>:<elapsed>;<command>` and plain records, joins escaped-newline multiline entries, decodes mixed raw UTF-8 and zsh metafied bytes before screening, emits one synthetic session per file with an opaque filename-hash session ID and null timestamps when absent, and excludes live host history paths.
- Claude adapter (planned, UC-R3e, completeness): proposed `firstparty.claude` for Claude Code project transcripts. Candidate layout is `<claude-root>/projects/<encoded-project>/<session-id>.jsonl`; the supported root/export form and record schema must be verified from a documented format and synthetic fixtures before implementation because Claude history is not present in the current validation environment. The adapter must exclude settings, credentials, tool caches, and non-transcript artifacts and must not inspect a live store without an operator-approved read-only copy.
- dsh adapter (planned, UC-R3f, completeness): proposed `firstparty.dsh` for DeepSeek Harness (DSH) sessions. Candidate state root is the container-persisted `DSH_HOME` state volume containing session state and storage directories. DSH is pre-release and container-scoped; the adapter must pin a supported DSH release and session format, require an operator-provided read-only export or snapshot rather than mounting live state, and exclude settings, `cordis.patch.yml`, credentials, telemetry, and image/runtime state.

All implemented harness adapters use the same contract, explicit closed registration, synthetic fixtures, shared screening and reduction rules, tombstone behavior, and content-safe errors as `firstparty.cursor`. Claude and dsh remain open work; no speculative parser or registration entry is added before their input-format decisions and fixture contracts are recorded. Implemented adapter IDs are `firstparty.hermes`, `firstparty.codex`, `firstparty.omp`, `firstparty.hx`, `firstparty.bash-history`, and `firstparty.zsh-history` (the last two opt in); planned completeness IDs are `firstparty.claude` and `firstparty.dsh`.

The existing Hermes and Cursor files under `examples/homelab/mcp_adapter` are MCP client configuration proposals. They do not import conversation history. The adapters above are input adapters and need their own contract, fixtures, tests, and documentation.

### Adapter contract documentation

Add `docs/ADAPTER-AUTHORING.md` covering:

1. Source descriptor and declared source kinds.
2. Read-only and network-access constraints.
3. Collection, checkpoint, idempotency, cancellation, and error behavior.
4. Document and turn normalization, identifiers, timestamps, and provenance.
5. Redaction, residual scan, and screening preset handling.
6. Optional relevance reduction and its separation from screening.
7. Tombstones, deletion boundaries, and immutable input handling.
8. Packaging, explicit registration, and version compatibility.
9. Synthetic fixtures and adapter contract tests.
10. Security checklist and operator review requirements.

A scaffold and a minimal contract-test fixture belong with that guide so a new adapter is not written by copying deployment scripts.

## Live corpus growth and scheduling

The incumbent currently has automatic scheduling for the KB:

- `kb-webhook.service` is active and is intended to pull the clone and start `kb-indexer@<target>.service` on main-branch pushes from Forgejo.
- `agent-kb-sync.timer` runs nightly, pulls the tracked clones, and runs `kb-index.sh all` as a fallback.
- `kb-gmail-sync.timer` handles the separate Gmail ingest, and `kb-index-metrics.timer` exports freshness metrics every five minutes.
- The nightly service is currently failing at foundation consumption drift before its KB index step, so the fallback index is not completing even though the timer and webhook receiver are active.

Unified Context already has the implementation and unit templates for a comparable path: `ops/index-cycle`, `uc-webhook.service`, `uc-indexer@.service`, `uc-reconcile.service`, `uc-index-metrics.service`, and their timers. They are documented in `docs/OPERATIONS.md` but are not installed on the index host; only `uc-mcp.service` and `uc-soak.timer` are live there today.

The target operating model is:

1. Push-triggered indexing for main-branch KB changes through the UC webhook receiver, with a fast-forward pull and a single-flight index cycle.
2. Nightly UC reconcile as the fallback for missed events, failed webhook delivery, and scheduled full checks.
3. Five-minute UC freshness and health metrics, with alerting when lag crosses the deployment freshness target.
4. Side-by-side generation builds with validation, restore-receipt gating for source removals, and activation only after the existing safety gates pass.
5. Growth-aware builds: reuse unchanged content, embed only changed content where the planner supports it, retain the active generation and rollback generation, prune older generations only through the receipt gate, and record document, chunk, turn, storage, and build-duration trends.
6. A shadow-mode period before activation: build UC generations from scheduled triggers, compare freshness and health with the incumbent, and keep incumbent activation in place until the operator approves the switch. Retirement freezes the incumbent triggers only through the separate retirement gates.

This work is tracked as UC-R7. It needs an operator freshness target and a decision on whether UC runs in shadow mode alongside the incumbent before the incumbent timers are retired.

## Validation and performance infrastructure

The repository needs a validation kit that a new deployment can run without reading private homelab configuration.

### Accuracy

Add a committed validation guide and generic golden-set schema for new deployments. The kit should support:

- Golden queries with expected documents or sessions, negative queries, and new-capability gates.
- Metrics already present in the evaluation package: recall@10, MRR, nDCG@10, negative false-positive rate, prompt-injection leaks, and latency.
- Optional comparison against an incumbent capture.
- Seed datasets for CI and operator-provided deployment datasets kept outside git.
- Content-safe JSON reports and approval rules for promoting a seed set to production status.

### Performance

Include a performance harness and runbook that records:

- Index build duration and embedding throughput.
- Index size, chunk count, document count, and turn count.
- Search latency p50, p95, and p99 for representative queries.
- Warm and cold query behavior, concurrency limits, and memory envelope.
- Baseline and candidate comparisons with explicit acceptance thresholds.

### New deployment validation runbook

`docs/DEPLOYMENT-VALIDATION.md` should give an operator the exact sequence:

1. Validate configuration and policy references.
2. Run the synthetic fixture smoke test.
3. Build, validate, and activate the index.
4. Verify the MCP surface with a small authenticated search.
5. Run the deployment golden set and inspect the content-safe report.
6. Run the performance benchmark and record the result.
7. Run the security canary through every enabled adapter and confirm no raw secret appears in the index, reports, logs, or telemetry.
8. Run restore and rollback checks, then record the deployment evidence.

CI runs the synthetic portion of this sequence. Live deployment steps remain operator-run and gated.

## CI, lint, and repository polish

Add and enforce:

- `ruff check` and `ruff format --check`.
- Type checking with a declared mypy or pyright configuration.
- Pre-commit hooks that match CI.
- CI jobs for lint, type checks, unit tests, security tests, conformance suites, SQLite integration, Postgres integration or fake-backend conformance, package build, sdist standalone test, sanitizer scan, and release artifact verification.
- Dependency and workflow hygiene, including pinned actions and an update policy.
- A top-level license decision, `CONTRIBUTING.md`, `CHANGELOG.md`, security reporting pointer, issue templates, and pull request template.
- A README restructuring that starts with what Unified Context is, how the repository is organized, and how to choose an adapter and screening preset.
- Documentation navigation for architecture, adapters, screening, validation, operations, and deployment.

Generated build output and bytecode must stay out of commits. Sanitizer checks must run on the real tree and the built sdist.

## Work packages

| ID | Work package | Scope | Dependencies | Acceptance |
|---|---|---|---|---|
| UC-R0 | Repository and product boundary | Naming ADR, license and public-scope decision, adapter package location, compatibility approach | None | Decisions recorded; no breaking rename without shim |
| UC-R1 | Project documentation base | README restructure, architecture, adapter authoring, screening, validation, deployment, contributing docs | UC-R0 | New reader can locate runtime, adapters, policy, validation, and deployment assets |
| UC-R2 | Shared screening engine and presets | Detector, redaction, residual scan, strict and balanced and permissive configuration, audit metadata, policy fingerprinting, ChatGPT risk migration | UC-R1 | Same detector behavior across all adapters; strict, balanced, permissive tests pass; no raw values in reports |
| UC-R3 | Adapter framework and first-party adapters | KB and Cursor adapters (UC-R3a), plus implemented Hermes (UC-R3b), Codex (UC-R3c), and omp (UC-R3d) adapters; Claude and dsh are UC-R3e and UC-R3f | UC-R0, UC-R2 | Each adapter imports synthetic fixtures, emits normalized records, and passes screening and deletion tests |
| UC-R3b | Hermes first-party adapter (implemented) | Hermes JSONL session export contract, session/turn projection, inactive-row exclusion, synthetic fixtures, contract tests, docs | UC-R3a | Hermes fixture sessions import read-only, preserve provenance, pass screening and tombstone tests, and never touch live Hermes state |
| UC-R3c | Codex first-party adapter (implemented) | Codex rollout event schema support (`0.177.` to `0.179.`), event-to-turn mapping, excluded stores, synthetic fixtures, contract tests, docs | UC-R3a | Codex fixture rollouts import read-only with pinned event support, deterministic turns, provenance, screening, and fail-closed unknown-version behavior |
| UC-R3d | omp first-party adapter (implemented) | omp session JSONL version 3 projection, text-block policy, synthetic fixtures, contract tests, docs | UC-R3a | omp fixture sessions import read-only with pinned schema support, provenance, screening, and malformed/future record fail-closed behavior |
| UC-R3e | Claude first-party adapter | Verified Claude Code transcript format and root contract, record projection, synthetic fixtures, contract tests, docs | UC-R3a, decision 11 | Claude fixture sessions import read-only with deterministic identity, provenance, screening, and malformed/unsupported schema fail-closed behavior |
| UC-R3f | dsh first-party adapter | Pinned DSH release and session format, read-only export/snapshot contract, record projection, synthetic fixtures, contract tests, docs | UC-R3a, decision 11 | dsh fixture sessions import from an operator-provided snapshot, pass screening and tombstone tests, and never mount or mutate live container state |
| UC-R4 | Validation and performance kit | Generic golden schema, accuracy runner, benchmark harness, deployment validation guide, synthetic datasets | UC-R1, UC-R2 | New deployment can run accuracy and performance checks from the documented commands with content-safe reports |
| UC-R5 | CI, lint, type, and release quality | Ruff, type checks, pre-commit, expanded GitHub Actions, packaging, license, contributing, changelog, templates | UC-R1 | Every PR runs lint, type, tests, conformance, package, sdist, and sanitizer checks |
| UC-R6 | Shareable release and migration | Compatibility aliases, deprecation notes, version and migration guide, docs review, reference deployment cleanup | UC-R2, UC-R3, UC-R4, UC-R5 | Release candidate installs, imports fixtures, and passes validation on a clean environment |
| UC-R7 | Live corpus growth and scheduled indexing | Push webhook, nightly reconcile, freshness metrics, single-flight builds, shadow-mode validation, growth and pruning metrics | UC-R4, UC-R5, UC-R6 | Scheduled cycle builds and safely activates new generations; freshness stays within target; rollback and receipt gates hold |

## Sequencing

1. UC-R0 and UC-R1 establish the product language, boundaries, and documentation surface.
2. UC-R2 defines the shared screening contract before adapters depend on it.
3. UC-R3a shipped the adapter framework with the knowledge base reference adapter and Cursor adapter. UC-R3b through UC-R3d (Hermes, Codex, omp) and the hx, bash-history, and zsh-history adapters are implemented (the shell-history snapshot adapters are opt in); Claude and dsh remain UC-R3e and UC-R3f completeness work and each starts only after its input-format/source-artifact decision and synthetic fixture contract are recorded.
4. UC-R4 can begin its schema and synthetic harness in parallel with UC-R3, then integrate adapter fixtures and deployment commands.
5. UC-R5 adds quality gates incrementally so lint and type checks do not become a late rewrite.
6. UC-R6 is the first release that presents the repository as the complete Unified Context project rather than only a core package.
7. UC-R7 installs and validates scheduled indexing after the release candidate, in shadow mode first, then switches activation only after operator approval.

## Decisions needed before implementation

1. What is the public sharing scope and license for the repository?
2. Should `unified-context-core` remain the installable distribution name for the 1.x line while the repository presents itself as Unified Context, or should a distribution rename be planned now with compatibility aliases?
3. Should first-party adapters ship inside the same distribution as optional extras, as a separate distribution in the same repository, or as a workspace monorepo?
4. What Hermes input should be supported: a documented export format, a read-only session store adapter, or both?
5. For Cursor, should the first adapter import main session transcripts only, or also subagent traces and compaction artifacts? Should terminal logs and assets remain excluded by default?
6. Which sensitive categories belong in the shared detector first, and what review process applies before a real secret is rotated or a restricted conversation is reclassified?
7. Should strict screening exclude only credential and financial patterns or also contact and personal-data patterns? What acknowledgement is required for permissive mode?
8. What accuracy and latency thresholds define acceptance for a new deployment?
9. Which deployment assets stay generic in `examples/` and which move under a named deployment directory?
10. What KB freshness target and alert threshold should scheduled indexing meet, and should UC run in shadow mode alongside the incumbent before incumbent triggers are retired?
11. Source-format decisions for UC-R3b (Hermes JSONL session export), UC-R3c (Codex rollout versions `0.177.` to `0.179.`), and UC-R3d (omp session format version 3) are recorded and implemented. Remaining open decisions: Claude Code project transcript root/export and record schema; dsh pre-release `DSH_HOME` session format and version pin.

## Next step

Implement the next approved work package. The repository now supports KB, Cursor, Hermes, Codex, and omp source adapters; the next operator-gated step is exporting/preparing those sources, updating live deployment config, building/validating/activating an index, and restarting the soak. Claude and dsh remain completeness work, and UC-R5 quality work (type checks, dependency hygiene, docs checks, and the license decision) remains open. Each implementation proposal will name exact files, validation commands, rollback, and any operator-gated live change.
