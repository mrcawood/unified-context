# Unified Context Core security profile

This document describes the security contract for `unified-context-core` and
the adapter-local controls that surround it. All examples are synthetic. No
production endpoint, credential, private identifier, or personal path is part
of this profile.

## Transport profile

The default transport is `stdio`: it creates no listener and rejects any
configured bind address. A `loopback` transport is also permitted, but only
with the exact address `127.0.0.1` or `::1`; wildcard and LAN addresses are
rejected before socket creation. `allow_wildcard_bind=true` is invalid for
both default modes.

A `non-loopback` transport is disabled unless every control below is present
and validated before any socket is created:

- an explicit, non-loopback IP bind address;
- a named consumer;
- a resolvable adapter-local `authn_ref`;
- at least one non-empty client scope; and
- `allow_wildcard_bind=true` when the bind address is unspecified.

The normative cross-field matrix is enforced by
`unified_context_core.config.validate_transport_matrix` and
`unified_context_core.mcp.transport_security.validate_transport_security`.
The validator accepts a `socket_factory` probe so callers can prove invalid
configurations fail before listener construction. Generic conformance and
release examples use only `stdio` or `loopback`.

## Adapter-local authenticator and scope contract

Caller authentication is adapter-local. Core never contains a production
authenticator, token, credential, or discovery mechanism. A non-loopback
adapter supplies an `authn_ref` resolver that returns an object with an
`authenticate(credentials)` method; unresolvable or malformed authenticators
fail closed with `AUTHN_UNRESOLVED` or `AUTHN_INVALID`.

`AuthorizationPolicy` performs server-side authorization. Client-side
filtering is not authorization. Each `ClientScope` grants:

- `client_id`;
- allowed `source_instances`;
- allowed `tools`; and
- independent `session_silos`.

Requested sources and silos are intersected with the caller scope and the
available set. Session-silo grants never derive from source-instance grants.
An unknown caller, an ungranted tool, or an empty intersection receives the
same non-disclosure error as a missing resource; private source names and
foreign silo existence are not revealed.

## Loopback adapter authentication

The upstream MCP adapter (`unified_context_core.adapter`) verifies
`Authorization: Bearer <token>` on every HTTP request even in loopback mode.
The adapter config carries `schema_version`, `core_config`,
`backend_registry`, loopback-only `transport`, `auth.token_file` and
`auth.realm`, bounded `limits`, and content-free `audit` settings. Bind
addresses are validated to `127.0.0.1` or `::1` before any listener is
constructed; `0.0.0.0`, `::`, LAN addresses, and non-loopback modes fail
closed. The adapter serves only the nine core tools.

Per-client tokens load from one operator-owned token file that must be a
regular non-symlink file, owned by the current or trusted UID, strictly mode
`0600` (for example `0400` and `0700` are rejected), and bounded in size. The
file is opened with `O_NOFOLLOW`, validated by `fstat` on the descriptor, and
read from that same descriptor so a path swap cannot bypass validation.
Entries carry `client_id`, `token`, and optional RFC3339 `expires_at` with
timezone. The adapter hashes candidate and stored tokens to fixed-length
digests and calls `hmac.compare_digest` against every entry without
short-circuiting. Missing, malformed, wrong, and expired credentials return
the same content-free 401 response; negative tests cover all four. Only the
ASGI `lifespan` scope passes unauthenticated; HTTP requests require auth,
`websocket` scopes are closed, and unknown ASGI scope types fail closed.
Successful calls record only the authenticated client id and contract audit
fields. Adapter requests are bounded by `limits.request_timeout_ms` and
`limits.max_request_bytes`; the body limit is enforced over the actual ASGI
receive stream so chunked or dishonest Content-Length bodies cannot bypass it,
and conflicting or invalid Content-Length headers are rejected. Raw exception
text, queries, headers, paths, and tokens never enter errors or audit.
Timed-out tool calls return a bounded `TIMEOUT` from a fixed worker pool with
capped in-flight calls; Python threads cannot be cancelled cooperatively, so a
timed-out worker holds its slot until it returns and repeated timeouts shed
capacity instead of accumulating unbounded threads. Raw-content audit is
rejected (`AUDIT_CONTENT_FORBIDDEN`).

## Content-free audit schema

Audit is content-free by default. `build_audit_record` accepts only the
contract fields below and drops every other input field:

| Field | Type | Rule |
| --- | --- | --- |
| `timestamp` | string | bounded RFC3339 with timezone |
| `client_id` | string | `^[a-z0-9][a-z0-9._-]{0,63}$` or `redacted` |
| `tool` | string | same token grammar or `redacted` |
| `source_instances` | array | sorted unique safe source tokens |
| `silo` | string | optional safe silo token |
| `outcome` | string | bounded audit token |
| `error_code` | string | optional bounded audit token |
| `latency_ms` | integer | non-negative |
| `index_build_id` | string | optional bounded audit token |

Raw queries, prompts, bodies, paths, credentials, and arbitrary payload keys
are not audit fields. `assert_content_free_audit` rejects non-contract keys,
control characters, unsafe tokens, and invalid timestamps.
`audit_content=true` is a local-only retention option: it requires an
explicit `audit_retention_days`, and strict validation rejects it with
`STRICT_AUDIT_CONTENT`.

## Local-only raw-query retention profile

Core does not retain raw queries in audit, health, capabilities, logs, or
evidence. The only supported raw-query retention mode is an adapter-local,
explicitly configured `audit_content=true` profile with a bounded retention
period. That mode is outside generic conformance and release artifacts, and
it never makes raw query text part of the portable core contract.

## Snapshot, identity, and storage controls

- Silo, source, and producer IDs use strict grammars before path or remote
  operations. Native IDs are percent-encoded into stable URIs. `ucturn:v1`
  supports both the numeric positional index and the canonical
  `id=<encoded turn_id>` form; the two are unambiguous because `=` is not
  emitted by the percent-encoder's unreserved set.
- Snapshot v2 names are injective: `<silo>~<producer_id>.jsonl`. The `~`
  delimiter is forbidden by the ID grammar. Current and last-good snapshots
  receive the same full validation, including producer authorization,
  owner-only modes, count and digest checks, and full-record leak scans.
- Legacy v1 snapshots are read-only preflighted and require an explicit
  `sessions re-export` before activation. Original bytes remain unchanged
  until the replacement passes the complete gate.
- Tombstones filter ingestion, indexes, caches, exports, current and last-good
  snapshots, retained generations, read paths, activation, and rollback.
  A tombstoned retained generation is replaced by a validated filtered
  generation rather than being activated directly.
- SQLite generations are private, validated, and activated by an atomic
  symlink transition. Readers open `mode=ro` and create nothing.
- Source-driven absence or explicit-deletion pruning requires complete
  coverage, a fresh restore receipt covering every affected store and realm,
  and first-prune authorization. `DELTA` omissions carry forward and never
  infer absence.

## Conformance and sanitized-source scanning

`unified-context-core conformance run` maps SEC-01 through SEC-16 and AC-01
through AC-25 to tests, emits JUnit and JSON, runs both `generic-v1` and
`synthetic-v1` profiles, includes the SQLite backend-conformance report, and
executes mutation checks that prove the suite detects removed controls.

`scripts/scan_sanitized.py --source-tree` checks source for private
identifiers, credential shapes, tokens, private keys, email addresses,
absolute personal paths, non-allowlisted URLs, IP addresses, and reduction
metadata grammar. `--release` applies the same checks to every file and
archive member. The scanner reports `status`, `files_scanned`,
`archives_scanned`, `findings`, `reduction_metadata_values_valid`, and
`network_used`. Archives are recognized by magic bytes (gzip, zip, tar,
bzip2, and xz), independent of extension, and inspected recursively under
depth, member, and byte bounds; symlinks and non-regular files are rejected.
Absolute POSIX path detection covers common system and private roots, with
only the exact documented safe system paths `/usr/bin/env`, `/bin/sh`,
`/bin/bash`, and `/dev/null` allowlisted.

Requirement statuses are derived from cited test node IDs in JUnit XML
supplied with `conformance run --test-results`. A requirement is `PASS`
only when every cited test exists and passed; missing or failing results
are `NOT_RUN` or `FAIL`. In-process conformance probes supplement, but never
replace, those test results.

## Residual security notes

- Operations secrets (webhook HMAC secret, Postgres auth, restic
  repository and password, provider API keys) are file or environment inputs
  outside the repository. The webhook verifies HMAC-SHA256 before parsing,
  refuses wildcard binds, and returns content-free errors. Metrics state and
  Prometheus exposition are content-free; restore receipts live in the
  configured private directory with `0700` or `0600` modes. Provider balance
  and usage tooling is not served by the core MCP surface.
- The current core keeps the 1.0.0 generation as a rollback-only previous
  release; adapter compatibility for legacy adapter 0.2.2 against the current
  core and adapter 0.3.0 is `NOT_RUN` until an adapter compatibility test is
  installed. The explicit remote negotiation matrix is covered by core tests.
- Backup erasure without a configured adapter is `UNSUPPORTED/UNVERIFIED` and
  is not claimed as erased.
- Snapshots are projections, not canonical full-fidelity archives.
- The conversation archive connector reads only `manifest.json` and
  `canonical/` shards, refuses raw export layouts, rejects `DELTA`, verifies
  canonical content hashes and manifest and record counts, validates citation
  identifiers, maps attachment references to turn artifacts, and declares
  `network_access=false` and `mutates_sources=false`. Tombstone-store load
  failures abort collection fail-closed.
- Raw ChatGPT reduction tooling reads only root-level conversation JSON
  files; raw zips and `User Online Activity`, `Financial`, and `User Profile`
  are excluded without being opened, zip and archive magic bytes fail closed,
  and symlinks or non-regular entries fail containment. Dry-run plans and
  review records are content-safe. Any write requires a signed `APPROVED`
  non-synthetic PII review artifact bound to the policy fingerprint and plan
  digest, verified with an operator-owned mode `0600` or `0400` key; pending,
  unsigned, tampered, expired, wrong-policy, synthetic-only, or
  exclusion-altered artifacts are rejected. Apply emits only
  reduction-eligible records to a private atomic reduced archive and verifies
  archive citations resolve; raw zips are never indexed. Live raw ingest
  remains gated on the signed review artifact.
- No production signer, live endpoint, or deployment credential is part of
  this repository.
