# Screening presets and shared sensitivity engine

Unified Context applies one portable screening contract to every source family
that passes through connector normalization (Markdown KB, workstream, Git, and
conversation-archive turns) and to reduced raw-import tooling. The engine lives
in `src/unified_context_core/screening.py`; it contains no hostnames, silo IDs,
or private paths. First-party adapters (`src/unified_context_adapters`, see
`docs/ADAPTER-AUTHORING.md`) call the same selection, redaction, and residual
scan path; `firstparty.kb` delegates to the Markdown KB connector and
`firstparty.cursor` uses the shared session turn redaction helper.

## Presets

Screening is configured per source under `source.options`. Omitted options
default to `balanced`. Preset selection is fail-closed: unknown values fail
config validation and connector execution, and `permissive` is never selected
by fallback.

| Preset | Behavior |
| --- | --- |
| `strict` | Any record/conversation matching a restricted sensitivity rule is excluded from the imported/searchable copy. Exclusions are counted cleanly (skipped counters and connector `screening_excluded` stats) instead of failing the build. A single match excludes the whole document or archive conversation. |
| `balanced` (default) | Exact detected spans are replaced with typed placeholders; surrounding text is preserved. An independent residual scan must be clean, and known-secret handling remains fail-closed. Redaction changes `content_sha256`/derived URIs for matching records. |
| `permissive` | Data is imported without screening redaction or shape scanning for that explicitly acknowledged source, including the build-layer post-build leak scan for that source's emitted documents/turns. Requires explicit per-source opt-in and acknowledgement; known-secret handling, config validation, authority checks, provenance/citation checks, tombstone/deletion boundaries, and index integrity checks still fail closed. |

### Config examples

Balanced default (no options needed):

```json
{
  "id": "kb-main",
  "kind": "kb",
  "root": "path/to/kb",
  "options": {}
}
```

Strict exclusion:

```json
{
  "id": "kb-main",
  "kind": "kb",
  "root": "path/to/kb",
  "options": {"screening_preset": "strict"}
}
```

Permissive opt-in (permitted only with acknowledgement):

```json
{
  "id": "session-main",
  "kind": "session",
  "root": "path/to/archive",
  "options": {
    "screening_preset": "permissive",
    "screening_permissive_acknowledged": true
  }
}
```

`permissive` without `screening_permissive_acknowledged: true` fails config
validation with `SCREENING_PERMISSIVE_ACK_REQUIRED`. A non-boolean
acknowledgement or an acknowledgement on a non-permissive preset fails with
`SCREENING_PERMISSIVE_ACK_INVALID`. Invalid preset values fail with
`SCREENING_PRESET_INVALID`.

## Detector categories and placeholders

The shared detector covers credentials, secret-shaped values, government
identifiers, and payment-card formats. Balanced redaction replaces each matched
span with a typed placeholder:

| Category | Examples (synthetic shapes) | Placeholder |
| --- | --- | --- |
| Credentials | private key blocks/headers, API keys, provider tokens (including GitHub `gho_`/`ghp_`/`ghu_`/`ghs_`/`ghr_` and `github_pat_` tokens), JWTs, authorization headers, URL credentials, CLI auth flags, cloud access keys | `[REDACTED_PRIVATE_KEY]`, `[REDACTED_API_KEY]`, `[REDACTED_TOKEN]`, `[REDACTED_JWT]`, `[REDACTED_AUTH_HEADER]`, `[REDACTED_URL_CREDS]`, `-u [REDACTED_CLI_AUTH]`, `[REDACTED_AWS_KEY]` |
| Secret-shaped values | credential-like assignments such as an API key, token, password, or client secret followed by a value | `[REDACTED_ASSIGNMENT]` |
| Government identifiers | US Social Security number format | `[REDACTED_SSN]` |
| Payment cards | Visa/Mastercard/Discover/Amex card-number formats with optional separators; the numeric value must also pass the Luhn checksum | `[REDACTED_PAYMENT_CARD]` |

### Behavior change for existing sources

The `government_id_ssn` and `payment_card` categories now apply by default to
**every** source family (Markdown KB, workstream, Git, conversation archive, and
raw-import screening), not only to the former ChatGPT reduction-pack risk
patterns. Because `balanced` is the default:

- A document or archive turn containing an SSN-shaped or Luhn-valid card-shaped
  value is redacted, which changes its normalized `content_sha256` and any
  derived URI.
- Under `strict`, any single match excludes the whole document or archive
  conversation (whole-record data loss).
- False positives are expected: the SSN rule is format-only (`NNN-NN-NNNN` can
  match dates or identifiers), and the payment-card rule is Luhn-gated but can
  still match a Luhn-valid 16-digit/15-digit numeric run that is an order or
  account identifier. Context gating (field names, surrounding labels, card
  issuer context) is not implemented because the shared engine is portable and
  deliberately stateless; Luhn validation is the only checksum gate.

### Assignment value semantics

Credential-label assignments require a value of **at least 8 characters** after
the optional quote. Shorter values such as `passwd: 1234567` or `password: abc`
are not detected, redacted, or excluded in any preset; this is an explicit
false-negative tradeoff that avoids flagging labels and short ordinary tokens.
The environment-style assignment rule bounds its name prefix (128 characters
before the credential keyword and up to eight suffix segments) so matching stays
linear-time on large hyphenated identifiers.

A credential label alone is not a secret. For example `password:` or
`password: [REDACTED_ASSIGNMENT]` does not match when no secret-shaped value
remains, so balanced redaction leaves it intact and residual scanning stays
clean. Only **exact known placeholder tokens** (the emitted placeholders above
and the legacy `[REDACTED_PREFIX_TOKEN]`) are skipped idempotently. Input text
that merely starts with or contains `[REDACTED_` is not trusted: values such as
`password: [REDACTED_FAKE]realpassword`, `token:[REDACTED_X]abcdefghij`, and
`password: [REDACTED_ASSIGNMENT]abcdefghij` are treated as real values and are
detected, redacted, or excluded like any other matching value. Detection walks
nested record fields, list items, and mapping keys; it does not rely on
serialized JSON boundaries.

## Guardrails

- Screening runs before relevance reduction and before chunking/embedding, so
  reduction and chunk text only see the screened copy. Relevance reduction
  thresholds and rule behavior are unchanged; ChatGPT sensitivity exclusion
  moved from the reduction rule pack into this shared engine.
- Balanced redaction is followed by an independent policy scan over the
  record/document and derived fields. Residual shape matches or exact
  known-secret matches raise `POLICY_LEAK_DETECTED`. The build layer carries the
  effective per-source preset into its post-build leak scan: balanced and strict
  sources are shape-scanned, while a permissive-acknowledged source's emitted
  documents/turns bypass the shape scan (known-secret and integrity checks still
  run). Wiring failures fall back to balanced and fail closed.
- Strict exclusion is a typed path (`RedactionResult.excluded` in the policy
  layer; skipped documents/conversations in connectors). Excluded results are
  never publishable: `RedactionResult.safe` is always false when `excluded` is
  true, and connectors check `excluded` before publication. Archive
  conversations are excluded whole, preserving manifest count/validation checks.
- Permissive bypasses redaction and shape scanning only for that explicitly
  acknowledged source, including the build-layer post-build scan for its emitted
  records. It still runs validation, provenance/citation checks, tombstone
  filtering, deletion boundaries, and known-secret scanning; known-secret hits
  still fail closed. Permissive is not a fallback for invalid config.
- Policy packs extend the generic redaction rules for balanced redaction;
  strict and permissive preset handling applies to both the generic rules and
  pack additions.

## Archive projection screening inheritance

Derived archive-projection builds inherit screening options from the base
config's session source: `_projection_config` selects the configured source
matching `source_id` (or the first `session` source) and copies its
`screening_preset` / `screening_permissive_acknowledged` options into the
projection source. Inheritance is deliberate: source options are explicit
operator configuration, and the projection is a derived build of that same
archive. A permissive acknowledgement on the session source is therefore
inherited by projection builds; change the base session source options if the
projection should run under a different preset. This decision is reported, not
hidden: preflight reports, build reports, and the projection manifest all carry a
content-safe `screening` object with `preset`, `permissive_acknowledged`, and
`excluded_conversations` (plus the existing projection counts that reflect
exclusions).

## Separation from relevance reduction

Screening answers "does this content carry restricted sensitivity material?"
Relevance reduction answers "is this document/conversation worth indexing and
searching?" They are separate phases and separate statistics:

- Screening runs at connector normalization/turn redaction and before the
  archive reduction filter (and before raw reduced-ingest reduction).
- The ChatGPT reduction pack (`examples/homelab/reduction/chatgpt-default-v1.json`)
  retains code, authored, short-exchange, and stub relevance rules only. Its
  former `risk_patterns`/`chatgpt_restricted` rule was removed.
- Raw ChatGPT reduced ingest applies `strict` shared screening before relevance
  reduction and reports a content-safe `screening` section with counts and rule
  IDs only.
- Connectors report `screening_preset` and `screening_excluded` (or
  `screening_excluded_conversations` for archives) alongside existing skipped
  counters and `redaction_count`.

## Audit and telemetry expectations

- Never log or emit raw matched values, credentials, PII, or document bodies in
  screening diagnostics. Reports may carry preset names, stable rule IDs,
  counts, placeholders, and existing redaction counters only.
- `document.redaction_count` and archive/session counters continue to record
  redaction and skip totals; connector stats record the effective preset and
  screening exclusions.
- Source `options` (including the preset and permissive acknowledgement flag)
  remain part of the source checkpoint fingerprint, so changing a preset
  invalidates resume bindings.
- Strict exclusions and permissive acknowledgements are operator-visible
  decisions; they belong in the source config and review artifacts, not hidden
  defaults.
