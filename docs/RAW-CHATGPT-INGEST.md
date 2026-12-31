# Raw ChatGPT reduced ingest

Status: repository tooling and synthetic gates are implemented; live raw export
ingest is gated on a signed PII review artifact.

## Scope

The reduced raw ChatGPT export ingest path applies the reviewed ChatGPT
reduction policy (`examples/reduction/chatgpt-default-v1.json`) over an
operator-approved raw export root. It never indexes a raw export directory.

Excluded paths stay local and unindexed:

| Category | Examples | Handling |
| --- | --- | --- |
| `raw_zip` | `export.zip`, any `.zip` or zip/archive magic bytes | Refused as an ingest root or conversation input; excluded entries are never opened |
| `user_online_activity` | `User Online Activity` | Excluded and never descended into |
| `financial` | `Financial` | Excluded and never descended into |
| `user_profile` | `User Profile`, `user.json` | Excluded and never descended into |

Only manifest-style raw conversation JSON files (`conversations.json` or
`conversations-<n>.json` at the export root) are read. Every other entry is
counted as exclusion metadata and never indexed. Symlinks and non-regular
entries fail closed.

## Flow

1. **Preflight** classifies the root without opening excluded paths.
2. **Plan** parses conversations into canonical record features, applies
   shared `strict` screening to exclude sensitivity matches, and runs the
   ChatGPT relevance rule pack as a content-safe dry run. Counts, tokens,
   fingerprints, and citation shape only; no titles, prompts, bodies,
   identifiers, or paths. See `docs/SCREENING.md` for presets and detector
   categories.
3. **Review record** creates a signed PII review artifact tied to the policy
   fingerprint, plan digest, input commitment, counts, exclusions, operator,
   approval status, and expiry.
4. **Ingest** defaults to dry run. `--apply` requires a signed `APPROVED`
   non-synthetic review artifact and a valid operator key, then recomputes the
   plan from the current export and rejects any policy, input commitment,
   count, exclusion, or plan-digest mismatch before writing. It enforces the
   reduction policy and writes a reduced `conversation-archive-v1` archive
   atomically with owner-only private modes. Only `index_eligible` records are
   written; raw zips and excluded categories never enter the archive.
   There is no CLI clock override; expiry is always evaluated against the
   real clock (the Python API keeps explicit `now` injection for tests only).
5. **Citation verification** checks every archive citation
   (`manifest.json#sha256=<manifest_sha256>;canonical/<shard>.jsonl#sha256=<shard_sha256>;record=<source_id>;turn=<turn_id>`)
   resolves to a manifest-listed shard, matching shard sha256, record ID, and
   turn ID.

## PII review artifact

The artifact kind is `raw-chatgpt-pii-review`. Required controls:

- `status`: `APPROVED` (pending records are rejected at ingest);
- signed `signature: hmac-sha256:<hex>` over canonical JSON of all fields;
- operator-owned key file mode exactly `0600` or `0400` (owner-execute modes
  such as `0700` and `0500` are rejected), at least 16 bytes, never in git;
- `policy_id`, `policy_version`, and `policy_fingerprint` match the loaded
  `chatgpt-default-v1` pack;
- `excluded_categories` equals the four excluded categories,
  `excluded_counts` matches the preflight exclusion counts, and
  `excluded_never_opened` is true;
- `raw_zip_indexed` is false and `content_safe` is true;
- `reviewed_at` and `expires_at` are bounded RFC3339 times; expired, future,
  or missing times fail closed;
- `synthetic_only` must be false and `live_dry_run` must not be `NOT_RUN` for
  apply (a synthetic-only approval cannot authorize ingest);
- `input_sha256` binds the canonical input commitment: sorted conversation
  file paths with byte counts and sha256 digests plus ordered per-record
  canonical content digests (including titles and text);
- `counts` and `plan_sha256` bind the deterministic dry-run plan (policy
  fingerprint, exclusion counts, input commitment, and reduction
  counts, classes, and reasons). Apply recomputes all of these from the
  current export and fails closed on mismatch (`PII_REVIEW_INPUT_MISMATCH`,
  `PII_REVIEW_COUNTS_MISMATCH`, `PII_REVIEW_EXCLUSIONS_MISMATCH`,
  `PII_REVIEW_PLAN_MISMATCH`, `PII_REVIEW_POLICY_MISMATCH`);
- archive magic detection probes 512 bytes so tar `ustar` headers at offset
  257 fail as `RAW_ARCHIVE_REFUSED`; a `.zip` root path is rejected whether
  it is a file or a directory.

The committed `examples/raw_chatgpt/pii-review.example.json` is an unsigned
template only. It is rejected by verification.

## Operator runbook

Placeholders only; set private paths in the operator shell. Never put the key
or raw exports in git.

```bash
export UC_RAW_POLICY="examples/reduction/chatgpt-default-v1.json"
export UC_RAW_EXPORT_ROOT="/path/to/approved-raw-export"
export UC_REDUCED_ARCHIVE="/path/to/reduced-raw-chatgpt-archive"
export UC_RAW_PLAN="/path/to/raw-chatgpt-plan.json"
export UC_PII_REVIEW="/path/to/pii-review.json"
export UC_PII_KEY_FILE="/path/to/pii-review.key"
export UC_OPERATOR="operator"
```

1. Preflight:

```bash
unified-context-core ops raw-chatgpt preflight \
  --root "$UC_RAW_EXPORT_ROOT" --policy "$UC_RAW_POLICY" --json
```

2. Content-safe dry-run plan (synthetic fixture example):

```bash
unified-context-core ops raw-chatgpt plan \
  --root conformance/fixtures/raw_chatgpt \
  --policy "$UC_RAW_POLICY" --max-reason-samples 16 \
  --synthetic-only --json
```

Approved live dry run (only after the PII review gate is satisfied; this
repository does not run it):

```bash
unified-context-core ops raw-chatgpt plan \
  --root "$UC_RAW_EXPORT_ROOT" --policy "$UC_RAW_POLICY" \
  --max-reason-samples 16 --live-dry-run RUN --json > "$UC_RAW_PLAN"
```

3. Operator PII review and signed approval:

```bash
# Create the private key once, never in git:
umask 077
openssl rand -hex 32 > "$UC_PII_KEY_FILE"
chmod 600 "$UC_PII_KEY_FILE"

# Record the signed approval only after reviewing the plan:
unified-context-core ops raw-chatgpt review-record \
  --report "$UC_RAW_PLAN" --output "$UC_PII_REVIEW" \
  --operator "$UC_OPERATOR" --approval APPROVED \
  --key-file "$UC_PII_KEY_FILE" --ttl-seconds 86400 --json
```

Use `--approval PENDING_OPERATOR_REVIEW` to record a signed pending decision.
`--input-provenance` and `--live-dry-run` override report provenance only for
explicit operator workflows. Review and ingest commands always use the real
clock; there is no CLI clock override.

4. Ingest dry run (no review required, writes nothing):

```bash
unified-context-core ops raw-chatgpt ingest \
  --root "$UC_RAW_EXPORT_ROOT" --policy "$UC_RAW_POLICY" \
  --output "$UC_REDUCED_ARCHIVE" --json
```

5. Reduced ingest apply (requires the signed approved review above):

```bash
unified-context-core ops raw-chatgpt ingest \
  --root "$UC_RAW_EXPORT_ROOT" --policy "$UC_RAW_POLICY" \
  --output "$UC_REDUCED_ARCHIVE" --pii-review "$UC_PII_REVIEW" \
  --key-file "$UC_PII_KEY_FILE" --apply --json
```

6. Verify every archive citation:

```bash
unified-context-core ops raw-chatgpt verify-citations \
  --archive "$UC_REDUCED_ARCHIVE" --json
```

7. Enablement config text only: see
   `examples/raw_chatgpt/config.raw-chatgpt-enable.txt`. The reduced archive
   is a `conversation-archive` source; never point a source at any raw export
   directory. Sessions remain disabled unless explicitly enabled in the core
   config.

## Rollback

- The raw export root is read-only input and is never modified by ingest.
- To roll back a reduced archive, remove the `conversation-archive` source
  entry or restore the prior core config, then delete the generated reduced
  archive after confirming no build references it.
- Keep the PII review artifact, key file, and dry-run plan for audit unless
  rotation or removal is directed; never copy them into git.
- Confirm no index source points at a raw export root, and do not use any raw
  zip as an ingest input.

## Acceptance and pending gates

Verified in repository scope with synthetic fixtures only:

- excluded paths are never opened or indexed;
- raw zip bytes are refused or excluded; `raw_zip_indexed` remains false;
- PII review signature and `APPROVED` status are required fail closed;
- the ChatGPT reduction policy is applied and only eligible records are
  emitted;
- archive citations are fielded and resolvable, including through the
  `conversation-archive` connector;
- dry-run and review outputs are content-safe with no fixture content or path
  leak;
- synthetic tests and the sanitizer pass.

Pending and not claimed:

- no real raw ChatGPT export has been read; no live host, config, or index was
  changed;
- a signed PII review over a real approved sample and approval of a
  deployment dry run remain pending;
- live reduced ingest and production archive or session enablement remain
  gated until the signed approved PII review artifact, the private key, an
  approved raw export root, and the session or archive configuration exist.
