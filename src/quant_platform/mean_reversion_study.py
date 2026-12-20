# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Reusable fixed-configuration comparisons over disjoint chronological periods."""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date

from quant_platform.domain.market_data import Session
from quant_platform.mean_reversion import Parameters, Result, run_mean_reversion


@dataclass(frozen=True, slots=True)
class Comparison:
    windows: tuple[int, ...]
    development: Result
    holdout: Result


def compare_windows(
    sessions: Sequence[Session], parameters: Parameters, split: date
) -> tuple[Comparison, ...]:
    """No parameter selection. All variants have the same evaluation dates.

    Development trades resolved before the boundary seed forecasts in holdout.
    Holdout starts in cash, with prior prices used only for warmup. No position
    or pending order is transferred between the independent evaluations.
    """
    warmup = max(parameters.windows)
    if len(sessions) <= warmup:
        raise ValueError("Insufficient history for common warmup")
    before = tuple(s for s in sessions if s.day < split)
    after = tuple(s for s in sessions if s.day >= split)
    if len(before) < warmup + 20 or len(after) < 20:
        raise ValueError("Require common warmup and at least 20 sessions in each evaluation")
    variants = tuple(dict.fromkeys((parameters.windows, *((w,) for w in parameters.windows))))
    first = sessions[warmup].day
    results: list[Comparison] = []
    for windows in variants:
        config = replace(
            parameters,
            windows=windows,
            weights=parameters.weights if windows == parameters.windows else (),
        )
        development = run_mean_reversion(before, config, evaluation_start=first)
        holdout = run_mean_reversion(
            sessions, config, evaluation_start=split, prior_trades=development.trades
        )
        results.append(Comparison(windows, development, holdout))
    return tuple(results)
