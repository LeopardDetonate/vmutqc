"""Causal feature cache and bounded development-only sweep."""

from datetime import date, timedelta
from math import sin

import pytest

from quant_platform.domain.market_data import Session
from quant_platform.mean_reversion import (
    Parameters,
    composite_z,
    prepare_scores,
    run_mean_reversion,
    run_prepared,
)
from quant_platform.mean_sweep import run_sweep


def history(scale: float = 1, *, alter_later: bool = False) -> tuple[Session, ...]:
    rows: list[Session] = []
    for i in range(180):
        price = scale * (100 + 0.03 * i + 3 * sin(i / 3))
        if alter_later and i >= 100:
            price *= 1.2 + 0.1 * sin(i)
        rows.append(Session(date(2020, 1, 1) + timedelta(days=i), price, price))
    return tuple(rows)


def test_cached_indicators_match_direct_calculation() -> None:
    sessions = history()
    prices = [s.close / sessions[0].close for s in sessions]
    scores = prepare_scores(sessions, (5, 20))
    for i in range(20, len(prices)):
        assert scores[5][i] == pytest.approx(composite_z(prices[: i + 1], (5,)))
    params = Parameters((5, 20), weights=(1, 2))
    assert run_prepared(sessions, params, scores) == run_mean_reversion(sessions, params)
    assert composite_z(prices, (5, 20), (1, 3)) != composite_z(prices, (5, 20))


def test_sweep_never_ranks_by_later_data() -> None:
    baseline = history()
    split = baseline[100].day
    reference = Parameters((5, 20), entry_z=0.8, min_samples=2)
    grid = (
        reference,
        Parameters((5,), entry_z=1, min_samples=2),
        Parameters((5, 20), weights=(1, 3), min_samples=2),
    )
    first = run_sweep({"A": baseline, "B": history(2)}, grid, split, reference)
    second = run_sweep({"A": history(alter_later=True), "B": history(2)}, grid, split, reference)
    assert first.rows == second.rows
    assert first.development_baskets == second.development_baskets
    assert first.later.dates == second.later.dates
    assert first.later.equity != second.later.equity
    assert first.reference == second.reference == reference
    assert set(first.development_baskets) == {"A", "B", "A+B"}
    assert first.later.metrics.total_return == pytest.approx(
        sum(m.total_return for m in first.later.funds.values()) / 2
    )
    with pytest.raises(ValueError):
        run_sweep({"A": baseline, "B": baseline[1:]}, grid, split, reference)
