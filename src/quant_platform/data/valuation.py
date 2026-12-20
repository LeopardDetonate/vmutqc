# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Select explicit stored marks and reuse the domain valuation rules."""

from collections.abc import Mapping
from datetime import datetime, timedelta

from quant_platform.data.bars import BarStore
from quant_platform.domain.instruments import ListingId
from quant_platform.domain.market_data import Bar
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import PortfolioSnapshot
from quant_platform.domain.valuation import value


def stored_valuation(
    snapshot: PortfolioSnapshot,
    market: BarStore | None,
    *,
    dataset: str,
    as_of: datetime,
    max_age: timedelta,
) -> tuple[dict[Currency, Money], dict[ListingId, Bar]]:
    """Return validated totals and the exact marks used to calculate them."""
    return stored_valuations({as_of: snapshot}, market, dataset=dataset, max_age=max_age)[as_of]


def stored_valuations(
    snapshots: Mapping[datetime, PortfolioSnapshot],
    market: BarStore | None,
    *,
    dataset: str,
    max_age: timedelta,
) -> dict[datetime, tuple[dict[Currency, Money], dict[ListingId, Bar]]]:
    """Value each snapshot at its own cutoff with marks from one market read."""
    if not dataset or dataset != dataset.strip():
        raise ValueError("A nonempty dataset is required")
    holdings = {cutoff: snap.positions for cutoff, snap in snapshots.items() if snap.positions}
    if dataset == "cash-only" and holdings:
        raise ValueError("Cash-only report requires no holdings")
    if holdings and market is None:
        raise ValueError("Market database does not exist")
    marks_by_cutoff = (
        market.latest_marks_at(dataset, holdings) if holdings and market is not None else {}
    )
    results: dict[datetime, tuple[dict[Currency, Money], dict[ListingId, Bar]]] = {}
    for cutoff, snapshot in snapshots.items():
        marks = marks_by_cutoff.get(cutoff, {})
        results[cutoff] = value(snapshot, marks, as_of=cutoff, max_age=max_age), marks
    return results


def stored_value(
    snapshot: PortfolioSnapshot,
    market: BarStore | None,
    *,
    dataset: str,
    as_of: datetime,
    max_age: timedelta,
) -> dict[Currency, Money]:
    totals, _ = stored_valuation(snapshot, market, dataset=dataset, as_of=as_of, max_age=max_age)
    return totals
