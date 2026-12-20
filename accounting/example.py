# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""A fictional trade, dividend and split. Run uv run python -m accounting.example."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from quant_platform.domain.instruments import InstrumentId, Listing, ListingId
from quant_platform.domain.market_data import Bar
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashDividend, CashMovement, Fill, StockSplit, replay
from quant_platform.domain.valuation import value

USD = Currency("USD")
LISTING = Listing(ListingId(UUID(int=10)), InstrumentId(UUID(int=11)), "DEMO", "XNAS", USD)
CLOSE = datetime(2024, 5, 3, 20, tzinfo=UTC)


def usd(amount):
    return Money(Decimal(amount), USD)


def entries():
    return [
        CashMovement(UUID(int=1), usd("1000")),
        Fill(UUID(int=2), LISTING, Decimal(10), usd("40"), usd("1")),
        CashDividend(UUID(int=3), LISTING, usd("10"), usd("1.50"), "Example dividend"),
        StockSplit(UUID(int=4), LISTING, CLOSE - timedelta(days=1), 2, 1, "Example split"),
    ]


def marked(snapshot, cutoff):
    key = LISTING.listing_id
    bar = Bar(
        key, CLOSE - timedelta(minutes=1), CLOSE, CLOSE + timedelta(minutes=1), 21, 21, 21, 21, 100
    )
    return value(snapshot, {key: bar}, as_of=cutoff, max_age=timedelta(hours=1))[USD]


if __name__ == "__main__":
    book = replay(entries())
    total = marked(book, CLOSE + timedelta(minutes=2))
    print(f"Synthetic account | {book.positions[LISTING.listing_id]} shares")
    print(f"Cash USD {book.cash[USD].amount:.2f} | Total USD {total.amount:.2f}")
