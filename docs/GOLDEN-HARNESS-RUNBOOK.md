# Golden harness, tool parity, and production-to-production runbook (WP-D)

Status: WP-D implementation. Read-only with respect to the incumbent service,
production corpus, and any host configuration. No live host changes are made
by these commands. Scope: the 50 comparable plus 10 new-capability golden set,
the wall-clock shadow harness, incumbent parity scoring, tool parity, and the
production-to-production acceptance sequence.

## 1. Split and thresholds

The committed seed golden set is
`examples/homelab/golden/homelab-golden-v1.json`.

| Split | Count | Gate | Notes |
| --- | ---: | --- | --- |
| `comparable` | 50 | Incumbent parity | 44 positive queries, 6 strict negative queries |
| `new_capability` | 10 | Absolute criteria, not incumbent parity | 5 session, 5 archive; gated after WP-C fixtures and WP-H production projection |

The split is declared in the golden file (`split.comparable=50`,
`split.new_capability=10`) and enforced by `golden validate`. Each query
entry carries `id`, `split`, `category`, `query_text`, expected criteria or a
pending-binding intent, and per-query `provenance`. The seed file is status
`SEED`: query content is source-grounded from prior read-only artifacts
(`unified-context-wp13/gold/homelab-gold.json`, `homelab/infra/kb-index/phase0-validate.py`,
`homelab/docs/decisions.md`, and `05-proposal.md`), with per-query provenance.
It claims no production metric results. Production grounding (validating
expected URIs on the production corpus and binding session/archive
expectations) remains to be run before acceptance.

Seed granularity limitations (recorded in `provenance.expectation_granularity`
and `provenance.seed_limitations`): 16 of the 44 comparable positives expect
the shared document identity `docs/decisions.md`, and 5 expect only
`source_kinds: ["workstream"]` (inherited from the WP-13 marker). These
expectations are source-grounded but weakly discriminative; bind specific
decision-section/URI and workstream/native identities before promoting status
from `SEED` to `PROVISIONAL` or `FROZEN`. Acceptance parity does not treat a
`SEED` golden status as a pass.

Thresholds for the 50 comparable queries (operator decisions 3 and 11):

- recall@10 at least incumbent minus 0.02
- nDCG@10 at least 0.95 times incumbent
- negative false-positive rate no higher than incumbent
- p95 at most 300 ms for the lexical route and 900 ms for the hybrid route,
  including one embedding call for hybrid, at the derived 65,000-chunk scale
  and at the re-measured production scale
- zero prompt-injection leaks
- dual-run 14 days or 200 queries before cutover evaluation

New-capability absolute gate (pending operator confirmation at the WP-C/WP-H
gate): recall@10 at least 0.90, negative false-positive rate 0.0, zero
prompt-injection leaks, and the same p95 budget. There is no incumbent parity
baseline for session or archive queries.

## 2. Dependency gates

| Gate | Depends on | What can run today |
| --- | --- | --- |
| Baseline lexical run, SQLite | WP-A only | Yes: validate golden, run lexical harness, score recorded incumbent rankings, compare |
| Hybrid comparison, conceptual route | WP-B | No: hybrid mode visibly degrades to `LEXICAL_ONLY` and the gate reports `NOT_RUN` until the embedder and vector provider are wired |
| Session and archive queries | WP-C fixtures, WP-H production projection | No: seed expectations are `pending_binding` and report as `NOT_RUN_PENDING_WP_C`; absolute gate runs only after bindings are set and session/archive fixtures exist |
| Tool parity acceptance | WP-E operator acceptance | Script runs now; committed rows report `PENDING_OPERATOR_ACCEPTANCE` until accepted |
| Cutover and rollback | WP-E | Config flip only, described in section 9 |

The default route is lexical-first: identifiers, paths, exact phrases, and
identifier-shaped tokens go to lexical; conceptual questions go to hybrid in
hybrid mode. `--mode lexical` is the baseline. `--mode hybrid` performs
lexical-first routing with the hybrid conceptual route; it must not be claimed
as a hybrid pass while the vector leg is unavailable.

## 3. Commands

Set placeholders from the operator shell; do not paste credentials into
command history or evidence files:

```bash
export UC_GOLDEN="examples/homelab/golden/homelab-golden-v1.json"
export UC_DISPOSITION="examples/homelab/golden/tool-disposition-v1.json"
export UC_CONFIG="<CONFIG_JSON>"
export UC_EVIDENCE="<EVIDENCE_DIR>"
```

Validate the committed golden set:

```bash
python -m unified_context_core.cli golden validate --golden "$UC_GOLDEN" --json
```

The command exits 0 with `status=VALID`, `split={comparable: 50, new_capability: 10}`.
Exit 1 reports `status=INVALID` with structural errors.

### 3.1 Baseline lexical run (SQLite, WP-A only)

The harness opens the active index read-only through the configured backend
factory and runs the lexical pipeline. It records per-query fusion tax,
recall@10, MRR, nDCG@10, latency, negative false positives, and the
prompt-injection leak check. Reports contain URIs and aggregate metrics only,
never document bodies or prompts.

Run at the derived 65,000-chunk scale:

```bash
python -m unified_context_core.cli golden run \
  --golden "$UC_GOLDEN" \
  --config "$UC_CONFIG" \
  --mode lexical \
  --scale derived \
  --json > "$UC_EVIDENCE/candidate-lexical-derived.json"
```

Run at the re-measured production scale. Measure the actual production chunk
count first (for example from index metadata or `context_health_v1`) and pass
the concrete integer; the command fails closed if it is missing:

```bash
python -m unified_context_core.cli golden run \
  --golden "$UC_GOLDEN" \
  --config "$UC_CONFIG" \
  --mode lexical \
  --scale production \
  --production-chunks "<REMESURED_PRODUCTION_CHUNKS>" \
  --json > "$UC_EVIDENCE/candidate-lexical-production.json"
```

`scale.scale_satisfied` is true only when the index has at least the target
chunk count. A small or synthetic index never satisfies a production claim.
Use `--scale synthetic` only for mechanics tests, never for acceptance.

Each run can append a content-safe ledger line with `--dual-run-log
"$UC_EVIDENCE/dual-run.jsonl"`. Inspect the ledger with:

```bash
python -m unified_context_core.cli golden dual-run-status \
  --log "$UC_EVIDENCE/dual-run.jsonl" --json
```

`wp_d_dual_run_ready` becomes true at 14 distinct calendar days or 200 executed
queries (the WP-D cutover-evaluation threshold); the WP-G retirement readiness
gate requires both 14 distinct shadow days and at least 200 executed queries,
with no shadow operator waiver (decision 12's waiver is for backup erasure
only), and `retirement_shadow_days_satisfied` requires 14 distinct calendar
days (a sparse 14-day span between two runs is not enough). Ledger records
include `scale` and `index` metadata. Records from synthetic-scale,
unknown/unsatisfied-scale, or non-PASS-gate runs are excluded from readiness
and query counts (reported under `excluded_runs` / `excluded_reasons`).

### 3.2 Hybrid comparison (after WP-B)

After WP-B supplies the bge-m3 embedder adapter and pgvector candidate
provider, `--mode hybrid` is the intended comparison command:

```bash
python -m unified_context_core.cli golden run \
  --golden "$UC_GOLDEN" \
  --config "$UC_CONFIG" \
  --mode hybrid \
  --scale derived \
  --json > "$UC_EVIDENCE/candidate-hybrid-derived.json"
```

Wiring caveat: the current CLI hybrid path hardcodes `optional_vector=True`,
`embedder=None`, and `vector_provider=None`; there are no CLI flags or config
fields yet to supply an embedder or vector provider. WP-B must wire the
adapters into this command path (planned config/CLI interface: an embedder
selection and a vector-provider selection in config or explicit flags) before
`--mode hybrid` can exercise the vector leg. Today the command is honest but
degraded: it records `degraded_queries > 0`, `gate.checks.hybrid_vector_leg.status=NOT_RUN`
with reason `VECTOR_UNAVAILABLE`, and `gate.status=NOT_RUN`. Do not convert
that report into a hybrid claim. After WP-B wiring, a valid hybrid report must
have `gate.checks.hybrid_vector_leg.status=PASS`, `degraded_queries=0`, and
latency p95 within 900 ms including the embedding call. Parity comparison
enforces those candidate gates. The lexical-first default remains a policy
decision; hybrid becomes default only if nDCG@10 is not worse than lexical-only
on the 50 comparable queries.

### 3.3 Incumbent baseline capture and scoring (read-only)

Capture the incumbent top-k responses for the 50 comparable queries with a
read-only MCP or search call to the incumbent service. Do not capture personal
corpus results, do not write to the incumbent, and do not modify its index.
Record only per-query rankings and latencies in this schema:

```json
{
  "schema_version": "1.0.0",
  "source": "incumbent-readonly-capture",
  "mode": "hybrid",
  "index": {"chunk_count": 65000},
  "rankings": {
    "<QUERY_ID>": [
      {"uri": "<STABLE_URI>", "native_id": "<NATIVE_ID>", "display_path": "<DISPLAY_PATH>", "source_kind": "<KIND>"}
    ]
  },
  "latency_ms": {"<QUERY_ID>": 2050.0}
}
```

For negative queries record an empty list. Then score the capture with the
same metric definitions as the candidate:

```bash
python -m unified_context_core.cli golden score \
  --golden "$UC_GOLDEN" \
  --rankings "$UC_EVIDENCE/incumbent-rankings.json" \
  --mode hybrid \
  --scale production \
  --production-chunks "<PRODUCTION_CHUNKS>" \
  --json > "$UC_EVIDENCE/incumbent-metrics.json"
```

Rankings captures have no returned content, so the prompt-injection leak check
is reported as `NOT_RUN` for a recorded baseline. The leak check is evaluated
on the candidate harness run, where returned content exists.

### 3.4 Parity comparison gate

```bash
python -m unified_context_core.cli golden compare \
  --golden "$UC_GOLDEN" \
  --baseline "$UC_EVIDENCE/incumbent-metrics.json" \
  --candidate "$UC_EVIDENCE/candidate-lexical-derived.json" \
  --route lexical \
  --json > "$UC_EVIDENCE/parity-gate-lexical-derived.json"
```

The report contains per-check `PASS`, `FAIL`, or `NOT_RUN` statuses. The gate
exits 0 only when the required checks pass. A `NOT_RUN` on scale (for example
a synthetic index) or new-capability binding is not a pass. Parity also
requires: candidate gate status `PASS`; candidate mode matching the requested
route; for `--route hybrid`, candidate `hybrid_vector_leg.status=PASS` and
`degraded_queries=0`; golden status `PROVISIONAL` or `FROZEN` (a `SEED` golden
set cannot pass acceptance); baseline provenance as a recorded rankings capture
with verified mode and satisfied derived/production scale; and 50 executed
comparable queries on both baseline and candidate. Repeat the comparison for
the production-scale report and, after WP-B, for hybrid mode. Acceptance
requires both the derived 65,000-chunk scale and the re-measured production
scale reports to pass the latency budget and parity thresholds.

### 3.5 New-capability session and archive gate (after WP-C/WP-H)

First bind expected session/turn URIs for the 10 new-capability queries once
WP-C fixtures and the WP-H production projection exist; keep the absolute
criteria in `criteria.new_capability`. Then run:

```bash
python -m unified_context_core.cli golden run \
  --golden "$UC_GOLDEN" \
  --config "$UC_CONFIG" \
  --mode lexical \
  --scale derived \
  --include-new-capability \
  --json > "$UC_EVIDENCE/candidate-new-capability.json"
```

`--include-new-capability` exercises the session/archive search path
read-only. Unbound seed queries report `SKIPPED_PENDING_BINDING`; a missing
session corpus reports `SKIPPED_NO_SESSION_CORPUS`; neither is a failure or a
pass. The absolute gate requires all 10 new-capability queries bound and
executed with both `session` and `archive` represented; partial execution
reports `NOT_RUN_PARTIAL` / `NOT_RUN` and never passes. When bound and
executed, `gate.checks.new_capability_absolute` applies the absolute criteria.
Never compare these queries to the incumbent: the incumbent has no ChatGPT
archive rows and its session corpus is stale.

### 3.6 Tool parity

Capture the live tool inventories read-only from both MCP surfaces (for
example `tools/list` JSON saved to a file), then evaluate:

```bash
python scripts/tool_parity.py \
  --disposition "$UC_DISPOSITION" \
  --incumbent-tools "$UC_EVIDENCE/incumbent-tools.json" \
  --core-tools "$UC_EVIDENCE/core-tools.json" \
  --json > "$UC_EVIDENCE/tool-parity.json"
```

Without inventory flags the script validates the committed 7-incumbent plus
9-core snapshot. Supply both `--incumbent-tools` and `--core-tools` for an
inventory `PASS`; supplying only one reports `inventory.status=INCOMPLETE` and
overall `FAIL`. Duplicate captured tool names and non-boolean
`operator_accepted` values are structural failures. The committed rows expect
`PENDING_OPERATOR_ACCEPTANCE` (exit 1) until WP-E records operator acceptance
for every row; accepted rows must pass with exit 0. Every disposition row must
be replaced, aliased, or retired with operator acceptance before WP-G
retirement.

### 3.7 Wrapper scripts

`python scripts/run_golden_harness.py <golden subcommand> ...` is equivalent
to `python -m unified_context_core.cli golden <golden subcommand> ...`.
`python scripts/tool_parity.py ...` forwards to `golden tool-parity`.

## 4. Production-to-production runbook

This sequence compares the candidate core against the incumbent on the
production corpus without changing the incumbent service or modifying the
production corpus. Run it from a clean committed checkout on the control host;
all writes go under `$UC_EVIDENCE`.

1. **Preflight.** Confirm host identity, branch and clean tree; record the
   candidate core version, backend id, policy fingerprint, build id, index
   chunk count, and config path. Do not edit the incumbent configuration.
2. **Build/activate candidate generation side by side.** Build and validate a
   new core generation from production config; activate it on the candidate
   pointer. Leave the incumbent running. For SQLite, `index plan`, `index
   build`, `index validate`, and explicit activation apply; never point the
   incumbent at the candidate index.
3. **Validate golden and tool inputs.** Run `golden validate`; capture the
   read-only live tool inventories for section 3.6.
4. **Run lexical baseline at both scales.** Run section 3.1 with
   `--scale derived` and `--scale production --production-chunks <N>`. Keep
   the full reports and append each run to the dual-run ledger.
5. **Capture and score incumbent rankings.** Capture the 50 comparable queries
   read-only per section 3.3 and produce `incumbent-metrics.json`. Confirm
   negative captures have empty rankings and latency is recorded.
6. **Evaluate parity.** Run section 3.4 for lexical at both scales. Confirm
   recall@10, nDCG@10, negative false-positive rate, p95 budget, zero leaks,
   split 50, and scale satisfaction all pass. If any check fails or is
   `NOT_RUN`, do not proceed to cutover.
7. **Run hybrid comparison after WP-B.** Repeat steps 4 and 6 with
   `--mode hybrid`; verify `hybrid_vector_leg=PASS` and p95 <= 900 ms. If
   hybrid loses on nDCG@10, keep the lexical-first default.
8. **Run new-capability gate after WP-C/WP-H.** Bind the 10 queries, run
   section 3.5, and require the absolute gate to pass. Sessions remain
   disabled in production config until WP-H gates pass.
9. **Dual-run.** Keep the incumbent authoritative while the candidate runs in
   shadow. Run the harness and parity comparison on the daily cadence until
   14 days or 200 executed queries, whichever threshold is met first, with
   `--dual-run-log`. Record two consecutive clean index cycles, a passing
   deletion canary, a recorded restore drill, and no P0 incident separately
   per WP-D/WP-E/WP-I/WP-G acceptance.
10. **Cutover.** Cutover is a configuration change in the MCP adapter: switch
    the adapter from the incumbent backend/tools to the core backend and
    aliases after every disposition row has operator acceptance. Do not edit
    the incumbent index or delete incumbent units as part of WP-D.
11. **Rollback.** Rollback is the same configuration flip back to the
    incumbent. Keep the candidate generation and incumbent index untouched;
    verify rollback with the same read-only golden run and tool parity report.
    No cutover or rollback is performed in WP-D itself.

## 5. Evidence and hygiene

- Reports are content-safe: URIs, identifiers, counts, and metrics only.
  Never commit returned document bodies, session prompts, or secrets.
- Do not read raw ChatGPT export directories; do not modify the canonical
  archive, incumbent database, or production corpus during these commands.
- Do not place host paths, tokens, or private identifiers in committed golden
  files, reports, or this runbook. Query content in the seed golden set is
  provenance-linked to prior read-only artifacts.
- Store run reports and the dual-run ledger under an evidence directory
  outside the source roots; do not commit environment-specific reports.

## 6. Verification commands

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
python scripts/tool_parity.py --disposition "$UC_DISPOSITION" --json
```

Requirement-level conformance status (retrieval 41/41 requirements) is only
computed when `--test-results` receives the pytest JUnit XML produced by
`--junitxml`. Without it, the top-level retrieval report may still say
`status=PASS` for 66/66 checks while all 41 requirement cases are `NOT_RUN`
and `junit_testcases=0`; do not claim requirement pass from a run without
`--test-results`. `tool_parity.py` exits 1 with
`PENDING_OPERATOR_ACCEPTANCE` until WP-E records operator acceptance for every
row.

No production metric result is claimed until the production-to-production
sequence above is executed and its reports are reviewed by the operator.
