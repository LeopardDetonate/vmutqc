# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Plan, import and verify ALFRED snapshots without provider access."""

import argparse
import csv
import hashlib
import io
import json
import sqlite3
from datetime import date, datetime
from pathlib import Path

from quant_platform.data.alfred import (
    DATABASE,
    ENDPOINT,
    HOST,
    MAX_BYTES,
    MAX_CHECKS,
    MAX_DISCOVERY_PAGE,
    MAX_RECEIPTS,
    ORIGINS,
    VintageCheck,
    VintageImport,
    VintageRequest,
    archive_vintage,
    archive_vintages,
    discover_vintage_receipts,
    read_vintage,
    review_vintage_set,
    select_vintage_observation,
    select_vintage_observations,
    vintage_summary,
)
from quant_platform.local_inputs import read_regular_file


def _read_import_batch(path: Path, manifest_digest: str) -> list[VintageImport]:
    manifest = read_regular_file(path, max_bytes=128_000)
    if hashlib.sha256(manifest).hexdigest() != manifest_digest:
        raise ValueError("ALFRED import manifest digest mismatch")
    rows = csv.reader(io.StringIO(manifest.decode("utf-8"), newline=""), strict=True)
    header = ["series", "vintage", "start", "end", "received_at", "response", "response_sha256"]
    if next(rows, None) != header:
        raise ValueError("Invalid ALFRED import header")
    inputs: list[VintageImport] = []
    for row in rows:
        if len(row) != len(header) or len(inputs) >= MAX_RECEIPTS:
            raise ValueError("Invalid ALFRED import row")
        series, vintage, start, end, received_at, response, digest = row
        request = VintageRequest(
            series,
            date.fromisoformat(vintage),
            date.fromisoformat(start),
            date.fromisoformat(end),
        )
        response_path = Path(response)
        if not response_path.is_absolute():
            raise ValueError("ALFRED response path must be absolute")
        raw = read_regular_file(response_path, max_bytes=MAX_BYTES)
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("ALFRED response digest mismatch")
        inputs.append(VintageImport(request, raw, datetime.fromisoformat(received_at)))
    return inputs


def _read_checks(path: Path) -> tuple[str, list[VintageCheck]]:
    raw = read_regular_file(path, max_bytes=128_000)
    rows = csv.reader(io.StringIO(raw.decode("utf-8"), newline=""), strict=True)
    if next(rows, None) != ["series", "vintage", "period", "decision_at"]:
        raise ValueError("Invalid ALFRED check header")
    checks: list[VintageCheck] = []
    for row in rows:
        if len(row) != 4 or len(checks) >= MAX_CHECKS:
            raise ValueError("Invalid ALFRED check row")
        series, vintage, period, decision_at = row
        vintage_day = date.fromisoformat(vintage)
        period_day = date.fromisoformat(period)
        if vintage != vintage_day.isoformat() or period != period_day.isoformat():
            raise ValueError("Invalid ALFRED check date")
        checks.append(
            VintageCheck(series, vintage_day, period_day, datetime.fromisoformat(decision_at))
        )
    return hashlib.sha256(raw).hexdigest(), checks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan")
    ingest = commands.add_parser("import")
    batch = commands.add_parser("import-batch", help="Import a reviewed local response manifest")
    batch.add_argument("--manifest", type=Path, required=True)
    batch.add_argument("--manifest-sha256", required=True)
    review = commands.add_parser("review")
    review_set = commands.add_parser("review-set")
    discover = commands.add_parser("list-receipts")
    select = commands.add_parser("check-observation")
    coverage = commands.add_parser("check-coverage")
    coverage.add_argument("--checks", type=Path, required=True)
    for command in (plan, ingest):
        command.add_argument("--series", choices=sorted(ORIGINS), required=True)
        command.add_argument("--vintage", type=date.fromisoformat, required=True)
        command.add_argument("--start", type=date.fromisoformat, required=True)
        command.add_argument("--end", type=date.fromisoformat, required=True)
    for command in (ingest, batch, review, review_set, discover, select, coverage):
        command.add_argument("--data-dir", type=Path, required=True)
    ingest.add_argument("--response", type=Path, required=True)
    ingest.add_argument("--received-at", type=datetime.fromisoformat, required=True)
    for command in (ingest, batch):
        command.add_argument("--confirm", action="store_true")
    review.add_argument("--receipt", required=True)
    review.add_argument("--known-at", type=datetime.fromisoformat, required=True)
    discover.add_argument("--series", choices=sorted(ORIGINS), required=True)
    discover.add_argument("--vintage", type=date.fromisoformat, required=True)
    discover.add_argument("--known-at", type=datetime.fromisoformat, required=True)
    discover.add_argument("--after")
    discover.add_argument("--limit", type=int, default=MAX_DISCOVERY_PAGE)
    for command in (review_set, select, coverage):
        command.add_argument("--receipt", action="append", required=True)
        command.add_argument("--known-at", type=datetime.fromisoformat, required=True)
    for command in (select, coverage):
        command.add_argument("--set-digest", required=True)
    select.add_argument("--decision-at", type=datetime.fromisoformat, required=True)
    select.add_argument("--series", choices=sorted(ORIGINS), required=True)
    select.add_argument("--vintage", type=date.fromisoformat, required=True)
    select.add_argument("--period", type=date.fromisoformat, required=True)
    args: argparse.Namespace = parser.parse_args(argv)

    try:
        if args.command == "import-batch":
            if not args.confirm:
                parser.error("Import requires confirmation of request, receipt time and rights")
            inputs = _read_import_batch(args.manifest, args.manifest_sha256)
            receipts = archive_vintages(args.data_dir / DATABASE, inputs)
            print(json.dumps({"manifest_sha256": args.manifest_sha256, "receipts": receipts}))
        elif args.command == "review":
            snapshot = read_vintage(args.data_dir / DATABASE, args.receipt, known_at=args.known_at)
            print(json.dumps(vintage_summary(snapshot)))
        elif args.command == "review-set":
            summary = review_vintage_set(
                args.data_dir / DATABASE, args.receipt, known_at=args.known_at
            )
            print(json.dumps(summary))
        elif args.command == "list-receipts":
            summary = discover_vintage_receipts(
                args.data_dir / DATABASE,
                series=args.series,
                vintage=args.vintage,
                known_at=args.known_at,
                after=args.after,
                limit=args.limit,
            )
            print(json.dumps(summary))
        elif args.command == "check-coverage":
            checks_digest, checks = _read_checks(args.checks)
            selections = select_vintage_observations(
                args.data_dir / DATABASE,
                args.receipt,
                known_at=args.known_at,
                set_digest=args.set_digest,
                checks=checks,
            )
            counts = dict.fromkeys(("observed", "missing", "absent", "unavailable", "conflict"), 0)
            rows: list[dict[str, object]] = []
            for row, selection in enumerate(selections, start=1):
                counts[selection.status] += 1
                rows.append(
                    {
                        "row": row,
                        "status": selection.status,
                        "matching_receipts": len(selection.receipts),
                    }
                )
            print(
                json.dumps(
                    {
                        "method": "alfred-coverage-v1",
                        "set_digest": args.set_digest,
                        "checks_sha256": checks_digest,
                        "counts": counts,
                        "rows": rows,
                    }
                )
            )
        elif args.command == "check-observation":
            selection = select_vintage_observation(
                args.data_dir / DATABASE,
                args.receipt,
                known_at=args.known_at,
                set_digest=args.set_digest,
                decision_at=args.decision_at,
                series=args.series,
                vintage=args.vintage,
                period=args.period,
            )
            report = {"status": selection.status, "matching_receipts": len(selection.receipts)}
            print(json.dumps(report))
        else:
            request = VintageRequest(args.series, args.vintage, args.start, args.end)
            if args.command == "plan":
                print(
                    json.dumps(
                        {
                            "url": f"https://{HOST}{ENDPOINT}",
                            "parameters": request.parameters(),
                            "origin": ORIGINS[request.series],
                        }
                    )
                )
            else:
                if not args.confirm:
                    parser.error("Import requires confirmation of request, receipt time and rights")
                raw = read_regular_file(args.response, max_bytes=MAX_BYTES)
                receipt = archive_vintage(args.data_dir / DATABASE, request, raw, args.received_at)
                print(json.dumps({"receipt": receipt}))
    except (OSError, ValueError, OverflowError, csv.Error, sqlite3.Error):
        parser.exit(1, "ALFRED operation failed. Check scope, timestamps, response and archive.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
