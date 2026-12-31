# Compatibility and release matrix

## Distribution versions

| Component | Version |
| --- | --- |
| `unified-context-core` | `1.2.0` |
| MCP contract | `1.0.0` |
| Config/policy schema | `1.0.0` |
| Normalized document/turn schema | `1.0.0` |
| SQLite storage schema | `3.1.0` |
| Postgres storage schema | `3.1.0` (builtin:postgres; public schema only; legacy v1/v2 migration sources rejected; current-schema side-by-side migration typed unsupported) |
| Snapshot envelope | `2.0.0` |
| Backend contract | `storage-retrieval-v1` |
| Identity map | `1.0.0` |

`unified-context-core` is the single installable runtime distribution in the
repository. First-party adapters live in `src/unified_context_adapters` in the
same repository and distribution. The repository uses one layout with no
`packages/` directory and no workspace lock file.

## Runtime matrix

- CPython `>=3.14,<3.15` on Linux/POSIX only.
- The release evidence records the exact CPython, Linux kernel, and SQLite
  tuple used for the clean-install smoke. The current baseline tuple is
  CPython 3.14.9 and SQLite 3.53.1.
- Unsupported platforms fail closed with `UNSUPPORTED_PLATFORM`.
- No Windows-native, macOS, or non-POSIX ACL support is claimed.
- Additional runtimes require separate evidence and a specification
  revision.

## Compatibility policy

Core N/N-1 compatibility: core `1.2.0` treats `1.1.0` as the rollback-only
previous generation. The remote contract negotiation matrix is covered by core
tests. Adapter N/N-1 compatibility requires a prior-version adapter installed
next to the core; the core-only conformance suite reports it as `NOT_RUN` and
records `core_n_n_minus_1` with the previous core generation `1.1.0`.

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

Release artifacts are built from a clean committed source tree and are not
part of the public source tree. `scripts/build_release_metadata.py` produces
`release-manifest.json`, `provenance.json`, and `SHA256SUMS` and maps the
contract/config/document/turn/storage/snapshot versions to the exact wheel
and sdist hashes. `provenance.json` binds those artifacts to the clean source
tree (source commit, tree, and source diff hash), and
`scripts/verify_release.py` verifies the metadata and hashes.

A checksum provides integrity only; release trust additionally requires an
operator-configured signer/trust anchor before any publication. No production
signing identity or artifact-store endpoint is embedded in these artifacts.
