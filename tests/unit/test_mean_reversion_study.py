# free signals: https://194-242-56-10.sslip.io/m/gh
from datetime import date, timedelta
from math import log1p

import pytest

from quant_platform.domain.market_data import Session
from quant_platform.mean_reversion import Parameters, Trade, conditional_estimate, estimate
from quant_platform.mean_reversion_study import compare_windows


def observations() -> tuple[Session, ...]:
    return tuple(
        Session(date(2024, 1, 1) + timedelta(days=i), price, price)
        for i, price in enumerate([100, 101, 90, 95, 110, 100] * 20)
    )


def test_comparisons_use_identical_dates_and_development_is_future_independent() -> None:
    sessions = observations()
    parameters = Parameters((2, 3, 5), 0.5, 3, 5, 0.05, 1)
    split = sessions[60].day
    studies = compare_windows(sessions, parameters, split)
    assert tuple(c.windows for c in studies) == ((2, 3, 5), (2,), (3,), (5,))
    for c in studies:
        assert c.development.dates == studies[0].development.dates
        assert c.holdout.dates == studies[0].holdout.dates
        assert c.development.benchmark == studies[0].development.benchmark
        assert c.holdout.benchmark == studies[0].holdout.benchmark
        assert c.development.end < split == c.holdout.start
        assert all(t.entry >= split for t in c.holdout.trades)
        if c.holdout.trades and c.development.trades:
            forecast = c.holdout.trades[0].forecast
            assert forecast is not None and forecast.samples == len(c.development.trades)
    changed = sessions[:60] + tuple(Session(s.day, 80, 80) for s in sessions[60:])
    assert [c.development for c in studies] == [
        c.development for c in compare_windows(changed, parameters, split)
    ]


def test_single_window_deduplicated_and_short_period_refused() -> None:
    sessions = observations()
    parameters = Parameters((3,))
    assert len(compare_windows(sessions, parameters, sessions[60].day)) == 1
    with pytest.raises(ValueError, match="20 sessions"):
        compare_windows(sessions, parameters, sessions[5].day)


def test_conditional_forecasts_and_capital_day_growth() -> None:
    t = date(2024, 1, 1)
    trades = [
        Trade(t, t + timedelta(days=5), 4, 5, 0.02, "mean", None, -2.5),
        Trade(t, t + timedelta(days=10), 8, 10, -0.01, "timeout", None, -2.2),
        Trade(t, t + timedelta(days=2), 2, 2, 0.10, "mean", None, -1.6),
    ]
    parameters = Parameters(min_samples=2)
    result = conditional_estimate(trades, parameters, -2.3)
    assert result is not None
    assert result.samples == 2 and result.median_days == 7.5
    assert result.probability_profit == 0.5
    assert result.log_excess_bps_per_day == pytest.approx(
        10_000 * ((log1p(0.02) + log1p(-0.01)) / 15 - log1p(0.05) / 365)
    )
    assert conditional_estimate(trades, parameters, -1.6) is None
    assert conditional_estimate(trades, parameters, 0) is None
    assert estimate(trades, parameters) is not None
