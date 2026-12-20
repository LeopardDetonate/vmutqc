# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from quant_platform.domain.instruments import InstrumentId, Listing, ListingId
from quant_platform.domain.market_data import Bar
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashMovement, Fill, replay
from quant_platform.rehearsal import rehearse
from quant_platform.risk import RiskLimits, assess, cash_funded

CAD = Currency("CAD")
NOW = datetime(2026, 1, 5, tzinfo=UTC)
LISTING = Listing(ListingId(UUID(int=1)), InstrumentId(UUID(int=2)), "DEMO", "XTSE", CAD)
BAR = Bar(LISTING.listing_id, NOW - timedelta(hours=1), NOW, NOW, 10, 10, 10, 10, 100)


def money(amount: str) -> Money:
    return Money(Decimal(amount), CAD)


def preview(quantity: str, *, at: datetime = NOW):
    return rehearse(
        [CashMovement(uuid4(), money("100"))],
        [(LISTING, Decimal(quantity))],
        {LISTING.listing_id: BAR},
        fee=money("1"),
        slippage_bps=100,
        as_of=at,
        max_age=timedelta(hours=1),
        limits=RiskLimits(5000, 1000),
    )


def test_projected_fees_and_slippage_reduce_equity() -> None:
    result = preview("4")
    assert result.before.equity == money("100")
    assert result.after.equity == money("98.60")
    assert result.after.cash == money("58.60")
    assert not result.after.breaches
    assert result.fills[0].price == money("10.10")


def test_independent_risk_checks_concentration_cash_and_shorts() -> None:
    assert any("maximum position" in b for b in preview("6").after.breaches)
    assert "minimum cash reserve" in preview("9").after.breaches
    assert "negative cash" in preview("10").after.breaches
    assert "short position" in preview("-1").after.breaches


def test_stale_and_future_marks_rejected() -> None:
    with pytest.raises(ValueError, match="Stale"):
        preview("1", at=NOW + timedelta(hours=2))
    with pytest.raises(ValueError, match="Future"):
        preview("1", at=NOW - timedelta(seconds=1))


def test_exact_position_boundary_and_cash_funded_policy() -> None:
    snap = replay(
        [CashMovement(uuid4(), money("100")), Fill(uuid4(), LISTING, Decimal(5), money("10"))]
    )
    assert cash_funded(snap)
    assert not assess(snap, {LISTING.listing_id: money("10")}, CAD, RiskLimits(5000, 5000)).breaches
    assert assess(snap, {LISTING.listing_id: money("10")}, CAD, RiskLimits(4999, 5000)).breaches
    short = replay([Fill(uuid4(), LISTING, Decimal(-1), money("10"))])
    assert not cash_funded(short)


def test_foreign_currency_and_missing_mark_rejected() -> None:
    snap = replay([CashMovement(uuid4(), Money(Decimal(10), Currency("USD")))])
    with pytest.raises(ValueError, match="single-currency"):
        assess(snap, {}, CAD, RiskLimits(10000, 0))
    snap = replay([Fill(uuid4(), LISTING, Decimal(1), money("10"))])
    with pytest.raises(ValueError, match="mark"):
        assess(snap, {}, CAD, RiskLimits(10000, 0))


def test_duplicate_changes_and_zero_volume_rejected() -> None:
    from dataclasses import replace

    params = dict(
        fee=money("0"),
        slippage_bps=0,
        as_of=NOW,
        max_age=timedelta(hours=1),
        limits=RiskLimits(10_000, 0),
    )
    entries = [CashMovement(uuid4(), money("100"))]
    change = (LISTING, Decimal(1))
    with pytest.raises(ValueError, match="unique"):
        rehearse(entries, [change, change], {LISTING.listing_id: BAR}, **params)
    with pytest.raises(ValueError, match="Zero-volume"):
        rehearse(entries, [change], {LISTING.listing_id: replace(BAR, volume=0)}, **params)
