# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
import pytest

from quant_platform.cohort_baselines import CohortDate, compare_cohort_baselines
from quant_platform.return_baselines import MIN_HOLDOUT_PAIRS


def test_dates_have_equal_weight_and_partial_dates_do_not_score() -> None:
    training = [
        CohortDate(1, [(0.0, 0.0)]),
        CohortDate(2, [(0.0, 0.0), (0.0, 0.0)]),
        CohortDate(1, [(0.0, 0.3)]),
    ]
    holdout = [
        CohortDate(1, [(0.2, 0.2)]),
        CohortDate(2, [(0.0, 0.0), (0.0, 0.0)]),
        CohortDate(2, [(0.5, 0.5)]),
    ]
    result = compare_cohort_baselines(training, holdout)
    assert result["training_mean"] == pytest.approx(0.1)
    assert result["zero_mae"] == pytest.approx(0.1)
    assert result["training_mean_mae"] == pytest.approx(0.1)
    assert result["trailing_spread_mae"] == 0
    assert result["holdout_rows_jointly_available"] == 4
    assert result["holdout_rows_scored"] == 3
    assert result["interval_status"] == "incomplete_holdout"
    assert result["mae_gain_interval"] is None


def test_interval_threshold_counts_dates_and_resamples_date_losses() -> None:
    training = [CohortDate(1, [(0.0, 0.0)]) for _ in range(3)]
    holdout = [CohortDate(2, [(0.1, 0.1), (0.3, 0.3)]) for _ in range(MIN_HOLDOUT_PAIRS)]
    short = compare_cohort_baselines(training, holdout[:-1])
    assert short["interval_status"] == "insufficient_holdout"
    assert short["mae_gain_interval"] is None
    result = compare_cohort_baselines(training, holdout)
    assert result["interval_status"] == "estimated"
    assert result["mae_gain_interval"] == pytest.approx((0.2, 0.2))
    unfitted = compare_cohort_baselines(training[:-1], holdout)
    assert unfitted["holdout_rows_scored"] == 0
    assert unfitted["interval_status"] == "insufficient_training"
