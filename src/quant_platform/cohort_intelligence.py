# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Reviewed demand inputs and matched chronological cohort ridge comparisons."""

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from math import isfinite
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from quant_platform.cohort_baselines import MIN_TRAINING_DATES, date_mean
from quant_platform.research_inputs import read_research_json
from quant_platform.return_baselines import (
    BLOCK_LENGTH,
    BOOTSTRAP_DRAWS,
    BOOTSTRAP_SEED,
    MIN_HOLDOUT_PAIRS,
    MODEL_PENALTY,
    paired_block_interval,
)
from quant_platform.return_economics import RoundTripCosts, compare_round_trips

MAX_FACTOR_ROWS = 512
MAX_FACTOR_BYTES = 512_000


class ReviewedDemand(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    decision_at: datetime
    instrument_id: UUID
    received_at: datetime
    assessment_id: UUID
    score: Annotated[int, Field(ge=-2, le=2)] | None
    evidence_ids: Annotated[tuple[UUID, ...], Field(max_length=20)]


class ReviewedDemandFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    method: Literal["reviewed_company_demand_v1"]
    rows: Annotated[tuple[ReviewedDemand, ...], Field(max_length=MAX_FACTOR_ROWS)]


def read_reviewed_demand(path: Path) -> tuple[ReviewedDemandFile, str]:
    raw, _ = read_research_json(path, max_bytes=MAX_FACTOR_BYTES, input_name="reviewed demand")
    return ReviewedDemandFile.model_validate_json(raw), hashlib.sha256(raw).hexdigest()


def intelligence_design(digest: str) -> dict[str, object]:
    return {
        "method": "cohort_reviewed_demand_ridge_v1",
        "factor": "demand_growth",
        "feature": "positive_score_indicator",
        "reviewed_demand_sha256": digest,
        "predictors": ["trailing_spread_ridge", "trailing_spread_and_reviewed_demand_ridge"],
        **_matched_ridge_design(),
    }


def financial_ridge_design() -> dict[str, object]:
    return {
        "method": "cohort_financial_ratio_ridge_v1",
        "feature": "ratio_divided_by_one_plus_absolute_ratio",
        "predictors": ["trailing_spread_ridge", "trailing_spread_and_financial_ratio_ridge"],
        **_matched_ridge_design(),
    }


def _matched_ridge_design() -> dict[str, object]:
    return {
        "weighting": "equal_utc_dates_then_equal_rows",
        "sample": "complete_matched_utc_dates",
        "slope_penalty": MODEL_PENALTY,
        "min_training_dates": MIN_TRAINING_DATES,
        "interval": _paired_interval_design("quantitative_mae_minus_augmented_mae"),
    }


def _paired_interval_design(estimand: str) -> dict[str, object]:
    return {
        "method": "paired_circular_block_bootstrap",
        "estimand": estimand,
        "block_length_dates": BLOCK_LENGTH,
        "min_complete_holdout_dates": MIN_HOLDOUT_PAIRS,
        "draws": BOOTSTRAP_DRAWS,
        "seed": BOOTSTRAP_SEED,
        "nominal_interval": 0.95,
    }


def matched_economics_interval_design() -> dict[str, object]:
    return _paired_interval_design("augmented_minus_quantitative_net_return")


def intelligence_economics_design(costs: RoundTripCosts) -> dict[str, object]:
    return _matched_economics_design(costs, "trailing_spread_and_reviewed_demand_ridge")


def financial_economics_design(costs: RoundTripCosts) -> dict[str, object]:
    return _matched_economics_design(costs, "trailing_spread_and_financial_ratio_ridge")


def _matched_economics_design(costs: RoundTripCosts, augmented: str) -> dict[str, object]:
    return {
        **costs.design(selection="asset_if_fitted_spread_positive_else_benchmark"),
        "predictors": ["trailing_spread_ridge", augmented],
        "weighting": "equal_utc_dates_then_equal_rows",
        "sample": "full_matched_holdout_required",
    }


@dataclass
class IntelligenceDate:
    planned_rows: int = 0
    rows: list[tuple[float, float, float]] = field(
        default_factory=lambda: list[tuple[float, float, float]]()
    )
    return_legs: list[tuple[float, float]] = field(
        default_factory=lambda: list[tuple[float, float]]()
    )

    @property
    def complete(self) -> bool:
        return bool(self.planned_rows) and len(self.rows) == self.planned_rows


def compare_intelligence(
    training: list[IntelligenceDate],
    holdout: list[IntelligenceDate],
    *,
    costs: RoundTripCosts | None = None,
    economics_interval: bool = False,
) -> dict[str, object]:
    return _compare_matched_ridge(
        training, holdout, feature="demand", costs=costs, economics_interval=economics_interval
    )


def compare_financial_ratio(
    training: list[IntelligenceDate],
    holdout: list[IntelligenceDate],
    *,
    costs: RoundTripCosts | None = None,
    economics_interval: bool = False,
) -> dict[str, object]:
    return _compare_matched_ridge(
        training,
        holdout,
        feature="financial_ratio",
        costs=costs,
        economics_interval=economics_interval,
    )


def matched_training_status(
    complete_dates: int, factors: Iterable[float]
) -> Literal["insufficient_training", "no_training_factor_variation", "ready"]:
    """Check the matched ridge training sample without fitting to outcomes."""
    if complete_dates < MIN_TRAINING_DATES:
        return "insufficient_training"
    if len(set(factors)) < 2:
        return "no_training_factor_variation"
    return "ready"


def _compare_matched_ridge(
    training: list[IntelligenceDate],
    holdout: list[IntelligenceDate],
    *,
    feature: Literal["demand", "financial_ratio"],
    costs: RoundTripCosts | None,
    economics_interval: bool,
) -> dict[str, object]:
    if economics_interval and costs is None:
        raise ValueError("Matched economics interval requires round-trip costs")
    train = [day.rows for day in training if day.complete]
    test = [day.rows for day in holdout if day.complete]
    result: dict[str, object] = {
        "training_dates_planned": len(training),
        "training_dates_complete": len(train),
        "holdout_dates_planned": len(holdout),
        "holdout_dates_complete": len(test),
        "holdout_rows_planned": sum(day.planned_rows for day in holdout),
        "holdout_rows_jointly_available": sum(len(day.rows) for day in holdout),
        "holdout_rows_scored": 0,
        "fit": None,
        "quantitative_mae": None,
        "augmented_mae": None,
        "mae_gain": None,
        "interval_status": "insufficient_training",
        "mae_gain_interval": None,
    }
    economics: dict[str, object] = {
        "status": "insufficient_training",
        "mean_incremental_net_return": None,
        "quantitative": None,
        "augmented": None,
    }
    if economics_interval:
        economics["incremental_net_return_interval"] = None
    if costs is not None:
        result["round_trip_comparison"] = economics
    training_status = matched_training_status(len(train), (z for rows in train for _, z, _ in rows))
    if training_status != "ready":
        result["interval_status"] = training_status
        economics["status"] = training_status
        return result

    x_mean = date_mean([date_mean([x for x, _, _ in rows]) for rows in train])
    z_mean = date_mean([date_mean([z for _, z, _ in rows]) for rows in train])
    y_mean = date_mean([date_mean([y for _, _, y in rows]) for rows in train])

    centered = [[(x - x_mean, z - z_mean, y - y_mean) for x, z, y in rows] for rows in train]
    xx = date_mean([date_mean([x * x for x, _, _ in rows]) for rows in centered])
    xz = date_mean([date_mean([x * z for x, z, _ in rows]) for rows in centered])
    xy = date_mean([date_mean([x * y for x, _, y in rows]) for rows in centered])
    zy = date_mean([date_mean([z * y for _, z, y in rows]) for rows in centered])
    a = xx + MODEL_PENALTY
    quantitative = xy / a
    # Eliminate the momentum coefficient from the second ridge normal equation.
    zz = (
        z_mean * (1 - z_mean)
        if feature == "demand"
        else date_mean([date_mean([z * z for _, z, _ in rows]) for rows in centered])
    )
    remaining_variance = zz + MODEL_PENALTY - xz * (xz / a)
    if remaining_variance <= 0:
        raise ValueError("Invalid intelligence model variance")
    factor_slope = (zy - xz * quantitative) / remaining_variance
    augmented = quantitative - (xz / a) * factor_slope
    if not all(map(isfinite, (quantitative, factor_slope, augmented))):
        raise ValueError("Nonfinite intelligence model fit")

    result.update(
        fit={
            "training_means": {"trailing_spread": x_mean, feature: z_mean, "target": y_mean},
            "quantitative_trailing_slope": quantitative,
            "augmented_trailing_slope": augmented,
            f"augmented_{feature}_slope": factor_slope,
        },
        interval_status="incomplete_holdout",
    )
    economics["status"] = "incomplete_holdout"
    if not test:
        return result

    quantitative_errors: list[float] = []
    augmented_errors: list[float] = []
    for rows in test:
        quantitative_errors.append(
            date_mean([abs(y - y_mean - quantitative * (x - x_mean)) for x, _, y in rows])
        )
        augmented_errors.append(
            date_mean(
                [
                    abs(y - y_mean - augmented * (x - x_mean) - factor_slope * (z - z_mean))
                    for x, z, y in rows
                ]
            )
        )
    gains = [a - b for a, b in zip(quantitative_errors, augmented_errors, strict=True)]
    result.update(
        holdout_rows_scored=sum(len(rows) for rows in test),
        quantitative_mae=date_mean(quantitative_errors),
        augmented_mae=date_mean(augmented_errors),
        mae_gain=date_mean(gains),
    )
    if len(test) == len(holdout):
        result["interval_status"] = "insufficient_holdout"
        if len(test) >= MIN_HOLDOUT_PAIRS:
            result.update(
                interval_status="estimated", mae_gain_interval=paired_block_interval(gains)
            )
    if (
        costs is not None
        and len(test) == len(holdout)
        and all(len(day.return_legs) == day.planned_rows for day in holdout)
    ):
        quantitative_trips: list[dict[str, float]] = []
        augmented_trips: list[dict[str, float]] = []
        for day in holdout:
            quantitative_predictions = [
                y_mean + quantitative * (x - x_mean) for x, _, _ in day.rows
            ]
            augmented_predictions = [
                y_mean + augmented * (x - x_mean) + factor_slope * (z - z_mean)
                for x, z, _ in day.rows
            ]
            quantitative_trips.append(_date_round_trips(costs, day, quantitative_predictions))
            augmented_trips.append(_date_round_trips(costs, day, augmented_predictions))
        net_gains = [
            aug["strategy_net_return"] - quant["strategy_net_return"]
            for quant, aug in zip(quantitative_trips, augmented_trips, strict=True)
        ]
        economics.update(
            status="scored",
            quantitative=_average_trips(quantitative_trips),
            augmented=_average_trips(augmented_trips),
            mean_incremental_net_return=date_mean(net_gains),
        )
        if economics_interval and len(net_gains) >= MIN_HOLDOUT_PAIRS:
            economics["incremental_net_return_interval"] = paired_block_interval(net_gains)
    return result


def _date_round_trips(
    costs: RoundTripCosts, day: IntelligenceDate, predictions: list[float]
) -> dict[str, float]:
    if not all(map(isfinite, predictions)):
        raise ValueError("Nonfinite intelligence model prediction")
    return _average_trips(
        [
            compare_round_trips(
                costs,
                select_asset=prediction > 0,
                asset_return=asset,
                benchmark_return=benchmark,
            )
            for prediction, (asset, benchmark) in zip(predictions, day.return_legs, strict=True)
        ]
    )


def _average_trips(trips: list[dict[str, float]]) -> dict[str, float]:
    return {key: date_mean([trip[key] for trip in trips]) for key in trips[0]}
