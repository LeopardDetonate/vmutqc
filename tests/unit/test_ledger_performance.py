# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from quant_platform.data import bars
from quant_platform.data.bars import BarStore
from quant_platform.data.portfolios import LedgerEntry
from quant_platform.domain.instruments import InstrumentId, Listing, ListingId
from quant_platform.domain.market_data import Bar
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashDividend, CashMovement, Fill
from quant_platform.ledger_performance import (
    CashFlow,
    DietzResult,
    ledger_performance,
    modified_dietz,
)

START = datetime(2026, 1, 1, tzinfo=UTC)
END = START + timedelta(days=10)
MID = START + timedelta(days=5)
CAD = Currency("CAD")


def test_dietz_deposit_is_not_profit() -> None:
    result = modified_dietz(Decimal(100), Decimal(215), START, END, [CashFlow(MID, Decimal(100))])
    assert result.gain == Decimal(15)
    assert result.weighted_external == Decimal(50)
    assert result.return_fraction == Decimal("0.1")


def test_end_flow_has_zero_weight_and_withdrawal_is_signed() -> None:
    result = modified_dietz(
        Decimal(100),
        Decimal(85),
        START,
        END,
        [CashFlow(MID, Decimal(-20)), CashFlow(END, Decimal(5))],
    )
    assert result.external == -15
    assert result.weighted_external == -10
    assert result.return_fraction == 0


def test_dietz_rounds_reported_weight_and_return_independently() -> None:
    result = modified_dietz(
        Decimal(1),
        Decimal(3),
        START,
        START + timedelta(days=3),
        [CashFlow(START + timedelta(days=2), Decimal(1))],
    )
    assert result.weighted_external == Decimal("0.3333333333333333333333333333")
    assert result.return_fraction == Decimal("0.75")


def test_dietz_keeps_small_positive_weighted_capital() -> None:
    result = modified_dietz(
        Decimal("100000000000000000000000000000"),
        Decimal(0),
        START,
        END,
        [CashFlow(MID, Decimal("-199999999999999999999999999998"))],
    )
    assert result.gain == Decimal("99999999999999999999999999998")
    assert result.return_fraction == Decimal("1e29")


def test_dietz_rejects_exact_zero_weighted_capital() -> None:
    with pytest.raises(ValueError, match="Nonpositive"):
        modified_dietz(
            Decimal("100000000000000000000000000001"),
            Decimal(0),
            START,
            END,
            [CashFlow(MID, Decimal("-200000000000000000000000000002"))],
        )


def test_late_known_ledger_and_explicit_flow_classification() -> None:
    def cash(at, amount):
        return LedgerEntry(CashMovement(uuid4(), Money(Decimal(amount), CAD)), at, END)

    opening, deposit, income = cash(START, 100), cash(MID, 100), cash(END, 15)
    params = dict(
        currency=CAD,
        dataset="cash-only",
        start=START,
        end=END,
        as_of=END,
        max_age=timedelta(days=1),
        external_ids={deposit.entry.entry_id},
        internal_ids={income.entry.entry_id},
    )
    result = ledger_performance([opening, deposit, income], None, **params)
    assert result.return_fraction == Decimal("0.1")
    with pytest.raises(ValueError, match="Classify every"):
        ledger_performance([opening, deposit, income], None, **{**params, "internal_ids": set()})


def test_invalid_period_and_nonpositive_weighted_capital_rejected() -> None:
    with pytest.raises(ValueError, match="within"):
        modified_dietz(Decimal(100), Decimal(100), START, END, [CashFlow(START, Decimal(1))])
    with pytest.raises(ValueError, match="Nonpositive"):
        modified_dietz(Decimal(100), Decimal(0), START, END, [CashFlow(MID, Decimal(-200))])


def test_single_currency_dividends_use_payment_currency() -> None:
    usd = Currency("USD")
    asset = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "EX", "XNYS", usd)
    opening = LedgerEntry(CashMovement(uuid4(), Money(Decimal(100), CAD)), START, START)

    def performance_for_payment(currency: Currency) -> DietzResult:
        dividend = CashDividend(
            uuid4(), asset, Money(Decimal(12), currency), Money(Decimal(2), currency), "synthetic"
        )
        return ledger_performance(
            [opening, LedgerEntry(dividend, MID, END)],
            None,
            currency=CAD,
            dataset="cash-only",
            start=START,
            end=END,
            as_of=END,
            max_age=timedelta(0),
            external_ids=set(),
            internal_ids=set(),
        )

    result = performance_for_payment(CAD)
    assert result.opening == 100 and result.closing == 110
    assert result.external == 0 and result.gain == 10
    assert result.return_fraction == Decimal("0.1")
    with pytest.raises(ValueError, match="single currency"):
        performance_for_payment(usd)


def test_endpoint_marks_keep_cutoffs_and_share_market_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "EX", "XTSE", CAD)
    store = BarStore(tmp_path / "market.sqlite")
    with closing(sqlite3.connect(store.path)) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)

    opening = Bar(listing.listing_id, START - timedelta(hours=1), START, START, 10, 10, 10, 10, 1)
    earlier_end = END - timedelta(minutes=1)
    closing_bar = Bar(listing.listing_id, MID, earlier_end, earlier_end, 11, 12, 11, 11, 1)
    store.write("test", [opening, closing_bar])
    revisions = [
        Bar(listing.listing_id, opening.start, START, END, 20, 20, 20, 20, 1),
        replace(closing_bar, available_at=END, close=12),
    ]
    records = [
        LedgerEntry(CashMovement(uuid4(), Money(Decimal(100), CAD)), START, END),
        LedgerEntry(Fill(uuid4(), listing, Decimal(5), Money(Decimal(10), CAD)), START, END),
    ]
    reader = BarStore(store.path, read_only=True)
    decode = bars._decode_bar

    def import_during_opening_read(listing_id: ListingId, row: bars._BarRow) -> Bar:
        mark = decode(listing_id, row)
        if mark == opening:
            assert store.write("test", revisions) == 2
        return mark

    def calculate() -> DietzResult:
        return ledger_performance(
            records,
            reader,
            currency=CAD,
            dataset="test",
            start=START,
            end=END,
            as_of=END,
            max_age=timedelta(minutes=1),
            external_ids=set(),
            internal_ids=set(),
        )

    with monkeypatch.context() as patch:
        patch.setattr(bars, "_decode_bar", import_during_opening_read)
        before = calculate()
    assert before.opening == 100 and before.closing == 105
    assert before.return_fraction == Decimal("0.05")

    after = calculate()
    assert after.opening == 100 and after.closing == 110
    assert after.return_fraction == Decimal("0.1")
