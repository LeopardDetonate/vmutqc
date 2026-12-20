# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, Inexact
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from quant_platform.api import create_app
from quant_platform.data.bars import BarStore
from quant_platform.data.portfolios import LedgerEntry, PortfolioStore
from quant_platform.domain.instruments import InstrumentId, Listing, ListingId
from quant_platform.domain.market_data import Bar
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashInLieu, CashMovement, Fill, StockSplit
from quant_platform.domain.valuation import value
from quant_platform.ledger_performance import ledger_performance
from quant_platform.portfolio_cli import main
from quant_platform.reconciliation import reconcile

CAD = Currency("CAD")
OPEN = datetime(2025, 1, 1, tzinfo=UTC)
SPLIT = OPEN + timedelta(days=1)
CLOSE = SPLIT + timedelta(days=1)
RECEIPT = CLOSE + timedelta(days=1)


def listing() -> Listing:
    return Listing(ListingId(uuid4()), InstrumentId(uuid4()), "EX", "XTSE", CAD)


def test_confirmed_split_retry_and_same_instant_fill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    store = PortfolioStore(Path("data/manual-portfolios.sqlite"))
    book = store.create("Example").portfolio_id
    asset = listing()
    buy = Fill(uuid4(), asset, Decimal(2), Money(Decimal(10), CAD))
    sell = Fill(uuid4(), asset, Decimal(-1), Money(Decimal(5), CAD))
    store.append(book, [LedgerEntry(buy, OPEN, OPEN), LedgerEntry(sell, SPLIT, SPLIT)])
    entry_id = uuid4()
    args = [
        "split",
        "Example",
        str(asset.listing_id),
        str(asset.instrument_id),
        asset.symbol,
        asset.venue_mic,
        "2",
        "1",
        "CAD",
        "--reference",
        "synthetic statement",
        "--entry-id",
        str(entry_id),
        "--at",
        SPLIT.isoformat(),
    ]
    with pytest.raises(SystemExit) as missing_confirmation:
        main(["--ledger", "manual", *args])
    assert missing_confirmation.value.code == 2
    with pytest.raises(SystemExit) as wrong_ledger:
        main([*args, "--confirmed"])
    assert wrong_ledger.value.code == 1
    assert not Path("data/simulated-portfolios.sqlite").exists()
    main(["--ledger", "manual", *args, "--confirmed"])
    cutoff = datetime.now(UTC)
    records = store.entries(book, as_of=cutoff)
    assert [record.entry.entry_id for record in records] == [buy.entry_id, entry_id, sell.entry_id]
    main(["--ledger", "manual", *args, "--confirmed"])
    assert store.entries(book, as_of=datetime.now(UTC)) == records
    assert store.snapshot(book, as_of=CLOSE).positions == {asset.listing_id: Decimal(1)}
    assert store.snapshot(book, as_of=cutoff, effective_through=OPEN).positions == {
        asset.listing_id: Decimal(2)
    }
    snapshot = store.snapshot(book, as_of=cutoff)
    assert snapshot.positions == {asset.listing_id: Decimal(3)}
    assert snapshot.cash == {CAD: Money(Decimal(-15), CAD)}
    statement = f"kind,key,balance\ncash,CAD,-15\nposition,{asset.listing_id},3"
    differences = reconcile(snapshot, statement)
    assert len(differences) == 2 and all(row.difference == 0 for row in differences)
    with TestClient(create_app(tmp_path / "data"), base_url="http://127.0.0.1") as client:
        response = client.get(f"/api/portfolio/manual/{book}/entries")
        assert response.status_code == 200, response.text
        split_row = response.json()[1]
        assert split_row["kind"] == "split"
        assert split_row["quantity"] == "2 for 1"
        assert split_row["reference"] == "synthetic statement"


def test_split_rejects_duplicate_and_inexact_replay_atomically(tmp_path: Path) -> None:
    store = PortfolioStore(tmp_path / "manual-portfolios.sqlite")
    book = store.create("Example").portfolio_id
    asset = listing()
    buy = Fill(uuid4(), asset, Decimal(2), Money(Decimal(10), CAD))
    split = StockSplit(uuid4(), asset, SPLIT, 1, 3, "synthetic statement")
    original = LedgerEntry(buy, OPEN, OPEN)
    store.append(book, [original])
    with pytest.raises(Inexact):
        store.append(book, [LedgerEntry(split, SPLIT, RECEIPT)])
    assert store.entries(book, as_of=RECEIPT) == [original]
    reverse = replace(split, old_shares=2)
    store.append(book, [LedgerEntry(reverse, SPLIT, RECEIPT)])
    duplicate = replace(reverse, entry_id=uuid4())
    with pytest.raises(ValueError, match="Duplicate or out-of-order split"):
        store.append(book, [LedgerEntry(duplicate, SPLIT, RECEIPT)])
    assert store.snapshot(book, as_of=RECEIPT).positions == {asset.listing_id: Decimal(1)}
    with pytest.raises(ValueError, match="printable characters"):
        replace(reverse, reference="synthetic\x1b[2J")
    with pytest.raises(ValueError, match="distinct positive ratio terms"):
        replace(reverse, old_shares=0)


def test_split_performance_and_mark_guard(tmp_path: Path) -> None:
    asset = listing()
    funding = CashMovement(uuid4(), Money(Decimal(100), CAD))
    buy = Fill(uuid4(), asset, Decimal(2), Money(Decimal(10), CAD))
    split = StockSplit(uuid4(), asset, SPLIT, 2, 1, "synthetic statement")
    store = PortfolioStore(tmp_path / "manual-portfolios.sqlite")
    book = store.create("Example").portfolio_id
    store.append(
        book,
        [
            LedgerEntry(funding, OPEN, OPEN),
            LedgerEntry(buy, OPEN, OPEN),
            LedgerEntry(split, SPLIT, RECEIPT),
        ],
    )
    before = Bar(asset.listing_id, OPEN - timedelta(hours=1), OPEN, OPEN, 10, 10, 10, 10, 0)
    after = Bar(asset.listing_id, SPLIT, CLOSE, CLOSE, 5, 5, 5, 5, 0)
    crossing = replace(after, start=SPLIT - timedelta(minutes=1))
    closing = store.snapshot(book, as_of=RECEIPT, effective_through=CLOSE)
    for bar in (before, crossing):
        with pytest.raises(ValueError, match="Mark must start at or after the latest split"):
            value(closing, {asset.listing_id: bar}, as_of=CLOSE, max_age=timedelta(days=7))
    market = BarStore(tmp_path / "market.sqlite")
    market.write("synthetic-raw", [before, after])
    result = ledger_performance(
        store.entries(book, as_of=RECEIPT),
        market,
        currency=CAD,
        dataset="synthetic-raw",
        start=OPEN,
        end=CLOSE,
        as_of=RECEIPT,
        max_age=timedelta(days=7),
        external_ids=set(),
        internal_ids=set(),
    )
    assert result.gain == result.external == result.return_fraction == 0


def test_cash_in_lieu_cli_records_both_legs_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    store = PortfolioStore(Path("data/manual-portfolios.sqlite"))
    book = store.create("Example").portfolio_id
    asset = listing()
    buy = Fill(uuid4(), asset, Decimal(3), Money(Decimal(10), CAD))
    initial = LedgerEntry(buy, OPEN, OPEN)
    store.append(book, [initial])
    args = [
        "--ledger",
        "manual",
        "split",
        "Example",
        str(asset.listing_id),
        str(asset.instrument_id),
        asset.symbol,
        asset.venue_mic,
        "1",
        "2",
        "CAD",
        "--reference",
        "synthetic combined line",
        "--entry-id",
        str(uuid4()),
        "--at",
        SPLIT.isoformat(),
        "--disposed-shares",
        "0.5",
        "--cash-in-lieu-currency",
        "USD",
    ]
    with pytest.raises(SystemExit) as incomplete:
        main([*args, "--confirmed"])
    assert incomplete.value.code == 1
    with pytest.raises(SystemExit) as unconfirmed:
        main([*args, "--cash-in-lieu", "8"])
    assert unconfirmed.value.code == 2
    assert store.entries(book, as_of=datetime.now(UTC)) == [initial]

    main([*args, "--cash-in-lieu", "8", "--confirmed"])
    records = store.entries(book, as_of=datetime.now(UTC))
    assert len(records) == 2
    main([*args, "--cash-in-lieu", "8", "--confirmed"])
    with pytest.raises(SystemExit) as conflicting:
        main([*args, "--cash-in-lieu", "9", "--confirmed"])
    assert conflicting.value.code == 1
    assert store.entries(book, as_of=datetime.now(UTC)) == records
    as_of = records[-1].available_at
    unknown = store.snapshot(book, as_of=as_of - timedelta(microseconds=1))
    early = store.snapshot(book, as_of=as_of, effective_through=OPEN)
    assert unknown == early
    assert early.positions == {asset.listing_id: Decimal(3)}
    assert early.cash == {CAD: Money(Decimal(-30), CAD)}
    snapshot = store.snapshot(book, as_of=as_of, effective_through=SPLIT)
    statement = f"kind,key,balance\ncash,CAD,-30\ncash,USD,8\nposition,{asset.listing_id},1"
    differences = reconcile(snapshot, statement)
    assert len(differences) == 3 and all(row.difference == 0 for row in differences)
    with TestClient(create_app(tmp_path / "data"), base_url="http://127.0.0.1") as client:
        response = client.get(f"/api/portfolio/manual/{book}/entries")
        assert response.status_code == 200, response.text
        row = response.json()[1]
        assert row["disposed_shares"] == "0.5"
        assert row["cash_in_lieu"] == "8"
        assert row["cash_in_lieu_currency"] == "USD"


def test_cash_in_lieu_excess_disposal_rolls_back_batch(tmp_path: Path) -> None:
    store = PortfolioStore(tmp_path / "manual-portfolios.sqlite")
    book = store.create("Example").portfolio_id
    asset = listing()
    buy = Fill(uuid4(), asset, Decimal(1), Money(Decimal(10), CAD))
    split = StockSplit(
        uuid4(),
        asset,
        SPLIT,
        1,
        2,
        "synthetic statement",
        CashInLieu(Decimal("0.75"), Money(Decimal(10), CAD)),
    )
    with pytest.raises(ValueError, match="exceeds the post-split long position"):
        store.append(book, [LedgerEntry(buy, OPEN, OPEN), LedgerEntry(split, SPLIT, RECEIPT)])
    assert store.entries(book, as_of=RECEIPT) == []


@pytest.mark.parametrize("quantity", ["NaN", "-0.5", "0", "1"])
def test_cash_in_lieu_rejects_invalid_disposed_quantity(quantity: str) -> None:
    with pytest.raises(ValueError, match="disposed share quantity"):
        CashInLieu(Decimal(quantity), Money(Decimal(5), CAD))


@pytest.mark.parametrize("proceeds", ["0", "-1"])
def test_cash_in_lieu_rejects_nonpositive_proceeds(proceeds: str) -> None:
    with pytest.raises(ValueError, match="positive proceeds"):
        CashInLieu(Decimal("0.5"), Money(Decimal(proceeds), CAD))


def test_cash_in_lieu_is_internal_performance_cash(tmp_path: Path) -> None:
    asset = listing()
    funding = CashMovement(uuid4(), Money(Decimal(100), CAD))
    buy = Fill(uuid4(), asset, Decimal(3), Money(Decimal(10), CAD))
    proceeds = CashInLieu(Decimal("0.5"), Money(Decimal(10), CAD))
    split = StockSplit(uuid4(), asset, SPLIT, 1, 2, "synthetic statement", proceeds)
    before = Bar(asset.listing_id, OPEN - timedelta(hours=1), OPEN, OPEN, 10, 10, 10, 10, 0)
    after = Bar(asset.listing_id, SPLIT, CLOSE, CLOSE, 20, 20, 20, 20, 0)
    market = BarStore(tmp_path / "market.sqlite")
    market.write("synthetic-raw", [before, after])
    result = ledger_performance(
        [
            LedgerEntry(funding, OPEN, OPEN),
            LedgerEntry(buy, OPEN, OPEN),
            LedgerEntry(split, SPLIT, RECEIPT),
        ],
        market,
        currency=CAD,
        dataset="synthetic-raw",
        start=OPEN,
        end=CLOSE,
        as_of=RECEIPT,
        max_age=timedelta(days=7),
        external_ids=set(),
        internal_ids=set(),
    )
    assert result.gain == result.external == result.return_fraction == 0
