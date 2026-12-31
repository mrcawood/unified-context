# Retrieval efficiency and result-shape acceptance

This guide describes how to measure and accept the client-visible context cost
and result shape of the unified-context search surfaces with
`scripts/measure_retrieval_efficiency.py`. No deployment measurements are
claimed in this document. Measurements write evidence outside the repository
tree, and the script does not modify any service, config, or index.

## 1. Scope and non-claims

The harness measures client-visible retrieval efficiency over the 50
comparable golden queries:

- candidate surfaces: `search_context` and `context_search_v1`;
- an optional baseline endpoint for read-only comparison;
- the `verbosity` parameter with default 2 and valid range 0 through 5,
  measured at least at default verbosity and verbosity 5 when advertised;
- per-query and aggregate: returned hits, unique documents, characters,
  estimated tokens (`chars / 4`), omitted count when present,
  weak/moderate/strong band counts when present, duplicate payload detection
  (`hits` versus `results` or repeated body fields), latency, and
  default-verbosity expected-document retention when a golden file is supplied.

The script detects the `verbosity` argument per surface from the MCP
`inputSchema` in endpoint mode or from the Python callable signature in direct
core mode. A surface without the argument fails clearly with
`VERBOSITY_UNSUPPORTED` unless `--allow-unsupported-verbosity` is supplied. That
option writes an explicit `verbosity_supported=false` fallback report, measures
only default verbosity implicitly, skips non-default levels with
`SKIPPED_VERBOSITY_UNSUPPORTED`, and exits non-zero because the run is partial.

No secret, token, DSN, config body, query text, or returned document body is
written to the report. Tokens are read from an operator-owned file or
environment variable; config is passed as a path; DSN comes from the process
environment, an environment file, or a command option that is never printed.
Evidence files stay outside the repository.

## 2. Preconditions

1. The candidate core and MCP adapter advertise `verbosity` for the requested
   surfaces, with default 2 and range 0 through 5. Confirm with the report's
   `verbosity_supported: true` and `measurement_status: "COMPLETE"`.
2. Candidate and optional baseline endpoints are reachable read-only. Do not
   modify a baseline index, production config, or service for this
   measurement.
3. A golden file with the 50 comparable queries is present. The committed
   default is `examples/validation/golden.example.json`.
4. An evidence directory and operator token or environment files are set in
   the operator shell. Never paste token or DSN values into commands or
   evidence.

## 3. Commands

Set placeholders in the operator shell; keep values out of command history:

```bash
export UC_GOLDEN="examples/validation/golden.example.json"
export UC_EVIDENCE="<EVIDENCE_DIR>"
export UC_CONFIG="<CONFIG_JSON>"
export UC_ENV_FILE="<ENV_FILE_WITH_DSN>"
export UC_TOKEN_FILE="<OPERATOR_TOKEN_JSON>"
export UC_PYTHON="<TEST_VENV_PYTHON>"
```

### 3.1 Candidate MCP endpoint

```bash
python scripts/measure_retrieval_efficiency.py \
  --golden "$UC_GOLDEN" \
  --candidate-url http://127.0.0.1:8795/mcp \
  --candidate-token-file "$UC_TOKEN_FILE" \
  --candidate-client-id example-client \
  --verbosity 2,5 \
  --output "$UC_EVIDENCE/efficiency-candidate.json"
```

The default `--surfaces` value is `search_context,context_search_v1`. Omit or
override surfaces that a candidate endpoint does not advertise, and record why.

The script also accepts options for an optional baseline endpoint and token
file. Use them only for read-only comparison runs and see `--help` for the
exact option names. Omit those options for candidate-only measurement.

### 3.2 Direct core mode

Direct mode measures `search_context` and `context_search_v1` through
`ContextService` using the core config and backend registry:

```bash
python scripts/measure_retrieval_efficiency.py \
  --golden "$UC_GOLDEN" \
  --candidate-config "$UC_CONFIG" \
  --backend-registry builtin:postgres \
  --candidate-env-file "$UC_ENV_FILE" \
  --verbosity 2,5 \
  --output "$UC_EVIDENCE/efficiency-direct.json"
```

Use `--backend-registry builtin:sqlite` for the SQLite baseline. The report
records only the transport kind, backend registry, and sanitized endpoint; it
does not record the config path, DSN value, or token. Use endpoint mode when
the full MCP surface behavior must be compared.

### 3.3 Explicit fallback for surfaces without verbosity

```bash
python scripts/measure_retrieval_efficiency.py \
  --golden "$UC_GOLDEN" \
  --candidate-config "$UC_CONFIG" \
  --backend-registry builtin:sqlite \
  --allow-unsupported-verbosity \
  --output "$UC_EVIDENCE/efficiency-verbosity-fallback.json"
```

Expect `verbosity_supported=false`, `measurement_status` containing
`PARTIAL_VERBOSITY_UNSUPPORTED`, and a non-zero exit. Do not present this as
an acceptance run; it records baseline mechanics and the integration gap only.

### 3.4 Unit validation

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src "$UC_PYTHON" -m pytest -q \
  tests/unit/test_retrieval_efficiency_measurement.py
git diff --check
```

## 4. Acceptance checklist

Record evidence paths and values alongside the run. Mark each item `PASS`,
`FAIL`, or `NOT_RUN`; do not claim an unrun item as a pass.

| # | Check | Evidence in report | Acceptance |
| ---: | --- | --- | --- |
| 1 | Integration and verbosity advertisement | `verbosity_supported`, `measurement_status`, `verbosity.requested_levels` | `verbosity_supported=true`; `measurement_status=COMPLETE`; requested levels include `2` and `5`; all requested candidate surfaces support verbosity. |
| 2 | 50 comparable golden queries executed | `golden.comparable_queries`, `aggregates.*.executed_count`, `status_counts` | `golden.comparable_queries=50`; each candidate surface/level has 50 `OK` records and zero `SKIPPED_VERBOSITY_UNSUPPORTED` or `UNAVAILABLE_SURFACE` records. |
| 3 | Default verbosity presentation | `default_verbosity_retention`, `aggregates.<scope>.<surface>.2` | Default verbosity 2 presents the nominal five-hit result set, expands a strong or tier-1 anchor window up to the caller limit of 10, uses bounded snippets, suppresses the weak tail where applicable, and includes the omitted-count hint where applicable. Review per-query hit counts, characters, and bands; record any deviation. |
| 4 | High verbosity behavior | `aggregates.*.<surface>.5` | Verbosity 5 executes all 50 queries; returned hits and characters are recorded and bounded; no parse or transport errors. |
| 5 | Default-verbosity expected-document retention | `default_verbosity_retention.scopes.candidate.<surface>.retention` | Positive-query retention is recorded; `retention_rate` at default verbosity is not lower than at verbosity 5; any failed query IDs are triaged. Negative queries are tracked separately. |
| 6 | Duplicate payload removed | `aggregates.*.<surface>.<level>.duplicate_payload`, per-query `duplicate_payload` | `context_search_v1` has `queries_with_duplicate=0` and `hits_results_duplicate=false`; no duplicate body fields across surfaces. |
| 7 | Result-shape fields | per-query `returned_hits`, `unique_documents`, `omitted_count`, `weak_count`, `moderate_count`, `strong_count` | Fields are present when the surface provides them; aggregate counts are consistent with per-query records. |
| 8 | Efficiency comparison | `comparisons`, `aggregates` chars and estimated tokens | Candidate and optional baseline mean characters, estimated tokens, and returned-hit ratios are recorded. Default-verbosity candidate mean characters and estimated tokens are at or below the baseline, or within a documented target. High-verbosity cost is bounded and explained. |
| 9 | Latency observed | `latency_ms` aggregates | Latency p50 and p95 are recorded per surface and level. The golden harness remains the owner of the lexical and hybrid p95 gate; this report's HTTP latency is evidence, not a substitute. |
| 10 | Golden parity and prompt leaks | Separate golden harness evidence (`scripts/run_golden_harness.py`) | Golden comparison passes on the 50 comparable queries; zero prompt-injection leaks; parity and leak checks are recorded separately from this efficiency report. |
| 11 | Full test suite | pytest JUnit or console evidence | Full suite green, including the retrieval efficiency unit tests and the existing conformance suite. |
| 12 | Evidence hygiene | paths recorded in the run notes | Reports and logs are under the evidence directory outside the repository; no token, DSN, config body, or document body was emitted; `git status` has only intended source, test, and doc changes. |

## 5. Report fields to review

The report is JSON (`schema_version=1.0.0`, `harness=retrieval-efficiency-v1`):

- `generated_at`, `golden`, and `limits` (limit override, verbosity levels,
  default verbosity, and range);
- `candidate.transport` and `candidate.surfaces.<surface>.levels`: sanitized
  endpoint or direct transport, per-surface availability and verbosity
  support, and per-level invocation status;
- optional baseline entry present only when a baseline endpoint is supplied:
  sanitized endpoint and surface;
- `verbosity.requested_levels`, support flags, strict or fallback mode, and
  the integration note when verbosity is unavailable;
- `measurement_status`, `verbosity_supported`, and `status_counts`;
- `measures[]`: one record per `query_id`, `scope`, `surface`, and
  `verbosity_requested` with `status`, `chars`, `bytes`, `est_tokens`,
  `returned_hits`, `declared_hits`, `unique_documents`, `omitted_count`,
  `weak_count`, `moderate_count`, `strong_count`, `duplicate_payload`,
  `latency_ms`, `expected_criteria_total`, `expected_criteria_matched`,
  `expected_retention`, `expected_retained`, `missing_expected`, and
  `negative_false_positive`. Query text and returned bodies are not included;
- `aggregates.<scope>.<surface>.<verbosity>`: count, mean, p50, p95, p99, min,
  max, and total summaries for characters, bytes, estimated tokens, returned
  hits, unique documents, and latency; omitted and band totals; duplicate
  payload totals; retention summary with failed query IDs;
- `comparisons[]`: candidate-versus-baseline mean character, token, and
  returned-hit ratios;
- `default_verbosity_retention`: retention and execution summary at verbosity
  2; and
- `notes`: measurement definitions and content-safety notes.

## 6. Reporting template

```text
Retrieval efficiency acceptance
- Branch / commit under test: <branch> @ <sha>
- Harness unit tests: <N> passed
- Report: <EVIDENCE path>/efficiency-candidate.json
- measurement_status: <COMPLETE|PARTIAL_*|ERROR>
- verbosity_supported: <true|false>
- Queries: 50 comparable; surfaces: <list>; levels: 2,5
- Candidate default (verbosity 2) mean chars / est tokens / hits:
  <search_context / context_search_v1>
- Candidate verbosity 5 mean chars / est tokens / hits: <...>
- Baseline (if run) mean chars / est tokens / hits: <...>
- Ratios (comparisons[]): <...>
- Default-verbosity retention rate and failed query IDs: <...>
- Duplicate payload queries: <count; expected 0 for context_search_v1>
- Omitted and band counts: <summary or not provided by surface>
- Latency p95 (ms): <per surface/level>
- Golden compare, prompt leak, and full suite evidence: <paths>
- Checklist items 1-12: <PASS/FAIL/NOT_RUN summary>
```

## 7. Remaining work

1. Confirm the verbosity parameter and capability report are visible on the
   MCP surfaces.
2. Re-run the retrieval efficiency unit tests on the integrated branch.
3. Run endpoint mode against the candidate and, read-only when needed, an
   optional baseline over the 50 comparable queries at verbosity 2 and 5;
   store the report under the evidence directory.
4. Optionally run direct core mode for the SQLite baseline; use endpoint mode
   when the full MCP surface must be compared.
5. Re-run golden validate, run, score, and compare plus prompt-leak checks per
   the golden harness runbook; do not substitute this efficiency report for
   parity evidence.
6. Complete checklist items 1 through 12, record evidence paths, and review
   the results. The harness itself performs no push or merge.
