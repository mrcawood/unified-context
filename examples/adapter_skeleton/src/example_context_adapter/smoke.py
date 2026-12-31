"""Synthetic smoke entry point."""

import json

from .config import load_example
from .connectors import connector_inventory
from .policy import policy_descriptor
from .server import tool_names


def run_smoke(root=None) -> dict[str, object]:
    config = load_example(root)
    fixture_roots = {
        "kb_root": config.kb_root,
        "workstreams_root": config.workstreams_root,
        "git_root": config.git_root,
    }
    roots_exist = {
        name: path.is_dir() for name, path in fixture_roots.items()
    }
    return {
        "ok": all(roots_exist.values()),
        "silo": config.silo,
        "repo_root": str(config.repo_root),
        "fixture_roots": {
            name: str(path) for name, path in fixture_roots.items()
        },
        "fixture_roots_exist": roots_exist,
        "sessions_enabled": config.sessions_enabled,
        "connectors": list(connector_inventory()),
        "policy": policy_descriptor(),
        "tools": list(tool_names()),
        "transport": "stdio",
        "synthetic": True,
    }


def main() -> int:
    payload = run_smoke()
    print(json.dumps(payload, sort_keys=True))
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
