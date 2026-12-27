# Retrieval efficiency and result-shape acceptance (WP-4)

Status: WP-4 harness and acceptance plan. No production measurements are claimed
in this document. This work stays in the repository and writes evidence outside
the repository tree. WP-1 (verbosity/presentation) and WP-2 (caching) are
integrated by the parent before the acceptance sequence is run.

## 1. Scope and non-claims

The harness `scripts/measure_retrieval_efficiency.py` measures the
client-visible context cost and result shape of the unified-context search
surfaces over the 50 comparable golden queries:

- candidate surfaces: `search_homelab_kb`, `search_context`, `context_search_v1`
- optional incumbent MCP endpoint baseline
- planned `verbosity` parameter (default 2, valid range 0..5), measuring at
  least default verbosity and verbosity 5 when advertised
- per-query and aggregate: returned hits, unique documents, characters,
  estimated tokens (`chars / 4`), omitted count if present, weak/moderate/strong
  counts if present, duplicate payload detection (`hits` vs `results` or
  repeated body fields), latency, and default-verbosity expected-document
  retention when a golden file is supplied

The script does not implement WP-1 verbosity or WP-2 caching. It detects the
`verbosity` argument per surface from the MCP `inputSchema` (endpoint mode) or
the Python callable signature (direct core mode). At the branch base before
WP-1 integration the argument is absent; a normal run fails clearly with
`VERBOSITY_UNSUPPORTED`. `--allow-unsupported-verbosity` instead writes an
explicit `verbosity_supported=false` fallback report, measures only default
verbosity implicitly, skips non-default levels with
`SKIPPED_VERBOSITY_UNSUPPORTED`, and exits non-zero because the run is partial.

No secret, token, DSN, config body, query text, or returned document body is
written to the report. Tokens are read from an operator-owned file or
environment variable; config is passed as a path; DSN comes from the process
environment or an environment file (or `--candidate-dsn`, which is never
printed). Evidence files stay outside the repository, matching the WP-D
runbook.

## 2. Preconditions (parent integration)

1. WP-1 verbosity/presentation and WP-2 caching are integrated on the branch
   under test.
2. The candidate core and MCP adapter advertise `verbosity` for the requested
   surfaces, with default 2 and range 0..5. Confirm with the report's
   `verbosity_supported: true` and `measurement_status: "COMPLETE"`.
3. Candidate and optional incumbent endpoints are reachable read-only. Do not
   modify the incumbent index, production config, or services for this
   measurement.
4. A golden file with the 50 comparable queries is present (the committed
   default is `examples/homelab/golden/homelab-golden-v1.json`).
5. Evidence directory and operator token/env files are set in the operator
   shell. Never paste token or DSN values into commands or evidence.

## 3. Commands

Set placeholders in the operator shell; keep values out of command history:

```bash
export UC_GOLDEN="examples/homelab/golden/homelab-golden-v1.json"
export UC_EVIDENCE="<EVIDENCE_DIR>"
export UC_CONFIG="<CONFIG_JSON>"
export UC_ENV_FILE="<ENV_FILE_WITH_DSN>"
export UC_TOKEN_FILE="<OPERATOR_TOKEN_JSON>"
export UC_PYTHON="<TEST_VENV_PYTHON>"
```

### 3.1 Candidate endpoint plus optional incumbent

```bash
python scripts/measure_retrieval_efficiency.py \
  --golden "$UC_GOLDEN" \
  --candidate-url http://127.0.0.1:8795/mcp \
  --candidate-token-file "$UC_TOKEN_FILE" \
  --candidate-client-id hermes-gateway \
  --incumbent-url http://127.0.0.1:8787/mcp \
  --verbosity 2,5 \
  --output "$UC_EVIDENCE/efficiency-wp4.json"
```

Use the incumbent token file/client ID options when the incumbent requires a
bearer token. Omit `--incumbent-url` for candidate-only measurement. The
default `--surfaces` value is
`search_homelab_kb,search_context,context_search_v1`; omit or override surfaces
that a candidate endpoint does not advertise, and record why.

### 3.2 Direct core mode (no MCP listener)

Direct mode measures `search_context` and `context_search_v1` through
`ContextService` using the core config and backend registry. The compatibility
alias `search_homelab_kb` is adapter-only and is reported unavailable in this
mode; use endpoint mode when the alias surface must be compared.

```bash
python scripts/measure_retrieval_efficiency.py \
  --golden "$UC_GOLDEN" \
  --candidate-config "$UC_CONFIG" \
  --backend-registry builtin:postgres \
  --candidate-env-file "$UC_ENV_FILE" \
  --verbosity 2,5 \
  --output "$UC_EVIDENCE/efficiency-wp4-direct.json"
```

Use `--backend-registry builtin:sqlite` for the SQLite baseline. The report
records only the transport kind, backend registry, and sanitized endpoint; it
does not record the config path, DSN value, or token.

### 3.3 Explicit fallback before WP-1 integration

```bash
python scripts/measure_retrieval_efficiency.py \
  --golden "$UC_GOLDEN" \
  --candidate-config "$UC_CONFIG" \
  --backend-registry builtin:sqlite \
  --allow-unsupported-verbosity \
  --output "$UC_EVIDENCE/efficiency-wp4-pre-wp1.json"
```

Expect `verbosity_supported=false`, `measurement_status` containing
`PARTIAL_VERBOSITY_UNSUPPORTED`, and non-zero exit. Do not present this as a
WP-4 acceptance run; it only records baseline mechanics and the integration
gap.

### 3.4 Unit validation

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src "$UC_PYTHON" -m pytest -q \
  tests/unit/test_retrieval_efficiency_measurement.py
git diff --check
```

## 4. Acceptance checklist

Record evidence paths and values in the parent ledger. Mark each item `PASS`,
`FAIL`, or `NOT_RUN`; do not claim an unrun item as a pass.

| # | Check | Evidence in report | Acceptance |
| ---: | --- | --- | --- |
| 1 | Integration and verbosity advertisement | `verbosity_supported`, `measurement_status`, `verbosity.requested_levels` | `verbosity_supported=true`; `measurement_status=COMPLETE`; requested levels include `2` and `5`; all requested candidate surfaces support verbosity. |
| 2 | 50 comparable golden queries executed | `golden.comparable_queries`, `aggregates.*.executed_count`, `status_counts` | `golden.comparable_queries=50`; each candidate surface/level has 50 `OK` records and zero `SKIPPED_VERBOSITY_UNSUPPORTED`/`UNAVAILABLE_SURFACE` records. |
| 3 | Default verbosity presentation | `default_verbosity_retention`, `aggregates.<scope>.<surface>.2` | Default verbosity 2 follows the WP-1 contract (nominal 5-hit presentation, strong/tier-1 anchor window up to the caller limit of 10, bounded snippets, weak-tail suppression, omitted-count hint where applicable). Review per-query hit counts, chars, and bands; record any deviation from the WP-1 spec. |
| 4 | High verbosity behavior | `aggregates.*.<surface>.5` | Verbosity 5 executes all 50 queries; its returned hits/chars are recorded and bounded; no parse/transport errors. |
| 5 | Default-verbosity expected-document retention | `default_verbosity_retention.scopes.candidate.<surface>.retention` | Positive-query retention is recorded; `retention_rate` at default verbosity is not lower than at verbosity 5; any failed query IDs are triaged. Negative queries are tracked separately. |
| 6 | Duplicate payload removed | `aggregates.*.<surface>.<level>.duplicate_payload`, per-query `duplicate_payload` | `context_search_v1` has `queries_with_duplicate=0` and `hits_results_duplicate=false`; no duplicate body fields across surfaces. |
| 7 | Result-shape fields | per-query `returned_hits`, `unique_documents`, `omitted_count`, `weak_count`, `moderate_count`, `strong_count` | Fields are present when the surface provides them; aggregate counts are consistent with per-query records. |
| 8 | Efficiency comparison | `comparisons`, `aggregates` chars/est_tokens | Candidate and incumbent mean chars/tokens/returned-hits ratios are recorded. Default-verbosity candidate mean chars/est tokens are at or below the incumbent baseline (or the operator-approved WP-1 target); high-verbosity cost is bounded and explained. |
| 9 | Latency observed | `latency_ms` aggregates | Latency p50/p95 recorded per surface/level. The golden harness remains the owner of the lexical/hybrid p95 gate; this report's HTTP latency is evidence, not a substitute. |
| 10 | Golden parity and prompt leaks | Separate WP-D harness evidence (`run_golden_harness.py`) | Golden compare PASS on the 50 comparable queries; zero prompt-injection leaks; the parity and leak checks are recorded separately from this efficiency report. |
| 11 | Full test suite | pytest JUnit/console evidence | Full suite green, including the WP-4 unit tests, WP-1/WP-2 tests, and existing conformance suite. |
| 12 | Evidence hygiene | paths recorded in ledger | Reports and logs are under the evidence directory outside the repository; no token, DSN, config body, or document body was emitted; `git status` has only intended source/test/doc changes. |

## 5. Report fields to review

The report is JSON (`schema_version=1.0.0`, `harness=retrieval-efficiency-v1`):

- `candidate.transport`, `candidate.surfaces.<surface>.levels` — endpoint
  sanitized URL or direct transport; per-surface availability and verbosity
  support; per-level invocation status.
- `incumbent` — optional baseline endpoint (sanitized) and surface.
- `measures[]` — one record per `query_id` × `scope` × `surface` ×
  `verbosity_requested`: `status`, `chars`, `bytes`, `est_tokens`,
  `returned_hits`, `declared_hits`, `unique_documents`, `omitted_count`,
  `weak_count`, `moderate_count`, `strong_count`, `duplicate_payload`,
  `latency_ms`, `expected_criteria_total`, `expected_criteria_matched`,
  `expected_retention`, `expected_retained`, `missing_expected`,
  `negative_false_positive`. Query text and returned bodies are not included.
- `aggregates.<scope>.<surface>.<verbosity>` — count/mean/p50/p95/p99/min/max/
  total summaries for chars, bytes, est_tokens, returned_hits,
  unique_documents, latency_ms; omitted and band totals; duplicate payload
  totals; retention summary with failed query IDs.
- `comparisons[]` — candidate-vs-incumbent mean chars/tokens/returned-hits
  ratios.
- `default_verbosity_retention` — retention and execution summary at
  verbosity 2.
- `verbosity` — requested levels, support flags, strict/fallback mode, and the
  integration note when verbosity is unavailable.

## 6. Reporting template for the parent ledger

```text
WP-4 retrieval efficiency acceptance
- Branch / commit under test: <branch> @ <sha>
- WP-1 / WP-2 integration commits: <shas>
- Harness unit tests: <N> passed
- Report: <EVIDENCE path>/efficiency-wp4.json
- measurement_status: <COMPLETE|PARTIAL_*|ERROR>
- verbosity_supported: <true|false>
- Queries: 50 comparable; surfaces: <list>; levels: 2,5
- Candidate default (verbosity 2) mean chars / est tokens / hits:
  <search_homelab_kb / search_context / context_search_v1>
- Candidate verbosity 5 mean chars / est tokens / hits: <...>
- Incumbent baseline (if run) mean chars / est tokens / hits: <...>
- Ratios (comparisons[]): <...>
- Default-verbosity retention rate and failed query IDs: <...>
- Duplicate payload queries: <count; expected 0 for context_search_v1>
- Omitted/band counts: <summary or not provided by surface>
- Latency p95 (ms): <per surface/level>
- Golden compare / prompt leak / full suite evidence: <paths>
- Checklist items 1-12: <PASS/FAIL/NOT_RUN summary>
```

## 7. Remaining work after WP-1/WP-2 integration

1. Integrate WP-1 and WP-2 on the parent branch; confirm the verbosity
   parameter and capability report are visible on the MCP surfaces.
2. Re-run the WP-4 unit tests on the integrated branch.
3. Run endpoint mode against the candidate (and incumbent, read-only) over the
   50 comparable queries at verbosity 2 and 5; store the report under the
   evidence directory.
4. Optionally run direct core mode for the SQLite baseline; record the
   adapter-only alias limitation for `search_homelab_kb`.
5. Re-run golden validate/run/compare and prompt-leak checks per the WP-D
   runbook; do not substitute this efficiency report for parity evidence.
6. Complete checklist items 1-12, update the execution ledger with evidence
   paths, and hand the results to the parent for PR/acceptance. No push or
   merge is performed by WP-4.
