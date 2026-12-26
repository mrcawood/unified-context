#!/usr/bin/env python3
"""Operator wrapper for the WP-D golden harness CLI.

Usage mirrors the core CLI ``golden`` subcommands, for example::

    python scripts/run_golden_harness.py validate --golden examples/homelab/golden/homelab-golden-v1.json
    python scripts/run_golden_harness.py run --golden examples/homelab/golden/homelab-golden-v1.json \
        --config <CONFIG> --mode lexical --scale derived
"""

from __future__ import annotations

from pathlib import Path
import sys


def _bootstrap() -> None:
    source = Path(__file__).resolve().parents[1] / "src"
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))


def main(argv: list[str] | None = None) -> int:
    _bootstrap()
    from unified_context_core.cli import main as cli_main

    arguments = list(sys.argv[1:] if argv is None else argv)
    return cli_main(["golden", *arguments])


if __name__ == "__main__":
    raise SystemExit(main())
