#!/usr/bin/env python3
# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Report real candidate endpoints; optional metadata discovery, never bulk acquisition."""

import argparse
import csv
import sqlite3
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from quant_platform.data.source_catalog import DIRECTORIES, Catalog, discover
from quant_platform.operations import NotDue, Operations


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--discover", nargs="+", choices=[*DIRECTORIES, "all"])
    parser.add_argument("--minimum", type=int, default=1000)
    parser.add_argument("--output", type=Path, default=Path("artifacts/source-inventory.csv"))
    args = parser.parse_args()
    data = Path("data")
    providers = (
        list(DIRECTORIES) if args.discover and "all" in args.discover else args.discover or []
    )
    for provider in dict.fromkeys(providers):
        try:
            print(f"{provider}: {discover(data, provider)} published endpoints")
        except (ValueError, NotDue, OSError, sqlite3.Error) as exc:
            print(f"{provider}: not refreshed ({exc})")
    rows = Catalog(data / "sources.sqlite").all()
    settings = (
        Operations(data / "operations.sqlite", read_only=True).settings()
        if (data / "operations.sqlite").is_file()
        else {}
    )
    output = args.output
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fields = ["id", "provider", "title", "kind", "url", "reference", "access", "priority", "status"]
    with output.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        for item in rows:
            record = {
                **asdict(item),
                "status": settings.get(f"public.catalog.source.{item.id}.status", "Not acquired"),
            }
            # External metadata can contain formula-like text; do not execute it in a spreadsheet.
            writer.writerow(
                {
                    k: "'" + v if v.startswith(("=", "+", "-", "@", "\t", "\r")) else v
                    for k, v in record.items()
                }
            )
    print(f"{len(rows)} distinct endpoints; {dict(Counter(s.provider for s in rows))}")
    print(f"Saved {output}; counts are candidates, not live-tested or independent publishers.")
    if len(rows) < args.minimum:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
