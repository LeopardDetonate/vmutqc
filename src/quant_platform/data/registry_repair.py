"""Offline repair of an unused registry ID; never rewrite financial history."""

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import UUID

from quant_platform.backups import backup_local
from quant_platform.data.imports import provider_mappings
from quant_platform.data.portfolios import PortfolioStore
from quant_platform.data.source_routes import routes
from quant_platform.domain.instruments import ListingId
from quant_platform.information import InformationStore
from quant_platform.operations import Operations


def _has(path: Path, query: str, values: tuple[str, ...]) -> bool:
    if not path.exists():
        return False
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute(query, values).fetchone() is not None


def repair_unused_listing(
    data: Path,
    artifacts: Path,
    old: ListingId,
    target: ListingId,
    *,
    provider: str,
    symbol: str,
    apply: bool = False,
) -> str:
    """Run only with all platform processes stopped. Default is a dry run."""
    if old == target:
        raise ValueError("Choose two different listing IDs")
    # The existing provider identity is evidence, not an automatic ticker match.
    mappings = provider_mappings(data, provider)
    if mappings.get(target) != symbol or list(mappings.values()).count(symbol) != 1:
        raise ValueError("Target must own the unique, explicitly verified provider symbol")
    old_id, target_id = str(old), str(target)
    registry = data / "registry.sqlite"
    if not registry.is_file():
        raise ValueError("Registry does not exist")
    with closing(sqlite3.connect(registry.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        row = conn.execute("SELECT symbol, venue FROM listings WHERE id=?", (old_id,)).fetchone()
        if row is None:
            raise ValueError("Source listing is not registered")
        if conn.execute("SELECT 1 FROM listings WHERE id=?", (target_id,)).fetchone():
            raise ValueError("Target is already registered")
        label = f"{row[0]} · {row[1]}"
    if any((data / "raw").glob(f"*/{old_id}")) or _has(
        data / "market.sqlite", "SELECT 1 FROM bars WHERE listing_id=?", (old_id,)
    ):
        raise ValueError("Source has market history; manual reconciliation required")
    if _has(data / "operations.sqlite", "SELECT 1 FROM requests WHERE listing_id=?", (old_id,)):
        raise ValueError("Source has request history; manual reconciliation required")
    operations = data / "operations.sqlite"
    if operations.is_file() and any(
        listing in (old, target)
        for listing, _ in routes(Operations(operations, read_only=True).settings()).values()
    ):
        raise ValueError("Either ID has a configured source route; remove the route first")
    for ledger in ("manual", "simulated"):
        if _has(
            data / f"{ledger}-portfolios.sqlite",
            "SELECT 1 FROM portfolio_entries WHERE json_extract(payload, '$.listing_id') IN (?, ?)",
            (old_id, target_id),
        ):
            raise ValueError("Either ID has ledger history; manual reconciliation required")
    simulated = data / "simulated-portfolios.sqlite"
    if simulated.is_file() and PortfolioStore(simulated, read_only=True).paper_intent_references(
        (old, target)
    ):
        raise ValueError("Either ID has paper intent history; manual reconciliation required")
    information = data / "information.sqlite"
    if information.is_file() and InformationStore(information, read_only=True).references(
        (old, target)
    ):
        raise ValueError("Either ID has information references; manual reconciliation required")
    for path in [*artifacts.rglob("*.json"), *(data / "statements").glob("statement-*.json")]:
        if old_id in path.read_text(encoding="utf-8"):
            raise ValueError(
                "Source has research or statement references; manual reconciliation required"
            )
    message = f"{label}: {old_id} -> {target_id}; preserve metadata and watchlists"
    if not apply:
        return "Dry run passed: " + message
    backup = backup_local(data, artifacts)
    if backup is None:
        raise ValueError("Backup was not created; repair cancelled")
    with closing(sqlite3.connect(registry)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("PRAGMA defer_foreign_keys=ON")
        result = conn.execute("UPDATE listings SET id=? WHERE id=?", (target_id, old_id))
        if result.rowcount != 1:
            raise ValueError("Source registration changed; repair cancelled")
        conn.execute(
            "UPDATE watchlist_members SET listing_id=? WHERE listing_id=?", (target_id, old_id)
        )
        if conn.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Registry integrity check failed; repair cancelled")
    return f"Repaired: {message}. Backup: {backup}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("old", type=UUID)
    parser.add_argument("target", type=UUID)
    parser.add_argument("--provider", required=True)
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        print(
            repair_unused_listing(
                Path("data"),
                Path("artifacts"),
                ListingId(UUID(str(args.old))),
                ListingId(UUID(str(args.target))),
                provider=str(args.provider),
                symbol=str(args.symbol),
                apply=bool(args.apply),
            )
        )
    except (ValueError, sqlite3.Error, OSError) as exc:
        parser.exit(1, f"Repair refused: {exc}\n")


if __name__ == "__main__":
    main()
