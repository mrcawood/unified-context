#!/usr/bin/env python3
"""Export unified-context Prometheus text metrics from a metrics state file."""

from __future__ import annotations

import argparse
import json

from unified_context_core.ops.metrics import export_metrics


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True)
    parser.add_argument("--output")
    parser.add_argument("--silo")
    args = parser.parse_args(argv)
    result = export_metrics(args.state, args.output, silo=args.silo)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
