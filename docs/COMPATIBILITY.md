# Compatibility and release matrix

## Distribution versions

| Component | Version |
|---|---|
| `unified-context-core` | `1.1.0` |
| `unified-context-mcp` (Dell adapter) | `0.3.0` |
| MCP contract | `1.0.0` |
| Config/policy schema | `1.0.0` |
| Normalized document/turn schema | `1.0.0` |
| SQLite storage schema | `3.1.0` |
| Postgres storage schema | `3.1.0` (builtin:postgres; public schema only; legacy v1/v2 migration sources rejected; current-schema side-by-side migration typed unsupported) |
| Snapshot envelope | `2.0.0` |
| Backend contract | `storage-retrieval-v1` |
| Identity map | `1.0.0` |

The adapter's published runtime dependency is the exact pin
`unified-context-core==1.1.0`. The uv workspace source mapping is
development metadata only; it is not a substitute for the published pin.
`packages/unified-context-mcp/uv.lock` is retired, and the root `uv.lock`
is the only workspace lock.

## Runtime matrix

- CPython `>=3.14,<3.15` on Linux/POSIX only.
- The release evidence records the exact CPython, Linux kernel, and SQLite
  tuple used for the clean-install smoke. The current baseline tuple is
  CPython 3.14.9 and SQLite 3.53.1.
- Unsupported platforms fail closed with `UNSUPPORTED_PLATFORM`.
- No Windows-native, macOS, or non-POSIX ACL support is claimed.
- Additional runtimes require separate evidence and a specification
  revision.

## Initial-release compatibility

Core N/N-1 compatibility is the rollback-only previous generation `1.0.0`
for core 1.1.0. Adapter compatibility for legacy adapter `0.2.2` against
core `1.1.0` / adapter `0.3.0` is `NOT_RUN` until an adapter compatibility
test is installed; the report records `core_contract.status=PASS` and
`adapter_compatibility.status=NOT_RUN`. The explicit remote contract
negotiation matrix is covered by core tests. N/N-1 is mandatory from this
minor onwards.

Within a major contract version:

- new response fields are optional and have documented defaults;
- `ucturn:v1` accepts an optional canonical `id=<encoded turn_id>` form in
  addition to the numeric positional index; existing numeric URIs remain
  valid and unchanged;
- existing field meaning, error codes, ranking stage order, and normal
  legacy text do not change silently;
- capabilities are advertised before use;
- deprecation lasts at least one minor release and one adapter release
  cycle, whichever is longer;
- security fixes may reject previously accepted unsafe input in a patch
  release with a stable error and migration note.

## Artifact compatibility

`release-manifest.json` maps the contract/config/document/turn/storage/
snapshot versions to the exact wheel and sdist hashes. `provenance.json`
binds those artifacts to the clean committed source tree (source commit,
tree, and source diff hash). A checksum provides integrity only; release
trust additionally requires an operator-configured signer/trust anchor
before any publication. No production signing identity or artifact-store
endpoint is embedded in these artifacts.