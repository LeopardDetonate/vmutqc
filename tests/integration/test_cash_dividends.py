# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from quant_platform.api import create_app
from quant_platform.data.portfolios import LedgerEntry, PortfolioStore
from quant_platform.domain.instruments import InstrumentId, Listing, ListingId
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashDividend, CashMovement, Fill, replay
from quant_platform.ledger_performance import ledger_performance
from quant_platform.portfolio_cli import main

CAD = Currency("CAD")
USD = Currency("USD")
START = datetime(2025, 1, 1, tzinfo=UTC)
END = START + timedelta(days=10)


def listing() -> Listing:
    return Listing(ListingId(uuid4()), InstrumentId(uuid4()), "ABC", "XTSE", CAD)


def dividend(asset: Listing, currency: Currency = CAD) -> CashDividend:
    return CashDividend(
        uuid4(),
        asset,
        Money(Decimal("12.50"), currency),
        Money(Decimal("2.50"), currency),
        "statement-1",
    )


def test_paid_dividend_no_position_change_and_late_receipt(tmp_path: Path) -> None:
    asset = listing()
    paid = dividend(asset, USD)
    store = PortfolioStore(tmp_path / "ledger.sqlite")
    book = store.create("Active")
    record = LedgerEntry(paid, START, END)
    assert store.append(book.portfolio_id, [record]) == 1
    assert store.append(book.portfolio_id, [record]) == 0
    assert store.snapshot(book.portfolio_id, as_of=START).cash == {}
    reopened = PortfolioStore(store.path, read_only=True)
    assert reopened.entries(book.portfolio_id, as_of=END) == [record]
    snapshot = reopened.snapshot(book.portfolio_id, as_of=END)
    assert snapshot.cash == {USD: Money(Decimal(10), USD)}
    assert snapshot.positions == {}
    assert snapshot.listings == {}
    with pytest.raises(ValueError, match="Classify only cash movements"):
        store.classify_cash(book.portfolio_id, {paid.entry_id: "external"}, as_of=END)
    with pytest.raises(ValueError, match="Conflicting portfolio entry"):
        store.append(
            book.portfolio_id,
            [
                LedgerEntry(
                    CashDividend(
                        paid.entry_id, asset, paid.gross, Money(Decimal(0), USD), "statement-1"
                    ),
                    START,
                    END,
                )
            ],
        )
    assert reopened.entries(book.portfolio_id, as_of=END) == [record]


def test_dividend_after_sale_and_identity_conflict() -> None:
    asset = listing()
    buy = Fill(uuid4(), asset, Decimal(2), Money(Decimal(10), CAD))
    sell = Fill(uuid4(), asset, Decimal(-2), Money(Decimal(10), CAD))
    paid = dividend(asset)
    assert replay([buy, paid]).positions == {asset.listing_id: Decimal(2)}
    snapshot = replay([buy, sell, paid])
    assert snapshot.positions == {}
    assert snapshot.cash[CAD].amount == 10
    conflict = Listing(asset.listing_id, InstrumentId(uuid4()), "ABC", "XTSE", CAD)
    with pytest.raises(ValueError, match="Conflicting listing identity"):
        replay([paid, Fill(uuid4(), conflict, Decimal(1), Money(Decimal(10), CAD))])


@pytest.mark.parametrize(
    "gross,withholding,currency,reference",
    [
        ("0", "0", CAD, "statement"),
        ("10", "-1", CAD, "statement"),
        ("10", "11", CAD, "statement"),
        ("10", "1", USD, "statement"),
        ("10", "1", CAD, ""),
    ],
)
def test_invalid_dividend(gross, withholding, currency, reference) -> None:
    with pytest.raises(ValueError):
        CashDividend(
            uuid4(),
            listing(),
            Money(Decimal(gross), CAD),
            Money(Decimal(withholding), currency),
            reference,
        )


def test_dividend_internal_performance_and_api_history(tmp_path: Path) -> None:
    store = PortfolioStore(tmp_path / "manual-portfolios.sqlite")
    book = store.create("Example")
    opening = CashMovement(uuid4(), Money(Decimal(100), CAD))
    paid = dividend(listing())
    store.append(
        book.portfolio_id, [LedgerEntry(opening, START, START), LedgerEntry(paid, END, END)]
    )
    params = dict(
        currency=CAD,
        dataset="cash-only",
        start=START,
        end=END,
        as_of=END,
        max_age=timedelta(0),
        external_ids=set(),
        internal_ids=set(),
    )
    result = ledger_performance(store.entries(book.portfolio_id, as_of=END), None, **params)
    assert result.gain == 10 and result.external == 0 and result.return_fraction == Decimal("0.1")
    with pytest.raises(ValueError, match="Classify every"):
        ledger_performance(
            store.entries(book.portfolio_id, as_of=END),
            None,
            **{**params, "external_ids": {paid.entry_id}},
        )
    foreign = LedgerEntry(dividend(listing(), USD), END, END)
    with pytest.raises(ValueError, match="single currency"):
        ledger_performance([LedgerEntry(opening, START, START), foreign], None, **params)
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        path = f"/api/portfolio/manual/{book.portfolio_id}"
        response = client.get(f"{path}/entries")
        assert response.status_code == 200, response.text
        row = response.json()[1]
        assert row["kind"] == "dividend" and row["amount"] == "10.00"
        assert row["gross"] == "12.50" and row["withholding"] == "2.50"
        assert row["reference"] == "statement-1"
        flows = client.get(
            f"{path}/performance-flows",
            params={"start": START.isoformat(), "end": END.isoformat()},
        )
        assert flows.status_code == 200 and flows.json()["rows"] == []


def test_cli_confirmed_dividend_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    main(["create", "Active"])
    asset = listing()
    args = [
        "dividend",
        "Active",
        str(asset.listing_id),
        str(asset.instrument_id),
        asset.symbol,
        asset.venue_mic,
        "12.50",
        "2.50",
        CAD.code,
        "--payment-currency",
        USD.code,
        "--reference",
        "statement-1",
        "--at",
        START.isoformat(),
        "--entry-id",
        str(uuid4()),
    ]
    with pytest.raises(SystemExit):
        main(args)
    main([*args, "--confirmed"])
    main([*args, "--confirmed"])
    store = PortfolioStore(tmp_path / "data/simulated-portfolios.sqlite", read_only=True)
    book = store.portfolios()[0]
    records = store.entries(book.portfolio_id, as_of=datetime.now(UTC))
    assert len(records) == 1 and isinstance(records[0].entry, CashDividend)
    assert records[0].entry.net == Money(Decimal(10), USD)
