#!/usr/bin/env python3
"""Run a non-destructive restore drill against a dump into a temporary DB."""

from __future__ import annotations

import argparse
import json

from unified_context_core.ops.restore import run_restore_drill


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dump", required=True)
    parser.add_argument("--production-database", default="unified_context")
    parser.add_argument("--restore-target")
    args = parser.parse_args(argv)
    result = run_restore_drill(
        args.dump,
        production_database=args.production_database,
        restore_target=args.restore_target,
    )
    print(json.dumps(result.to_dict(), sort_keys=True))
    return 0 if result.status == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
