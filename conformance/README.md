# Synthetic conformance package

- `profiles/generic-v1.json` is exported from the core generic profile.
- `fixtures/` is a synthetic corpus (KB, workstream, and Git fixtures) plus
  synthetic retrieval/connector/policy fixture documents. It contains no
  private roots, live identifiers, or raw evidence.
- `backend-conformance.json` can be generated from a release tree with:

```bash
export RELEASE_ROOT=/path/to/unified-context-core-<version>
unified-context-core conformance run --suite backend --backend sqlite \
  --fixtures "$RELEASE_ROOT/conformance/fixtures" \
  --json-report "$RELEASE_ROOT/conformance/backend-conformance.json"
```

The command produces `suite=backend`, `backend=sqlite`,
`contract=storage-retrieval-v1`, and `status=PASS`. The current SQLite suite
has 22 cases (19 storage/retrieval cases plus chunk layer, text-search-config
equality, the core BM25 scorer, and vector contract/degradation cases); the
offline Postgres suite has 31 cases and reports
`execution_mode=offline-in-memory-fake` with a behavioral-model evidence
scope (JSONB/constraints/tsquery/vector/validate realism, not live PostgreSQL
correctness). The backend suite runs core activation and rollback and needs
no adapter package.

If release metadata is maintained for a distribution, regenerate it with
`scripts/build_release_metadata.py` after generating the report.
