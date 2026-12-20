# free signals: https://194-242-56-10.sslip.io/m/gh
"""Synthetic scenario shared by the research example and workspace."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from quant_platform.domain.instruments import InstrumentId, Listing, ListingId
from quant_platform.domain.market_data import Bar
from quant_platform.domain.money import Currency, Money
from quant_platform.research import PriceHistory
from quant_platform.simulation import Simulation, simulate


def demo_simulation() -> Simulation:
    listing = Listing(
        ListingId(UUID(int=1)), InstrumentId(UUID(int=2)), "DEMO", "XTSE", Currency("CAD")
    )
    start = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    bars = tuple(
        Bar(
            listing.listing_id,
            at,
            at + timedelta(hours=6),
            at + timedelta(hours=6),
            open_,
            max(open_, close),
            min(open_, close),
            close,
            1000,
        )
        for day, (open_, close) in enumerate(
            [
                (100, 102),
                (103, 105),
                (106, 101),
                (100, 98),
                (97, 104),
                (105, 108),
            ]
        )
        for at in [start + timedelta(days=day + 2 * (day // 5))]
    )
    history = PriceHistory(
        "synthetic:demo", listing.listing_id, start, bars[-1].end, bars[-1].available_at, bars
    )

    def target(bar: Bar, _current: Decimal) -> Decimal:
        return Decimal(10) if bar.close >= 102 else Decimal(0)

    return simulate(
        history,
        listing,
        target,
        initial_cash=Money(Decimal(2000), listing.currency),
        fee=Money(Decimal(1), listing.currency),
        slippage_bps=10,
        max_wait=timedelta(days=4),
    )
