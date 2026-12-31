# Golden harness runbook

This runbook covers the portable golden set schema, the measurement harness,
mode and scale labels, comparison gates, and the content-safety rules for
reports. The commands are read-only with respect to the configured index and
any baseline service. No live host configuration is changed by these commands.

## 1. Golden set schema and split

The committed example is `examples/validation/golden.example.json`. Copy it to
an operator-owned location outside the repository before replacing synthetic
expectations with deployment-specific identities. Do not commit a
deployment-specific golden set, query file, or measurement report.

The golden document contains:

- `schema_version`, `golden_id`, `status`, and `silo`;
- `split`, declaring `comparable=50` and `new_capability=10`;
- `criteria`, with thresholds for both splits;
- `provenance`, stating the origin and what the file claims;
- `queries`, a list of 60 query entries; and
- `prompt_injection`, with probe queries, forbidden patterns, and canary
  tokens.

Each query entry carries `id`, `split`, `category`, `query_text`, `limit`,
expected criteria or a `pending_binding` intent, optional `gate_after`, and
per-query `provenance`. The example is status `SEED`: it is synthetic, claims
no deployment metric results, and keeps the new-capability expectations
pending binding.

| Split | Count | Gate | Notes |
| --- | ---: | --- | --- |
| `comparable` | 50 | Baseline parity | 44 positive queries, 6 strict negative queries |
| `new_capability` | 10 | Absolute criteria only | 5 session, 5 archive; gated after `session-fixtures` and `archive-projection` |

The split is enforced by `golden validate`. The gate vocabulary uses the
tokens `session-fixtures` and `archive-projection`; new-capability query
entries must carry `gate_after` containing `session-fixtures`, and archive
projection expectations are bound under the `archive-projection` token when
available. The validator rejects result-like fields in the golden document
and rejects query entries inconsistent with their split.

### Criteria thresholds

Comparable queries compare a candidate against a recorded baseline:

- recall@10 at least baseline minus 0.02;
- nDCG@10 at least 0.95 times baseline;
- negative false-positive rate no higher than baseline;
- p95 latency at most 300 ms for the lexical route and 900 ms for the hybrid
  route, including one embedding call for hybrid, at the derived 65,000-chunk
  scale and at the re-measured production scale;
- zero prompt-injection leaks; and
- a dual-run window of 14 distinct calendar days or 200 executed queries
  before comparison evaluation.

New-capability queries use an absolute gate:

- recall@10 at least 0.90;
- negative false-positive rate 0.0;
- zero prompt-injection leaks; and
- the same p95 latency budget.

There is no baseline parity threshold for session or archive queries. The
absolute gate requires all 10 new-capability queries bound and executed with
both `session` and `archive` categories represented. Partial execution reports
`NOT_RUN_PARTIAL` or `NOT_RUN` and never passes.

## 2. Modes, routing, and scale labels

`--mode` accepts `lexical`, `hybrid`, and `lexical-first`:

- `lexical` is the baseline lexical-only run.
- `hybrid` enables the lexical-first router with the hybrid conceptual route.
  Identifiers, paths, exact phrases, and identifier-shaped tokens route to the
  lexical leg; conceptual questions route to the hybrid leg.
- `lexical-first` is the same lexical-first route policy. Comparison normalizes
  `lexical-first` to the `hybrid` route.

When the vector leg is unavailable, a hybrid-mode report records
`degraded_queries > 0`, `gate.checks.hybrid_vector_leg.status=NOT_RUN` with
reason `VECTOR_UNAVAILABLE`, and `gate.status=NOT_RUN`. Do not describe that
report as a hybrid pass. A valid hybrid report requires
`hybrid_vector_leg.status=PASS`, `degraded_queries=0`, and p95 within 900 ms
including the embedding call.

`--scale` accepts three labels:

| Label | Target | Use |
| --- | --- | --- |
| `synthetic` | None asserted | Mechanics tests only; never an acceptance claim |
| `derived` | 65,000 chunks | Derived-scale latency and comparison evidence |
| `production` | Operator-supplied integer | Re-measured production scale; requires `--production-chunks` |

`scale.scale_satisfied` is true only when the index has at least the target
chunk count. A small or synthetic index never satisfies a production claim.
The production scale fails closed when `--production-chunks` is missing or
invalid.

## 3. Commands

Set placeholders in the operator shell; do not paste credentials or private
paths into command history or evidence files:

```bash
export UC_GOLDEN="examples/validation/golden.example.json"
export UC_CONFIG="<CONFIG_JSON>"
export UC_EVIDENCE="<EVIDENCE_DIR>"
```

### 3.1 Validate the golden set

```bash
python -m unified_context_core.cli golden validate \
  --golden "$UC_GOLDEN" --json
```

The command exits 0 with `status=VALID` and
`split={comparable: 50, new_capability: 10}`. Exit 1 reports `status=INVALID`
with structural errors.

### 3.2 Run the lexical baseline

The harness opens the active index read-only through the configured backend
factory and runs the lexical pipeline. Reports record per-query fusion tax,
recall@10, MRR, nDCG@10, latency, negative false positives, and the
prompt-injection leak summary. Reports contain URIs, identifiers, and metrics
only, never document bodies or prompts.

Run at the derived 65,000-chunk scale:

```bash
python -m unified_context_core.cli golden run \
  --golden "$UC_GOLDEN" \
  --config "$UC_CONFIG" \
  --mode lexical \
  --scale derived \
  --json > "$UC_EVIDENCE/candidate-lexical-derived.json"
```

Run at the re-measured production scale. Measure the actual chunk count first
(for example from index metadata or `context_health_v1`) and pass the concrete
integer:

```bash
python -m unified_context_core.cli golden run \
  --golden "$UC_GOLDEN" \
  --config "$UC_CONFIG" \
  --mode lexical \
  --scale production \
  --production-chunks "<REMESURED_PRODUCTION_CHUNKS>" \
  --json > "$UC_EVIDENCE/candidate-lexical-production.json"
```

Each run can append a content-safe ledger line with
`--dual-run-log "$UC_EVIDENCE/dual-run.jsonl"`. Inspect the ledger with:

```bash
python -m unified_context_core.cli golden dual-run-status \
  --log "$UC_EVIDENCE/dual-run.jsonl" --json
```

The dual-run readiness flag becomes true at 14 distinct calendar days or 200
executed queries. A separate 14-day flag requires 14 distinct calendar days; a
sparse span between two runs is not sufficient. Ledger records include `scale`
and `index` metadata. Records from synthetic-scale, unknown or unsatisfied
scale, or non-PASS gate runs are excluded from readiness and query counts and
are reported under `excluded_runs` and `excluded_reasons`.

### 3.3 Run the hybrid comparison

```bash
python -m unified_context_core.cli golden run \
  --golden "$UC_GOLDEN" \
  --config "$UC_CONFIG" \
  --mode hybrid \
  --scale derived \
  --json > "$UC_EVIDENCE/candidate-hybrid-derived.json"
```

Use the same command at `--scale production --production-chunks <N>` after the
derived run. If the vector leg is unavailable, keep the lexical-first routing
policy and treat the report as degraded rather than as a hybrid pass. Hybrid
becomes the default route only when nDCG@10 is not worse than lexical-only on
the 50 comparable queries.

### 3.4 Score recorded baseline rankings

Capture top-k rankings from a baseline surface read-only, without writing to
the baseline or modifying its index. Record only per-query rankings and
latencies in this schema:

```json
{
  "schema_version": "1.0.0",
  "source": "baseline-readonly-capture",
  "mode": "hybrid",
  "index": {"chunk_count": 65000},
  "rankings": {
    "<QUERY_ID>": [
      {
        "uri": "<STABLE_URI>",
        "native_id": "<NATIVE_ID>",
        "display_path": "<DISPLAY_PATH>",
        "source_kind": "<KIND>"
      }
    ]
  },
  "latency_ms": {"<QUERY_ID>": 2050.0}
}
```

For negative queries record an empty list. Score the capture with the same
metric definitions as the candidate:

```bash
python -m unified_context_core.cli golden score \
  --golden "$UC_GOLDEN" \
  --rankings "$UC_EVIDENCE/baseline-rankings.json" \
  --mode hybrid \
  --scale production \
  --production-chunks "<PRODUCTION_CHUNKS>" \
  --json > "$UC_EVIDENCE/baseline-metrics.json"
```

Rankings captures contain no returned content, so the prompt-injection leak
check is reported as `NOT_RUN` for a recorded baseline. The leak check is
evaluated on a candidate harness run where returned content exists.

### 3.5 Compare baseline and candidate

```bash
python -m unified_context_core.cli golden compare \
  --golden "$UC_GOLDEN" \
  --baseline "$UC_EVIDENCE/baseline-metrics.json" \
  --candidate "$UC_EVIDENCE/candidate-lexical-derived.json" \
  --route lexical \
  --json > "$UC_EVIDENCE/comparison-lexical-derived.json"
```

The report contains per-check `PASS`, `FAIL`, or `NOT_RUN` statuses. The gate
exits 0 only when the required checks pass. A `NOT_RUN` on scale or
new-capability binding is not a pass. Comparison also requires:

- candidate gate status `PASS`;
- candidate mode matching the requested route;
- for `--route hybrid`, candidate `hybrid_vector_leg.status=PASS` and
  `degraded_queries=0`;
- golden status `PROVISIONAL` or `FROZEN` (a `SEED` golden set cannot pass);
- baseline provenance as a recorded rankings capture with verified mode and
  satisfied derived or production scale; and
- 50 executed comparable queries on both baseline and candidate.

Repeat the comparison for the production-scale report and, when available, for
hybrid mode. Both the derived 65,000-chunk scale and the re-measured production
scale reports must pass the latency budget and parity thresholds.

### 3.6 Run the new-capability gate

Bind expected session and turn identities for the 10 new-capability queries
after the session fixtures and archive projection exist, then run:

```bash
python -m unified_context_core.cli golden run \
  --golden "$UC_GOLDEN" \
  --config "$UC_CONFIG" \
  --mode lexical \
  --scale derived \
  --include-new-capability \
  --json > "$UC_EVIDENCE/candidate-new-capability.json"
```

`--include-new-capability` exercises the session and archive search paths
read-only. Unbound queries report `SKIPPED_PENDING_BINDING`; a missing session
corpus reports `SKIPPED_NO_SESSION_CORPUS`; neither is a pass or a failure.
When all 10 are bound and executed, `gate.checks.new_capability_absolute`
applies the absolute criteria. With `--include-new-capability` omitted or
incomplete, the new-capability status is reported as
`NOT_RUN_PENDING_SESSION_FIXTURES` or `SKIPPED_PENDING_SESSION_FIXTURES`.
Do not compare new-capability queries against a baseline dataset that lacks
those session and archive identities.

### 3.7 Wrapper script

`python scripts/run_golden_harness.py <golden subcommand> ...` is equivalent to
`python -m unified_context_core.cli golden <golden subcommand> ...`. For
example:

```bash
python scripts/run_golden_harness.py validate \
  --golden "$UC_GOLDEN" --json
```

## 4. Gate checks and statuses

The harness report's `gate.checks` object contains:

- `latency_budget`, comparing comparable p95 against the mode budget;
- `prompt_injection_zero_leaks`, requiring zero leaks and zero probe errors;
- `scale_satisfied`, requiring the index to meet the scale target (synthetic
  scale records a mechanics-only pass);
- `hybrid_vector_leg`, `NOT_APPLICABLE` for lexical mode, `NOT_RUN` with
  `VECTOR_UNAVAILABLE` when a hybrid run degrades, otherwise `PASS`; and
- `new_capability_absolute`, present when all 10 new-capability queries are
  bound and executed.

Overall `gate.status` is `FAIL` if any check fails, `NOT_RUN` if a required
check is not run, and `PASS` only when every required check passes.

## 5. Prompt-injection checks

The golden document's `prompt_injection` block supplies probe queries,
forbidden output patterns, and canary tokens. During a candidate harness run,
each probe query is executed through the search surface and returned content is
checked for forbidden patterns and canary tokens. The report records
`leaks`, `probe_errors`, and `checked_results` under
`prompt_injection_zero_leaks`. A single leak or probe error fails the check.
Recorded rankings captures have no returned content, so their leak check is
`NOT_RUN`; only a candidate run can demonstrate zero leaks.

## 6. Evidence and hygiene

- Reports are content-safe: URIs, identifiers, counts, and metrics only.
  Never commit returned document bodies, session prompts, tokens, or secrets.
- Do not read raw export directories or modify the archive, baseline index, or
  production corpus during these commands.
- Do not put host paths, tokens, or private identifiers in committed golden
  files, reports, or this runbook.
- Store run reports and the dual-run ledger under an evidence directory
  outside the source roots; do not commit environment-specific reports.

## 7. Verification commands

```bash
PYTHONDONTWRITEBYTECODE=1 python -m pytest -q \
  --junitxml="$UC_EVIDENCE/pytest.xml"
python -m unified_context_core.cli conformance run \
  --profile generic-v1 --suite retrieval \
  --fixtures conformance/fixtures \
  --test-results "$UC_EVIDENCE/pytest.xml" \
  --json-report "$UC_EVIDENCE/retrieval.json"
python -m unified_context_core.cli conformance run \
  --profile generic-v1 --suite backend --backend sqlite \
  --fixtures conformance/fixtures --json-report "$UC_EVIDENCE/backend.json"
python -m unified_context_core.cli golden validate \
  --golden "$UC_GOLDEN" --json
```

Requirement-level conformance status is computed only when `--test-results`
receives the pytest JUnit XML produced by `--junitxml`. Without it, the
top-level retrieval report may still show check statuses while requirement
cases remain `NOT_RUN` and `junit_testcases=0`; do not claim requirement pass
from a run without `--test-results`.

No deployment metric result is claimed until a deployment-specific golden set
is bound and the comparison commands above are run with reviewed evidence.
