# Synthetic conformance package

- `profiles/generic-v1.json` is exported from the core generic profile.
- `fixtures/` is a synthetic corpus (KB, workstream, and Git fixtures) plus
  synthetic retrieval/connector/policy fixture documents. It contains no
  private roots, live identifiers, or raw evidence.
- `backend-conformance.json` is **generated after export** by WP-10 using:

```bash
export HANDOVER=/path/to/unified-context-core-1.0.0
unified-context-core conformance run --suite backend --backend sqlite --fixtures "$HANDOVER/conformance/fixtures" --json-report "$HANDOVER/conformance/backend-conformance.json"
```

The command must produce `suite=backend`, `backend=sqlite`,
`contract=storage-retrieval-v1`, and `status=PASS`. The current SQLite suite
has 22 cases (19 storage/retrieval cases plus chunk layer, text-search-config
equality, Postgres BM25 scorer, and vector contract/degradation cases); the
offline Postgres suite has 31 cases and reports
`execution_mode=offline-in-memory-fake` with a behavioral-model evidence
scope (JSONB/constraints/tsquery/vector/validate realism, not live PostgreSQL
correctness). The handover contains
only the core wheel, so the backend suite runs core activation/rollback and
reports the legacy-adapter old-binary sub-check as `NOT_RUN`
(`adapter_status=NOT_INSTALLED`) when the Dell adapter is absent; no adapter
wheel is needed.

The exporter allowlists that path and records it as generated after export;
it does not create or fabricate the report. After generation, run
`export_handover.py --finalize-generated conformance/backend-conformance.json`
to refresh `manifest.json` and `SHA256SUMS`.
