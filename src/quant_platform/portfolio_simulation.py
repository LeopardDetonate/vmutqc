# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Aligned-bar, single-currency portfolio simulation with shared cash and constraints."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

from quant_platform.domain.instruments import Listing, ListingId
from quant_platform.domain.market_data import Bar
from quant_platform.domain.money import Money, exact_context
from quant_platform.domain.portfolio import (
    CashMovement,
    Fill,
    PortfolioAccumulator,
    PortfolioSnapshot,
)
from quant_platform.performance import performance
from quant_platform.research import PriceHistory
from quant_platform.risk import (
    RiskLimits,
    assess,
    cash_funded,
    validate_participation_bps,
    within_participation,
)
from quant_platform.simulation import execution_price


@dataclass(frozen=True, slots=True)
class PortfolioProposal:
    """An all-or-none target with an exclusive execution deadline."""

    targets: Mapping[ListingId, Decimal]
    expires_at: datetime


# Custom Python strategies receive completed bars and a copy of current quantities.
PortfolioTarget = Callable[
    [Mapping[ListingId, Bar], Mapping[ListingId, Decimal]],
    Mapping[ListingId, Decimal] | PortfolioProposal,
]


@dataclass(frozen=True, slots=True)
class PortfolioPoint:
    at: datetime
    equity: Money
    cash: Money
    quantities: dict[ListingId, Decimal]


@dataclass(frozen=True, slots=True)
class PortfolioAttempt:
    decision_at: datetime
    at: datetime
    status: str
    fills: tuple[Fill, ...]
    risk_breaches: tuple[str, ...] = ()
    targets: tuple[tuple[ListingId, Decimal], ...] = ()
    proposal_expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class PortfolioSimulationLimits:
    risk: RiskLimits
    prior_volume_bps: int

    def __post_init__(self) -> None:
        validate_participation_bps(self.prior_volume_bps)


@dataclass(frozen=True, slots=True)
class PortfolioRun:
    initial: Money
    points: tuple[PortfolioPoint, ...]
    attempts: tuple[PortfolioAttempt, ...]
    pending: bool


@dataclass(frozen=True, slots=True)
class _PendingTarget:
    decision_at: datetime
    targets: dict[ListingId, Decimal]
    signal_bars: dict[ListingId, Bar]
    expires_at: datetime | None


def _append_risk_checked(
    state: PortfolioAccumulator,
    fills: Sequence[Fill],
    bars: Mapping[ListingId, Bar],
    fee: Money,
    limits: RiskLimits,
) -> tuple[str, ...]:
    marks = {id_: Money(Decimal(str(bar.open)), fee.currency) for id_, bar in bars.items()}
    breaches: tuple[str, ...] = ()

    def accept(candidate: PortfolioSnapshot) -> bool:
        nonlocal breaches
        breaches = assess(candidate, marks, fee.currency, limits).breaches
        return not breaches

    state.append(fills, accept=accept)
    return breaches


def simulate_portfolio(
    histories: Sequence[PriceHistory],
    listings: Mapping[ListingId, Listing],
    target: PortfolioTarget,
    *,
    initial_cash: Money,
    fee: Money,
    slippage_bps: int,
    max_wait: timedelta,
    limits: PortfolioSimulationLimits | None = None,
) -> PortfolioRun:
    """Strictly aligned intervals; batch fills are all-or-none in the model.

    The callback cannot see the next bar. Execute a target only at an open strictly
    after every signal bar is available. Optional limits check post-fill risk at
    the modeled open and cap share deltas using only signal-time bar volume.
    A proposal deadline also bounds the lifetime of the entire target.
    """
    if not histories or not histories[0].bars:
        raise ValueError("Nonempty histories required")
    ids = {h.listing_id for h in histories}
    if len(ids) != len(histories) or ids != set(listings):
        raise ValueError("Each listing needs exactly one explicit history")
    if limits is not None and len({item.instrument_id for item in listings.values()}) != len(ids):
        raise ValueError("Risk-limited simulation requires distinct instruments")
    if (
        any(
            item.listing_id != id_ or item.currency != initial_cash.currency
            for id_, item in listings.items()
        )
        or fee.currency != initial_cash.currency
    ):
        raise ValueError("Simulation requires matching listings and a single currency")
    if initial_cash.amount <= 0 or fee.amount < 0 or max_wait <= timedelta(0):
        raise ValueError("Invalid cash, fee or order lifetime")
    if type(slippage_bps) is not int or not 0 <= slippage_bps < 10_000:
        raise ValueError("Invalid slippage basis points")
    intervals = [(b.start, b.end) for b in histories[0].bars]
    if any([(b.start, b.end) for b in h.bars] != intervals for h in histories):
        raise ValueError("Portfolio simulation requires identical bar intervals")
    groups = list(zip(*(h.bars for h in histories), strict=True))
    if any(
        max(b.available_at for b in group) > following[0].start
        for group, following in zip(groups, groups[1:], strict=False)
    ):
        raise ValueError("Overlapping availability; not a sequential execution history")
    state = PortfolioAccumulator()
    state.append([CashMovement(UUID(int=0), initial_cash)])
    snapshot = state.snapshot()
    next_id = 1
    context = exact_context()
    zero = Decimal(0)
    points: list[PortfolioPoint] = []
    attempts: list[PortfolioAttempt] = []
    pending: _PendingTarget | None = None
    for group in groups:
        bars = {b.listing_id: b for b in group}
        start = group[0].start
        known = max(b.available_at for b in group)
        later_open = pending is not None and pending.decision_at < start
        attempt_at = start if later_open else known
        expires_at = pending.expires_at if pending is not None else None
        proposal_expired = expires_at is not None and attempt_at >= expires_at
        if pending is not None and (later_open or proposal_expired):
            decision_at, desired = pending.decision_at, pending.targets
            fills: list[Fill] = []
            status = "filled"
            breaches: tuple[str, ...] = ()
            if proposal_expired:
                status = "proposal expired"
            elif start - decision_at > max_wait:
                status = "expired"
            else:
                for id_ in sorted(ids):
                    delta = context.subtract(desired[id_], snapshot.positions.get(id_, zero))
                    if not delta:
                        continue
                    bar = bars[id_]
                    if limits is not None:
                        if not within_participation(
                            delta, pending.signal_bars[id_], limits.prior_volume_bps
                        ):
                            status = "prior volume cap"
                            break
                    elif bar.volume == 0:
                        status = "zero-volume bar"
                        break
                    price = execution_price(bar, delta, fee.currency, slippage_bps)
                    entry_id = UUID(int=next_id + len(fills))
                    fills.append(Fill(entry_id, listings[id_], delta, price, fee))
            if status == "filled":
                if limits is not None:
                    breaches = _append_risk_checked(state, fills, bars, fee, limits.risk)
                    if breaches:
                        status = "risk limits"
                elif not state.append(fills, accept=cash_funded):
                    status = "insufficient cash"
                if status == "filled":
                    snapshot = state.snapshot()
                    next_id += len(fills)
            attempts.append(
                PortfolioAttempt(
                    decision_at,
                    attempt_at,
                    status,
                    tuple(fills) if status == "filled" else (),
                    breaches,
                    tuple(sorted(desired.items()))
                    if limits is not None or expires_at is not None
                    else (),
                    expires_at,
                )
            )
            pending = None
        cash = snapshot.cash[fee.currency]
        equity = cash
        for id_, quantity in snapshot.positions.items():
            equity += Money(Decimal(str(bars[id_].close)), fee.currency) * quantity
        points.append(PortfolioPoint(known, equity, cash, snapshot.positions.copy()))
        if pending is None:
            proposal = target(bars.copy(), snapshot.positions.copy())
            expires_at = None
            if isinstance(proposal, PortfolioProposal):
                expires_at = proposal.expires_at
                if expires_at.utcoffset() is None or expires_at <= known:
                    raise ValueError("Proposal expiry must be timezone-aware and after decision")
                desired = dict(proposal.targets)
            else:
                desired = dict(proposal)
            if desired.keys() != ids or any(
                type(q) is not Decimal or not q.is_finite() or q < 0 for q in desired.values()
            ):
                raise ValueError(
                    "Strategy must return nonnegative Decimal targets for all listings"
                )
            if any(q != snapshot.positions.get(id_, zero) for id_, q in desired.items()):
                pending = _PendingTarget(known, desired, bars, expires_at)
    return PortfolioRun(initial_cash, tuple(points), tuple(attempts), pending is not None)


def portfolio_run_report(run: PortfolioRun) -> dict[str, object]:
    """Serialize marked performance and all attempted batches with exact money strings."""
    metrics = performance(run.initial.amount, [p.equity.amount for p in run.points])
    return {
        "currency": run.initial.currency.code,
        "initial_cash": str(run.initial.amount),
        "total_return": str(metrics.total_return),
        "max_drawdown": str(metrics.max_drawdown),
        "points": [
            {
                "at": p.at.isoformat(),
                "equity": str(p.equity.amount),
                "cash": str(p.cash.amount),
                "drawdown": str(drawdown),
                "quantities": {str(id_): str(q) for id_, q in p.quantities.items()},
            }
            for p, drawdown in zip(run.points, metrics.drawdowns, strict=True)
        ],
        "attempts": [
            {
                "decision_at": a.decision_at.isoformat(),
                "at": a.at.isoformat(),
                "status": a.status,
                **(
                    {"proposal_expires_at": a.proposal_expires_at.isoformat()}
                    if a.proposal_expires_at is not None
                    else {}
                ),
                **({"risk_breaches": a.risk_breaches} if a.risk_breaches else {}),
                **(
                    {"target_quantities": {str(id_): str(q) for id_, q in a.targets}}
                    if a.targets
                    else {}
                ),
                "fills": [
                    {
                        "symbol": f.listing.symbol,
                        "listing_id": str(f.listing.listing_id),
                        "quantity": str(f.quantity),
                        "price": str(f.price.amount),
                        "fee": str(f.fee.amount) if f.fee else "0",
                    }
                    for f in a.fills
                ],
            }
            for a in run.attempts
        ],
        "pending": run.pending,
    }
