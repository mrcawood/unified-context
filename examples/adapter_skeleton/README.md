# Adapter skeleton example

Synthetic-only local wiring for config, policy, connector, and server
shapes. It contains no discovery, deployment, credentials, real endpoint, or
archive implementation. It is not a second core implementation. The upstream
adapter lives in `unified_context_core.adapter`; this skeleton is kept as a
synthetic wiring example and its tool list mirrors the nine core tools.

## Offline install and test

Set `UNIFIED_CONTEXT_ROOT` to the repository root so `load_example()` can
resolve `conformance/fixtures`:

```bash
export UNIFIED_CONTEXT_ROOT="$PWD"
python -m venv venv
venv/bin/python -m pip install ".[test]"
venv/bin/python -m pytest -q tests/test_smoke.py
venv/bin/example-context-adapter-smoke --synthetic --json
```

The smoke payload reports all three fixture roots and is `ok=false` (exit 1)
if any is missing. `load_example(root=...)` may be used instead of the
environment variable. The source layout can derive the repository root
automatically; an installed skeleton requires `UNIFIED_CONTEXT_ROOT`.
