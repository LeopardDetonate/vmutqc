# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Independent cash-funded risk checks for simulated allocations; never place orders."""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal

from quant_platform.domain.instruments import ListingId
from quant_platform.domain.market_data import Bar
from quant_platform.domain.money import Currency, Money, exact_context
from quant_platform.domain.portfolio import PortfolioSnapshot


def cash_funded(snapshot: PortfolioSnapshot) -> bool:
    """The initial simulation mandate: no negative cash or short positions."""
    return all(m.amount >= 0 for m in snapshot.cash.values()) and all(
        q >= 0 for q in snapshot.positions.values()
    )


def validate_participation_bps(max_bps: int) -> None:
    if type(max_bps) is not int or not 1 <= max_bps <= 10_000:
        raise ValueError("Maximum participation must be integer basis points in [1, 10000]")


def within_participation(quantity: Decimal, bar: Bar, max_bps: int) -> bool:
    """Compare absolute shares to a fraction of one bar's volume exactly."""
    validate_participation_bps(max_bps)
    ctx = exact_context()
    return ctx.multiply(quantity.copy_abs(), Decimal(10_000)) <= ctx.multiply(
        Decimal(bar.volume), Decimal(max_bps)
    )


@dataclass(frozen=True, slots=True)
class RiskLimits:
    max_position_bps: int
    min_cash_bps: int

    def __post_init__(self) -> None:
        for limit in (self.max_position_bps, self.min_cash_bps):
            if type(limit) is not int or not 0 <= limit <= 10_000:
                raise ValueError("Risk limits must be integer basis points in [0, 10000]")


@dataclass(frozen=True, slots=True)
class RiskAssessment:
    cash: Money
    equity: Money
    positions: dict[ListingId, Money]
    breaches: tuple[str, ...]


def assess(
    snapshot: PortfolioSnapshot,
    prices: Mapping[ListingId, Money],
    currency: Currency,
    limits: RiskLimits,
) -> RiskAssessment:
    """Single-currency, marked, long-only cash-funded assessment.

    Compare against net equity (not gross exposure), without rounded ratios.
    Caller validates freshness and provenance. No implicit FX or margin model.
    """
    if any(c != currency and m.amount != 0 for c, m in snapshot.cash.items()):
        raise ValueError("Risk rehearsal requires a single-currency book")
    cash = snapshot.cash.get(currency, Money(Decimal(0), currency))
    positions: dict[ListingId, Money] = {}
    equity = cash
    for id_, quantity in snapshot.positions.items():
        price = prices.get(id_)
        if (
            snapshot.listings[id_].currency != currency
            or price is None
            or price.currency != currency
            or price.amount <= 0
        ):
            raise ValueError("Missing or incompatible risk mark")
        marked = price * quantity
        positions[id_] = marked
        equity += marked
    breaches: list[str] = []
    if cash.amount < 0:
        breaches.append("negative cash")
    if any(q < 0 for q in snapshot.positions.values()):
        breaches.append("short position")
    if equity.amount <= 0:
        breaches.append("nonpositive equity")
    else:
        ctx = exact_context()
        if ctx.multiply(cash.amount, Decimal(10_000)) < ctx.multiply(
            equity.amount, Decimal(limits.min_cash_bps)
        ):
            breaches.append("minimum cash reserve")
        for id_, marked in positions.items():
            if ctx.multiply(marked.amount.copy_abs(), Decimal(10_000)) > ctx.multiply(
                equity.amount, Decimal(limits.max_position_bps)
            ):
                breaches.append(f"maximum position: {id_}")
    return RiskAssessment(cash, equity, positions, tuple(breaches))
