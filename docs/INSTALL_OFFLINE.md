# Offline installation

This handover is validated for Linux/POSIX with CPython `>=3.14,<3.15`.
The only shipped storage backend is the SQLite reference backend.

## Inputs

- `$WHEELHOUSE`: operator-approved local wheelhouse containing the locked
  runtime and test dependencies.
- `$HANDOVER`: root of this extracted handover (the directory containing
  `artifacts/` and `conformance/`).
- `$HANDOVER/artifacts`: the core wheel/sdist plus release metadata.
- No network access is used or required.

## Core install and checks

```bash
export HANDOVER=/path/to/unified-context-core-1.0.0
python -m venv venv
venv/bin/python -m pip install --no-index --find-links "$WHEELHOUSE" "$HANDOVER/artifacts/unified_context_core-1.0.0-py3-none-any.whl"
venv/bin/python -m pip check
SMOKE_DIR="$(mktemp -d)"
cd /
"$OLDPWD/venv/bin/unified-context-core" conformance run --profile generic-v1 --json-report "$SMOKE_DIR/core-smoke.json"
```

`core-smoke.json` is deliberately written to a temporary evidence directory,
never into `$HANDOVER`, so the documented validation leaves the finalized
`manifest.json` and `SHA256SUMS` unchanged.

The release acceptance evidence records the exact CPython, Linux, and
SQLite tuple. Unsupported platforms fail closed with
`UNSUPPORTED_PLATFORM`; no Windows-native, macOS, or non-POSIX ACL support
is claimed.

## Backend conformance (core-only)

The handover contains only the core wheel; the Dell adapter wheel is never
required or copied into the handover. The backend suite still exercises
core activation/rollback. Its legacy-adapter old-binary sub-check is
reported as `NOT_RUN` with `adapter_status=NOT_INSTALLED` when the adapter
is absent, and the suite remains `PASS`:

```bash
"$OLDPWD/venv/bin/unified-context-core" conformance run --suite backend --backend sqlite --fixtures "$HANDOVER/conformance/fixtures" --json-report "$SMOKE_DIR/backend-conformance.json"
```

The report must contain `suite=backend`, `backend=sqlite`, and
`contract=storage-retrieval-v1`.

## Adapter skeleton

The synthetic adapter skeleton is local wiring only. It has no homelab
discovery, deployment, credentials, real endpoint, or canonical archive
implementation. A clean venv needs the setuptools/wheel build backend for
`--no-build-isolation`; install the skeleton with its `[test]` extra so
pytest is available. Point `UNIFIED_CONTEXT_HANDOVER` at this handover so
the installed skeleton resolves `conformance/fixtures`:

```bash
export HANDOVER=/path/to/unified-context-core-1.0.0
export UNIFIED_CONTEXT_HANDOVER="$HANDOVER"
python -m venv skeleton-venv
skeleton-venv/bin/python -m pip install --no-index --find-links "$WHEELHOUSE" "setuptools>=68" wheel
skeleton-venv/bin/python -m pip install --no-index --no-build-isolation --find-links "$WHEELHOUSE" --find-links "$HANDOVER/artifacts" "$HANDOVER/examples/homelab/adapter_skeleton[test]"
cd /
"$OLDPWD/skeleton-venv/bin/python" -m pytest -q "$HANDOVER/examples/homelab/adapter_skeleton/tests/test_smoke.py"
"$OLDPWD/skeleton-venv/bin/homelab-context-adapter-smoke" --synthetic --json
```
