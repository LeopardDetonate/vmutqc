# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Read-only hypothetical allocation preview on an explicit stored mark set."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from quant_platform.domain.instruments import Listing, ListingId
from quant_platform.domain.market_data import Bar, utc_timestamp
from quant_platform.domain.money import Money, exact_context
from quant_platform.domain.portfolio import (
    Fill,
    PortfolioAccumulator,
    PortfolioEntry,
    PortfolioSnapshot,
)
from quant_platform.domain.valuation import mark_price
from quant_platform.risk import RiskAssessment, RiskLimits, assess


@dataclass(frozen=True, slots=True)
class Rehearsal:
    before: RiskAssessment
    after: RiskAssessment
    fills: tuple[Fill, ...]
    marks: dict[ListingId, Bar]
    after_snapshot: PortfolioSnapshot
    ordered_risk: tuple[RiskAssessment, ...] = ()


def rehearse(
    entries: Iterable[PortfolioEntry],
    changes: Iterable[tuple[Listing, Decimal]],
    bars: Mapping[ListingId, Bar],
    *,
    fee: Money,
    slippage_bps: int,
    as_of: datetime,
    max_age: timedelta,
    limits: RiskLimits,
    assess_in_order: bool = False,
) -> Rehearsal:
    """Mark both states at the same closes; estimate fills at adverse prices.

    This is neither an order nor an executable quote. Reject missing/stale marks,
    mixed currencies, repeated listings and unbounded costs. A breached preview
    is returned for diagnosis, not committed anywhere.
    Ordered assessment includes each intermediate state at the same marks.
    """
    cutoff = utc_timestamp(as_of)
    if max_age < timedelta(0) or fee.amount < 0:
        raise ValueError("Invalid mark age or fee")
    if type(slippage_bps) is not int or not 0 <= slippage_bps < 10_000:
        raise ValueError("Slippage must be integer basis points in [0, 10000)")
    state = PortfolioAccumulator()
    state.append(entries)
    snapshot = state.snapshot()
    changes = tuple(changes)
    if not changes or len({listing.listing_id for listing, _ in changes}) != len(changes):
        raise ValueError("Supply unique listing changes")
    listings = snapshot.listings.copy()
    for listing, quantity in changes:
        if listing.currency != fee.currency:
            raise ValueError("Risk rehearsal requires a single-currency book")
        if type(quantity) is not Decimal or not quantity.is_finite() or not quantity:
            raise ValueError("Change must be a nonzero finite Decimal")
        listings[listing.listing_id] = listing
    marks: dict[ListingId, Bar] = {}
    prices: dict[ListingId, Money] = {}
    for id_, listing in listings.items():
        bar = bars.get(id_)
        split_at = snapshot.last_splits.get(id_)
        if split_at is not None and bar is not None and bar.start < split_at:
            raise ValueError(f"Mark must start at or after the latest split for {id_}")
        prices[id_] = mark_price(listing, bar, as_of=cutoff, max_age=max_age)
        if bar is not None:
            marks[id_] = bar
    if any(marks[listing.listing_id].volume == 0 for listing, _ in changes):
        raise ValueError("Zero-volume mark for proposed change")
    before = assess(snapshot, prices, fee.currency, limits)
    ctx = exact_context()
    fills = tuple(
        Fill(
            uuid4(),
            listing,
            quantity,
            prices[listing.listing_id]
            * ctx.scaleb(
                Decimal(10_000 + (slippage_bps if quantity > 0 else -slippage_bps)),
                Decimal(-4),
            ),
            fee,
        )
        for listing, quantity in changes
    )
    steps: list[RiskAssessment] = []
    if assess_in_order:
        for fill in fills:
            state.append((fill,))
            steps.append(assess(state.snapshot(), prices, fee.currency, limits))
    else:
        state.append(fills)
    after_snapshot = state.snapshot()
    after = steps[-1] if steps else assess(after_snapshot, prices, fee.currency, limits)
    return Rehearsal(before, after, fills, marks, after_snapshot, tuple(steps))
