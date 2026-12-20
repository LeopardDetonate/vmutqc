# free signals: https://194-242-56-10.sslip.io/m/gh
from datetime import date, timedelta

import pytest

from quant_platform.domain.market_data import Session
from quant_platform.mean_reversion import Parameters, composite_z, run_mean_reversion


def sessions(prices: list[float]) -> list[Session]:
    return [Session(date(2025, 1, 1) + timedelta(days=i), p, p) for i, p in enumerate(prices)]


def test_next_open_and_forecast_no_lookahead() -> None:
    data = sessions([100, 101, 90, 95, 110, 100, 90, 94, 110, 100, 90, 95, 110, 100])
    config = Parameters((2, 3), 0.5, 3, 0, 0.05, 1)
    result = run_mean_reversion(data, config)
    assert len(result.trades) >= 2
    first, second = result.trades[:2]
    assert first.entry == data[3].day  # Signal at index 2, cannot fill at signal close.
    assert first.forecast is None
    assert second.forecast is not None and second.forecast.samples == 1
    assert second.forecast.mean_return == first.net_return
    assert second.forecast.discounted_return < first.net_return
    prefix = run_mean_reversion(data[:8], config)
    assert prefix.equity == result.equity[: len(prefix.equity)]
    assert prefix.trades == result.trades[: len(prefix.trades)]


def test_time_stop_and_no_future_exit() -> None:
    data = sessions([120, 110, 100, 90, 80, 70, 60, 50])
    config = Parameters((2, 3), 0.5, 2, 0, 0, 1)
    result = run_mean_reversion(data, config)
    assert result.trades[0].reason == "timeout"
    assert result.trades[0].sessions == 2
    assert result.trades[0].net_return < 0
    assert result.forecast is not None and result.forecast.probability_profit == 0
    assert run_mean_reversion(data[:5], config).open_position
    assert not run_mean_reversion(data[:5], config).trades


def test_distribution_on_exit_date_belongs_to_previous_holder() -> None:
    data = sessions([100, 101, 90, 95, 110, 110])
    data[4] = Session(data[4].day, 110, 110, 5)
    result = run_mean_reversion(data, Parameters((2, 3), 0.5, 3, 0, 0, 1))
    assert result.trades[0].exit == data[4].day
    assert result.trades[0].net_return == pytest.approx(115 / 95 - 1)
    assert result.strategy_return == pytest.approx(115 / 95 - 1)
    assert result.benchmark_return == pytest.approx(115 / 95 - 1)


def test_costs_benchmark_and_warmup() -> None:
    data = sessions([100] * 8)
    result = run_mean_reversion(data, Parameters((2, 3), 1, 2, 100, 0))
    assert result.strategy_return == 0
    assert result.benchmark_return == pytest.approx(1 / 1.01 - 1)
    assert result.forecast is None
    assert result.start == data[3].day
    assert composite_z([1, 2], (2, 3)) is None
    assert composite_z([1, 1, 1], (2, 3)) is None


def test_invalid_inputs() -> None:
    with pytest.raises(ValueError):
        Parameters((20, 5))
    with pytest.raises(ValueError):
        Session(date.today(), float("nan"), 1)
    with pytest.raises(ValueError):
        run_mean_reversion(sessions([1, 2]), Parameters())
