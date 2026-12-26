# unified-context-core

Portable, backend-neutral contract/config/identity core for the
unified-context abstraction.  WP-01 is the first vertical slice: strict JSON
config validation, stable URIs and legacy aliases, an explicit backend
registry contract, and the authoritative JSON Schemas.  It does not import a
silo adapter and it does not open or create an index.

## Runtime contract

- Distribution: `unified-context-core` `1.1.0`
- Import package: `unified_context_core`
- Python: `>=3.14,<3.15`
- Console entry: `unified-context-core = unified_context_core.cli:main`
- Config/policy schema: `1.0.0`
- Document/turn schema: `1.0.0`
- Storage schema: `3.1.0` (the SQLite implementation is a later package)
- Snapshot envelope: `2.0.0`
- Backend contract: `storage-retrieval-v1`

## WP-01 CLI

```bash
unified-context-core [--backend-registry builtin:sqlite] \
  validate-config --config /path/to/config.json --json
```

`--backend-registry` is an explicit `module:factory` import.  The default
`builtin:sqlite` registry contains the `sqlite` ID; there is no installed
entry-point discovery.  Resolving a backend during config validation never
calls its factory and never opens a database.

A valid config emits the effective JSON report, including the resolved
`policy` (the policy scope named by `default_policy_ref`), concrete
per-source policy refs, the transport matrix result, and the registered
`index.backend`.  Invalid configs emit a sanitized error envelope and exit
with status 2.

## Identity

The core implements the versioned `ucdoc:v1:`, `ucsession:v1:`, and
`ucturn:v1:` grammar from spec §8.1.  Resolution order is exact URI, then a
unique legacy alias, then fail-closed ambiguity/miss.  Legacy
`session://<silo>/<sid>/<index>` values remain aliases; existing KB, Git,
workstream, and session artifact bytes are never rewritten.  The
`wsl-devin` and `tunas-devin` silo IDs are preserved; `dell` and `homelab`
are trust-domain labels, not silent session-silo renames.

`ucturn:v1` keeps the numeric positional form
`ucturn:v1:<silo>:<encoded session-id>:<turn-index>` and also accepts a
canonical string turn identifier as
`ucturn:v1:<silo>:<encoded session-id>:id=<encoded turn-id>`.  Because `=`
is never emitted by the percent-encoder's unreserved set, the two forms
cannot collide; `Turn.turn_id` carries the decoded canonical identifier when
present.

## Config safety

- Config paths are resolved relative to the config file, not the caller's
  working directory.
- Explicit source roots must exist, be directories, and resolve strictly.
  `UNSET` may select an adapter default; `SET BUT INVALID` never falls back.
- Index/snapshot/restore-receipt output paths must be outside source roots.
- `policy_scopes` is non-empty, `default_policy_ref` must resolve exactly,
  and source/reduction refs resolve only when explicitly present.
- The transport cross-field matrix is enforced before any socket exists:
  stdio rejects a bind, loopback accepts only `127.0.0.1`/`::1`,
  non-loopback requires a named consumer, explicit bind, authn reference,
  and client scopes; wildcard bind additionally requires
  `allow_wildcard_bind=true`.
- Revision pins are full 40-lowercase-hex Git commits and are valid only for
  Git-backed directory kinds (`kb`, `workstream`) or `kind=git`.  `kind=git`
  rejects refs/discovery options that imply additional commits.
- Config, policy, and restore-receipt inputs are regular non-symlink files
  with bounded size and POSIX ownership/mode checks.

## Schemas

`src/unified_context_core/contracts/` contains the package-data JSON Schemas
for config, policy, document, turn, source state, index metadata, connector
descriptor, restore receipt, error envelope, and identity map.  Connector
descriptor schemas require explicit `network_access` and `mutates_sources`
fields even though the Python constructor has safe `False` defaults.

## Chunk layer

Documents are chunked deterministically by the core chunker
(`chunker-v1`): split on markdown headings and fenced code blocks, packed
into 200-400 token windows with roughly 15 percent overlap, and prefixed
with repo, path, title, heading, and commit metadata. Chunk policy lives on
`GenericPolicy` (`chunker_version`, `chunk_min_tokens`, `chunk_max_tokens`,
`chunk_overlap_tokens`) and is included in `policy_fingerprint`.
`IndexWriter.build` accepts an optional `chunks=` sequence or generates
chunks from documents; explicit chunks must cover every eligible document
that produces chunks and stay within the 200-400 token bounds, except
documents whose generated chunks include a short section (whole-document
exemption matching the chunker) and empty-body documents. Sections shorter
than the minimum yield shorter chunks. A single code line longer than the token budget is split at token
boundaries as a last resort and wrapped in balanced fences. Sections that
are shorter than `min_tokens`, or whose size cannot be partitioned into
chunks between `min_tokens` and `max_tokens`, may yield shorter chunks. `IndexMetadata`
records `chunk_count`, `chunker_version`, and `tokenizer_id`. `IndexReader`
exposes `chunks_for_document` and `chunk_candidates`; RRF dedupe remains by
parent document URI. Indexes built with storage schema 3.0.0 lack the chunk
tables and must be rebuilt; readers raise `INDEX_SCHEMA_UNSUPPORTED`.

## Golden harness and tool parity

WP-D adds a committed seed golden set at
`examples/homelab/golden/homelab-golden-v1.json` with an enforced 50
comparable plus 10 new-capability (5 session, 5 archive) split and per-query
provenance. `examples/homelab/golden/tool-disposition-v1.json` records the 7
incumbent and 9 core MCP tool dispositions. The `golden` CLI group exposes
`validate`, `run` (wall-clock harness), `score`, `compare`, `dual-run-status`,
and `tool-parity`; `scripts/run_golden_harness.py` and `scripts/tool_parity.py`
are operator wrappers. The harness records per-query fusion tax, recall@10,
MRR, nDCG@10, latency p95, negative false positives, and prompt-injection
leaks; reports are content-safe. Lexical-first is the default route, hybrid
comparisons follow WP-B, and session/archive queries gate after WP-C/WP-H
against absolute criteria rather than incumbent parity. See
`docs/GOLDEN-HARNESS-RUNBOOK.md` for the production-to-production runbook,
thresholds, and rollback config flip.

## Conversation archive connector

`builtin.conversation-archive` (`kind=session`) projects a local
`conversation-archive-v1` canonical archive into normalized session turns.
It reads only `manifest.json` and the JSONL shards declared under
`canonical/`; raw export directories, export zips, and unlisted paths are
never opened and raw export layouts fail closed with `RAW_EXPORT_REFUSED`.
The connector declares `network_access=false` and `mutates_sources=false`.

U-02 mapping:

- `ucsession:v1:<silo>:<encoded conversation-id>` binds the silo plus the
  canonical archive `source_id`; `ucturn:v1:<silo>:<encoded session-id>:id=<encoded turn_id>`
  binds that session plus the canonical `turn_id` (while numeric `ucturn:v1`
  remains supported for other producers).  The canonical `turn_id` is also
  preserved as `turn_id` and `archive_turn_id` identifiers.
- `content_sha256` on turns and session source states is the canonical
  record `content_hash`, verified by recomputing the canonical
  `role\0text\0` per-turn digest; a stale or mismatched hash fails closed.
- Canonical conversation-level `attachments[].ref` values map into every
  projected turn's `artifacts` tuple; `asset_pointer` and `scheme` remain
  canonical-archive metadata and are validated but not projected.
- No legacy `session://` alias is emitted; sessions remain
  `sessions.enabled=false` in WP-C.
- The manifest sha256 is the revision pin in `SourceState.watermark` and
  `checkpoint_fingerprint`; session states also record it as
  `source_revision`.
- D7 citations are archive-relative and fielded: manifest path, manifest
  sha256, shard path and sha256, and record identifier (`source_id`, plus
  `turn_id` on turns). Each turn carries an `archive_citation` identifier
  built from `ArchiveCitation`. Citation and identifier fields reject
  control characters, non-NFC values, and the `;`, `=`, and `#` separators.

Manifest and shard validation fails closed on missing or invalid manifests,
unsupported schema versions, shard path traversal or symlink escape, shard
sha256 or record-count mismatch, manifest count mismatch, duplicate
conversation or turn IDs, and invalid content hashes. Manifest metadata is
reconciled against canonical records: `canonical_conversations`,
`turns_total`, `assistant_turns`, `user_turns`, `context_turns`, `roles`,
`duplicate_source_ids` and its top-level list, attachment counts, and each
record's `turn_count`, `user_text_chars`, `assistant_text_chars`, and
`text_chars`; malformed attachment entries fail closed. `DELTA` mode is
rejected with `SOURCE_MODE_UNSUPPORTED`. Tombstone lookup uses
`base.is_tombstoned` and propagates tombstone-store load errors so a
corrupt, bad-mode, or unreadable store aborts collection; tombstoned
sessions are filtered before payload validation and before turns and session
states are emitted.

Committed synthetic fixtures live in `conformance/fixtures/archive/` and
exercise fixture projection, revision pinning, manifest/shard
reconciliation, generation rollback, and the tombstone canary. WP-C is
fixtures-only: no production archive is built and no session is enabled.

## Tests and offline use

The committed suite lives under `tests/`; run it with
`PYTHONDONTWRITEBYTECODE=1 python -m pytest -q --junitxml=build/pytest-junit.xml`.
Release artifacts and provenance live in `artifacts/` beside the source tree
and are not embedded in the sdist (which would be self-referential);
release-only tests skip when run from an extracted sdist. CI runs the
extracted sdist suite to verify that the source suite passes standalone.
CI then runs
`unified-context-core conformance run --suite retrieval --test-results
build/pytest-junit.xml` and requires all 41 requirement entries to be PASS
with no NOT_RUN or PENDING entries, plus the 19-case SQLite backend suite
(including the chunk layer case).

The workspace root is a virtual uv workspace with exactly
`packages/unified-context-core` and `packages/unified-context-mcp`.  The root
`uv.lock` is the only lock.  WP-01 performs the first offline lock/sync; no
`.venv` is created in the source tree:

```bash
export UV_PROJECT_ENVIRONMENT="$EVIDENCE/wp01/uv-env"
export UV_OFFLINE=1
cd packages/unified-context-core
uv run --offline --extra test pytest -q \
  tests/unit/test_config.py \
  tests/unit/test_identity.py \
  tests/unit/test_contracts.py \
  tests/unit/test_backend_registry.py \
  tests/unit/test_transport_config.py \
  tests/unit/test_revision_pin_validation.py \
  tests/integration/test_read_only_config.py
```

No test performs network access, real SSH/SCP, live-source mutation, or
writes outside its temporary directory.