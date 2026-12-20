# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
import pytest

from quant_platform.cohort_intelligence import (
    IntelligenceDate,
    compare_financial_ratio,
    compare_intelligence,
)
from quant_platform.return_baselines import MIN_HOLDOUT_PAIRS, MODEL_PENALTY, paired_block_interval
from quant_platform.return_economics import RoundTripCosts


def test_intelligence_ridge_is_nested_date_balanced_and_paired() -> None:
    # Demand varies but momentum is constant. The first training date has three
    # times the rows of the others, without receiving any extra weight.
    low = (0.1, 0.0, -0.2)
    high = (0.1, 1.0, 0.2)
    training = [IntelligenceDate(3, [low] * 3), IntelligenceDate(1, [high])] * 2
    training.append(IntelligenceDate(2, [(0.1, 1.0, 500.0)]))
    complete = IntelligenceDate(2, [low, high])
    result = compare_intelligence(training, [complete] * MIN_HOLDOUT_PAIRS)
    slope = 0.1 / (0.25 + MODEL_PENALTY)
    assert result["training_dates_complete"] == 4
    assert result["fit"]["training_means"] == pytest.approx(
        {"trailing_spread": 0.1, "demand": 0.5, "target": 0.0}
    )
    assert result["fit"]["augmented_demand_slope"] == pytest.approx(slope)
    assert result["quantitative_mae"] == pytest.approx(0.2)
    assert result["augmented_mae"] == pytest.approx(0.2 - slope / 2)
    assert result["mae_gain_interval"] == pytest.approx((slope / 2, slope / 2))

    incomplete = IntelligenceDate(2, [high])
    partial = compare_intelligence(training, [complete] * MIN_HOLDOUT_PAIRS + [incomplete])
    assert partial["holdout_rows_jointly_available"] == MIN_HOLDOUT_PAIRS * 2 + 1
    assert partial["holdout_rows_scored"] == MIN_HOLDOUT_PAIRS * 2
    assert partial["mae_gain"] == pytest.approx(result["mae_gain"])
    assert partial["interval_status"] == "incomplete_holdout"
    assert partial["mae_gain_interval"] is None


def test_intelligence_ridge_checks_both_coefficients_with_collinear_inputs() -> None:
    day = IntelligenceDate(2, [(0.0, 0.0, -0.2), (1.0, 1.0, 0.2)])
    result = compare_intelligence([day] * 3, [day])
    assert result["fit"]["quantitative_trailing_slope"] == pytest.approx(
        0.1 / (0.25 + MODEL_PENALTY)
    )
    for feature in ("trailing", "demand"):
        assert result["fit"][f"augmented_{feature}_slope"] == pytest.approx(
            0.1 / (0.5 + MODEL_PENALTY)
        )


def test_intelligence_comparison_abstains_without_training_factor_variation() -> None:
    low = IntelligenceDate(1, [(0.1, 0.0, -0.2)])
    high = IntelligenceDate(1, [(0.1, 1.0, 0.2)])
    result = compare_intelligence([low] * 3, [high])
    assert result["interval_status"] == "no_training_factor_variation"
    assert result["holdout_rows_scored"] == 0
    assert result["quantitative_mae"] is None


def test_matched_economics_costs_both_legs_and_weights_dates_equally() -> None:
    low = (0.0, 0.0, -0.2)
    high = (0.0, 1.0, 0.2)
    training = [IntelligenceDate(2, [low, high])] * 3
    holdout = [
        IntelligenceDate(1, [high], [(0.3, 0.1)]),
        IntelligenceDate(3, [low] * 3, [(-0.1, 0.1)] * 3),
    ]
    costs = RoundTripCosts(100, 50)
    economics = compare_intelligence(training, holdout, costs=costs)["round_trip_comparison"]
    # The quantitative forecast ties zero. Only the augmented first date selects the asset.
    asset_net = 1.3 / 1.01 * 0.99 - 1
    benchmark_net = 1.1 / 1.005 * 0.995 - 1
    assert economics["status"] == "scored"
    assert economics["quantitative"]["strategy_net_return"] == pytest.approx(benchmark_net)
    incremental = (asset_net - benchmark_net) / 2
    assert economics["mean_incremental_net_return"] == pytest.approx(incremental)
    assert economics["augmented"]["strategy_turnover"] == pytest.approx(
        (2.3 / 1.01 + 2.1 / 1.005) / 2
    )

    missing_leg = IntelligenceDate(1, [high])
    partial = compare_intelligence(training, [missing_leg], costs=costs)["round_trip_comparison"]
    assert partial == {
        "status": "incomplete_holdout",
        "mean_incremental_net_return": None,
        "quantitative": None,
        "augmented": None,
    }


def test_financial_ridge_uses_signed_continuous_variance_and_matched_dates() -> None:
    low = (0.0, -0.5, -0.2)
    zero = (0.0, 0.0, 0.0)
    high = (0.0, 0.5, 0.2)
    training = [
        IntelligenceDate(3, [low] * 3),
        IntelligenceDate(1, [zero]),
        IntelligenceDate(1, [high]),
    ]
    training.append(IntelligenceDate(2, [(0.0, 0.9, 10.0)]))
    holdout = [IntelligenceDate(3, [low, zero, high]), IntelligenceDate(2, [high])]
    result = compare_financial_ratio(training, holdout)
    slope = (0.2 / 3) / (0.5 / 3 + MODEL_PENALTY)
    assert result["training_dates_complete"] == 3
    assert result["holdout_rows_scored"] == 3
    assert result["fit"]["augmented_financial_ratio_slope"] == pytest.approx(slope)
    assert result["mae_gain"] == pytest.approx(slope / 3)
    assert result["interval_status"] == "incomplete_holdout"
    assert result["mae_gain_interval"] is None


def test_financial_economics_compares_the_same_holdout_legs_after_costs() -> None:
    low = (0.0, -0.5, -0.2)
    high = (0.0, 0.5, 0.2)
    training = [IntelligenceDate(2, [low, high])] * 3
    holdout = [IntelligenceDate(1, [high], [(0.3, 0.1)])]
    costs = RoundTripCosts(100, 50)
    economics = compare_financial_ratio(training, holdout, costs=costs)["round_trip_comparison"]
    asset_net = 1.3 / 1.01 * 0.99 - 1
    benchmark_net = 1.1 / 1.005 * 0.995 - 1
    assert economics["status"] == "scored"
    assert economics["quantitative"]["strategy_net_return"] == pytest.approx(benchmark_net)
    assert economics["augmented"]["strategy_net_return"] == pytest.approx(asset_net)
    assert economics["mean_incremental_net_return"] == pytest.approx(asset_net - benchmark_net)


@pytest.mark.parametrize("compare", [compare_intelligence, compare_financial_ratio])
def test_economic_interval_uses_chronological_date_balanced_net_gains(compare) -> None:
    low = (0.0, 0.0, -0.2)
    high = (0.0, 1.0, 0.2)
    training = [IntelligenceDate(2, [low, high])] * 3
    winning = IntelligenceDate(1, [high], [(0.3, 0.1)])
    tied = IntelligenceDate(3, [low] * 3, [(-0.1, 0.1)] * 3)
    holdout = [winning] * (MIN_HOLDOUT_PAIRS // 2)
    holdout += [tied] * (MIN_HOLDOUT_PAIRS - len(holdout))
    costs = RoundTripCosts(100, 50)

    def economics(days):
        result = compare(training, days, costs=costs, economics_interval=True)
        return result["round_trip_comparison"]

    net_gain = 1.3 / 1.01 * 0.99 - 1.1 / 1.005 * 0.995
    expected_gains = [net_gain if day is winning else 0.0 for day in holdout]
    scored = economics(holdout)
    assert scored["mean_incremental_net_return"] == pytest.approx(
        sum(expected_gains) / len(expected_gains)
    )
    assert scored["incremental_net_return_interval"] == pytest.approx(
        paired_block_interval(expected_gains)
    )
    short = economics(holdout[:-1])
    assert short["status"] == "scored"
    assert short["incremental_net_return_interval"] is None

    # All forecast inputs are present. A missing gross leg still blocks the interval.
    missing_leg = IntelligenceDate(1, [high])
    partial = economics([missing_leg, *holdout])
    assert partial["status"] == "incomplete_holdout"
    assert partial["mean_incremental_net_return"] is None
    assert partial["incremental_net_return_interval"] is None
