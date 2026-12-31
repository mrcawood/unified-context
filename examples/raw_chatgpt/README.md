# Raw ChatGPT reduced ingest

This directory holds an operator runbook and config text for the reduced raw
ChatGPT ingest. It contains no raw exports, no PII, and no signing key. The
core runbook is `docs/RAW-CHATGPT-INGEST.md`.

Scope and exclusions are fixed:

- run only after the archive and session gates pass and only under
  `examples/reduction/chatgpt-default-v1.json`;
- raw zips, `User Online Activity`, `Financial`, and `User Profile` stay
  unindexed and local and are never opened;
- a signed approved PII review artifact is required before any write;
- no raw zip is indexed; emitted archive citations must verify.

## Operator review/approval and enablement commands

Set placeholders in the operator shell; paths and key files stay private.

```bash
export UC_RAW_POLICY="examples/reduction/chatgpt-default-v1.json"
export UC_RAW_EXPORT_ROOT="/path/to/approved-raw-export"
export UC_REDUCED_ARCHIVE="/path/to/reduced-raw-chatgpt-archive"
export UC_RAW_PLAN="/path/to/raw-chatgpt-plan.json"
export UC_PII_REVIEW="/path/to/pii-review.json"
export UC_PII_KEY_FILE="/path/to/pii-review.key"
export UC_OPERATOR="operator"
```

Create/keep the operator key private (`umask 077`, file mode exactly `0600`
or `0400`, at least 16 bytes, never git). Review and ingest use the real
clock; there is no `--now` CLI override. Then:

```bash
# 1. Preflight (metadata only; excluded paths never opened)
unified-context-core ops raw-chatgpt preflight \
  --root "$UC_RAW_EXPORT_ROOT" --policy "$UC_RAW_POLICY" --json

# 2. Content-safe plan / dry run over the approved sample
unified-context-core ops raw-chatgpt plan \
  --root "$UC_RAW_EXPORT_ROOT" --policy "$UC_RAW_POLICY" \
  --max-reason-samples 16 --live-dry-run RUN --json > "$UC_RAW_PLAN"

# 3. Operator PII review + signed approval
unified-context-core ops raw-chatgpt review-record \
  --report "$UC_RAW_PLAN" --output "$UC_PII_REVIEW" \
  --operator "$UC_OPERATOR" --approval APPROVED \
  --key-file "$UC_PII_KEY_FILE" --ttl-seconds 86400 --json

# 4. Ingest dry run (writes nothing)
unified-context-core ops raw-chatgpt ingest \
  --root "$UC_RAW_EXPORT_ROOT" --policy "$UC_RAW_POLICY" \
  --output "$UC_REDUCED_ARCHIVE" --json

# 5. Signed-review-gated reduced ingest apply
unified-context-core ops raw-chatgpt ingest \
  --root "$UC_RAW_EXPORT_ROOT" --policy "$UC_RAW_POLICY" \
  --output "$UC_REDUCED_ARCHIVE" --pii-review "$UC_PII_REVIEW" \
  --key-file "$UC_PII_KEY_FILE" --apply --json

# 6. Verify all archive citations resolve
unified-context-core ops raw-chatgpt verify-citations \
  --archive "$UC_REDUCED_ARCHIVE" --json
```

Synthetic rehearsal (committed fixture only; never a production review):

```bash
unified-context-core ops raw-chatgpt plan \
  --root conformance/fixtures/raw_chatgpt \
  --policy "$UC_RAW_POLICY" --max-reason-samples 16 \
  --synthetic-only --json
```

## Enablement

After the signed review and successful reduced archive verification, apply the
config text in `config.raw-chatgpt-enable.txt` so a
`builtin.conversation-archive` source points only at the reduced archive. Do
not enable sessions or point at a raw export root before the gates pass.

## Rollback

Drop the reduced archive source/config entry and remove the operator-owned
reduced archive output directory. Keep the incumbent and existing index
generations untouched. No live rollback is performed by this repository.
