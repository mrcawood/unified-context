# Adapter skeleton example

Synthetic-only local wiring for config, policy, connector, and server
shapes. It contains no discovery, deployment, credentials, real endpoint, or
archive implementation. It is not a second core implementation. The upstream
adapter lives in `unified_context_core.adapter`; this skeleton is kept as a
synthetic wiring example and its tool list mirrors the nine core tools.

## Local install and test

Run from the repository root (or set `REPO=/path/to/unified-context` and prefix
the commands with `cd "$REPO"`):

```bash
# From the repository root: generate the synthetic fixtures first.
python3.14 scripts/setup_fixtures.py
export UNIFIED_CONTEXT_ROOT="$PWD"
cd examples/adapter_skeleton
python -m venv venv
venv/bin/python -m pip install --upgrade pip
venv/bin/python -m pip install -e ".[test]"
venv/bin/python -m pytest -q tests/test_smoke.py
venv/bin/example-context-adapter-smoke --synthetic --json
```

Offline installs from a wheelhouse follow the same sequence as
`docs/INSTALL_OFFLINE.md`: install `setuptools` and `wheel` first, then
`pip install --no-index --no-build-isolation --find-links "$WHEELHOUSE"
"$REPO/examples/adapter_skeleton[test]"` with `UNIFIED_CONTEXT_ROOT="$REPO"`.

The smoke payload reports all three fixture roots and is `ok=false` (exit 1)
if any is missing. `load_example(root=...)` may be used instead of the
environment variable. The source layout can derive the repository root
automatically; an installed skeleton requires `UNIFIED_CONTEXT_ROOT`.
