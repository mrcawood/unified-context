#!/usr/bin/env python3
"""Run the WP-I unified-context webhook receiver from environment settings."""

from __future__ import annotations

import sys

from unified_context_core.ops.webhook import WebhookError, config_from_env, serve


def main() -> int:
    try:
        config = config_from_env()
    except WebhookError as exc:
        sys.stderr.write(f"webhook configuration error: {exc.reason}\n")
        return 2
    serve(config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
