# Offline installation

This guide installs Unified Context on Linux/POSIX with CPython
`>=3.14,<3.15` without network access. SQLite is the default and reference
storage backend; `builtin:postgres` is optional.

## Inputs

- `$WHEELHOUSE`: operator-approved local wheelhouse containing the runtime
  and optional test dependencies.
- `$SOURCE`: an extracted source distribution (`unified-context-core-1.2.0`)
  or a git clone of the repository.
- No network access is used or required.

Release artifacts are built from source on a clean committed tree and are not
shipped in the public repository. To produce a wheel, sdist, and release
metadata from a clean checkout, use `python -m build` and
`scripts/build_release_metadata.py`, then verify with
`scripts/verify_release.py`. For an offline install, install directly from
the extracted sdist or clone, or from a wheel built from that source.

## Core install and checks

```bash
export SOURCE=/path/to/unified-context-core-1.2.0
python -m venv venv
venv/bin/python -m pip install --no-index --find-links "$WHEELHOUSE" "$SOURCE"
venv/bin/python -m pip check
SMOKE_DIR="$(mktemp -d)"
cd /
"$OLDPWD/venv/bin/unified-context-core" conformance run --profile synthetic-v1 --json-report "$SMOKE_DIR/core-smoke.json"
```

`core-smoke.json` is deliberately written to a temporary evidence directory,
never into the source tree, so the documented validation leaves source and
release files unchanged. The `generic-v1` profile remains the default;
`synthetic-v1` is an alternate synthetic conformance profile.

The release acceptance evidence records the exact CPython, Linux, and
SQLite tuple. Unsupported platforms fail closed with
`UNSUPPORTED_PLATFORM`; no Windows-native, macOS, or non-POSIX ACL support
is claimed.

## Backend conformance (core-only)

No additional adapter wheel is required or needed for backend conformance. The
backend suite exercises core activation and rollback. Its legacy-adapter
old-binary sub-check is reported as `NOT_RUN` with
`adapter_status=NOT_INSTALLED` when no adapter is installed, and the suite
remains `PASS`:

```bash
"$OLDPWD/venv/bin/unified-context-core" conformance run --suite backend --backend sqlite --fixtures "$SOURCE/conformance/fixtures" --json-report "$SMOKE_DIR/backend-conformance.json"
```

The report must contain `suite=backend`, `backend=sqlite`, and
`contract=storage-retrieval-v1`.

## Adapter skeleton

The synthetic adapter skeleton under `examples/adapter_skeleton` (package
`example_context_adapter`, console command
`example-context-adapter-smoke`) is local wiring only. It has no discovery,
deployment, credentials, real endpoint, or canonical archive implementation.
A clean venv needs the setuptools and wheel build backend for
`--no-build-isolation`; install the skeleton with its `[test]` extra so
pytest is available. Point `UNIFIED_CONTEXT_ROOT` at the extracted source or
checkout so `load_example()` resolves `conformance/fixtures`:

```bash
export SOURCE=/path/to/unified-context-core-1.2.0
export UNIFIED_CONTEXT_ROOT="$SOURCE"
python3.14 "$SOURCE/scripts/setup_fixtures.py"
python -m venv skeleton-venv
skeleton-venv/bin/python -m pip install --no-index --find-links "$WHEELHOUSE" "setuptools>=68" wheel
skeleton-venv/bin/python -m pip install --no-index --no-build-isolation --find-links "$WHEELHOUSE" "$SOURCE/examples/adapter_skeleton[test]"
cd /
"$OLDPWD/skeleton-venv/bin/python" -m pytest -q "$SOURCE/examples/adapter_skeleton/tests/test_smoke.py"
"$OLDPWD/skeleton-venv/bin/example-context-adapter-smoke" --synthetic --json
```
