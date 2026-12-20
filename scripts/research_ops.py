#!/usr/bin/env python3
"""Local research operations; explicit confirmations for configuration and retrieval."""

import argparse
import json
import sqlite3
from dataclasses import asdict
from pathlib import Path
from uuid import UUID

from quant_platform.company_features import registered_equities
from quant_platform.data.objective_sources import (
    configurations,
    configure,
    identity,
    refresh_configured,
    supported,
)
from quant_platform.data.registry import Registry
from quant_platform.data.source_catalog import Catalog, discover, sec_contact_configured
from quant_platform.data.source_routes import configure_route, routes
from quant_platform.domain.instruments import AssetClass, InstrumentId, ListingId
from quant_platform.feature_snapshots import (
    STATUS_KEY,
    capture_due,
    configure_cohort,
    configured_cohort,
)
from quant_platform.operations import NotDue, Operations


def settings_for(data: Path) -> dict[str, str]:
    path = data / "operations.sqlite"
    return Operations(path, read_only=True).settings() if path.is_file() else {}


def status(data: Path, artifacts: Path, *, coverage_only: bool = False) -> dict[str, object]:
    settings = settings_for(data)
    catalog = Catalog(data / "sources.sqlite")
    rows: list[dict[str, object]] = []
    for source_id, config in sorted(configurations(settings).items()):
        ready = False
        title = "Unavailable catalog source"
        try:
            source = catalog.get(source_id)
            title = source.title
            current = identity(data, source, settings)
            ready = (current.entity, current.listing) == (config.entity, config.listing)
        except ValueError:
            pass
        prefix = f"public.catalog.source.objective.{source_id}"
        rows.append(
            {
                "source_id": source_id,
                "title": title,
                "enabled": config.enabled,
                "identity_matches": ready,
                "listing": config.listing,
                "last_attempt": settings.get(prefix + ".attempt"),
                "status": settings.get(prefix + ".status", "Not acquired"),
            }
        )
    summary = {
        "sec_contact_configured": sec_contact_configured(),
        "last_worker_heartbeat": settings.get("worker.heartbeat"),
        "objective_worker_status": settings.get("objective.worker.status"),
        "configured_objective_sources": len(rows),
        "enabled_objective_sources": sum(row["enabled"] is True for row in rows),
        "enabled_identity_matches": sum(
            row["enabled"] is True and row["identity_matches"] is True for row in rows
        ),
        "snapshot_companies": len(configured_cohort(settings)),
        "snapshot_status": settings.get(STATUS_KEY, "Not checked"),
        "snapshot_files": sum(
            1 for p in (artifacts / "financial-snapshots").glob("????-??-??.json") if p.is_file()
        ),
    }
    if coverage_only:
        return summary
    return {
        **summary,
        "objective_sources": rows,
        "snapshot_cohort": list(map(str, configured_cohort(settings))),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--artifacts", type=Path, default=Path("artifacts"))
    commands = parser.add_subparsers(dest="command", required=True)
    status_parser = commands.add_parser("status")
    status_parser.add_argument("--coverage-only", action="store_true")
    commands.add_parser("equities")
    search = commands.add_parser("search")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=30)
    for name in (
        "discover-sec",
        "route",
        "enable",
        "pause",
        "fetch",
        "enable-snapshots",
        "pause-snapshots",
        "capture",
    ):
        command = commands.add_parser(name)
        command.add_argument("--confirm", action="store_true", required=True)
        if name in ("route", "enable", "pause", "fetch"):
            command.add_argument("source_id")
        if name == "route":
            command.add_argument("listing_id", type=UUID)
        if name == "enable-snapshots":
            group = command.add_mutually_exclusive_group(required=True)
            group.add_argument("--all-current", action="store_true")
            group.add_argument("--instrument", type=UUID, action="append")
    args = parser.parse_args()
    data, artifacts = args.data, args.artifacts
    catalog = Catalog(data / "sources.sqlite")
    try:
        if args.command == "status":
            result = status(data, artifacts, coverage_only=args.coverage_only)
        elif args.command == "equities":
            path = data / "registry.sqlite"
            result = (
                [
                    asdict(row.listing)
                    for row in Registry(path, read_only=True).listings()
                    if row.asset_class == AssetClass.EQUITY
                ]
                if path.is_file()
                else []
            )
        elif args.command == "search":
            query = args.query.strip().casefold()
            if not query or not 1 <= args.limit <= 100:
                raise ValueError("Provide a search term and limit 1–100")
            matches = [
                s
                for s in catalog.all()
                if supported(s) and query in (s.title + " " + s.url).casefold()
            ]
            result = {
                "matches": len(matches),
                "candidates": [asdict(s) for s in matches[: args.limit]],
            }
        elif args.command == "discover-sec":
            result = {"published_endpoints": discover(data, "sec")}
        elif args.command == "route":
            source = catalog.get(args.source_id)
            if source.kind != "sec" or not supported(source):
                raise ValueError("Choose a supported SEC issuer")
            listing = ListingId(args.listing_id)
            current = routes(settings_for(data)).get(source.id)
            if current is not None and current[0] != listing:
                raise ValueError("Existing route differs; review identity before changing it")
            if current is None:
                configure_route(data, source.id, listing, False)
            result = {"routed": source.id}
        elif args.command in ("enable", "pause"):
            configure(data, args.source_id, args.command == "enable")
            result = {"enabled": args.command == "enable", "source_id": args.source_id}
        elif args.command == "fetch":
            result = {"inserted": refresh_configured(data, args.source_id)}
        elif args.command == "enable-snapshots":
            cohort = (
                registered_equities(data)
                if args.all_current
                else tuple(InstrumentId(i) for i in args.instrument)
            )
            if not cohort:
                raise ValueError("No equities selected")
            configure_cohort(data, cohort)
            result = {"enabled": True, "companies": len(cohort)}
        elif args.command == "pause-snapshots":
            configure_cohort(data, ())
            result = {"enabled": False}
        elif args.command == "capture":
            path = data / "operations.sqlite"
            result = {
                "status": (
                    capture_due(data, artifacts, Operations(path, read_only=True))
                    if path.is_file()
                    else "Paused"
                )
            }
        else:
            raise ValueError("Unknown operation")
    except NotDue as exc:
        result = {"status": "not_due", "reason": str(exc)}
    except (OSError, sqlite3.Error):
        parser.exit(1, "Local storage or request failed; inspect operation status.\n")
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2, default=str, allow_nan=False))


if __name__ == "__main__":
    main()
