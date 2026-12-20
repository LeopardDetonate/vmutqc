# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Exploratory single-listing, cash-funded simulation on frozen observations."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

from quant_platform.domain.instruments import Listing
from quant_platform.domain.market_data import Bar
from quant_platform.domain.money import Currency, Money, exact_context
from quant_platform.domain.portfolio import CashMovement, Fill, PortfolioAccumulator
from quant_platform.research import PriceHistory
from quant_platform.risk import cash_funded

# The callback sees the current completed observation and current share count only.
Target = Callable[[Bar, Decimal], Decimal]


@dataclass(frozen=True, slots=True)
class Decision:
    at: datetime
    target: Decimal


@dataclass(frozen=True, slots=True)
class Attempt:
    decision: Decision
    at: datetime
    status: str
    fill: Fill | None = None


@dataclass(frozen=True, slots=True)
class EquityPoint:
    at: datetime
    cash: Money
    quantity: Decimal
    equity: Money


@dataclass(frozen=True, slots=True)
class Simulation:
    dataset: str
    listing: Listing
    initial_cash: Money
    fee: Money
    slippage_bps: int
    max_wait: timedelta
    points: tuple[EquityPoint, ...]
    attempts: tuple[Attempt, ...]
    pending: Decision | None


def execution_price(bar: Bar, quantity: Decimal, currency: Currency, slippage_bps: int) -> Money:
    """Synthetic open-price proxy with adverse slippage; caller validates inputs."""
    context = exact_context()
    direction = 1 if quantity > 0 else -1
    factor = context.divide(Decimal(10_000 + direction * slippage_bps), Decimal(10_000))
    return Money(context.multiply(Decimal(str(bar.open)), factor), currency)


def simulate(
    history: PriceHistory,
    listing: Listing,
    target: Target,
    *,
    initial_cash: Money,
    fee: Money,
    slippage_bps: int,
    max_wait: timedelta,
) -> Simulation:
    """Use a later observed bar's open as a fill proxy, never its own signal bar.

    One pending target at a time. Reject rather than resize unaffordable trades.
    Observations must be available before or at the next bar's start; batch
    downloads and delayed overlapping observations are not execution histories.
    No liquidity, corporate actions, settlement, or execution guarantees.
    """
    if history.listing_id != listing.listing_id or not history.bars:
        raise ValueError("Simulation requires matching, nonempty history")
    if initial_cash.currency != listing.currency or fee.currency != listing.currency:
        raise ValueError("Simulation requires one currency")
    if initial_cash.amount <= 0 or fee.amount < 0:
        raise ValueError("Initial cash must be positive and fees nonnegative")
    if type(slippage_bps) is not int or not 0 <= slippage_bps < 10_000:
        raise ValueError("Slippage must be integer basis points in [0, 10000)")
    if max_wait <= timedelta(0):
        raise ValueError("Order lifetime must be positive")
    if any(a.available_at > b.start for a, b in zip(history.bars, history.bars[1:], strict=False)):
        raise ValueError("Overlapping availability; not a sequential execution history")

    state = PortfolioAccumulator()
    state.append([CashMovement(UUID(int=0), initial_cash)])
    snapshot = state.snapshot()
    next_id = 1
    points: list[EquityPoint] = []
    attempts: list[Attempt] = []
    pending: Decision | None = None
    context = exact_context()
    zero = Decimal(0)
    for bar in history.bars:
        quantity = snapshot.positions.get(listing.listing_id, zero)
        if pending is not None and pending.at < bar.start:
            delta = context.subtract(pending.target, quantity)
            if bar.start - pending.at > max_wait:
                attempts.append(Attempt(pending, bar.start, "expired"))
            elif bar.volume == 0:
                attempts.append(Attempt(pending, bar.start, "zero-volume bar"))
            else:
                # The open is a synthetic execution proxy, not an observed fill.
                price = execution_price(bar, delta, fee.currency, slippage_bps)
                fill = Fill(UUID(int=next_id), listing, delta, price, fee)
                if state.append([fill], accept=cash_funded):
                    next_id += 1
                    snapshot = state.snapshot()
                    attempts.append(Attempt(pending, bar.start, "filled", fill))
                else:
                    attempts.append(Attempt(pending, bar.start, "insufficient cash"))
            pending = None
        quantity = snapshot.positions.get(listing.listing_id, zero)
        cash = snapshot.cash[listing.currency]
        equity = cash + Money(Decimal(str(bar.close)), listing.currency) * quantity
        points.append(EquityPoint(bar.available_at, cash, quantity, equity))
        if pending is None:
            desired = target(bar, quantity)
            if type(desired) is not Decimal or not desired.is_finite() or desired < 0:
                raise ValueError("Target must be a finite, nonnegative Decimal share count")
            if desired != quantity:
                pending = Decision(bar.available_at, desired)
    return Simulation(
        history.dataset,
        listing,
        initial_cash,
        fee,
        slippage_bps,
        max_wait,
        tuple(points),
        tuple(attempts),
        pending,
    )
