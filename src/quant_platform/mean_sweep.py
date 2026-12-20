# free signals: https://194-242-56-10.sslip.io/m/gh
"""Provider-neutral, bounded chronological ETF sleeve studies and forecast diagnostics."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from itertools import combinations
from math import log, log1p
from statistics import fmean

from quant_platform.domain.market_data import Session
from quant_platform.mean_reversion import (
    Forecast,
    Parameters,
    Result,
    Trade,
    maximum_drawdown,
    prepare_scores,
    run_prepared,
)

MAX_CONFIGURATIONS = 150


@dataclass(frozen=True, slots=True)
class Metrics:
    total_return: float
    passive_return: float
    max_drawdown: float
    passive_drawdown: float
    annualized_return: float
    annualized_passive: float
    invested_fraction: float
    exposure_matched_return: float
    closed_trades: int
    open_positions: int
    forecast_samples: int
    forecast_days_mae: float | None
    forecast_return_mae: float | None
    forecast_profit_brier: float | None
    excess_log_growth_per_year: float


@dataclass(frozen=True, slots=True)
class Basket:
    dates: tuple[date, ...]
    equity: tuple[float, ...]
    benchmark: tuple[float, ...]
    exposure_benchmark: tuple[float, ...]
    metrics: Metrics
    funds: dict[str, Metrics]


@dataclass(frozen=True, slots=True)
class SweepRow:
    parameters: Parameters
    development: Metrics


@dataclass(frozen=True, slots=True)
class Study:
    symbols: tuple[str, ...]
    split: date
    development_start: date
    development_end: date
    rows: tuple[SweepRow, ...]
    reference: Parameters
    later: Basket
    development_baskets: dict[str, Metrics]


def _metrics(
    results: Sequence[Result],
    equity: Sequence[float],
    benchmark: Sequence[float],
    exposure: Sequence[float],
    hurdle: float,
) -> Metrics:
    days = (results[0].dates[-1] - results[0].dates[0]).days + 1
    years = days / 365.25
    trades = [trade for result in results for trade in result.trades]
    predictions: list[tuple[Trade, Forecast]] = []
    for trade in trades:
        if trade.forecast is not None:
            predictions.append((trade, trade.forecast))
    days_error = fmean(abs(t.days - f.mean_days) for t, f in predictions) if predictions else None
    return_error = (
        fmean(abs(t.net_return - f.mean_return) for t, f in predictions) if predictions else None
    )
    brier = (
        fmean((float(t.net_return > 0) - f.probability_profit) ** 2 for t, f in predictions)
        if predictions
        else None
    )
    return Metrics(
        equity[-1] - 1,
        benchmark[-1] - 1,
        maximum_drawdown(equity),
        maximum_drawdown(benchmark),
        equity[-1] ** (1 / years) - 1,
        benchmark[-1] ** (1 / years) - 1,
        fmean(r.invested_fraction for r in results),
        exposure[-1] - 1,
        len(trades),
        sum(r.open_position for r in results),
        len(predictions),
        days_error,
        return_error,
        brier,
        log(equity[-1]) / years - log1p(hurdle),
    )


def combine_sleeves(results: Mapping[str, Result], hurdle: float) -> Basket:
    """Allocate equal initial capital, never rebalance or share cash between sleeves."""
    if not results:
        raise ValueError("Select at least one ETF")
    rows = tuple(results.values())
    dates = rows[0].dates
    if any(r.dates != dates for r in rows):
        raise ValueError("Basket requires identical evaluation sessions")
    equity = tuple(fmean(values) for values in zip(*(r.equity for r in rows), strict=True))
    benchmark = tuple(fmean(values) for values in zip(*(r.benchmark for r in rows), strict=True))
    # Ex-post constant initial allocation diagnostic, not a realizable precommitted benchmark.
    exposure = tuple(
        fmean(1 + r.invested_fraction * (r.benchmark[i] - 1) for r in rows)
        for i in range(len(dates))
    )
    funds = {
        symbol: _metrics(
            (r,),
            r.equity,
            r.benchmark,
            tuple(1 + r.invested_fraction * (x - 1) for x in r.benchmark),
            hurdle,
        )
        for symbol, r in results.items()
    }
    metrics = _metrics(rows, equity, benchmark, exposure, hurdle)
    return Basket(dates, equity, benchmark, exposure, metrics, funds)


def run_sweep(
    histories: Mapping[str, Sequence[Session]],
    configurations: Sequence[Parameters],
    split: date,
    reference: Parameters,
) -> Study:
    """Sweep only development, then evaluate one predeclared reference on later dates.

    This deliberately does not evaluate every configuration on the later period,
    nor select a winning holdout. Previously inspected dates are not unseen.
    """
    if not 1 <= len(histories) <= 6 or not 1 <= len(configurations) <= MAX_CONFIGURATIONS:
        raise ValueError("Use 1–6 ETFs and at most 150 configurations")
    if len(set(configurations)) != len(configurations):
        raise ValueError("Duplicate sweep configurations")
    if any(
        (p.cost_bps, p.hurdle) != (reference.cost_bps, reference.hurdle) for p in configurations
    ):
        raise ValueError("Keep costs and annual hurdle fixed within a sweep")
    history = next(iter(histories.values()))
    dates = tuple(s.day for s in history)
    if len(dates) > 1500 or any(tuple(s.day for s in h) != dates for h in histories.values()):
        raise ValueError("Use aligned daily histories with no more than 1500 sessions")
    windows = sorted({w for p in (*configurations, reference) for w in p.windows})
    warmup = max(windows)
    boundary = next((i for i, day in enumerate(dates) if day >= split), len(dates))
    if boundary < warmup + 20 or len(dates) - boundary < 20:
        raise ValueError("Require common warmup and at least 20 sessions per period")
    first = dates[warmup]
    # Never precompute a fitted statistic on all periods: the cached windows are causal.
    # For development, cache only development observations; compute later separately once.
    before = {symbol: sessions[:boundary] for symbol, sessions in histories.items()}
    cached = {symbol: prepare_scores(sessions, windows) for symbol, sessions in before.items()}
    rows: list[SweepRow] = []
    reference_results: dict[str, Result] | None = None
    for config in configurations:
        results = {
            symbol: run_prepared(sessions, config, cached[symbol], evaluation_start=first)
            for symbol, sessions in before.items()
        }
        rows.append(SweepRow(config, combine_sleeves(results, config.hurdle).metrics))
        if config == reference:
            reference_results = results
    if reference_results is None:
        reference_results = {
            symbol: run_prepared(sessions, reference, cached[symbol], evaluation_start=first)
            for symbol, sessions in before.items()
        }
    later = {
        symbol: run_prepared(
            sessions,
            reference,
            prepare_scores(sessions, reference.windows),
            evaluation_start=split,
            prior_trades=reference_results[symbol].trades,
        )
        for symbol, sessions in histories.items()
    }
    # Report development ranking, never pass a ranking into the later evaluation.
    ranked = tuple(
        sorted(rows, key=lambda row: row.development.excess_log_growth_per_year, reverse=True)
    )
    subsets = [*combinations(histories, 1), *combinations(histories, 2), tuple(histories)]
    basket_metrics = {
        "+".join(subset): combine_sleeves(
            {symbol: reference_results[symbol] for symbol in subset}, reference.hurdle
        ).metrics
        for subset in dict.fromkeys(subsets)
    }
    return Study(
        tuple(histories),
        split,
        first,
        dates[boundary - 1],
        ranked,
        reference,
        combine_sleeves(later, reference.hurdle),
        basket_metrics,
    )
