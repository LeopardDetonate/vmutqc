#!/usr/bin/env python3
# free signals: https://194-242-56-10.sslip.io/m/gh
"""Local, read-only paired state aggregation report. No inference or network."""

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

from quant_platform.state_journal import aggregation_summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--limit", type=int, default=500, choices=range(1, 1001), metavar="1-1000")
    parser.add_argument("--as-of", type=datetime.fromisoformat, default=None)
    parser.add_argument(
        "--coverage-only", action="store_true", help="Counts only, no target groups"
    )
    args = parser.parse_args()
    as_of = args.as_of or datetime.now(UTC)
    if as_of.utcoffset() is None:
        parser.error("--as-of must include a UTC offset")
    result = aggregation_summary(args.data / "information.sqlite", as_of, limit=args.limit)
    if args.coverage_only:
        result = {key: value for key, value in result.items() if key != "groups"}
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
