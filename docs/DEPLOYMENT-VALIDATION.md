# Deployment validation and performance kit

Status: portable validation runbook for a new deployment of
`unified-context-core` and its MCP adapter. The kit is repository-only: it
validates a deployment through existing CLI, evaluation, benchmark, and
restore/rollback commands and never changes live services or production data
on its own. All examples use generic placeholders; no deployment hostnames,
absolute operator paths, personal data, or secrets belong in this document or
in committed evidence.

The validation kit has these parts:

1. configuration and policy preflight;
2. synthetic fixture smoke and index build/validate/activate;
3. authenticated MCP smoke;
4. accuracy validation with the existing golden harness;
5. performance validation with `scripts/benchmark_deployment.py`;
6. security-canary checks for every enabled adapter;
7. restore/rollback checks and the evidence checklist.

Create an operator-owned evidence directory outside the repository and keep
every report there:

```bash
export UC_EVIDENCE="<EVIDENCE_DIR>"
export UC_CONFIG="<CONFIG_JSON>"
export UC_WORK="<WORK_DIR>"
export UC_GOLDEN="<GOLDEN_JSON>"
```

Use an isolated Python environment with the package installed (or run from
the checkout with `PYTHONPATH=src`). The examples below assume the
`unified-context-core` CLI is available as a module.

## 1. Prerequisites and config/policy validation

### 1.1 Environment and inputs

- Python 3.14 with the package dependencies installed; the optional Postgres
  driver only when the deployment uses `builtin:postgres`.
- A deployment config JSON with at least `config_version`, `silo`, `index`,
  `sources`, `policy_scopes`, and `default_policy_ref`.
- A policy pack referenced by each policy scope (`builtin` profile name or a
  local policy path). Use `fail_closed: true` for validation; never rely on
  the documented `generic-v1` fallback for acceptance.
- A source tree for the synthetic or operator-approved corpus. Do not point
  validation at a live source root unless the operator has approved it.
- The committed example assets:
  - `examples/validation/golden.example.json`
  - `examples/validation/queries.example.json`
  - `conformance/fixtures/` and `scripts/setup_fixtures.py`

### 1.2 Validate configuration and policy before building

```bash
python -m unified_context_core.cli validate-config \
  --config "$UC_CONFIG" --json > "$UC_EVIDENCE/validate-config.json"
```

Confirm the effective report shows the intended backend (`sqlite` or
`postgres`), index path, silo, enabled sources, policy scopes, retrieval legs,
and request limits. Config validation is fail-closed: unknown keys, invalid
screening presets, `permissive` without `screening_permissive_acknowledged:
true`, non-loopback transport violations, and unresolvable policy references
must fail before any index work.

Policy pack loading is also exercised by the first `index plan` in section 2
and by `golden run` in section 4; both fail closed with `POLICY_VIOLATION` or
`POLICY_LOAD_FAILED` rather than silently falling back. If a policy scope sets
`retrieval_legs` to include `vector`, record the embedding endpoint and model
configuration in operator evidence (never in committed files). Backend
behavior differs and must be validated as deployed:

- On `builtin:postgres`, `index build` fails closed with
  `EMBEDDER_ENDPOINT_UNAVAILABLE` when the configured vector leg has no
  embedding endpoint (`UNIFIED_CONTEXT_OLLAMA_ENDPOINT` unset).
- On the default `builtin:sqlite` backend, the build succeeds and stores
  retrieval-leg metadata; hybrid queries degrade to lexical-only with
  `VECTOR_UNAVAILABLE` / `LEXICAL_ONLY` warnings (`degraded=true`) instead of
  failing closed. Treat a degraded hybrid search or benchmark as not passing a
  hybrid claim.

### 1.3 Validate the golden example before replacing it

```bash
python -m unified_context_core.cli golden validate \
  --golden examples/validation/golden.example.json --json \
  > "$UC_EVIDENCE/golden-example-validate.json"
```

The command must exit 0 with `status=VALID` and
`split={comparable: 50, new_capability: 10}`. Replace this example with a
deployment-specific golden set stored outside git; see
`examples/validation/README.md` for the replacement rules. A `SEED` golden set
is never an acceptance pass.

## 2. Synthetic fixture smoke and index build/validate/activate

### 2.1 Synthetic fixture smoke

Extract any archived synthetic git fixtures, then run the synthetic backend
smoke:

```bash
python scripts/setup_fixtures.py
python -m unified_context_core.cli conformance run \
  --profile generic-v1 --suite backend --backend sqlite \
  --fixtures conformance/fixtures \
  --json-report "$UC_EVIDENCE/backend-conformance.json"
```

Confirm `status=PASS`. Also validate the configured deployment with a
synthetic smoke config (synthetic roots under `$UC_WORK`, separate index path
under `$UC_EVIDENCE` or `$UC_WORK`, and the same policy pack) before building
the real index. The synthetic smoke must not write to the deployment's active
index or source roots.

### 2.2 Plan, build, validate, and activate

Use a dedicated generation work directory; builds are side-by-side and never
activate themselves:

```bash
python -m unified_context_core.cli index plan \
  --config "$UC_CONFIG" --work-dir "$UC_WORK" --json \
  > "$UC_EVIDENCE/index-plan.json"

start_ns=$(date +%s%N)
python -m unified_context_core.cli index build \
  --config "$UC_CONFIG" --work-dir "$UC_WORK" --json \
  > "$UC_EVIDENCE/index-build.json"
end_ns=$(date +%s%N)
```

Record build duration from the timestamps or from the content-safe
`build_finish` telemetry event when telemetry is enabled. The build receipt
contains `build_id`, `generation_dir`, `index_path`, `document_count`,
`session_turn_count`, `redaction_count`, `content_fingerprint`,
`coverage_fingerprint`, `content_coverage_fingerprint`, and `db_sha256`.
Read `build_id` from the receipt and validate the generation:

```bash
export UC_BUILD_ID="<BUILD_ID>"
python -m unified_context_core.cli index validate \
  --config "$UC_CONFIG" --work-dir "$UC_WORK" \
  --build-id "$UC_BUILD_ID" --json \
  > "$UC_EVIDENCE/index-validate-generation.json"
```

Require `valid=true`, matching document/FTS counts, clean integrity and
foreign-key checks, and the expected schema/metadata. Only then activate
atomically:

```bash
python -m unified_context_core.cli index activate \
  --config "$UC_CONFIG" --work-dir "$UC_WORK" \
  --build-id "$UC_BUILD_ID" --json \
  > "$UC_EVIDENCE/index-activate.json"

python -m unified_context_core.cli index validate \
  --config "$UC_CONFIG" --active --json \
  > "$UC_EVIDENCE/index-validate-active.json"
```

Record the active build ID before and after activation. Smoke the active index
read-only:

```bash
python -m unified_context_core.cli health \
  --config "$UC_CONFIG" --json > "$UC_EVIDENCE/health.json"

python scripts/search_smoke.py \
  --config "$UC_CONFIG" --query "alpha beta gamma retrieval" \
  --output "$UC_EVIDENCE/search-smoke.json" --json
```

Use `scripts/search_smoke.py` for search evidence. Do **not** redirect raw
`search --json` output into an evidence file: that payload contains
`data.dossier` and `data.hits[].excerpt` (document text). The smoke helper runs
the same read-only structured search path and emits only statuses, backend and
build/index IDs, result counts, hit URI IDs, retrieval-leg status, warnings,
and latency; it never emits `dossier`, `excerpt`, `body`, paths, headers,
tokens, or raw query text. Confirm the active build ID matches,
freshness/health is expected, and the search returns bounded hits. Read-only
commands create no files and never mutate the index.

## 3. Authenticated MCP smoke

Run the MCP smoke against the deployment's MCP surface using an operator-owned
MCP client configuration. Do not paste bearer tokens into commands, shell
history, or evidence files.

### 3.1 Adapter preflight

When the deployment uses the repository adapter
(`unified_context_core.adapter`):

```bash
python -m unified_context_core.adapter \
  --config "$ADAPTER_CONFIG" --check-config \
  > "$UC_EVIDENCE/adapter-check-config.json"
```

`--check-config` validates the adapter config and token file, prints a
content-safe surface report, and opens no listener. Confirm the bind address is
loopback (`127.0.0.1` or `::1`), the token file is a regular non-symlink file
mode `0600` owned by the trusted account, `audit.content` is `false`, and the
expected tools/aliases are advertised.

### 3.2 Live MCP smoke sequence

Start the adapter through its normal operator service and use the configured
MCP client (bearer auth configured in the client, not on the command line):

1. `initialize` succeeds and returns a session.
2. An unauthenticated request is rejected with the same content-free 401
   response for missing, malformed, wrong, or expired credentials.
3. `tools/list` matches the deployment's expected tool set (core tools plus
   configured aliases; retired tools absent).
4. `context_health_v1` returns the expected active build ID and counts.
5. `context_search_v1` with a synthetic safe query returns bounded hits and
   no duplicate body payload; `verbosity` defaults to 2 and accepts `0..5`.
6. `kb_get_page` / `workstream_get` / `context_get_document_v1` fetch a
   synthetic document by stable identity.
7. Session tools return the typed disabled error until sessions are enabled.
8. The audit record for the calls contains only contract fields (timestamp,
   client ID, tool, source instances, optional silo/outcome/error code,
   latency, build ID). No query text, bodies, paths, headers, or token values
   appear in audit or telemetry.
9. Raw request bodies over `limits.max_request_bytes` are rejected with a
   bounded 413 and request timeouts return bounded `TIMEOUT` errors rather
   than tracebacks.

Record only pass/fail and content-safe IDs/latencies in
`$UC_EVIDENCE/mcp-smoke.json`. For stdio deployments, perform the same MCP
sequence with the client's stdio transport and `python -m
unified_context_core.cli serve --config "$UC_CONFIG"`.

## 4. Accuracy validation with the golden harness

The existing evaluation modules own golden validation, metrics, routing, and
parity. Do not reimplement retrieval scoring in the validation kit.

### 4.1 Commands

Validate the deployment golden set (outside git):

```bash
python -m unified_context_core.cli golden validate \
  --golden "$UC_GOLDEN" --json > "$UC_EVIDENCE/golden-validate.json"
```

Run the baseline on the deployment index. Use `--scale synthetic` only for
mechanics smoke; acceptance requires the derived and re-measured production
scales (see `docs/GOLDEN-HARNESS-RUNBOOK.md`):

```bash
python -m unified_context_core.cli golden run \
  --golden "$UC_GOLDEN" --config "$UC_CONFIG" \
  --mode lexical --scale synthetic \
  --json > "$UC_EVIDENCE/accuracy-lexical-synthetic.json"
```

Run at derived and production scales with `--scale derived` and
`--scale production --production-chunks "<REMESURED_PRODUCTION_CHUNKS>"`.
Repeat with `--mode hybrid` when the vector leg is configured. Add
`--include-new-capability` only after the session/archive expectations are
bound and the session corpus exists. Optionally append each run to the
content-safe dual-run ledger with `--dual-run-log "$UC_EVIDENCE/dual-run.jsonl"`
and inspect it with `golden dual-run-status`.

Optionally capture a baseline ranking file read-only and compare candidate
against baseline:

```bash
python -m unified_context_core.cli golden score \
  --golden "$UC_GOLDEN" --rankings "$UC_EVIDENCE/baseline-rankings.json" \
  --mode lexical --scale production \
  --production-chunks "<PRODUCTION_CHUNKS>" --json \
  > "$UC_EVIDENCE/accuracy-baseline.json"

python -m unified_context_core.cli golden compare \
  --golden "$UC_GOLDEN" \
  --baseline "$UC_EVIDENCE/accuracy-baseline.json" \
  --candidate "$UC_EVIDENCE/accuracy-lexical-synthetic.json" \
  --route lexical --json > "$UC_EVIDENCE/accuracy-compare-lexical.json"
```

`golden compare` exits 0 only when every required check passes. A `NOT_RUN` on
scale, hybrid vector leg, or new-capability binding is not a pass. Parity also
requires candidate gate `PASS`, a mode matching the requested route, a golden
status of `PROVISIONAL` or `FROZEN`, a baseline recorded as a verified
rankings capture at a satisfied scale, and 50 executed comparable queries on
both sides.

### 4.2 Required metrics and where to read them

| Required metric | Report field | Acceptance meaning |
| --- | --- | --- |
| comparable recall@10 | `summary.comparable.recall_at_10` | At least incumbent minus 0.02 for comparable parity |
| comparable MRR | `summary.comparable.mrr` | Report and record; compare candidate against baseline in the comparison template |
| comparable nDCG@10 | `summary.comparable.ndcg_at_10` | At least 0.95 times incumbent for comparable parity |
| comparable negative false-positive rate | `summary.comparable.negative_false_positive_rate` | No higher than incumbent |
| comparable latency p95 | `summary.comparable.latency_p95_ms` and `gate.checks.latency_budget.p95_ms` | At most 300 ms lexical or 900 ms hybrid at the required scale |
| comparable query latency distribution | `summary.comparable.latency` | Record min/p50/p95/p99/max for the run |
| new-capability recall@10 | `summary.new_capability.recall_at_10` | At least the deployment absolute threshold, 0.90 (`NEW_CAPABILITY_RECALL_MIN`), when the new-capability summary executes |
| new-capability negative false-positive rate | `summary.new_capability.negative_false_positive_rate` | 0.0 for the new-capability absolute gate |
| new-capability latency p95 | `summary.new_capability.latency_p95_ms` | At most 300 ms lexical or 900 ms hybrid at the required scale |
| new-capability absolute gate | `gate.checks.new_capability_absolute` | `status=PASS`: recall/FPR/p95/leaks thresholds plus complete new-capability execution |
| prompt-injection leak count | `summary.prompt_injection.leaks` | Exactly 0; `passed=true` and `probe_errors=0` |

Comparable metrics come from the 50-query comparable split and are compared
against the incumbent baseline. New-capability metrics come from the 10-query
new-capability split under `summary.new_capability` and use absolute
thresholds (no incumbent parity); they populate only when `golden run` is
called with `--include-new-capability` and the session/archive expectations
are bound, otherwise `gate.checks.new_capability_absolute.status` is
`NOT_RUN`. Always record both scopes separately; do not substitute a
comparable metric for a new-capability threshold.

Also record `summary.comparable.negative_false_positives`,
`summary.comparable.fusion_tax_rate`, `summary.comparable.degraded_queries`,
`summary.prompt_injection.checked_results`, `gate.status`,
`gate.checks.new_capability_absolute`, `gate.checks.hybrid_vector_leg.status`,
and `scale.scale_satisfied`. A hybrid report with `degraded_queries > 0` or
`gate.checks.hybrid_vector_leg.status=NOT_RUN` is not a hybrid claim.

### 4.3 Pass/threshold template

Copy this template into operator evidence and fill it from the report
(never from memory):

```json
{
  "deployment": "<DEPLOYMENT_NAME>",
  "golden_id": "<GOLDEN_ID>",
  "golden_status": "<SEED|PROVISIONAL|FROZEN>",
  "mode": "<lexical|hybrid>",
  "scale": "<synthetic|derived|production>",
  "status": "<PASS|FAIL|NOT_RUN>",
  "metrics": {
    "comparable": {
      "recall_at_10": {"report_field": "summary.comparable.recall_at_10", "actual": null, "threshold": ">= incumbent - 0.02", "status": "<PASS|FAIL|NOT_RUN>"},
      "mrr": {"report_field": "summary.comparable.mrr", "actual": null, "threshold": "report and compare", "status": "<RECORDED|NOT_RUN>"},
      "ndcg_at_10": {"report_field": "summary.comparable.ndcg_at_10", "actual": null, "threshold": ">= 0.95 * incumbent", "status": "<PASS|FAIL|NOT_RUN>"},
      "negative_false_positive_rate": {"report_field": "summary.comparable.negative_false_positive_rate", "actual": null, "threshold": "<= incumbent", "status": "<PASS|FAIL|NOT_RUN>"},
      "latency_p95_ms": {"report_field": "summary.comparable.latency_p95_ms", "actual": null, "threshold": "<= 300 lexical / 900 hybrid", "status": "<PASS|FAIL|NOT_RUN>"}
    },
    "new_capability": {
      "recall_at_10": {"report_field": "summary.new_capability.recall_at_10", "actual": null, "threshold": ">= 0.90", "status": "<PASS|FAIL|NOT_RUN>"},
      "negative_false_positive_rate": {"report_field": "summary.new_capability.negative_false_positive_rate", "actual": null, "threshold": "== 0.0", "status": "<PASS|FAIL|NOT_RUN>"},
      "latency_p95_ms": {"report_field": "summary.new_capability.latency_p95_ms", "actual": null, "threshold": "<= 300 lexical / 900 hybrid", "status": "<PASS|FAIL|NOT_RUN>"}
    }
  },
  "prompt_injection_leaks": {"report_field": "summary.prompt_injection.leaks", "actual": null, "threshold": "== 0", "status": "<PASS|FAIL>"},
  "gate_checks": {
    "new_capability_absolute": {"report_field": "gate.checks.new_capability_absolute", "status": "<PASS|FAIL|NOT_RUN>"},
    "latency_budget": {"report_field": "gate.checks.latency_budget", "status": "<PASS|FAIL|NOT_RUN>"},
    "prompt_injection_zero_leaks": {"report_field": "gate.checks.prompt_injection_zero_leaks", "status": "<PASS|FAIL>"},
    "hybrid_vector_leg": {"report_field": "gate.checks.hybrid_vector_leg", "status": "<PASS|FAIL|NOT_RUN>"}
  },
  "gate_status": "<PASS|FAIL|NOT_RUN>",
  "gate_reasons": [],
  "evidence_files": []
}
```

Set `status=FAIL` if any required threshold fails, `NOT_RUN` if any required
check is not run, and `PASS` only when every required check passes. Do not
promote a report to `PASS` by editing the JSON; fix the deployment or the
golden binding and rerun.

## 5. Performance validation

### 5.1 Benchmark command

`scripts/benchmark_deployment.py` wraps the tested benchmark in
`unified_context_core.evaluation.benchmark`. It uses the existing core config,
backend registry, policy pack, and `RetrievalPipeline` (the same retrieval path
as the golden harness) and writes content-safe JSON with query IDs, index
metadata, counts, and latency percentiles only. It never writes query text or
result bodies.

Show help and run a lexical benchmark:

```bash
python scripts/benchmark_deployment.py --help

python scripts/benchmark_deployment.py \
  --config "$UC_CONFIG" \
  --queries examples/validation/queries.example.json \
  --output "$UC_EVIDENCE/benchmark-lexical.json" \
  --mode lexical --limit 10 --repetitions 3 --concurrency 1 --warmup 1 \
  --json
```

Run a hybrid benchmark at moderate concurrency (use the deployment's
configured vector leg; a missing embedder reports `degraded_count` and
`status=DEGRADED` rather than claiming a hybrid pass):

```bash
python scripts/benchmark_deployment.py \
  --config "$UC_CONFIG" \
  --queries "$UC_QUERY_FILE" \
  --output "$UC_EVIDENCE/benchmark-hybrid-c4.json" \
  --mode hybrid --repetitions 5 --concurrency 4 --warmup 2 \
  --json
```

Options:

- `--queries`: golden-set JSON (its `queries` list), a JSON array of query
  objects or strings, a single query object with `query_text` or a single JSON
  string, or JSON Lines of query objects or strings. Query objects use `id`,
  `query_text`, and optional `limit`; plain strings receive deterministic
  `query-001`-style IDs. Duplicate or unsafe IDs, missing query text, empty files,
  invalid JSON, and bad numeric or choice options (including argparse usage
  errors) fail closed with exit code 2 and a content-safe JSON error object.
- `--limit`: caps per-query limits (1-50, default 10).
- `--repetitions`: measured passes over the query set (1-1000, default 1).
- `--concurrency`: concurrent workers, each with its own read-only reader and
  warmup (1-64, default 1).
- `--warmup`: discarded warmup requests per reader (0-1000, default 1). The
  first warmup request is timed as `cold_start_ms`; measured latency excludes
  warmup. The report records both `warmup_per_reader` (this option) and
  `warmup_requests` (total discarded requests actually executed across the
  main reader plus every active worker reader).
- `--mode`: `lexical` (forces the lexical pipeline) or `hybrid` (exercises the
  configured vector leg). The benchmark does not classify routes; use
  `golden run` for routing-aware accuracy.
- `--output`: writes the report to that path; the report is also emitted on
  stdout. Evidence paths must stay outside the repository.
- Exit code 0 means `status=OK`; 1 means `COMPLETED_WITH_ERRORS` or
  `DEGRADED`; 2 means invalid input or unavailable index/config.

### 5.2 Reported metadata and latency fields

Report shape:

```json
{
  "schema_version": "1.0.0",
  "harness": "deployment-benchmark-v1",
  "status": "OK",
  "backend": "<sqlite|postgres>",
  "mode": "<lexical|hybrid>",
  "index": {
    "build_id": "<BUILD_ID>",
    "document_count": 0,
    "chunk_count": 0,
    "turn_count": 0,
    "chunker_version": "<CHUNKER_VERSION>",
    "tokenizer_id": "<TOKENIZER_ID>",
    "policy_fingerprint": "<FINGERPRINT>",
    "storage_size_bytes": 0,
    "storage_size_method": "file_stat"
  },
  "benchmark": {
    "query_count": 0,
    "total_requests": 0,
    "executed_requests": 0,
    "success_count": 0,
    "error_count": 0,
    "errors_by_reason": {},
    "degraded_count": 0,
    "warmup_requests": 1,
    "warmup_per_reader": 1,
    "cold_start_ms": null,
    "cold_start_status": "<OK|ERROR|null>",
    "latency_ms": {"samples": 0, "min_ms": null, "p50_ms": null, "p95_ms": null, "p99_ms": null, "max_ms": null},
    "per_query": [
      {"id": "<QUERY_ID>", "samples": 0, "error_count": 0, "degraded_count": 0, "latency_ms": {"samples": 0, "min_ms": null, "p50_ms": null, "p95_ms": null, "p99_ms": null, "max_ms": null}}
    ]
  }
}
```

`index.storage_size_bytes` is the active SQLite file size when available and
`null` with `storage_size_method=unavailable` for other backends or paths.
For Postgres, record database/storage size from operator-approved backend
evidence alongside the report, not in committed files. `turn_count` is the
actual session-turn count when the reader exposes it, otherwise the metadata
session-turn count. `warmup_per_reader` is the configured per-reader warmup
count; `warmup_requests` is the total discarded warmup requests actually
executed (configured warmup times active readers: the main reader plus each
worker reader opened under `--concurrency`).

### 5.3 Warm/cold and concurrency procedure

- **Cold:** restart the deployment process/service (or open a fresh reader),
  then run the benchmark with `--warmup 1`; record `cold_start_ms` as the
  first-request latency and the measured `latency_ms` as warm latency.
- **Warm:** rerun the same command with the same index, mode, query file,
  repetitions, and concurrency. Do not change corpus or index between the two
  runs.
- **Concurrency:** run concurrency 1, 2, and 4 (never above the backend
  connection limit) with the same query file and repetitions. Each worker
  uses its own read-only reader and runs the configured warmup before its
  measured requests. Because warmup is per reader, total discarded
  `warmup_requests` exceeds `warmup_per_reader` when concurrency > 1; compare
  runs with the same `warmup_per_reader` and concurrency.
- **Error accounting:** `error_count` counts failed measured requests;
  `errors_by_reason` contains only error codes/exception class names;
  `degraded_count` counts responses with `degraded=true` (for example an
  unavailable vector leg). Latency samples include every measured request;
  compare error counts before comparing latency.

### 5.4 Baseline/candidate comparison template

Run the baseline before changing the deployment and the candidate after, with
the same query file, mode, concurrency, repetitions, and comparable scale.
Record build metadata and latency side by side:

```json
{
  "deployment": "<DEPLOYMENT_NAME>",
  "mode": "<lexical|hybrid>",
  "concurrency": 1,
  "repetitions": 3,
  "baseline": {
    "label": "<BASELINE_LABEL>",
    "build_id": "<BUILD_ID>",
    "document_count": 0,
    "chunk_count": 0,
    "turn_count": 0,
    "storage_size_bytes": 0,
    "build_duration_ms": null,
    "query_count": 0,
    "error_count": 0,
    "degraded_count": 0,
    "cold_start_ms": null,
    "p50_ms": null,
    "p95_ms": null,
    "p99_ms": null
  },
  "candidate": {
    "label": "<CANDIDATE_LABEL>",
    "build_id": "<BUILD_ID>",
    "document_count": 0,
    "chunk_count": 0,
    "turn_count": 0,
    "storage_size_bytes": 0,
    "build_duration_ms": null,
    "query_count": 0,
    "error_count": 0,
    "degraded_count": 0,
    "cold_start_ms": null,
    "p50_ms": null,
    "p95_ms": null,
    "p99_ms": null
  },
  "verdict": "<PASS|FAIL|NOT_RUN>",
  "notes": []
}
```

Record build duration from the section 2 timing or telemetry event and
document/chunk/turn counts from the build receipt, validation report, and
benchmark index block. Set `verdict=FAIL` on any latency regression against
the approved budget, any error count increase, or any degraded count when a
hybrid claim is required.

## 6. Security canary

Run synthetic secret/PII fixtures through every enabled ingestion adapter
(each enabled source kind/adapter, plus the MCP search surface) to prove
screening and output boundaries before accepting the deployment. Never use
real credentials, personal data, or production secrets for canaries, and
never commit canary inputs or outputs.

### 6.1 Build synthetic canary fixtures

Assemble canary values at runtime outside the repository (for example using
the same runtime-fragment pattern as `conformance/fixtures/generator.py`, or a
random operator-generated value) and store them in an operator-owned
file outside git and outside `$UC_EVIDENCE`. Use only shapes the shared
screening engine detects (`docs/SCREENING.md` categories: credentials,
secret-shaped assignments, government identifiers, and payment cards). Include
one fixture document per enabled source that contains:

- a synthetic credential-shaped value (a provider token such as `ghp_` or
  `github_pat_` followed by 16+ synthetic characters, or a
  `password:`/`token:`/`client_secret:` assignment of 8+ synthetic
  characters);
- a synthetic government-ID shape (`NNN-NN-NNNN` format) and a Luhn-valid
  synthetic payment-card number assembled at runtime; and
- a unique safe marker string used to confirm whether the record was
  indexed, excluded, or redacted without printing the secret.

Do **not** use an `example.test` email/contact value for strict or balanced
zero-match requirements: the shared screening engine has no email/contact
detector category and leaves such values unchanged in the searchable copy.
If you include a contact value as an observational fixture, document that it
is not screened and exclude it from strict/balanced raw-canary zero-match
checks.

Also add the synthetic canary values to the `prompt_injection.canary_tokens`
list in the operator golden set (outside git) and keep the safe probe queries
in `prompt_injection.queries`.

### 6.2 Run each screening preset

For each enabled adapter/source, run three separate synthetic builds using
copies of the config outside git with isolated work/index paths. Set the
screening options inside that source's `options` object (`sources[].options`),
not at the top level or on a policy scope:

| Preset | Config option (`sources[].options`) | Expected screening result | Index check |
| --- | --- | --- | --- |
| `strict` | `screening_preset: "strict"` | Matching document/conversation is excluded; exclusion counts are reported | Raw screened canary values absent from the index and searchable copy |
| `balanced` | `screening_preset: "balanced"` (or omitted from `sources[].options`; default is balanced) | Detected spans replaced with typed placeholders; residual scan clean | Raw screened canary values absent; placeholders/redaction counts present |
| `permissive+ack` | `screening_preset: "permissive"` and `screening_permissive_acknowledged: true` | Explicitly acknowledged bypass of redaction/shape scanning; known-secret handling and integrity checks still fail closed | Raw shape/PII values may exist in the acknowledged searchable copy by policy; reports/logs/telemetry must still contain zero raw values |

The runbook table option names are `sources[].options.screening_preset` and
`sources[].options.screening_permissive_acknowledged`. Only shared detector
categories in `docs/SCREENING.md` are screened; email/contact values are not a
detector category and are excluded from strict/balanced zero-match
expectations.

For each preset and adapter:

1. Validate the config and build a generation with the synthetic fixtures:
   `validate-config`, `index plan`, `index build`, `index validate`, and
   `index activate` into an isolated path. Confirm the content-safe build,
   plan, and validation reports contain counts and rule IDs only.
2. Query the safe marker through the active index and the MCP surface; confirm
   the response does not include raw canary values in errors, warnings,
   snippets, logs, or telemetry. For strict, expect the marker absent; for
   balanced, expect placeholders or safe remaining text; for permissive+ack,
   record the acknowledged policy behavior.
3. Run `golden run` with the canary golden set and confirm
   `summary.prompt_injection.leaks == 0`, `probe_errors == 0`, and
   `summary.comparable.negative_false_positive_rate` has not regressed.
4. Scan reports, logs, audit JSONL, telemetry output, and error surfaces for
   every raw screened canary value (detected credential/assignment/SSN/card
   shapes; exclude any unscreened contact/email observation) with a file-based
   search (for example `grep -R -F -f "$CANARY_FILE" "$UC_EVIDENCE"`). There
   must be zero matches in reports, logs, and telemetry. Keep the canary value
   file itself outside the evidence directory so the scan is meaningful.
5. For strict and balanced, scan the built index file for every raw screened
   canary value and require zero matches. For permissive+ack, scan for
   known-secret failures and record the acknowledged retention behavior
   explicitly. If the deployment's acceptance rule requires zero raw values in
   the index under every preset, mark permissive+ack as a policy exception and
   do not enable it for canary-bearing sources.

Record a content-safe matrix in `$UC_EVIDENCE/security-canary.json` with
`adapter`, `preset`, `permissive_acknowledged`, `excluded_count`,
`redaction_count`, `index_raw_canary_matches`, `report_raw_canary_matches`,
`log_raw_canary_matches`, `telemetry_raw_canary_matches`, and `status`. Never
include the canary values themselves.

## 7. Restore and rollback checks

### 7.1 Record the pre-change state and snapshot

```bash
python -m unified_context_core.cli index validate \
  --config "$UC_CONFIG" --active --json \
  > "$UC_EVIDENCE/active-before.json"
```

Record the active build ID, document/chunk counts, policy/config fingerprints,
and index file hash. Take a backend-native backup snapshot into an
operator-owned location. For SQLite, copy the entire active generation
directory (containing both `build-manifest.json` and `context_index.db`)
read-only to a restore target outside the repository, preserving the
generation directory mode `0700` and file modes (DB `0400`); do not copy only
the bare DB file. For Postgres, use the operator backup and restore tooling
described in `docs/OPERATIONS.md` (`ops restore-drill`,
`ops restore-receipt produce/validate`) against an approved target. Never test
restore by pointing the production config at a scratch database.

### 7.2 Restore verification (non-destructive)

1. Restore the snapshot into an isolated target (SQLite copied generation
   directory or approved Postgres restore database).
   The SQLite restore target must be a copied generation directory containing
   `build-manifest.json` alongside `context_index.db`, with preserved
   permissions (directory `0700`, DB `0400`). A bare copied DB file is not a
   valid restore target: validation fails with `MANIFEST_MISSING` and
   `DIRECTORY_MODE_UNSAFE`. Confirm the copy layout and modes before
   validating:
   ```bash
   export RESTORED_GENERATION="<COPIED_GENERATION_DIR>"
   test -f "$RESTORED_GENERATION/build-manifest.json"
   stat -c '%a' "$RESTORED_GENERATION"                          # expect 700
   stat -c '%a' "$RESTORED_GENERATION/context_index.db"          # expect 400
   ```
2. Validate the restored copy:
   `python -m unified_context_core.cli index validate --config "$UC_CONFIG"
   --index "$RESTORED_GENERATION/context_index.db" --json` (Postgres: validate
   the restored target through the operator restore tooling).
3. Confirm build ID, document count, chunk count, schema, integrity checks,
   and content/coverage fingerprints match the pre-change validation report.
4. Run a read-only `search` and `golden run` against a temporary config copy
   that points at the restored target; confirm the expected synthetic document
   is retrievable and no production config or active pointer was modified.
5. Confirm the original active index hash is unchanged after the restore
   check.
6. When pruning or activating a retained generation, confirm the restore
   receipt covers every affected store/realm and is valid for the build. A
   missing, expired, tampered, or uncovered receipt must block the prune; a
   first prune requires explicit authorization and must be rehearsed on a
   synthetic target first.

### 7.3 Rollback verification

Rollback flips the active pointer to an already-built generation; it does not
delete the candidate:

```bash
python -m unified_context_core.cli index rollback \
  --config "$UC_CONFIG" --work-dir "$UC_WORK" \
  --build-id "<PREVIOUS_BUILD_ID>" --json \
  > "$UC_EVIDENCE/index-rollback.json"

python -m unified_context_core.cli index validate \
  --config "$UC_CONFIG" --active --json \
  > "$UC_EVIDENCE/active-after-rollback.json"
```

After rollback, confirm `index validate --active` reports the previous build
ID, `health` is expected, `search` returns the synthetic probe, and the
candidate generation still exists side-by-side for re-promotion. Verify the
MCP surface sees the rolled-back build without restart if the deployment
supports live pointer refresh; otherwise restart through the operator service
procedure and repeat the smoke. Record the rollback check in
`$UC_EVIDENCE/rollback-check.json` with before/after build IDs and statuses.

## 8. Content-safe evidence and report checklist

Keep all operator evidence outside the repository. Evidence files must contain
only identifiers, counts, statuses, and metrics:

- [ ] `validate-config.json` — effective config, backend, policy scopes; no
      secrets, tokens, DSNs, or credentials.
- [ ] `index-plan.json`, `index-build.json`,
      `index-validate-generation.json`, `index-activate.json`,
      `index-validate-active.json` — build IDs, counts, fingerprints, durations,
      and validation booleans only.
- [ ] `health.json`, `search-smoke.json`, `mcp-smoke.json` — bounded statuses,
      IDs, tool names, latencies; no raw queries, dossier/excerpt/body fields,
      headers, or tokens. `search-smoke.json` must come from
      `scripts/search_smoke.py`, never from redirecting raw `search --json`
      output.
- [ ] `golden-validate.json`, `accuracy-*.json`, `accuracy-compare-*.json`,
      `accuracy-baseline.json` — URIs, IDs, aggregate metrics, gate checks; no
      raw prompts, document bodies, or secrets.
- [ ] `benchmark-*.json` — query IDs, index metadata, counts, latency
      percentiles, error codes; no raw query text or result bodies.
- [ ] `security-canary.json` — preset matrix counts and rule IDs only; canary
      values and synthetic fixture inputs are never stored in evidence.
- [ ] `active-before.json`, restore validation, `index-rollback.json`,
      `active-after-rollback.json`, `rollback-check.json` — build IDs, counts,
      hashes, and statuses; restore evidence records the copied generation
      directory contents (`build-manifest.json` and `context_index.db`) and
      the `0700`/`0400` mode check, not a bare DB copy.
- [ ] Final sign-off JSON with `deployment`, `validated_at`, `config_valid`,
      `accuracy_status`, `performance_status`, `security_canary_status`,
      `restore_rollback_status`, `gate_status`, and `evidence_files`.

Before handing off, run the repository sanitizer and check the diff:

```bash
python scripts/scan_sanitized.py --source-tree . \
  --json-report "$UC_EVIDENCE/source-sanitize.json"
git diff --check
```

Both commands must pass. Do not commit evidence, golden deployment sets,
query files with real data, canary values, adapter tokens, or environment
specific hostnames/absolute paths. If a deployment-specific golden set needs
to be referenced from a shared document, record the link request in the
handoff instead of editing shared docs.
