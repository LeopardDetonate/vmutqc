# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from quant_platform.dashboard import render_simulation
from quant_platform.domain.instruments import InstrumentId, Listing, ListingId
from quant_platform.domain.market_data import Bar
from quant_platform.domain.money import Currency, Money
from quant_platform.research import PriceHistory
from quant_platform.simulation import Simulation, Target, simulate

USD = Currency("USD")
LISTING = Listing(ListingId(UUID(int=1)), InstrumentId(UUID(int=2)), "TEST", "XNYS", USD)
START = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
DEFAULT_WAIT = timedelta(days=2)


def history(*, volume: int = 100) -> PriceHistory:
    bars = tuple(
        Bar(
            LISTING.listing_id,
            at,
            at + timedelta(hours=6),
            at + timedelta(hours=6),
            price,
            price,
            price,
            price,
            volume,
        )
        for day, price in enumerate((10, 11, 12))
        for at in [START + timedelta(days=day)]
    )
    return PriceHistory(
        "synthetic", LISTING.listing_id, START, bars[-1].end, bars[-1].available_at, bars
    )


def run(
    target: Target,
    *,
    data: PriceHistory | None = None,
    cash: str = "100",
    fee: str = "1",
    slippage: int = 100,
    wait: timedelta = DEFAULT_WAIT,
) -> Simulation:
    return simulate(
        data or history(),
        LISTING,
        target,
        initial_cash=Money(Decimal(cash), USD),
        fee=Money(Decimal(fee), USD),
        slippage_bps=slippage,
        max_wait=wait,
    )


def test_next_open_fees_slippage_and_determinism() -> None:
    def target(bar: Bar, quantity: Decimal) -> Decimal:
        return Decimal(2) if bar.close == 10 else Decimal(0)

    result = run(target)
    assert result == run(target)
    assert result.points[0].quantity == 0
    assert result.points[1].cash.amount == Decimal("76.78")
    assert result.points[1].quantity == 2
    assert result.points[2].cash.amount == Decimal("99.54")
    assert result.points[2].quantity == 0
    assert [attempt.status for attempt in result.attempts] == ["filled", "filled"]
    assert all(attempt.decision.at < attempt.at for attempt in result.attempts)
    assert result.pending is None
    html = render_simulation(result)
    assert "99.54" in html and "<polyline" in html
    assert "not validated trading performance" in html


def test_insufficient_cash_is_rejected_and_final_target_remains_pending() -> None:
    result = run(lambda bar, quantity: Decimal(100))
    assert all(point.cash.amount == 100 and point.quantity == 0 for point in result.points)
    assert all(attempt.status == "insufficient cash" for attempt in result.attempts)
    assert result.pending is not None


@pytest.mark.parametrize("desired", [Decimal(-1), Decimal("NaN"), Decimal("Infinity")])
def test_invalid_target_rejected(desired: Decimal) -> None:
    with pytest.raises(ValueError, match="Target"):
        run(lambda bar, quantity: desired)


def test_expiry_and_zero_volume() -> None:
    expired = run(lambda bar, quantity: Decimal(1), wait=timedelta(hours=1))
    assert all(attempt.status == "expired" for attempt in expired.attempts)
    empty = run(lambda bar, quantity: Decimal(1), data=history(volume=0))
    assert all(attempt.status == "zero-volume bar" for attempt in empty.attempts)
    assert all(point.quantity == 0 for point in expired.points + empty.points)


def test_batch_availability_cannot_be_backdated() -> None:
    original = history()
    batch = replace(
        original, bars=tuple(replace(bar, available_at=original.as_of) for bar in original.bars)
    )
    with pytest.raises(ValueError, match="availability"):
        run(lambda bar, quantity: Decimal(1), data=batch)


def test_equal_timestamp_does_not_fill_at_same_time() -> None:
    original = history()
    first, second, third = original.bars
    same = replace(original, bars=(replace(first, available_at=second.start), second, third))
    result = run(lambda bar, quantity: Decimal(1), data=same)
    assert result.points[1].quantity == 0
    assert result.points[2].quantity == 1
    assert result.attempts[0].at == third.start


def test_invalid_configuration() -> None:
    with pytest.raises(ValueError, match="positive"):
        run(lambda bar, quantity: Decimal(0), cash="0")
    with pytest.raises(ValueError, match="Slippage"):
        run(lambda bar, quantity: Decimal(0), slippage=10_000)
    with pytest.raises(ValueError, match="nonnegative"):
        run(lambda bar, quantity: Decimal(0), fee="-1")
