# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Value trade-date balances in native currencies using explicitly selected bars."""

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, Context, Decimal

from quant_platform.domain.instruments import Listing, ListingId
from quant_platform.domain.market_data import Bar, utc_timestamp
from quant_platform.domain.money import Currency, Money, exact_context
from quant_platform.domain.portfolio import PortfolioSnapshot


def mark_price(listing: Listing, bar: Bar | None, *, as_of: datetime, max_age: timedelta) -> Money:
    """Validate a single explicit mark and convert its close to native Money."""
    cutoff = utc_timestamp(as_of)
    if max_age < timedelta(0):
        raise ValueError("Maximum mark age must be nonnegative")
    id_ = listing.listing_id
    if bar is None or bar.listing_id != id_:
        raise ValueError(f"Missing or mismatched mark for {id_}")
    if bar.available_at > cutoff:
        raise ValueError(f"Future mark for {id_}")
    if cutoff - bar.end > max_age:
        raise ValueError(f"Stale mark for {id_}")
    return Money(Decimal(str(bar.close)), listing.currency)


def position_values(
    snapshot: PortfolioSnapshot,
    bars: Mapping[ListingId, Bar],
    *,
    as_of: datetime,
    max_age: timedelta,
) -> dict[ListingId, Money]:
    """Return signed holding values; reject missing, future or stale marks.

    Caller must supply a snapshot at the same cutoff and bars selected from an
    explicit dataset. The age is measured from the bar's end, not its download.
    """
    cutoff = utc_timestamp(as_of)
    if max_age < timedelta(0):
        raise ValueError("Maximum mark age must be nonnegative")
    positions: dict[ListingId, Money] = {}
    for listing_id, quantity in snapshot.positions.items():
        bar = bars.get(listing_id)
        split_at = snapshot.last_splits.get(listing_id)
        if split_at is not None and bar is not None and bar.start < split_at:
            raise ValueError(f"Mark must start at or after the latest split for {listing_id}")
        mark = mark_price(snapshot.listings[listing_id], bar, as_of=cutoff, max_age=max_age)
        positions[listing_id] = mark * quantity
    return positions


def value(
    snapshot: PortfolioSnapshot,
    bars: Mapping[ListingId, Bar],
    *,
    as_of: datetime,
    max_age: timedelta,
) -> dict[Currency, Money]:
    """Return native-currency net values, including cash."""
    totals = snapshot.cash.copy()
    for marked in position_values(snapshot, bars, as_of=as_of, max_age=max_age).values():
        currency = marked.currency
        totals[currency] = totals.get(currency, Money(Decimal(0), currency)) + marked
    return totals


def gross_exposure(positions: Mapping[ListingId, Money]) -> dict[Currency, Money]:
    """Sum absolute marked holding values separately per currency; exclude cash."""
    gross: dict[Currency, Money] = {}
    for marked in positions.values():
        currency = marked.currency
        absolute = Money(marked.amount.copy_abs(), currency)
        gross[currency] = gross.get(currency, Money(Decimal(0), currency)) + absolute
    return gross


def exposure_percent(marked: Money, gross: Money) -> Decimal | None:
    """Absolute holding share of same-currency gross exposure, for display only."""
    if marked.currency != gross.currency or gross.amount < marked.amount.copy_abs():
        raise ValueError("Invalid gross exposure denominator")
    if not gross.amount:
        return None
    context = Context(prec=28, rounding=ROUND_HALF_EVEN)
    share = context.divide(marked.amount.copy_abs(), gross.amount)
    return context.quantize(context.multiply(share, Decimal(100)), Decimal("0.01"))


def price_shock(
    totals: Mapping[Currency, Money],
    holdings: Iterable[Money],
    shock_bps: int,
) -> dict[Currency, Money]:
    """Instantaneous uniform price shock, unchanged cash and FX; not a probability model."""
    if not -10_000 <= shock_bps <= 100_000:
        raise ValueError("Price shock must be between -100% and +1000%")
    factor = exact_context().scaleb(Decimal(shock_bps), Decimal(-4))
    changes = {currency: Money(Decimal(0), currency) for currency in totals}
    for holding in holdings:
        currency = holding.currency
        if currency not in changes:
            raise ValueError("Holding currency missing from portfolio totals")
        changes[currency] += holding * factor
    return {currency: total + changes[currency] for currency, total in totals.items()}
