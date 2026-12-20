"""Chronological baseline replay over the fixed-vintage gross return protocol."""

import hashlib
import json
from datetime import datetime, timedelta
from importlib.metadata import version
from math import fsum, isfinite
from random import Random

from quant_platform.domain.instruments import Listing
from quant_platform.domain.market_data import utc_timestamp
from quant_platform.return_economics import RoundTripCosts, holdout_economics
from quant_platform.return_labels import (
    LABEL_FREEZE_DELAY,
    METHOD,
    ReturnSeries,
    forward_return_label,
    forward_return_sessions,
    trailing_return_spread,
)

MAX_DECISIONS = 128
REPLAY_METHOD = "fixed_holdout_return_baselines_v1"
MOMENTUM_METHOD = "trailing_21_session_return_spread_v1"
MODEL_METHOD = "fixed_holdout_momentum_ridge_v1"
MODEL_MIN_TRAINING = 3
MODEL_PENALTY = 0.01
DATASET_METHOD = "fixed_holdout_return_dataset_v1"
UNCERTAINTY_METHOD = "paired_circular_block_mae_gain_v1"
BLOCK_LENGTH = 4
MIN_HOLDOUT_PAIRS = 24
BOOTSTRAP_SEED = 0
BOOTSTRAP_DRAWS = 2_000


def _chronological_decisions(decisions: list[datetime], boundary: datetime) -> list[datetime]:
    if not 2 <= len(decisions) <= MAX_DECISIONS:
        raise ValueError(f"Supply between 2 and {MAX_DECISIONS} decision cutoffs")
    ordered = sorted(map(utc_timestamp, decisions))
    if len(set(ordered)) != len(ordered) or not ordered[0] < boundary <= ordered[-1]:
        raise ValueError("Require unique decisions and both chronological partitions")
    return ordered


def plan_return_baselines(
    asset: Listing,
    benchmark: Listing,
    *,
    dataset: str,
    decisions: list[datetime],
    holdout_start: datetime,
    horizon: int,
    include_momentum: bool = False,
    fit_momentum: bool = False,
    include_uncertainty: bool = False,
    round_trip_costs: RoundTripCosts | None = None,
) -> tuple[dict[str, object], str]:
    """Describe and fingerprint a replay design before any outcomes are loaded."""
    if not dataset.strip() or len(dataset) > 120:
        raise ValueError("Require an explicit total-return dataset")
    if include_uncertainty and not fit_momentum:
        raise ValueError("Holdout uncertainty requires the momentum model")
    if round_trip_costs is not None and not fit_momentum:
        raise ValueError("Round-trip economics requires the momentum model")
    boundary = utc_timestamp(holdout_start)
    windows: list[dict[str, object]] = []
    previous_holdout_exit: datetime | None = None
    for decision in _chronological_decisions(decisions, boundary):
        sessions = forward_return_sessions(asset, benchmark, decision_at=decision, horizon=horizon)
        entry, exit_ = sessions[0][1], sessions[-1][1]
        freeze = exit_ + LABEL_FREEZE_DELAY
        in_holdout = decision >= boundary
        if in_holdout:
            if previous_holdout_exit is not None and entry <= previous_holdout_exit:
                raise ValueError("Holdout return windows must not overlap or share a close")
            previous_holdout_exit = exit_
        windows.append(
            {
                "decision_at": decision.isoformat(),
                "partition": "holdout" if in_holdout else "training",
                "session_closes": [close.isoformat() for _, close in sessions],
                "label_freeze": freeze.isoformat(),
                "eligible_for_training": not in_holdout and freeze < boundary,
            }
        )
    plan: dict[str, object] = {
        "method": "return_baseline_design_v1",
        "replay_method": REPLAY_METHOD,
        "label_method": METHOD,
        "calendar_version": version("exchange-calendars"),
        "dataset": dataset,
        "asset_listing_id": str(asset.listing_id),
        "asset_instrument_id": str(asset.instrument_id),
        "asset_venue": asset.venue_mic,
        "benchmark_listing_id": str(benchmark.listing_id),
        "benchmark_instrument_id": str(benchmark.instrument_id),
        "benchmark_venue": benchmark.venue_mic,
        "currency": asset.currency.code,
        "horizon_sessions": horizon,
        "holdout_start": boundary.isoformat(),
        "momentum_method": MOMENTUM_METHOD if include_momentum else None,
        "windows": windows,
    }
    if fit_momentum:
        plan["momentum_model"] = _model_design()
    if include_uncertainty:
        plan["holdout_uncertainty"] = _uncertainty_design()
    if round_trip_costs is not None:
        plan["holdout_economics"] = round_trip_costs.design()
    content = json.dumps(plan, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return plan, hashlib.sha256(content.encode()).hexdigest()


def _mae(pairs: list[tuple[float, float]]) -> float:
    count = len(pairs)
    result = fsum(abs(actual / count - predicted / count) for actual, predicted in pairs)
    if not isfinite(result):
        raise ValueError("Nonfinite baseline error")
    return result


def _model_design() -> dict[str, object]:
    return {
        "method": MODEL_METHOD,
        "feature_method": MOMENTUM_METHOD,
        "min_training_pairs": MODEL_MIN_TRAINING,
        "slope_penalty": MODEL_PENALTY,
    }


def _uncertainty_design() -> dict[str, object]:
    return {
        "method": UNCERTAINTY_METHOD,
        "estimand": "matched_mean_absolute_error_minus_model_absolute_error",
        "block_length_rows": BLOCK_LENGTH,
        "min_complete_holdout_rows": MIN_HOLDOUT_PAIRS,
        "draws": BOOTSTRAP_DRAWS,
        "seed": BOOTSTRAP_SEED,
        "nominal_interval": 0.95,
    }


def _holdout_uncertainty(gains: list[float], planned: int, *, fitted: bool) -> dict[str, object]:
    count = len(gains)
    if not all(map(isfinite, gains)):
        raise ValueError("Nonfinite paired holdout loss difference")
    report: dict[str, object] = {
        **_uncertainty_design(),
        "planned_holdout_rows": planned,
        "scored_pairs": count,
        "mean_mae_gain": fsum(gain / count for gain in gains) if gains else None,
        "lower": None,
        "upper": None,
    }
    if not fitted:
        report["status"] = "insufficient_training"
    elif count != planned:
        report["status"] = "incomplete_holdout"
    elif count < MIN_HOLDOUT_PAIRS:
        report["status"] = "insufficient_holdout"
    else:
        lower, upper = paired_block_interval(gains)
        report.update(status="estimated", lower=lower, upper=upper)
    return report


def paired_block_interval(gains: list[float]) -> tuple[float, float]:
    """Resample chronologically ordered gains, one value per evaluation unit."""
    count = len(gains)
    if count < MIN_HOLDOUT_PAIRS or not all(map(isfinite, gains)):
        raise ValueError("Require sufficient finite paired gains")
    rng = Random(BOOTSTRAP_SEED)
    estimates: list[float] = []
    for _ in range(BOOTSTRAP_DRAWS):
        sampled: list[float] = []
        for offset in range(0, count, BLOCK_LENGTH):
            start = int(rng.random() * count)
            length = min(BLOCK_LENGTH, count - offset)
            sampled.extend(gains[(start + step) % count] / count for step in range(length))
        estimates.append(fsum(sampled))
    estimates.sort()
    # Nearest ranks at 1/40 and 39/40 of the fixed 2,000 draws.
    tail = BOOTSTRAP_DRAWS // 40
    return estimates[tail - 1], estimates[-tail - 1]


def _momentum_model(
    training: list[tuple[float, float]],
    holdout: list[tuple[dict[str, object], float, float | None]],
    *,
    uncertainty_rows: int | None,
) -> dict[str, object]:
    result: dict[str, object] = {
        **_model_design(),
        "training_pairs": len(training),
        "holdout_feature_available": len(holdout),
        "holdout_jointly_available": sum(actual is not None for _, _, actual in holdout),
        "paired_samples": 0,
        "status": "insufficient_training",
        "slope": None,
        "training_feature_mean": None,
        "training_target_mean": None,
        "zero_mae": None,
        "matched_mean_mae": None,
        "momentum_mae": None,
        "model_mae": None,
    }
    count = len(training)
    if count < MODEL_MIN_TRAINING:
        if uncertainty_rows is not None:
            result["holdout_uncertainty"] = _holdout_uncertainty([], uncertainty_rows, fitted=False)
        return result
    x_mean = fsum(x / count for x, _ in training)
    y_mean = fsum(y / count for _, y in training)
    variance = fsum((x - x_mean) * ((x - x_mean) / count) for x, _ in training)
    covariance = fsum((x - x_mean) * ((y - y_mean) / count) for x, y in training)
    if not all(map(isfinite, (variance, covariance))):
        raise ValueError("Nonfinite momentum model moments")
    slope = covariance / (variance + MODEL_PENALTY)
    if not isfinite(slope):
        raise ValueError("Nonfinite momentum slope")

    scored: list[tuple[float, float, float]] = []
    for row, momentum, actual in holdout:
        prediction = y_mean + slope * (momentum - x_mean)
        if not isfinite(prediction):
            raise ValueError("Nonfinite momentum prediction")
        row["momentum_model_prediction"] = prediction
        if actual is not None:
            scored.append((actual, momentum, prediction))
    result.update(
        status="fitted",
        slope=slope,
        training_feature_mean=x_mean,
        training_target_mean=y_mean,
        paired_samples=len(scored),
    )
    if scored:
        result.update(
            zero_mae=_mae([(actual, 0.0) for actual, _, _ in scored]),
            matched_mean_mae=_mae([(actual, y_mean) for actual, _, _ in scored]),
            momentum_mae=_mae([(actual, momentum) for actual, momentum, _ in scored]),
            model_mae=_mae([(actual, prediction) for actual, _, prediction in scored]),
        )
    if uncertainty_rows is not None:
        gains = [
            abs(actual - y_mean) - abs(actual - prediction) for actual, _, prediction in scored
        ]
        result["holdout_uncertainty"] = _holdout_uncertainty(gains, uncertainty_rows, fitted=True)
    return result


def replay_return_baselines(
    asset: Listing,
    benchmark: Listing,
    asset_series: ReturnSeries,
    benchmark_series: ReturnSeries,
    *,
    decisions: list[datetime],
    holdout_start: datetime,
    horizon: int,
    as_of: datetime,
    include_momentum: bool = False,
    fit_momentum: bool = False,
    include_uncertainty: bool = False,
    round_trip_costs: RoundTripCosts | None = None,
    coverage_only: bool = False,
    dataset_only: bool = False,
) -> dict[str, object]:
    """Inspect coverage, construct causal rows, or fit and score a fixed holdout."""
    if include_uncertainty and not fit_momentum:
        raise ValueError("Holdout uncertainty requires the momentum model")
    if round_trip_costs is not None and not fit_momentum:
        raise ValueError("Round-trip economics requires the momentum model")
    if dataset_only and (coverage_only or not (include_momentum or fit_momentum)):
        raise ValueError("Dataset construction requires a momentum design and unblinded labels")
    cutoff, boundary = map(utc_timestamp, (as_of, holdout_start))
    ordered = _chronological_decisions(decisions, boundary)
    if ordered[-1] > cutoff:
        raise ValueError("Require unique decisions and both chronological partitions")

    training_cutoff = boundary - timedelta(microseconds=1)
    training: list[float] = []
    holdout: list[float] = []
    momentum_pairs: list[tuple[float, float]] = []
    model_training: list[tuple[float, float]] = []
    model_holdout: list[tuple[dict[str, object], float, float | None]] = []
    economic_rows: list[dict[str, object]] = []
    momentum_available = 0
    rows: list[dict[str, object]] = []
    previous_holdout_exit: str | None = None
    for decision in ordered:
        in_holdout = decision >= boundary
        report = forward_return_label(
            asset,
            benchmark,
            asset_series,
            benchmark_series,
            decision_at=decision,
            horizon=horizon,
            as_of=cutoff if in_holdout else training_cutoff,
            coverage_only=coverage_only,
        )
        entry = str(report["entry_close"])
        exit_ = str(report["exit_close"])
        if in_holdout:
            if previous_holdout_exit is not None and entry <= previous_holdout_exit:
                raise ValueError("Holdout return windows must not overlap or share a close")
            previous_holdout_exit = exit_
        status = report["status"]
        spread = report["return_spread"]
        digest = report.get("content_sha256")
        if not in_holdout and status == "pending_freeze":
            status = "freeze_not_before_holdout"
        if isinstance(spread, float) and not dataset_only:
            (holdout if in_holdout else training).append(spread)
        row: dict[str, object] = {
            "partition": "holdout" if in_holdout else "training",
            "decision_at": report["decision_at"],
            "entry_close": entry,
            "exit_close": exit_,
            "label_freeze": report["label_freeze"],
            "status": status,
            "return_spread": spread,
            "label_sha256": digest,
        }
        if coverage_only or dataset_only:
            for key in (
                "asset_missing",
                "benchmark_missing",
                "asset_conflicts",
                "benchmark_conflicts",
                "asset_late_only",
                "benchmark_late_only",
            ):
                if key in report:
                    row[key] = report[key]
        inspect_feature = (
            (include_momentum or fit_momentum)
            if in_holdout
            else fit_momentum and isinstance(spread, float)
        )
        if (dataset_only or inspect_feature) and not coverage_only:
            momentum, details = trailing_return_spread(
                asset, benchmark, asset_series, benchmark_series, decision=decision
            )
            row["momentum"] = {**details, "return_spread": momentum} if dataset_only else details
        else:
            momentum = None
        if inspect_feature and not (coverage_only or dataset_only):
            if in_holdout and include_momentum and momentum is not None:
                momentum_available += 1
                if isinstance(spread, float):
                    momentum_pairs.append((spread, momentum))
            if fit_momentum and in_holdout:
                row["momentum_model_prediction"] = None
                if round_trip_costs is not None:
                    row.update(
                        asset_return=report["asset_return"],
                        benchmark_return=report["benchmark_return"],
                    )
                    economic_rows.append(row)
                if momentum is not None:
                    actual = spread if isinstance(spread, float) else None
                    model_holdout.append((row, momentum, actual))
            elif fit_momentum and momentum is not None and isinstance(spread, float):
                model_training.append((momentum, spread))
        rows.append(row)

    result: dict[str, object] = {
        "method": "forward_return_coverage_v1" if coverage_only else REPLAY_METHOD,
        "label_method": METHOD,
        "calendar_version": version("exchange-calendars"),
        "dataset": asset_series.dataset,
        "asset_coverage_reference": asset_series.coverage_reference,
        "benchmark_coverage_reference": benchmark_series.coverage_reference,
        "asset_listing_id": str(asset.listing_id),
        "benchmark_listing_id": str(benchmark.listing_id),
        "horizon_sessions": horizon,
        "as_of": cutoff.isoformat(),
        "holdout_start": boundary.isoformat(),
        "rows": rows,
    }
    if dataset_only:
        result.update(
            method=DATASET_METHOD,
            feature_method=MOMENTUM_METHOD,
            convention=asset_series.convention,
            currency=asset.currency.code,
            input_status="caller_supplied_not_independently_verified",
            registry_status="current_reference_not_historical_universe",
        )
        return result
    if coverage_only:
        return result

    historical_mean = fsum(value / len(training) for value in training) if training else None
    zero_mae = None
    historical_mean_mae = None
    if holdout and historical_mean is not None:
        zero_mae = _mae([(value, 0.0) for value in holdout])
        historical_mean_mae = _mae([(value, historical_mean) for value in holdout])
    result.update(
        training_resolved=len(training),
        holdout_resolved=len(holdout),
        paired_samples=len(holdout) if historical_mean is not None else 0,
        historical_mean=historical_mean,
        zero_mae=zero_mae,
        historical_mean_mae=historical_mean_mae,
    )
    if include_momentum:
        paired = len(momentum_pairs) if historical_mean is not None else 0
        result["momentum_comparison"] = {
            "method": MOMENTUM_METHOD,
            "holdout_feature_available": momentum_available,
            "holdout_jointly_available": len(momentum_pairs),
            "paired_samples": paired,
            "zero_mae": _mae([(actual, 0.0) for actual, _ in momentum_pairs]) if paired else None,
            "historical_mean_mae": (
                _mae([(actual, historical_mean) for actual, _ in momentum_pairs])
                if historical_mean is not None and momentum_pairs
                else None
            ),
            "momentum_mae": _mae(momentum_pairs) if paired else None,
        }
    if fit_momentum:
        uncertainty_rows = (
            sum(decision >= boundary for decision in ordered) if include_uncertainty else None
        )
        model = _momentum_model(model_training, model_holdout, uncertainty_rows=uncertainty_rows)
        result["momentum_model"] = model
        if round_trip_costs is not None:
            result["holdout_economics"] = holdout_economics(
                round_trip_costs, economic_rows, fitted=model["status"] == "fitted"
            )
    return result
