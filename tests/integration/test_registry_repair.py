# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from quant_platform.data.portfolios import PaperIntent, PortfolioStore
from quant_platform.data.registry import ReferenceListing, Registry
from quant_platform.data.registry_repair import repair_unused_listing
from quant_platform.domain.instruments import AssetClass, InstrumentId, Listing, ListingId
from quant_platform.domain.money import Currency


def test_repair_preserves_metadata_watchlists_and_backup(tmp_path: Path) -> None:
    registry = Registry(tmp_path / "registry.sqlite")
    old, target = ListingId(uuid4()), ListingId(uuid4())
    instrument = InstrumentId(uuid4())
    original = ReferenceListing(
        Listing(old, instrument, "IBM", "XNYS", Currency("USD")), AssetClass.EQUITY
    )
    registry.register(original)
    registry.set_member("Core", old, included=True)
    archive = tmp_path / "raw" / "alpha-vantage" / str(target)
    archive.mkdir(parents=True)
    (archive / "symbol.txt").write_text("IBM\n")
    artifacts = tmp_path / "artifacts"
    result = repair_unused_listing(
        tmp_path, artifacts, old, target, provider="alpha-vantage", symbol="IBM"
    )
    assert result.startswith("Dry run")
    assert registry.listings() == [original]
    assert not (tmp_path / "backups").exists()
    repair_unused_listing(
        tmp_path, artifacts, old, target, provider="alpha-vantage", symbol="IBM", apply=True
    )
    assert registry.listings()[0].listing.instrument_id == instrument
    assert registry.listings()[0].listing.listing_id == target
    assert registry.watchlists() == {"Core": [target]}
    backup = next((tmp_path / "backups").glob("backup-*"))
    assert Registry(backup / "registry.sqlite", read_only=True).listings() == [original]
    assert (archive / "symbol.txt").read_text() == "IBM\n"


@pytest.mark.parametrize(
    "reason",
    ["archive", "research", "ledger", "target_ledger", "intent", "symbol", "bars", "requests"],
)
def test_repair_refuses_referenced_ids(tmp_path: Path, reason: str) -> None:
    registry = Registry(tmp_path / "registry.sqlite")
    old, target = ListingId(uuid4()), ListingId(uuid4())
    original = ReferenceListing(
        Listing(old, InstrumentId(uuid4()), "IBM", "XNYS", Currency("USD")), AssetClass.EQUITY
    )
    registry.register(original)
    archive = tmp_path / "raw" / "alpha-vantage" / str(target)
    archive.mkdir(parents=True)
    (archive / "symbol.txt").write_text("IBM\n")
    artifacts = tmp_path / "artifacts"
    if reason == "archive":
        (tmp_path / "raw" / "another-provider" / str(old)).mkdir(parents=True)
    elif reason == "research":
        artifacts.mkdir()
        (artifacts / "experiment.json").write_text(str(old))
    elif reason in {"ledger", "target_ledger"}:
        with closing(sqlite3.connect(tmp_path / "manual-portfolios.sqlite")) as conn, conn:
            conn.execute("CREATE TABLE portfolio_entries (payload TEXT)")
            conn.execute(
                "INSERT INTO portfolio_entries VALUES (?)",
                (f'{{"listing_id":"{old if reason == "ledger" else target}"}}',),
            )
    elif reason == "intent":
        ledger = PortfolioStore(tmp_path / "simulated-portfolios.sqlite")
        book = ledger.create("Example").portfolio_id
        intent = PaperIntent(uuid4(), old, Decimal(1), datetime.now(UTC) + timedelta(hours=1))
        assert ledger.submit_paper_intent(book, intent)
        assert ledger.cancel_paper_intent(book, intent.order_id)
    elif reason == "bars":
        with closing(sqlite3.connect(tmp_path / "market.sqlite")) as conn, conn:
            conn.execute("CREATE TABLE bars (listing_id TEXT)")
            conn.execute("INSERT INTO bars VALUES (?)", (str(old),))
    elif reason == "requests":
        with closing(sqlite3.connect(tmp_path / "operations.sqlite")) as conn, conn:
            conn.execute("CREATE TABLE requests (listing_id TEXT)")
            conn.execute("INSERT INTO requests VALUES (?)", (str(old),))
    match = "paper intent history" if reason == "intent" else None
    with pytest.raises(ValueError, match=match):
        repair_unused_listing(
            tmp_path,
            artifacts,
            old,
            target,
            provider="alpha-vantage",
            symbol="WRONG" if reason == "symbol" else "IBM",
            apply=True,
        )
    assert registry.listings() == [original]
    assert not (tmp_path / "backups").exists()
