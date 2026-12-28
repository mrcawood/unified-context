# Synthetic validation examples

These files are portable, synthetic examples for validating a new deployment.
They contain no user data, real credentials, hostnames, or deployment paths.

## Files

- `golden.example.json` — a 50 comparable plus 10 new-capability golden set
  that passes the existing validator
  (`python -m unified_context_core.cli golden validate --golden
  examples/validation/golden.example.json --json`). It is status `SEED` and
  claims no production metric results. The new-capability expectations are
  deliberately `pending_binding`.
- `queries.example.json` — a small query file for the performance benchmark
  (`scripts/benchmark_deployment.py`). It exercises the query-file loader and
  is safe to use for smoke measurements; it is not an accuracy golden set.

## Replace with a deployment-specific set outside git

Do not edit these examples to contain real data and do not commit a
deployment-specific golden set, query file, or measurement report. Instead:

1. Copy `golden.example.json` to an operator-owned location outside the
   repository, for example a path under your evidence directory.
2. Replace the positive expectations with identities from the deployment
   corpus (stable URI, native ID, display path, source kind, session ID, turn
   URI, or marker). Bind the 10 new-capability queries when session/archive
   fixtures exist; keep `criteria` and the 50/10 split unless the deployment
   has its own approved criteria.
3. Update `golden_id`, `silo`, `status`, and `provenance.metrics_claim` to
   describe the deployment set honestly. Do not add result-like fields to the
   golden document; the validator rejects them.
4. Validate the copy before use:

   ```bash
   python -m unified_context_core.cli golden validate \
     --golden "$UC_GOLDEN" --json
   ```

5. Pass the copy to the commands in `docs/DEPLOYMENT-VALIDATION.md` with
   `--golden "$UC_GOLDEN"`. Keep all reports under `$UC_EVIDENCE` outside the
   repository.

For benchmark queries, either point `--queries` at a golden-set copy (its
`queries` list is accepted) or create a separate operator file with synthetic
or deployment-approved query text. Query text is used only for the search
call and is never written to the benchmark report.
