# Authoring a Unified Context adapter (UC-R3)

First-party adapters extend Unified Context with input formats that are not
covered by the builtin connectors. They live in this repository and in the
same Python distribution as the core (`src/unified_context_adapters`) and use
an explicit, closed registration table. No Python entry points, plugin
directories, environment variables, or arbitrary module imports are inspected.

UC-R3a ships two base adapters and one reference example, and UC-R3b through UC-R3d add the deployment-priority harness adapters:

| Adapter ID | Source kind | Purpose |
| --- | --- | --- |
| `firstparty.kb` | `kb` | Reference adapter delegating to builtin Markdown KB behavior |
| `firstparty.cursor` | `session` | Read-only Cursor agent-transcript projection |
| `firstparty.hermes` | `session` | Read-only Hermes JSONL session-export projection (UC-R3b) |
| `firstparty.codex` | `session` | Read-only Codex rollout JSONL projection (UC-R3c) |
| `firstparty.omp` | `session` | Read-only omp session JSONL projection (UC-R3d) |
| `firstparty.hx` | `session` | Read-only hx shell-history JSONL export projection |
| `firstparty.bash-history` | `session` | Opt-in read-only bash-history snapshot projection |
| `firstparty.zsh-history` | `session` | Opt-in read-only zsh-history snapshot projection |

First-party adapters for Claude and dsh are planned completeness work (`UC-R3e` and `UC-R3f`). They are not implemented or registered yet. Do not guess a live harness transcript schema or add a partial adapter before its source artifact and version decision is recorded; when a format is decided, implement it through the same contract described here.

## Adapter lifecycle

1. Declare descriptor metadata (ID, version, source kinds, schema versions,
   capabilities) as class attributes on a `FirstPartyAdapter` subclass.
2. Implement `_collect(request, guard=...)` so it reads inputs only, emits
   normalized records or turns, and returns a `ConnectorBatch` plus a
   `SourceState`. Use the shared helpers in
   `unified_context_adapters.contract` and the core contracts in
   `unified_context_core.connectors.base`.
3. Register the adapter explicitly in
   `src/unified_context_adapters/registry.py` by adding one entry to
   `FIRST_PARTY_ADAPTERS`. Registration is the only discovery mechanism;
   duplicate IDs raise `ValueError`.
4. Add synthetic fixtures and contract tests (see below).
5. Document the supported layout, limitations, options, and unsupported-input
   behavior in this file or a linked reference.

At runtime, configuration names the connector with `sources[].connector`
(`connector: "firstparty.cursor"`). `load_config` rejects an unknown connector
with `CONNECTOR_NOT_REGISTERED`; `collect_source` resolves the same ID through
`default_connector_registry()`. Kind-based auto-resolution by omitting
`connector` remains limited to `builtin.*` IDs, so adding an adapter never makes
an existing builtin source ambiguous. Selecting a connector whose descriptor
does not include the configured source kind fails closed with
`CONNECTOR_KIND_MISMATCH`.

## Contract and base class

`unified_context_adapters.contract` provides the small reusable contract:

- `FirstPartyAdapter` — descriptor metadata, `describe()`, and `collect()`.
  `collect()` re-validates the descriptor and runs the shared
  `network_guard(False)` before calling `_collect()`.
- `validate_adapter_descriptor()` — enforces the `firstparty.` ID prefix and
  rejects `network_access=true`, `mutates_sources=true`, or non-first-party IDs
  with `ADAPTER_CONTRACT_VIOLATION`.
- `adapter_error()` — builds a `CoreError` from fixed, content-free message
  text plus a stable reason and safe field name.
- `read_contained_bytes()` — bounded read for a regular non-symlink file
  beneath the configured source root. It reopens every path component relative
  to its parent directory descriptor with `O_NOFOLLOW`, so symlinked parent
  components and scan-to-read races fail closed with `SOURCE_CONTAINMENT`.
- `safe_name()` — validates filesystem-derived identifiers for non-empty
  strings, length, Unicode NFC, and absence of control characters without
  echoing their values.

Delegating adapters (such as `firstparty.kb`) may call an existing builtin
connector and return its normalized batch, but they must still present a
validated first-party descriptor and preserve the delegate's read-only,
screening, and provenance behavior.

## Descriptor requirements

- `id` must start with `firstparty.` and match the token grammar
  `[a-z0-9][a-z0-9._-]{0,63}`. IDs are unique across the default registry.
- `version` identifies the adapter's normalization contract. Increment it when
  emitted content, identity, or provenance semantics change in a way that
  invalidates stored content hashes or URIs.
- `source_kinds` lists the configured `kind` values the adapter accepts. Core
  kinds are `kb`, `git`, `workstream`, and `session`; extension kinds use the
  `x-...` grammar.
- `document_schema_versions` and `turn_schema_versions` must match the schemas
  the adapter actually emits (`1.0.0`). Document-only adapters declare no turn
  versions and session adapters declare the turn schema version.
- `capabilities` is a truthful set of stable tokens describing supported
  features (for example `full_snapshot`, `containment_safe_transcripts`,
  `tombstone_filtered`, `screening_presets`). Do not claim delta support or
  revision pinning unless `_collect` implements it.
- `network_access` and `mutates_sources` are always `false` for first-party
  adapters. The descriptor validator rejects any other declaration before
  collection begins.

## Read-only and network constraints

- Never write, rename, delete, chmod, or create files inside a source root.
  Open inputs read-only and bound every read.
- Reject symlinked files and symlinked path components inside the source tree
  with `SOURCE_CONTAINMENT`; reject files that resolve outside the root. Open
  path components with `O_NOFOLLOW`/directory descriptors at read time so a
  swap after discovery cannot bypass the check.
- Handle `OSError` from every discovery operation (`iterdir`, `lstat`/stat
  checks, `os.walk` via `onerror`) fail-closed with a fixed-message
  `SOURCE_UNAVAILABLE` error. An unreadable directory must never be reported as
  an empty complete source; errors carry no absolute paths or raw OSError text.
- Enforce `limits.max_file_bytes`, `limits.max_documents_per_source`, and
  `limits.max_snapshot_records` (or equivalent bounded counters) with typed
  `FILE_TOO_LARGE` and `DOCUMENT_LIMIT` failures.
- Check `request.cancellation.check()` while scanning and parsing: at the start
  of discovery, per project/session/artifact directory and entry, per record
  line while parsing JSONL, and per emitted record.
- Do not attempt network access, subprocess network commands, or DNS lookups.
  The shared network guard rejects attempts and counts `network_attempts` in
  batch stats.
- Do not log, return, or persist raw content, credentials, absolute host paths,
  or secret values in errors, warnings, stats, identifiers, or artifact names.
  Error messages are fixed strings; diagnostics carry stable reason codes,
  counts, safe relative provenance, and field names only.
- Never read secrets or environment configuration for source content. Keep
  options and checkpoint fingerprints in the source state so changing options
  invalidates resume bindings.

## Normalization and provenance rules

- Documents: normalize through `normalize_document()` so screening, policy
  redaction, residual scanning, identifiers, aliases, and `content_sha256` use
  the shared contract. Emit stable `native_id`, `display_path`, and
  `legacy_aliases` values; do not leak absolute host paths.
- Sessions: use the core `Turn`, `SessionSourceState`, `session_uri()`, and
  `turn_uri()` contracts. Session IDs are stable native identifiers derived
  from input identity, not from the clock. Turn identity is positional
  (`turn_index`) or canonical (`turn_id`) and must remain deterministic across
  runs.
- Provenance: record source-instance, producer, project/session identity, and a
  safe relative transcript or file path in identifiers or metadata. Never emit
  absolute paths, real hostnames, or personal identifiers.
- Ordering: sort discovery output deterministically (for example by project,
  session ID, and relative path, then by record order). Two identical runs with
  the same clock must emit identical serialized batches.
- Content hashes: compute `content_sha256` deterministically from raw normalized
  content (not from the wall clock or redacted text) so screening presets do not
  silently change session identity. For sessions, turns and the matching
  `SessionSourceState` carry the same canonical digest; `source_revision` pins
  the file or manifest revision read.
- Tombstones: check `is_tombstoned(request.tombstones, request.silo, session_id)`
  before payload validation, skip tombstoned sessions cleanly, count them, and
  emit the `TOMBSTONED_SESSION_SKIPPED` warning. When an adapter derives
  separate session IDs from a parent (such as synthetic Cursor subagent
  sessions), tombstoning the parent session must cascade to the derived
  sessions; check both the derived ID and the carried parent session ID.
  Tombstone-store load failures propagate fail-closed.
- Session enablement, search, and index publication remain core concerns. The
  adapter only projects turns and session states; it never enables sessions or
  mutates session storage.

## Screening and reduction obligations

- Use the shared screening selection (`resolve_screening_settings`) and the
  shared policy redaction/scan path. Session adapters must call
  `redact_turn_fields()` from
  `unified_context_core.connectors.conversation_archive`; document adapters use
  `normalize_document()`. Do not copy detector regexes or placeholders into
  adapter code.
- Preserve preset semantics exactly:
  - `strict`: a restricted match excludes the whole document or session cleanly
    and increments `screening_excluded` / `screening_excluded_sessions` and
    skipped counters.
  - `balanced` (default): detected spans are replaced with typed placeholders
    and the independent residual scan must be clean (`POLICY_LEAK_DETECTED`
    otherwise).
  - `permissive`: requires explicit `screening_permissive_acknowledged: true`;
    unacknowledged/invalid selections fail closed with the shared screening
    reason codes. Permissive skips shape scanning for that source only; known
    secrets, config validation, provenance, tombstones, and integrity checks
    still fail closed.
- Report `screening_preset` and exclusion counts in batch stats. Never include
  raw matched values in warnings, stats, or errors.
- Screening runs before relevance reduction and chunking. Do not apply
  reduction before screening and do not bypass the shared screening path.
  Archive reduction options (`options.reduction_policy`) are currently
  implemented by the conversation archive connector only. The Cursor adapter
  rejects `options.reduction_policy` with a content-safe
  `SOURCE_OPTION_UNSUPPORTED` error rather than silently ignoring it; new
  adapters that do not implement reduction must do the same or document the
  boundary explicitly.

## Config and registration examples

Knowledge base source using the reference adapter:

```json
{
  "id": "kb-adapter",
  "kind": "kb",
  "connector": "firstparty.kb",
  "root": "path/to/kb",
  "options": {}
}
```

Cursor transcript source with explicit connector selection and default
main-transcript-only behavior:

```json
{
  "id": "cursor-main",
  "kind": "session",
  "connector": "firstparty.cursor",
  "root": "path/to/cursor-projects",
  "options": {
    "include_subagents": false,
    "screening_preset": "balanced"
  }
}
```

Opting in to synthetic subagent traces as separate sessions and acknowledging
permissive screening (operator-visible decision):

```json
{
  "id": "cursor-main",
  "kind": "session",
  "connector": "firstparty.cursor",
  "root": "path/to/cursor-projects",
  "options": {
    "include_subagents": true,
    "screening_preset": "permissive",
    "screening_permissive_acknowledged": true
  }
}
```

Python registration for a new adapter (one explicit line in the closed table):

```python
FIRST_PARTY_ADAPTERS: tuple[tuple[str, ConnectorFactory], ...] = (
    ("firstparty.kb", KnowledgeBaseReferenceAdapter),
    ("firstparty.cursor", CursorTranscriptAdapter),
    ("firstparty.example", ExampleAdapter),
)
```

## Cursor agent-transcript adapter (`firstparty.cursor`)

Supported layout (read-only):

```text
<root>/<project>/agent-transcripts/<session-id>/<session-id>.jsonl
```

Optional auxiliary directories under a session directory:

- `subagents/` — JSONL subagent traces. Excluded by default and counted in
  `subagents_excluded` with `CURSOR_SUBAGENT_TRACES_EXCLUDED`. With
  `options.include_subagents=true`, each JSONL file becomes a separate session
  with ID `<session-id>/subagents/<relative-path-without-suffix>` and is
  counted in `subagents_included`. Non-JSONL auxiliary files are ignored.
  Tombstoning the parent session cascades to its synthesized subagent sessions;
  tombstoning a synthesized subagent ID skips that subagent explicitly. Both
  count in `tombstoned_sessions` with `TOMBSTONED_SESSION_SKIPPED`.
- `compaction/` — compaction artifacts. Never read; counted in
  `compaction_artifacts_excluded` with `CURSOR_COMPACTION_ARTIFACTS_EXCLUDED`.

Layout consistency rules:

- Dotfile entries (names starting with `.`) are ignored consistently at every
  level: projects, sessions, subagent files/directories, and compaction
  artifacts.
- A project without `agent-transcripts/` is ignored. If `agent-transcripts`
  exists but is a regular file (not a directory or symlink), collection fails
  closed with `CURSOR_LAYOUT_INVALID`.
- Unexpected entries inside a session directory (other than the main
  `<session-id>.jsonl`, `subagents/`, and `compaction/`) are ignored for
  forward compatibility and are never read.
- Unreadable or inaccessible project, `agent-transcripts`, session, `subagents`,
  or `compaction` directories fail closed with a content-safe
  `SOURCE_UNAVAILABLE` error; collection never returns `complete=true` after a
  failed directory enumeration.

Options:

- `include_subagents` (boolean, default `false`) — promote synthesized Cursor
  subagent traces to separate sessions.
- `screening_preset` and `screening_permissive_acknowledged` — shared screening
  selection.
- `reduction_policy` is not supported by this adapter; configuration validation
  and collection both reject it with content-safe `SOURCE_OPTION_UNSUPPORTED`.

JSONL record contract:

- Each non-empty line is a JSON object with a non-empty `role` string and an
  object `message` whose `content` is either a string or a list of typed block
  objects. Lines are split on LF only (a trailing CR is tolerated), so Unicode
  line separators inside JSON strings remain part of the string.
- `{"type": "text", "text": "..."}` blocks are concatenated with a blank line
  to form turn text. All other block types, including `tool_use` and unknown or
  future block types, are intentionally ignored by default, counted in
  `skipped_blocks`, and never read for payload content. Malformed block shapes
  (for example a non-object block, non-string/empty `type`, or non-string
  `text` on a `text` block) still fail closed with `CURSOR_RECORD_INVALID`.
- A record with no non-empty text is skipped and counted in `skipped_records`;
  its record index is preserved so later turn identities remain stable.
- Optional timestamps (`timestamp` or `create_time` at record or message level)
  must be ISO-8601 strings with a timezone when present.
- Extra unknown fields are tolerated as versioned variation.

Emitted contract:

- `role` value `user` maps to `Turn.prompt`; other roles map to `Turn.summary`
  and roles outside `user`/`assistant` are marked `low_value=true`.
- Turn URI uses the positional `ucturn:v1:<silo>:<encoded-session-id>:<index>`
  form; session state uses `ucsession:v1:<silo>:<encoded-session-id>`.
- Identifiers carry `cursor_session`, `cursor_project`, `cursor_transcript`
  (relative path), and `cursor_record_index` provenance.
- Stats include `transcripts_scanned`, `sessions`, `turns`, `skipped_blocks`,
  `skipped_records`, `subagents_included`, `subagents_excluded`,
  `compaction_artifacts_excluded`, `tombstoned_sessions`,
  `screening_excluded_sessions`, `screening_preset`, `include_subagents`,
  `network_attempts`, and `required`.
- Only `FULL_SNAPSHOT` mode is supported; `DELTA` fails closed with
  `SOURCE_MODE_UNSUPPORTED`.

Fail-closed diagnostics: malformed JSON, non-object records, missing or invalid
`role`/`message`/`content`/blocks, invalid timestamps, non-UTF-8 files, and
invalid layout fail with `CURSOR_RECORD_INVALID` or `CURSOR_LAYOUT_INVALID`
using fixed content-free messages. Duplicate session IDs fail with
`CURSOR_SESSION_DUPLICATE`. Unreadable discovery paths fail with content-safe
`SOURCE_UNAVAILABLE`. Unknown/extended fields and all non-`text` block types
are ignored and counted rather than guessed; no real Cursor data is read to
infer them.

## Hermes session-export adapter (`firstparty.hermes`)

Supported layout (read-only):

```text
<root>/*.jsonl
```

Top-level regular non-dot `.jsonl` files produced by `hermes sessions export --format jsonl`; each non-empty LF-delimited line is one full session object. Do not point this adapter at a live Hermes profile; export sessions to files under the configured root. Top-level non-`.jsonl` files and dotfiles are ignored; symlinks, symlinked components, and unexpected top-level directories fail closed. The adapter rejects `reduction_policy` (config and collection) and supports only `mode=full_snapshot`.

Options: `screening_preset`, `screening_permissive_acknowledged`, `mode` (only `full_snapshot`). Unknown options fail with `SOURCE_OPTION_UNSUPPORTED`.

Record contract:
- Required `id` non-empty session identifier; required `messages` list. Optional `title` (used as redacted turn title, default `hermes / <session_id>`), `source` (safe provenance only). Other session fields including `timings` are ignored.
- Message objects require `role`; only `user` and `assistant` contribute turns. `tool`, `system`, `session_meta`, and other roles are skipped and counted in `skipped_records`.
- `content` is a string or list of typed blocks; `{"type":"text","text":"..."}` blocks contribute text. Non-text blocks are ignored and counted `skipped_blocks`; malformed blocks fail `HERMES_RECORD_INVALID`.
- `active`/`compacted` flags: include a row when either is truthy; explicit inactive/rewound rows (both falsy) are skipped and counted `inactive_records_skipped`; absent flags include the row.
- `timestamp` is an optional finite epoch-second number (converted to UTC ISO-8601) or ISO-8601 string with timezone; invalid values fail closed.
- Turn index is the message's list index (skipped rows preserve index). Identifiers are `hermes_session`, `hermes_export` (relative path), `hermes_message_index`, and optional `hermes_source`. Source revision is the export file SHA-256; content digest is deterministic over role+text records. Duplicate session IDs fail `HERMES_SESSION_DUPLICATE`.

Reason codes: `HERMES_RECORD_INVALID`, `HERMES_LAYOUT_INVALID`, `HERMES_SESSION_DUPLICATE`. Warnings: `HERMES_NON_TEXT_BLOCKS_SKIPPED`, `HERMES_EMPTY_RECORDS_SKIPPED`, `HERMES_INACTIVE_RECORDS_SKIPPED`, `TOMBSTONED_SESSION_SKIPPED`. Stats include `exports_scanned`, `sessions`, `turns`, `skipped_blocks`, `skipped_records`, `inactive_records_skipped`, tombstoned/screening counts, and `screening_preset`. Synthetic fixtures live in `tests/integration/adapters/hermes_fixtures.py` and tests in `test_hermes_adapter.py` and `tests/security/test_hermes_adapter_security.py`.

## Codex rollout adapter (`firstparty.codex`)

Supported layout (read-only):

```text
<root>/sessions/<YYYY>/<MM>/<DD>/rollout-*.jsonl
```

Read only regular non-dot `.jsonl` files recursively under `<root>/sessions`; require `sessions/` to be a directory. Other Codex stores (auth, config, plugins, SQLite state/log/memory/goals, caches, history indexes) are never read. Symlinks and path escapes fail closed. The adapter rejects `reduction_policy` and supports only `mode=full_snapshot`.

Options: `screening_preset`, `screening_permissive_acknowledged`, `mode` (only `full_snapshot`). Unknown options fail with `SOURCE_OPTION_UNSUPPORTED`.

Record contract:
- Each rollout file requires a `session_meta` record with payload `session_id` or `id` and `cli_version`; supported CLI prefixes are `0.177.`, `0.178.`, and `0.179.`. Unsupported versions fail `CODEX_VERSION_UNSUPPORTED`. Session id is preserved as provenance; cwd, account/user IDs, git metadata, and base instructions are not emitted.
- Only `response_item` payloads with `type: "message"` and role `user` or `assistant` yield turns; content blocks `input_text`, `output_text`, and `text` contribute text. Other roles, tool/reasoning/auth/config fields, encrypted payloads, and all other record/payload types are ignored and counted in `skipped_records` or `non_message_records_skipped`.
- Malformed known record/message/block shapes and invalid/naive timestamps fail `CODEX_RECORD_INVALID`. Top-level timestamps are ISO-8601 with timezone; missing timestamps are allowed.
- Turn index is the non-empty record line index. Title is `codex / <session_id>`. Identifiers are `codex_session`, `codex_rollout`, `codex_record_index`, `codex_cli_version`. Source revision is rollout SHA-256; duplicate session IDs fail `CODEX_SESSION_DUPLICATE`.

Reason codes: `CODEX_RECORD_INVALID`, `CODEX_LAYOUT_INVALID`, `CODEX_SESSION_DUPLICATE`, `CODEX_VERSION_UNSUPPORTED`. Warnings: `CODEX_NON_TEXT_BLOCKS_SKIPPED`, `CODEX_EMPTY_RECORDS_SKIPPED`, `CODEX_NON_MESSAGE_RECORDS_SKIPPED`, `TOMBSTONED_SESSION_SKIPPED`. Stats include `rollouts_scanned`, `sessions`, `turns`, `skipped_blocks`, `skipped_records`, `non_message_records_skipped`, tombstoned/screening counts, and `screening_preset`. Synthetic fixtures live in `tests/integration/adapters/codex_fixtures.py` and tests in `test_codex_adapter.py` and `tests/security/test_codex_adapter_security.py`.

## omp session adapter (`firstparty.omp`)

Supported layout (read-only):

```text
<root>/agent/sessions/<encoded-project>/<session>.jsonl
```

Read only regular non-dot `.jsonl` files one directory below `agent/sessions/`; require `agent/sessions/` to be a directory. Nested `blobs/` sidecars, logs, terminal sessions, state databases, caches, config, and non-jsonl files are never read. Symlinks and path escapes fail closed. The adapter rejects `reduction_policy` and supports only `mode=full_snapshot`.

Options: `screening_preset`, `screening_permissive_acknowledged`, `mode` (only `full_snapshot`). Unknown options fail with `SOURCE_OPTION_UNSUPPORTED`.

Record contract:
- Each session file requires exactly one `type: "session"` record with integer `version == 3` and non-empty `id`; unsupported versions fail `OMP_VERSION_UNSUPPORTED`. Session `cwd` and other metadata are not emitted.
- `type: "message"` records with role `user` or `assistant` yield turns from `text` blocks; `thinking`, `toolCall`, `toolResult`, and other roles/blocks are ignored and counted. Other record types (`title`, `title_change`, `model_change`, `thinking_level_change`, `model_usage`, `custom`, `change`, unknown) are ignored and counted `non_message_records_skipped`.
- Malformed known session/message/block shapes and invalid/naive timestamps fail `OMP_RECORD_INVALID`. Top-level timestamps are ISO-8601 with timezone; missing timestamps are allowed.
- Turn index is the non-empty record line index. Title is `omp / <project> / <session_id>`. Identifiers are `omp_session`, `omp_project`, `omp_transcript`, `omp_record_index`, `omp_version`. Source revision is file SHA-256; duplicate session IDs fail `OMP_SESSION_DUPLICATE`.

Reason codes: `OMP_RECORD_INVALID`, `OMP_LAYOUT_INVALID`, `OMP_SESSION_DUPLICATE`, `OMP_VERSION_UNSUPPORTED`. Warnings: `OMP_NON_TEXT_BLOCKS_SKIPPED`, `OMP_EMPTY_RECORDS_SKIPPED`, `OMP_NON_MESSAGE_RECORDS_SKIPPED`, `TOMBSTONED_SESSION_SKIPPED`. Stats include `transcripts_scanned`, `sessions`, `turns`, `skipped_blocks`, `skipped_records`, `non_message_records_skipped`, tombstoned/screening counts, and `screening_preset`. Synthetic fixtures live in `tests/integration/adapters/omp_fixtures.py` and tests in `test_omp_adapter.py` and `tests/security/test_omp_adapter_security.py`.

## hx shell-history export adapter (`firstparty.hx`)

Supported layout (read-only):

```text
<root>/*.jsonl
```

Read only top-level regular non-dot `*.jsonl` files directly under the configured root (normally `hx-export.jsonl`), produced by `hx export --format jsonl --all`. Do not point this adapter at live hx databases, WAL/state paths, artifact blobs, or configuration; only the configured export root is read. Non-JSONL files and dotfiles are ignored; symlinks, symlinked components, path escapes, unexpected top-level directories, and non-directory roots fail closed. The adapter rejects `reduction_policy` (config and collection) and supports only `mode=full_snapshot`.

Options: `screening_preset`, `screening_permissive_acknowledged`, `mode` (only `full_snapshot`). Unknown options fail with `SOURCE_OPTION_UNSUPPORTED`.

Record contract:
- Each non-empty LF-delimited line is one session object with `schema_version` exactly `1.0.0` (unsupported string versions fail `HX_VERSION_UNSUPPORTED`; missing or non-string versions fail `HX_RECORD_INVALID`). Required `session_id` non-empty identifier, required `host` non-empty string (validated but never emitted), required finite epoch-second `started_at`, nullable finite `ended_at`, required `events` list, and required `artifacts` list. Arrays may be empty; nullable fields may be JSON null.
- Sessions with zero events are emitted as complete `SessionSourceState` records with zero turns and a deterministic content digest.
- Each event object requires integer non-bool `event_id` and `seq` (non-negative), finite epoch-second `started_at`, string `cwd` and `cmd`, nullable finite `ended_at`/`duration_ms`, and nullable integer `exit_code`. Events are ordered deterministically by `(seq, event_id, source position)`. One turn is emitted per event: `prompt` is the screened `cmd`, `summary` is content-safe outcome metadata such as `exit_code=0 duration_ms=1000` (`exit_code=unknown` when null), `timestamp` is `started_at` converted to UTC ISO-8601, and `title` is `hx / <session_id>`.
- `cwd`, `host`, artifact `kind`/`blob_path` values are validated for shape but never emitted in content, summaries, identifiers, or diagnostics. Artifacts are counted in `artifacts_excluded` and trigger `HX_ARTIFACTS_EXCLUDED`; they are not ingested.
- Turn index is the positional index in deterministic event order. Identifiers are `hx_session`, `hx_export` (relative path), `hx_event_seq`, and `hx_event_id`. Source revision is the export file SHA-256; content digest is deterministic over ordered event fields. Duplicate session IDs fail `HX_SESSION_DUPLICATE`. Tombstones skip sessions before payload validation.

Reason codes: `HX_RECORD_INVALID`, `HX_LAYOUT_INVALID`, `HX_SESSION_DUPLICATE`, `HX_VERSION_UNSUPPORTED`. Warnings: `HX_ARTIFACTS_EXCLUDED`, `TOMBSTONED_SESSION_SKIPPED`. Stats include `exports_scanned`, `sessions`, `turns`, `artifacts_excluded`, tombstoned/screening counts, `screening_preset`, `network_attempts`, and `required`. Synthetic fixtures live in `tests/integration/adapters/hx_fixtures.py` and tests in `test_hx_adapter.py` and `tests/security/test_hx_adapter_security.py`.

## Bash history snapshot adapter (`firstparty.bash-history`)

`firstparty.bash-history` is opt in and inactive unless it is explicitly listed in `sources` with `connector: "firstparty.bash-history"` and a matching `kind: session`. Registering the adapter does not add it to any default source configuration. A configured history source is active by default; set `enabled: false` to keep it inactive. Never point the configured `root` at a live host shell-history location; pass an exported or copied snapshot directory.

Supported layout (read-only):

```text
<root>/*.bash_history
```

Read only top-level regular non-dot files ending in `.bash_history`. Non-symlink dotfiles and other top-level regular files are ignored and never opened. Every top-level entry is inspected before dotfile skipping, so symlinks including dotfile symlinks are rejected; symlinked components in the configured root path or snapshot tree, path escapes, non-directory roots, unexpected top-level directories/non-regular entries, and unreadable paths fail closed with content-safe errors. The adapter rejects `reduction_policy` (config and collection) and supports only `mode=full_snapshot`.

Options: `screening_preset`, `screening_permissive_acknowledged`, `mode` (only `full_snapshot`). Unknown options fail with `SOURCE_OPTION_UNSUPPORTED`.

Record contract:
- Split on LF only (a trailing CR is tolerated); invalid UTF-8 fails closed with `BASH_HISTORY_RECORD_INVALID`. Empty and whitespace-only lines are skipped.
- A line beginning with `#` is a timestamp marker and must be exactly `#<non-negative-decimal-epoch>`. A malformed, non-numeric, repeated, or dangling timestamp line fails closed with `BASH_HISTORY_RECORD_INVALID`; this is a documented limitation for command lines beginning with `#`. A valid timestamp applies to the next command and is converted to UTC ISO-8601.
- Every other non-empty physical line is one command record. Bash multiline history entries are not reconstructed; each physical line is a separate turn and a trailing backslash stays part of the command. Lines are not merged or parsed as continuations.
- One synthetic session is emitted per snapshot file. The session ID is an opaque deterministic SHA-256 of the relative filename, so filename values or tokens never appear raw in session IDs, URIs, identifiers, or session states; the screened turn title is `bash / <relative-filename>`. Turn index is sequential (0-based) in file order. `summary` is empty: no exit status, duration, working directory, host, or session boundary is invented. Missing timestamps stay null.
- Identifiers are `bash_history_session`, `bash_history_file` (opaque filename identity), and `bash_history_line`. `source_revision` is the snapshot file SHA-256; `content_sha256` is deterministic over normalized `(timestamp, command)` records. Zero-command files emit a complete `SessionSourceState` with zero turns and the deterministic empty digest.
- Tombstones are checked against the opaque session ID before payload parsing; tombstoned files are skipped, counted, and trigger `TOMBSTONED_SESSION_SKIPPED`. Limits enforce `limits.max_file_bytes`, `limits.max_documents_per_source`, and `limits.max_snapshot_records`; cancellation is checked during discovery, parsing, and emission.

Reason codes: `BASH_HISTORY_RECORD_INVALID`, `BASH_HISTORY_LAYOUT_INVALID`. Warning: `TOMBSTONED_SESSION_SKIPPED`. Stats include `files_scanned`, `sessions`, `turns`, `tombstoned_sessions`, `screening_excluded_sessions`, `screening_preset`, `network_attempts`, and `required`. Synthetic fixtures live in `tests/integration/adapters/shell_history_fixtures.py` and tests in `test_bash_history_adapter.py` and `tests/security/test_shell_history_adapter_security.py`.

## zsh history snapshot adapter (`firstparty.zsh-history`)

`firstparty.zsh-history` is opt in and inactive unless it is explicitly listed in `sources` with `connector: "firstparty.zsh-history"` and a matching `kind: session`. Registering the adapter does not add it to any default source configuration. A configured history source is active by default; set `enabled: false` to keep it inactive. Never point the configured `root` at a live host shell-history location; pass an exported or copied snapshot directory.

Supported layout (read-only):

```text
<root>/*.zsh_history
```

Read only top-level regular non-dot files ending in `.zsh_history`. Non-symlink dotfiles and other top-level regular files are ignored and never opened. Every top-level entry is inspected before dotfile skipping, so symlinks including dotfile symlinks are rejected; symlinked components in the configured root path or snapshot tree, path escapes, non-directory roots, unexpected top-level directories/non-regular entries, and unreadable paths fail closed with content-safe errors. The adapter rejects `reduction_policy` (config and collection) and supports only `mode=full_snapshot`.

Options: `screening_preset`, `screening_permissive_acknowledged`, `mode` (only `full_snapshot`). Unknown options fail with `SOURCE_OPTION_UNSUPPORTED`.

Record contract:
- Physical lines are split on LF (a trailing CR is tolerated). A physical line ending in a backslash continues the record on the next line: the trailing backslash is removed and the joined newline is kept in the command, matching zsh escaped-newline/multiline behavior. A dangling continuation fails closed.
- Before screening, record bytes are decoded at UTF-8 character boundaries. Raw valid UTF-8 (including multibyte characters containing continuation byte `0x83`) is preserved, and zsh metafied bytes (`0x83` followed by the original byte XOR `0x20`) are decoded safely, including when raw UTF-8 and metafied bytes are mixed in the same logical/multiline record. A trailing or malformed metafication marker or invalid UTF-8 fails closed with `ZSH_HISTORY_RECORD_INVALID`.
- Extended history records use `: <start_epoch>:<elapsed>;<command>` with non-negative decimal epoch and elapsed values; malformed headers, timestamps, or out-of-range elapsed values fail closed. Start timestamps are converted to UTC ISO-8601; elapsed is validated but not projected. A line beginning with `: ` must be a valid extended record (documented limitation for commands beginning with that prefix).
- Other non-empty logical lines are plain one-command-per-line records with null timestamps. Empty and whitespace-only records and empty extended commands are skipped. No exit status, working directory, or session boundary is invented.
- One synthetic session is emitted per snapshot file. The session ID is an opaque deterministic SHA-256 of the relative filename, so filename values or tokens never appear raw in session IDs, URIs, identifiers, or session states; the screened turn title is `zsh / <relative-filename>`. Turn index is sequential (0-based) in file order. `summary` is empty and missing timestamps stay null.
- Identifiers are `zsh_history_session`, `zsh_history_file` (opaque filename identity), and `zsh_history_line`. `source_revision` is the snapshot file SHA-256; `content_sha256` is deterministic over normalized `(timestamp, command)` records. Zero-command files emit a complete `SessionSourceState` with zero turns and the deterministic empty digest.
- Tombstones are checked against the opaque session ID before payload parsing; tombstoned files are skipped, counted, and trigger `TOMBSTONED_SESSION_SKIPPED`. Limits enforce `limits.max_file_bytes`, `limits.max_documents_per_source`, and `limits.max_snapshot_records`; cancellation is checked during discovery, parsing, and emission.

Reason codes: `ZSH_HISTORY_RECORD_INVALID`, `ZSH_HISTORY_LAYOUT_INVALID`. Warning: `TOMBSTONED_SESSION_SKIPPED`. Stats include `files_scanned`, `sessions`, `turns`, `tombstoned_sessions`, `screening_excluded_sessions`, `screening_preset`, `network_attempts`, and `required`. Synthetic fixtures live in `tests/integration/adapters/shell_history_fixtures.py` and tests in `test_zsh_history_adapter.py` and `tests/security/test_shell_history_adapter_security.py`.

## Planned first-party session adapters (completeness work)

The remaining first-party session adapters are open completeness work, tracked as UC-R3e and UC-R3f in `docs/ROADMAP.md`. Neither is implemented or registered. Each candidate layout below is a planning input, not a supported schema; the source artifact, version, projection, and exclusions must be decided and covered by synthetic fixtures before implementation.

| Planned ID | Work package | Candidate read-only surface | Open decision |
| --- | --- | --- | --- |
| `firstparty.claude` | UC-R3e | `<claude-root>/projects/<encoded-project>/<session-id>.jsonl` Claude Code project transcripts | Verified root/export form and record schema from documented format and synthetic fixtures; no live-store inspection |
| `firstparty.dsh` | UC-R3f | Container-persisted `DSH_HOME` state volume with session state and storages | Pinned pre-release DSH release and session format, operator-provided read-only export/snapshot contract, exclusion of settings/patch/credentials/telemetry/image state |

Do not inspect live harness storage to infer a schema, copy real transcripts into fixtures, or register a speculative adapter. When a decision lands, implement the adapter through this contract with synthetic fixtures, explicit registration, shared screening, tombstone handling, content-safe fail-closed diagnostics, and the read-only rules above. Planned completeness IDs are `firstparty.claude` and `firstparty.dsh`.

## Fixture and contract-test requirements

- Use synthetic fixtures only. Never copy real Cursor transcripts, ChatGPT
  exports, personal data, secrets, private hostnames, absolute host paths, or
  live service data into tests, fixtures, docs, or issues. Build runtime
  fixtures in temporary directories and keep committed fixtures minimal and
  clearly synthetic.
- UC-R3a committed a synthetic tree under `conformance/fixtures/cursor/` and
  runtime builders in `tests/integration/adapters/cursor_fixtures.py`.
- Minimum tests for a new adapter:
  - explicit registry resolution, duplicate registration, unknown connector
    (`CONNECTOR_NOT_REGISTERED`), and kind mismatch (`CONNECTOR_KIND_MISMATCH`);
  - descriptor contract (`network_access=false`, `mutates_sources=false`,
    first-party prefix) and config validation/integration;
  - parsing, ordering, deterministic identity, provenance, and stats;
  - malformed/unsupported input fail-closed behavior with content-safe
    errors/warnings (assert raw markers never appear in the error envelope);
  - symlink/containment, size/count limits, and source-tree immutability;
  - screening presets (`strict`, `balanced`, acknowledged `permissive`),
    permissive guardrails, and residual-scan cleanliness;
  - tombstones and session-state consistency;
  - CLI/config build path (for example `validate-config`, `index plan`, and an
    index build) using the first-party connector.
- Run the full suite, the sanitized-source scanner, and `git diff --check`
  before handing off. Do not weaken existing security tests or contracts.

## Packaging guidance

- Keep adapters in the same repository and Python distribution unless a
  packaging constraint forces otherwise. `pyproject.toml` discovers packages
  under `src`, so a new `unified_context_adapters` package is included without
  extra package-data rules.
- Do not add external dependencies. Adapters may use the Python standard
  library and public core contracts (`unified_context_core.connectors.base`,
  `models`, `identity`, `screening`, `errors`).
- Avoid import cycles: core imports the first-party registry lazily inside
  `default_connector_registry()`; adapter modules may import core modules at
  top level but must not import private core helpers without a documented,
  tested reason.
- If a future adapter must ship separately, keep registration explicit and
  operator-controlled. Do not introduce entry-point auto-discovery; document
  the compatibility requirement and pin against the core contract versions.

## Handling unsupported inputs

- Fail closed with a typed `CoreError`: fixed content-free message, stable
  reason code, safe `field_name`/`source_instance`, and the appropriate error
  code (`SOURCE_UNAVAILABLE` for missing roots, `POLICY_VIOLATION` for invalid
  records/containment/limits).
- Do not echo raw input lines, payload values, absolute paths, or identifiers
  that may carry secrets. Safe relative provenance and record line/index
  numbers are acceptable diagnostics.
- Do not silently skip malformed records, guess a schema version, or fall back
  to reading a neighboring file. Document the limitation and require an
  explicit adapter change plus synthetic tests when a new shape is observed.
- Warnings are stable content-free codes (for example
  `CURSOR_NON_TEXT_BLOCKS_SKIPPED`), never text fragments from the source.
