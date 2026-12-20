# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Retrospective, single-fund research; never write to a financial ledger."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from math import isfinite, log1p
from statistics import fmean, median, pstdev

from quant_platform.domain.market_data import Session


@dataclass(frozen=True, slots=True)
class Parameters:
    windows: tuple[int, ...] = (5, 20, 60)
    entry_z: float = 1.5
    max_hold: int = 10
    cost_bps: float = 5.0  # One-way proportional execution cost.
    hurdle: float = 0.05  # Annual alternative return, not credited to idle cash.
    min_samples: int = 10
    weights: tuple[float, ...] = ()  # Empty means equal weights.

    def __post_init__(self) -> None:
        if (
            not 1 <= len(self.windows) <= 8
            or tuple(sorted(set(self.windows))) != self.windows
            or any(type(w) is not int or not 2 <= w <= 252 for w in self.windows)
        ):
            raise ValueError("Use distinct ascending windows of 2–252 sessions")
        if self.weights and (
            len(self.weights) != len(self.windows)
            or any(not isfinite(w) or not 0 < w <= 100 for w in self.weights)
        ):
            raise ValueError("Use one finite positive weight per mean window")
        if not 0 < self.entry_z <= 5 or not 1 <= self.max_hold <= 252:
            raise ValueError("Invalid entry threshold or holding limit")
        if not 0 <= self.cost_bps < 1000 or not 0 <= self.hurdle <= 1:
            raise ValueError("Invalid cost or annual hurdle")
        if not 1 <= self.min_samples <= 1000:
            raise ValueError("Invalid minimum sample count")


@dataclass(frozen=True, slots=True)
class Forecast:
    samples: int
    mean_sessions: float
    mean_days: float
    mean_return: float
    probability_profit: float
    probability_reversion: float
    discounted_return: float
    median_days: float
    log_excess_bps_per_day: float


@dataclass(frozen=True, slots=True)
class Trade:
    entry: date
    exit: date
    sessions: int
    days: int
    net_return: float
    reason: str
    forecast: Forecast | None
    signal_z: float | None = None
    conditional_forecast: Forecast | None = None


@dataclass(frozen=True, slots=True)
class Result:
    observations: int
    start: date
    end: date
    trades: tuple[Trade, ...]
    open_position: bool
    pending: str | None
    strategy_return: float
    benchmark_return: float
    max_drawdown: float
    benchmark_drawdown: float
    invested_fraction: float
    latest_z: float | None
    forecast: Forecast | None
    equity: tuple[float, ...]
    benchmark: tuple[float, ...]
    dates: tuple[date, ...]
    conditional_forecast: Forecast | None


def estimate(trades: Sequence[Trade], parameters: Parameters) -> Forecast | None:
    """All resolved outcomes, including losses and timeouts; no forecast on small samples."""
    if len(trades) < parameters.min_samples:
        return None
    return Forecast(
        len(trades),
        fmean(t.sessions for t in trades),
        fmean(t.days for t in trades),
        fmean(t.net_return for t in trades),
        fmean(t.net_return > 0 for t in trades),
        fmean(t.reason == "mean" for t in trades),
        fmean((1 + t.net_return) / (1 + parameters.hurdle) ** (t.days / 365) - 1 for t in trades),
        float(median(t.days for t in trades)),
        10_000
        * (
            fmean(log1p(t.net_return) for t in trades) / fmean(t.days for t in trades)
            - log1p(parameters.hurdle) / 365
        ),
    )


def conditional_estimate(
    trades: Sequence[Trade], parameters: Parameters, z: float | None
) -> Forecast | None:
    """Fixed severity buckets, no fitted boundaries or fallback masquerading as conditional."""
    if z is None or z > -parameters.entry_z:
        return None
    return estimate(
        [t for t in trades if t.signal_z is not None and (t.signal_z <= -2) == (z <= -2)],
        parameters,
    )


def _combine(scores: Sequence[float | None], weights: tuple[float, ...]) -> float | None:
    values = [score for score in scores if score is not None]
    if len(values) != len(scores) or not values:
        return None
    if not weights:
        return fmean(values)
    return fmean(values, weights=weights)


def composite_z(
    prices: Sequence[float], windows: tuple[int, ...], weights: tuple[float, ...] = ()
) -> float | None:
    """Weighted standardized deviations using completed, past observations only."""
    if len(prices) < max(windows):
        return None
    scores: list[float | None] = []
    for window in windows:
        sample = prices[-window:]
        dispersion = pstdev(sample)
        scores.append((sample[-1] - fmean(sample)) / dispersion if dispersion else None)
    return _combine(scores, weights)


def prepare_scores(
    sessions: Sequence[Session], windows: Sequence[int]
) -> dict[int, tuple[float | None, ...]]:
    """Compute each rolling feature once per history, independent of trading rules."""
    if not sessions or any(a.day >= b.day for a, b in zip(sessions, sessions[1:], strict=False)):
        raise ValueError("Sessions must be unique and chronological")
    prices = [1.0]
    for previous, current in zip(sessions, sessions[1:], strict=False):
        value = prices[-1] * (current.close + current.dividend) / previous.close
        if not isfinite(value) or value <= 0:
            raise ValueError("Invalid distribution-adjusted index")
        prices.append(value)
    result: dict[int, tuple[float | None, ...]] = {}
    for window in sorted(set(windows)):
        if not 2 <= window <= 252:
            raise ValueError("Invalid mean window")
        scores: list[float | None] = [None] * min(window - 1, len(prices))
        for end in range(window, len(prices) + 1):
            scores.append(composite_z(prices[end - window : end], (window,)))
        result[window] = tuple(scores)
    return result


def maximum_drawdown(values: Sequence[float]) -> float:
    """Return the largest peak-to-trough loss from normalized initial capital of one."""
    peak = 1.0
    worst = 0.0
    for value in values:
        peak = max(peak, value)
        worst = max(worst, 1 - value / peak)
    return worst


def run_prepared(
    sessions: Sequence[Session],
    parameters: Parameters,
    scores: dict[int, tuple[float | None, ...]],
    *,
    evaluation_start: date | None = None,
    prior_trades: Sequence[Trade] = (),
) -> Result:
    """Next observed open, long/cash, fractional units, same-cost passive benchmark.

    Assumes retrospectively supplied completed sessions were knowable before the
    next open. Distributions accrue to wealth but are not reinvested or spendable.
    A split-free, complete history must be established by the caller. Scores must
    come from prepare_scores for the same sessions and include all requested windows.
    """
    if len(sessions) <= max(parameters.windows):
        raise ValueError("Not enough observations beyond warmup")
    if any(a.day >= b.day for a, b in zip(sessions, sessions[1:], strict=False)):
        raise ValueError("Sessions must be unique and chronological")
    cost = parameters.cost_bps / 10_000
    cash, shares, distributions = 1.0, 0.0, 0.0
    passive_shares, passive_distributions = 0.0, 0.0
    trade_dividends = 0.0
    entry_index = 0
    entry_capital = 0.0
    forecast_at_entry: Forecast | None = None
    conditional_at_entry: Forecast | None = None
    entry_z: float | None = None
    pending: str | None = None
    trades: list[Trade] = []
    equity: list[float] = []
    benchmark: list[float] = []
    dates: list[date] = []
    invested = 0
    z: float | None = None
    # Both portfolios begin on the first possible execution session after warmup.
    first = max(parameters.windows)
    if evaluation_start is not None:
        first = next(
            (i for i, bar in enumerate(sessions) if bar.day >= evaluation_start), len(sessions)
        )
        if not max(parameters.windows) <= first < len(sessions):
            raise ValueError(
                "Evaluation start requires sufficient warmup and evaluation observations"
            )
    if any(t.exit >= sessions[first].day for t in prior_trades):
        raise ValueError("Prior trade outcomes must precede evaluation")
    for i, session in enumerate(sessions):
        if i >= first:
            # Entitlement belongs to shares held before the ex-date open.
            entitlement = shares * session.dividend
            distributions += entitlement
            trade_dividends += entitlement
            passive_distributions += passive_shares * session.dividend
            if i == first:
                passive_shares = 1 / (session.open * (1 + cost))
            if pending == "entry":
                entry_index, entry_capital = i, cash
                shares = cash / (session.open * (1 + cost))
                cash = 0.0
                trade_dividends = 0.0
            elif pending is not None:
                proceeds = shares * session.open * (1 - cost)
                trades.append(
                    Trade(
                        sessions[entry_index].day,
                        session.day,
                        i - entry_index,
                        (session.day - sessions[entry_index].day).days,
                        (proceeds + trade_dividends) / entry_capital - 1,
                        pending,
                        forecast_at_entry,
                        entry_z,
                        conditional_at_entry,
                    )
                )
                cash, shares = proceeds, 0.0
            pending = None
            invested += int(shares > 0)
            equity.append(cash + shares * session.close + distributions)
            benchmark.append(passive_shares * session.close + passive_distributions)
            dates.append(session.day)
        z = _combine([scores[window][i] for window in parameters.windows], parameters.weights)
        if i < first - 1 or z is None:
            # A missing signal must not disable the time stop on an open position.
            if shares and i - entry_index + 1 >= parameters.max_hold:
                pending = "timeout"
            continue
        if shares:
            if z >= 0:
                pending = "mean"
            elif i - entry_index + 1 >= parameters.max_hold:
                pending = "timeout"
        elif z <= -parameters.entry_z:
            pending = "entry"
            history = [*prior_trades, *trades]
            entry_z = z
            forecast_at_entry = estimate(history, parameters)
            conditional_at_entry = conditional_estimate(history, parameters, z)
    return Result(
        len(sessions),
        dates[0],
        dates[-1],
        tuple(trades),
        shares > 0,
        pending,
        equity[-1] - 1,
        benchmark[-1] - 1,
        maximum_drawdown(equity),
        maximum_drawdown(benchmark),
        invested / len(equity),
        z,
        estimate([*prior_trades, *trades], parameters),
        tuple(equity),
        tuple(benchmark),
        tuple(dates),
        conditional_estimate([*prior_trades, *trades], parameters, z),
    )


def run_mean_reversion(
    sessions: Sequence[Session],
    parameters: Parameters,
    *,
    evaluation_start: date | None = None,
    prior_trades: Sequence[Trade] = (),
) -> Result:
    """Retrospective strategy using reusable causal rolling scores."""
    return run_prepared(
        sessions,
        parameters,
        prepare_scores(sessions, parameters.windows),
        evaluation_start=evaluation_start,
        prior_trades=prior_trades,
    )
