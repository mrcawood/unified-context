# Reduction dry-run review and enablement

Reduction stays disabled by default:

```json
{
  "reduction": {
    "enabled": false,
    "dry_run": true,
    "policy_ref": null,
    "max_reason_samples": 0
  }
}
```

The Gmail and ChatGPT incumbent YAML policies are ported as data:

- `gmail-default-v1.json` — Gmail default rule pack
- `chatgpt-default-v1.json` — ChatGPT conversation-archive rule pack

Both load through `JsonRuleReductionPolicy` and never contain raw content.
The `policy_fingerprint` commits to the full rule-pack document, including
`thresholds`, `content_class_rules`, `tier_mapping_rules`, and
`indexing_rules`; editing any configured section changes the fingerprint.
Sensitivity and risk matching moved into the shared screening engine
(`docs/SCREENING.md`); `chatgpt-default-v1.json` retains relevance reduction
rules only. The JSON rule engine currently evaluates only `rules` and the
default fields, so the other sections are fingerprinted configuration data,
not enforced matcher logic.

## Dry-run review (before enabling)

Review is an operator gate. No live corpus is included in this repository.

1. Run a dry run over a synthetic or approved local sample:

   ```bash
   unified-context-core ops reduction-dry-run \
     --policy examples/reduction/gmail-default-v1.json \
     --records /path/to/approved-records.json \
     --max-reason-samples 16 --json
   ```

   `--records` is a JSON array of content-safe rule inputs. The output is a
   content-safe plan with counts and class/reason tallies only; it never
   includes record bodies or queries. Dry-run fields are unambiguous:
   `configured_enabled: false`, `plan_enabled: true`, `dry_run: true`,
   `enforced: false`, `operator_gate_required: true`. Provenance fields
   `synthetic_only` and `live_dry_run` are included: pass `--synthetic-only`
   for synthetic fixtures, otherwise the approved-sample run reports
   `synthetic_only: false`, `live_dry_run: "RUN"` (override with
   `--live-dry-run LABEL`).

2. Review the plan: total/eligible/excluded counts, class counts, reason
   counts, reason samples (token grammar, at most 16), and policy
   fingerprint. Persist the review decision content-safely:

   ```bash
   unified-context-core ops reduction-review-record \
     --report "$UC_DRY_RUN_REPORT" --output "$UC_REVIEW_ARTIFACT" \
     --operator "$UC_OPERATOR" --operator-review REVIEWED --json
   ```

   The artifact carries `synthetic_only`/`live_dry_run` from the report;
   `--input-provenance synthetic|live` and `--live-dry-run` are explicit
   overrides. Recording a review never enables reduction.

3. Only after review, apply the enablement config text in
   `config.reduction-enable.txt` to the live config. This repository ships
   text only; does not apply it to a live host. Production review remains
   explicitly operator-blocked until an operator records a review over the
   real/approved sample.

The committed synthetic fixture dry run is recorded in
`dry-run-review.synthetic.json` as `PENDING_OPERATOR_REVIEW` with
`synthetic_only: true`; it is not a production review and does not enable
reduction.

Raw ChatGPT export ingest reuses the `chatgpt-default-v1` pack but has
its own signed PII review gate and excluded-path controls. See
`docs/RAW-CHATGPT-INGEST.md` and `examples/raw_chatgpt/README.md`;
live raw ingest remains operator-blocked.
