# free signals: https://194-242-56-10.sslip.io/m/gh
"""Date-balanced chronological baselines for a pinned return cohort."""

from dataclasses import dataclass, field
from math import fsum, isfinite

from quant_platform.return_baselines import (
    BLOCK_LENGTH,
    BOOTSTRAP_DRAWS,
    BOOTSTRAP_SEED,
    MIN_HOLDOUT_PAIRS,
    paired_block_interval,
)

MIN_TRAINING_DATES = 3


def cohort_baseline_design() -> dict[str, object]:
    return {
        "method": "cohort_date_balanced_momentum_v1",
        "predictors": ["zero", "training_mean", "trailing_spread"],
        "weighting": "equal_utc_dates_then_equal_rows",
        "sample": "complete_utc_dates",
        "min_training_dates": MIN_TRAINING_DATES,
        "interval": {
            "method": "paired_circular_block_bootstrap",
            "estimand": "training_mean_mae_minus_trailing_spread_mae",
            "block_length_dates": BLOCK_LENGTH,
            "min_complete_holdout_dates": MIN_HOLDOUT_PAIRS,
            "draws": BOOTSTRAP_DRAWS,
            "seed": BOOTSTRAP_SEED,
            "nominal_interval": 0.95,
        },
    }


@dataclass
class CohortDate:
    planned_rows: int = 0
    pairs: list[tuple[float, float]] = field(default_factory=lambda: list[tuple[float, float]]())


def _complete(dates: list[CohortDate]) -> list[CohortDate]:
    return [date for date in dates if date.planned_rows and len(date.pairs) == date.planned_rows]


def date_mean(values: list[float]) -> float:
    result = fsum(value / len(values) for value in values)
    if not isfinite(result):
        raise ValueError("Nonfinite cohort statistic")
    return result


def compare_cohort_baselines(
    training: list[CohortDate], holdout: list[CohortDate]
) -> dict[str, object]:
    """Compare predictors on complete holdout dates in chronological order."""
    train, test = _complete(training), _complete(holdout)
    result: dict[str, object] = {
        "training_dates_planned": len(training),
        "training_dates_complete": len(train),
        "holdout_dates_planned": len(holdout),
        "holdout_dates_complete": len(test),
        "holdout_rows_planned": sum(day.planned_rows for day in holdout),
        "holdout_rows_jointly_available": sum(len(day.pairs) for day in holdout),
        "holdout_rows_scored": 0,
        "training_mean": None,
        "zero_mae": None,
        "training_mean_mae": None,
        "trailing_spread_mae": None,
        "interval_status": "insufficient_training",
        "mae_gain_interval": None,
    }
    if len(train) < MIN_TRAINING_DATES:
        return result

    target_mean = date_mean([date_mean([actual for _, actual in day.pairs]) for day in train])
    result.update(training_mean=target_mean, interval_status="incomplete_holdout")
    if not test:
        return result

    zero_errors: list[float] = []
    mean_errors: list[float] = []
    trailing_errors: list[float] = []
    for day in test:
        zero_errors.append(date_mean([abs(actual) for _, actual in day.pairs]))
        mean_errors.append(date_mean([abs(actual - target_mean) for _, actual in day.pairs]))
        trailing_errors.append(date_mean([abs(actual - feature) for feature, actual in day.pairs]))
    result.update(
        holdout_rows_scored=sum(len(day.pairs) for day in test),
        zero_mae=date_mean(zero_errors),
        training_mean_mae=date_mean(mean_errors),
        trailing_spread_mae=date_mean(trailing_errors),
    )
    if len(test) == len(holdout):
        result["interval_status"] = "insufficient_holdout"
        if len(test) >= MIN_HOLDOUT_PAIRS:
            gains = [a - b for a, b in zip(mean_errors, trailing_errors, strict=True)]
            result.update(
                interval_status="estimated", mae_gain_interval=paired_block_interval(gains)
            )
    return result
