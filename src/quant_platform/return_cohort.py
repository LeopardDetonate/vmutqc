# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Pinned multi-listing datasets from explicit, decision-known cohort membership."""

import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from importlib.metadata import version
from math import fsum
from pathlib import Path
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from quant_platform.cohort_baselines import (
    CohortDate,
    cohort_baseline_design,
    compare_cohort_baselines,
)
from quant_platform.cohort_financials import JOIN_METHOD, FinancialCapture, FinancialRatioSelection
from quant_platform.cohort_intelligence import (
    IntelligenceDate,
    ReviewedDemand,
    ReviewedDemandFile,
    compare_financial_ratio,
    compare_intelligence,
    financial_economics_design,
    financial_ridge_design,
    intelligence_design,
    intelligence_economics_design,
    matched_economics_interval_design,
    matched_training_status,
)
from quant_platform.cohort_macro import CohortMacro
from quant_platform.data.alfred import VintageCheck, VintageSelection
from quant_platform.domain.instruments import InstrumentId, Listing, ListingId
from quant_platform.domain.market_data import utc_timestamp
from quant_platform.domain.money import Currency
from quant_platform.return_baselines import MAX_DECISIONS, MOMENTUM_METHOD
from quant_platform.return_economics import RoundTripCosts, compare_round_trips
from quant_platform.return_labels import (
    LABEL_FREEZE_DELAY,
    METHOD,
    ReturnSeries,
    forward_return_label,
    forward_return_sessions,
    trailing_return_spread,
)

MAX_LISTINGS = 20
MAX_ROWS = 512
COHORT_METHOD = "decision_known_return_cohort_v1"


class CohortListing(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    listing_id: UUID
    instrument_id: UUID
    symbol: Annotated[str, Field(min_length=1, max_length=32)]
    venue_mic: Annotated[str, Field(min_length=4, max_length=4)]
    currency: Annotated[str, Field(min_length=3, max_length=3)]

    def listing(self) -> Listing:
        return Listing(
            ListingId(self.listing_id),
            InstrumentId(self.instrument_id),
            self.symbol,
            self.venue_mic,
            Currency(self.currency),
        )


class CohortSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    decision_at: datetime
    received_at: datetime
    evidence: Annotated[str, Field(min_length=1, max_length=250)]
    members: Annotated[tuple[UUID, ...], Field(min_length=1, max_length=MAX_LISTINGS)]


class CohortDesign(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    dataset: Annotated[str, Field(min_length=1, max_length=120)]
    benchmark: CohortListing
    assets: Annotated[tuple[CohortListing, ...], Field(min_length=1, max_length=MAX_LISTINGS)]
    holdout_start: datetime
    horizon: int
    snapshots: Annotated[tuple[CohortSnapshot, ...], Field(min_length=2, max_length=MAX_DECISIONS)]
    macro: CohortMacro | None = None


def _digest(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def plan_cohort(
    design: CohortDesign,
    *,
    compare_baselines: bool = False,
    round_trip_costs: RoundTripCosts | None = None,
    reviewed_demand: tuple[ReviewedDemandFile, str] | None = None,
    compare_demand_economics: bool = False,
    financial_captures: tuple[tuple[FinancialCapture, str], ...] = (),
    financial_ratio: FinancialRatioSelection | None = None,
    compare_financial_ridge: bool = False,
    compare_financial_economics: bool = False,
    matched_economics_interval: bool = False,
) -> dict[str, object]:
    if compare_demand_economics and (reviewed_demand is None or round_trip_costs is None):
        raise ValueError("Demand economics requires reviewed demand and round-trip costs")
    if compare_financial_ridge and financial_ratio is None:
        raise ValueError("Financial ridge requires a predeclared financial ratio")
    if compare_financial_economics and (not compare_financial_ridge or round_trip_costs is None):
        raise ValueError("Financial economics requires financial ridge and round-trip costs")
    if matched_economics_interval and not (compare_demand_economics or compare_financial_economics):
        raise ValueError("Matched economics interval requires a costed matched comparison")
    if financial_ratio is not None and not financial_captures:
        raise ValueError("Financial ratio selection requires financial captures")
    assets = {row.listing_id: row.listing() for row in design.assets}
    benchmark = design.benchmark.listing()
    instrument_ids = {row.instrument_id for row in assets.values()}
    if (
        not design.dataset.strip()
        or len(assets) != len(design.assets)
        or len(instrument_ids) != len(assets)
        or benchmark.listing_id in assets
        or benchmark.instrument_id in instrument_ids
    ):
        raise ValueError("Require explicit dataset and distinct listing and instrument identities")
    boundary = utc_timestamp(design.holdout_start)
    snapshots = sorted(design.snapshots, key=lambda row: utc_timestamp(row.decision_at))
    decisions = [utc_timestamp(row.decision_at) for row in snapshots]
    if len(set(decisions)) != len(decisions) or not decisions[0] < boundary <= decisions[-1]:
        raise ValueError("Require unique decisions and both chronological partitions")
    if sum(len(row.members) for row in snapshots) > MAX_ROWS:
        raise ValueError("Too many planned cohort rows")

    now = datetime.now(UTC)
    windows: list[dict[str, object]] = []
    previous_exit: datetime | None = None
    all_members: set[UUID] = set()
    for decision, snapshot in zip(decisions, snapshots, strict=True):
        received = utc_timestamp(snapshot.received_at)
        if received > min(decision, now) or not snapshot.evidence.strip():
            raise ValueError("Require membership evidence received by the decision")
        members = sorted(set(snapshot.members))
        if not members or len(members) != len(snapshot.members) or set(members) - assets.keys():
            raise ValueError("Require unique declared members")
        all_members.update(members)
        # Each validated asset schedule equals the same benchmark schedule.
        schedule_asset, *other_members = members
        sessions = forward_return_sessions(
            assets[schedule_asset], benchmark, decision_at=decision, horizon=design.horizon
        )
        for member in other_members:
            forward_return_sessions(
                assets[member], benchmark, decision_at=decision, horizon=design.horizon
            )
        entry, exit_ = sessions[0][1], sessions[-1][1]
        freeze = exit_ + LABEL_FREEZE_DELAY
        in_holdout = decision >= boundary
        if in_holdout:
            if previous_exit is not None and entry <= previous_exit:
                raise ValueError("Holdout windows must not overlap or share a close")
            previous_exit = exit_
        windows.append(
            {
                "decision_at": decision.isoformat(),
                "received_at": received.isoformat(),
                "membership_evidence": snapshot.evidence,
                "members": [str(member) for member in members],
                "partition": "holdout" if in_holdout else "training",
                "session_closes": [close.isoformat() for _, close in sessions],
                "label_freeze": freeze.isoformat(),
                "eligible_for_training": not in_holdout and freeze < boundary,
            }
        )
    if all_members != assets.keys():
        raise ValueError("Each declared asset must participate in a snapshot")
    plan: dict[str, object] = {
        "method": COHORT_METHOD,
        "label_method": METHOD,
        "feature_method": MOMENTUM_METHOD,
        "calendar_version": version("exchange-calendars"),
        "dataset": design.dataset,
        "horizon_sessions": design.horizon,
        "holdout_start": boundary.isoformat(),
        "benchmark": design.benchmark.model_dump(mode="json"),
        "assets": [
            row.model_dump(mode="json")
            for row in sorted(design.assets, key=lambda row: row.listing_id)
        ],
        "membership_status": "caller_supplied_not_independently_verified",
        "windows": windows,
    }
    if compare_baselines or reviewed_demand is not None or compare_financial_ridge:
        last_training = max(decision for decision in decisions if decision < boundary)
        first_holdout = min(decision for decision in decisions if decision >= boundary)
        if last_training.date() == first_holdout.date():
            raise ValueError("Baseline training and holdout must use separate UTC dates")
    if compare_baselines:
        plan["baseline_design"] = cohort_baseline_design()
    if reviewed_demand is not None:
        _demand_index(design, reviewed_demand[0])
        plan["intelligence_design"] = intelligence_design(reviewed_demand[1])
    if financial_captures:
        decision_days = {decision.date() for decision in decisions}
        captures = _financial_index(financial_captures)
        if captures.keys() - decision_days:
            raise ValueError("Financial capture day is outside the cohort design")
        financial_design: dict[str, object] = {
            "method": JOIN_METHOD,
            "files_sha256": {
                day.isoformat(): digest for day, (_, digest) in sorted(captures.items())
            },
        }
        if financial_ratio is not None:
            financial_design["selection"] = financial_ratio.design()
        plan["financial_design"] = financial_design
    if compare_financial_ridge:
        plan["financial_ridge_design"] = financial_ridge_design()
    if round_trip_costs is not None:
        plan["economics_design"] = {
            **round_trip_costs.design(selection="asset_if_trailing_spread_positive_else_benchmark"),
            "weighting": "equal_utc_dates_then_equal_rows",
            "sample": "full_holdout_required",
        }
        if compare_demand_economics:
            plan["intelligence_economics_design"] = intelligence_economics_design(round_trip_costs)
        if compare_financial_economics:
            plan["financial_economics_design"] = financial_economics_design(round_trip_costs)
    if matched_economics_interval:
        plan["matched_economics_interval_design"] = matched_economics_interval_design()
    if design.macro is not None:
        plan["macro_design"] = design.macro.plan(decisions)
    return {**plan, "plan_sha256": _digest(plan)}


def _financial_index(
    captures: tuple[tuple[FinancialCapture, str], ...],
) -> dict[date, tuple[FinancialCapture, str]]:
    index: dict[date, tuple[FinancialCapture, str]] = {}
    for capture, digest in captures:
        day = utc_timestamp(capture.batch.as_of).date()
        if day in index:
            raise ValueError("Duplicate financial capture day")
        index[day] = capture, digest
    return index


def _demand_index(
    design: CohortDesign, data: ReviewedDemandFile
) -> dict[tuple[datetime, UUID], ReviewedDemand]:
    instruments = {asset.listing_id: asset.instrument_id for asset in design.assets}
    planned = {
        (utc_timestamp(snapshot.decision_at), instruments[member])
        for snapshot in design.snapshots
        for member in snapshot.members
    }
    index: dict[tuple[datetime, UUID], ReviewedDemand] = {}
    assessments: dict[UUID, tuple[UUID, datetime, int | None, frozenset[UUID]]] = {}
    now = datetime.now(UTC)
    for row in data.rows:
        decision = utc_timestamp(row.decision_at)
        key = (decision, row.instrument_id)
        received = utc_timestamp(row.received_at)
        evidence = frozenset(row.evidence_ids)
        assessment = (row.instrument_id, received, row.score, evidence)
        if (
            key not in planned
            or key in index
            or received > min(decision, now)
            or (row.score is not None and not row.evidence_ids)
            or len(evidence) != len(row.evidence_ids)
            or assessments.get(row.assessment_id, assessment) != assessment
        ):
            raise ValueError("Invalid decision-known reviewed demand row")
        assessments[row.assessment_id] = assessment
        index[key] = row
    return index


def _summarize_economics(days: dict[date, list[dict[str, float] | None]]) -> dict[str, object]:
    scored = [[row for row in rows if row is not None] for rows in days.values()]
    complete_count = sum(
        len(rows) == len(planned) for rows, planned in zip(scored, days.values(), strict=True)
    )
    full_holdout = bool(days) and complete_count == len(days)
    means: dict[str, float | None] = {}
    for metric in (
        "strategy_net_return",
        "benchmark_net_return",
        "net_excess_return",
        "strategy_turnover",
        "benchmark_turnover",
    ):
        means[f"mean_{metric}"] = (
            fsum(fsum(row[metric] / len(rows) for row in rows) / len(scored) for rows in scored)
            if full_holdout
            else None
        )
    return {
        "status": "scored" if full_holdout else "incomplete_holdout",
        "planned_holdout_dates": len(days),
        "complete_holdout_dates": complete_count,
        "planned_holdout_rows": sum(len(rows) for rows in days.values()),
        "scored_rows": sum(len(rows) for rows in scored),
        **means,
    }


def _summarize_coverage(days: dict[date, list[bool]]) -> dict[str, int]:
    return {
        "planned_dates": len(days),
        "complete_dates": sum(all(rows) for rows in days.values()),
        "planned_rows": sum(len(rows) for rows in days.values()),
        "jointly_covered_rows": sum(sum(rows) for rows in days.values()),
    }


def replay_cohort(
    design: CohortDesign,
    inputs: Mapping[UUID, tuple[ReturnSeries, str]],
    *,
    as_of: datetime,
    expect_plan_sha256: str,
    expect_input_sha256: str | None = None,
    macro_archive: Path | None = None,
    compare_baselines: bool = False,
    round_trip_costs: RoundTripCosts | None = None,
    reviewed_demand: tuple[ReviewedDemandFile, str] | None = None,
    compare_demand_economics: bool = False,
    financial_captures: tuple[tuple[FinancialCapture, str], ...] = (),
    financial_ratio: FinancialRatioSelection | None = None,
    compare_financial_ridge: bool = False,
    compare_financial_economics: bool = False,
    matched_economics_interval: bool = False,
) -> dict[str, object]:
    """Return blinded coverage by default and require its digest to unblind."""
    plan = plan_cohort(
        design,
        compare_baselines=compare_baselines,
        round_trip_costs=round_trip_costs,
        reviewed_demand=reviewed_demand,
        compare_demand_economics=compare_demand_economics,
        financial_captures=financial_captures,
        financial_ratio=financial_ratio,
        compare_financial_ridge=compare_financial_ridge,
        compare_financial_economics=compare_financial_economics,
        matched_economics_interval=matched_economics_interval,
    )
    if expect_plan_sha256 != plan["plan_sha256"]:
        raise ValueError("Cohort plan digest mismatch")
    cutoff = utc_timestamp(as_of)
    decisions = [utc_timestamp(row.decision_at) for row in design.snapshots]
    if not max(decisions) <= cutoff <= datetime.now(UTC):
        raise ValueError("Invalid cohort evaluation cutoff")
    assets = {row.listing_id: row.listing() for row in design.assets}
    benchmark = design.benchmark.listing()
    listings: dict[UUID, Listing] = {**assets, benchmark.listing_id: benchmark}
    for key, (series, _) in inputs.items():
        if (
            key not in listings
            or key != series.listing_id
            or series.dataset != design.dataset
            or not series.coverage_reference.strip()
        ):
            raise ValueError("Unexpected series identity, dataset or coverage reference")
    input_manifest = {
        "method": COHORT_METHOD,
        "plan_sha256": expect_plan_sha256,
        "as_of": cutoff.isoformat(),
        "series_sha256": {
            str(key): inputs[key][1] if key in inputs else None for key in sorted(listings)
        },
    }
    digest = _digest(input_manifest)
    coverage_only = expect_input_sha256 is None
    if not coverage_only and expect_input_sha256 != digest:
        raise ValueError("Cohort input digest mismatch")

    macro_selections: dict[datetime, list[tuple[VintageCheck, VintageSelection]]]
    if design.macro is not None and macro_archive is not None:
        if utc_timestamp(design.macro.known_at) > cutoff:
            raise ValueError("Macro receipt set cutoff exceeds cohort evaluation cutoff")
        macro_selections = design.macro.select(macro_archive)
    elif design.macro is not None or macro_archive is not None:
        raise ValueError("Cohort macro design and archive are both required")
    else:
        macro_selections = {}

    boundary = utc_timestamp(design.holdout_start)
    benchmark_input = inputs.get(benchmark.listing_id)
    rows: list[dict[str, object]] = []
    training_dates: dict[date, CohortDate] = {}
    holdout_dates: dict[date, CohortDate] = {}
    economic_dates: dict[date, list[dict[str, float] | None]] = {}
    demand_index = (
        _demand_index(design, reviewed_demand[0]) if reviewed_demand is not None else None
    )
    financial_index = _financial_index(financial_captures)
    feature_coverage: dict[str, dict[str, dict[date, list[bool]]]] = {}
    matched_coverage: dict[str, dict[str, dict[date, list[bool]]]] = {}
    training_factors: dict[str, dict[date, set[float]]] = {}
    if coverage_only and demand_index is not None:
        training_factors["demand"] = {}
    if coverage_only and compare_financial_ridge:
        training_factors["financial"] = {}
    intelligence_training: dict[date, IntelligenceDate] = {}
    intelligence_holdout: dict[date, IntelligenceDate] = {}
    financial_training: dict[date, IntelligenceDate] = {}
    financial_holdout: dict[date, IntelligenceDate] = {}
    score = compare_baselines and not coverage_only
    for snapshot in sorted(design.snapshots, key=lambda row: utc_timestamp(row.decision_at)):
        decision = utc_timestamp(snapshot.decision_at)
        in_holdout = decision >= boundary
        partition = "holdout" if in_holdout else "training"
        label_cutoff = cutoff if in_holdout else boundary - timedelta(microseconds=1)
        dates = holdout_dates if in_holdout else training_dates
        day = dates.setdefault(decision.date(), CohortDate()) if score else None
        costs = round_trip_costs if in_holdout and not coverage_only else None
        if day is not None:
            day.planned_rows += len(snapshot.members)
        intelligence_day = None
        if demand_index is not None and not coverage_only:
            intelligence_dates = intelligence_holdout if in_holdout else intelligence_training
            intelligence_day = intelligence_dates.setdefault(decision.date(), IntelligenceDate())
            intelligence_day.planned_rows += len(snapshot.members)
        financial_day = None
        if compare_financial_ridge and not coverage_only:
            financial_dates = financial_holdout if in_holdout else financial_training
            financial_day = financial_dates.setdefault(decision.date(), IntelligenceDate())
            financial_day.planned_rows += len(snapshot.members)
        decision_macro = macro_selections.get(decision)
        financial_input = financial_index.get(decision.date())
        if financial_input is not None and utc_timestamp(financial_input[0].captured_at) > decision:
            financial_input = None
        for member in sorted(snapshot.members):
            asset_input = inputs.get(member)
            economics: dict[str, float] | None = None
            row: dict[str, object] = {
                "decision_at": decision.isoformat(),
                "asset_listing_id": str(member),
                "partition": partition,
                "asset_series_missing": asset_input is None,
                "benchmark_series_missing": benchmark_input is None,
                "status": "missing_series",
            }
            demand = (
                demand_index.get((decision, assets[member].instrument_id))
                if demand_index is not None
                else None
            )
            if demand_index is not None and not coverage_only:
                row["reviewed_demand"] = demand.model_dump(mode="json") if demand else None
            demand_factor = (
                float(demand.score > 0) if demand is not None and demand.score is not None else None
            )
            financials = (
                financial_input[0].batch.companies.get(assets[member].instrument_id)
                if financial_input is not None
                else None
            )
            selected_period = (
                financial_ratio.select(financials)
                if financial_ratio is not None and financials is not None
                else None
            )
            ratio_value = (
                selected_period.ratios[financial_ratio.ratio]
                if selected_period is not None and financial_ratio is not None
                else None
            )
            ratio_factor = ratio_value / (1 + abs(ratio_value)) if ratio_value is not None else None
            if financial_ratio is not None and not coverage_only:
                row["selected_financial_ratio"] = (
                    {
                        "ratio": financial_ratio.ratio,
                        "value": ratio_value,
                        "start": selected_period.start.isoformat(),
                        "end": selected_period.end.isoformat(),
                        "unit": selected_period.unit,
                    }
                    if selected_period is not None
                    else None
                )
            if financial_index and not coverage_only:
                row["financial_features"] = (
                    {
                        "captured_at": financial_input[0].captured_at.isoformat(),
                        "capture_sha256": financial_input[1],
                        **financials.model_dump(mode="json"),
                    }
                    if financial_input is not None and financials is not None
                    else None
                )
            momentum_coverage: dict[str, object] = {"status": "missing_series"}
            if asset_input is not None and benchmark_input is not None:
                label = forward_return_label(
                    assets[member],
                    benchmark,
                    asset_input[0],
                    benchmark_input[0],
                    decision_at=decision,
                    horizon=design.horizon,
                    as_of=label_cutoff,
                    coverage_only=coverage_only,
                )
                status = label["status"]
                if not in_holdout and status == "pending_freeze":
                    status = "freeze_not_before_holdout"
                row.update(status=status, label=label)
                momentum, feature = trailing_return_spread(
                    assets[member],
                    benchmark,
                    asset_input[0],
                    benchmark_input[0],
                    decision=decision,
                    coverage_only=coverage_only,
                )
                momentum_coverage = feature
                if not coverage_only:
                    row["momentum"] = feature
                    actual = label["return_spread"]
                    asset_return = label["asset_return"]
                    benchmark_return = label["benchmark_return"]
                    if day is not None and momentum is not None and isinstance(actual, float):
                        day.pairs.append((momentum, actual))
                    if (
                        financial_day is not None
                        and ratio_factor is not None
                        and momentum is not None
                        and isinstance(actual, float)
                    ):
                        financial_day.rows.append((momentum, ratio_factor, actual))
                        if (
                            compare_financial_economics
                            and costs is not None
                            and isinstance(asset_return, float)
                            and isinstance(benchmark_return, float)
                        ):
                            financial_day.return_legs.append((asset_return, benchmark_return))
                    if (
                        intelligence_day is not None
                        and demand_factor is not None
                        and momentum is not None
                        and isinstance(actual, float)
                    ):
                        intelligence_day.rows.append((momentum, demand_factor, actual))
                        if (
                            compare_demand_economics
                            and costs is not None
                            and isinstance(asset_return, float)
                            and isinstance(benchmark_return, float)
                        ):
                            intelligence_day.return_legs.append((asset_return, benchmark_return))
                    if (
                        costs is not None
                        and momentum is not None
                        and isinstance(asset_return, float)
                        and isinstance(benchmark_return, float)
                    ):
                        economics = compare_round_trips(
                            costs,
                            select_asset=momentum > 0,
                            asset_return=asset_return,
                            benchmark_return=benchmark_return,
                        )
                        row["round_trip"] = {
                            "selected_leg": "asset" if momentum > 0 else "benchmark",
                            **economics,
                        }
            if coverage_only:
                row["momentum_coverage"] = momentum_coverage
                momentum_available = momentum_coverage["status"] == "available"
                label_complete = row["status"] == "complete_coverage"
                features = {"momentum": momentum_available}
                if decision_macro is not None:
                    features["macro"] = all(
                        selection.status == "observed" for _, selection in decision_macro
                    )
                if financial_index:
                    features["financial"] = (
                        selected_period is not None
                        if financial_ratio is not None
                        else financials is not None and bool(financials.periods)
                    )
                if demand_index is not None:
                    features["demand"] = demand_factor is not None

                features["all_configured"] = all(features.values())
                if "financial" in features and "demand" in features:
                    features["financial_demand"] = features["financial"] and features["demand"]
                decision_day = decision.date()
                for name, available in features.items():
                    available = momentum_available and available
                    feature_days = feature_coverage.setdefault(name, {}).setdefault(partition, {})
                    feature_days.setdefault(decision_day, []).append(available)
                    matched_days = matched_coverage.setdefault(name, {}).setdefault(partition, {})
                    matched_days.setdefault(decision_day, []).append(available and label_complete)
                if not in_holdout and momentum_available and label_complete:
                    for name, factor in (("demand", demand_factor), ("financial", ratio_factor)):
                        if name in training_factors and factor is not None:
                            training_factors[name].setdefault(decision_day, set()).add(factor)
            if costs is not None:
                economic_dates.setdefault(decision.date(), []).append(economics)
                row.setdefault("round_trip", None)
            rows.append(row)
    report: dict[str, object] = {
        **plan,
        **input_manifest,
        "input_sha256": digest,
        "mode": "coverage" if coverage_only else "dataset",
        "rows": rows,
    }
    if design.macro is not None:
        report["macro_decision_coverage"] = [
            {
                "decision_at": decision.isoformat(),
                **({"series": check.series} if design.macro.additional_series else {}),
                "status": selection.status,
                "matching_receipts": len(selection.receipts),
            }
            for decision, selections in macro_selections.items()
            for check, selection in selections
        ]
        if not coverage_only and design.macro.include_observations:
            report["macro_observations"] = [
                {
                    "decision_at": check.decision_at.isoformat(),
                    "series": check.series,
                    "vintage": check.vintage.isoformat(),
                    "period": check.period.isoformat(),
                    "status": selection.status,
                    "percent": str(selection.percent) if selection.percent is not None else None,
                    "receipts": list(selection.receipts),
                }
                for selections in macro_selections.values()
                for check, selection in selections
            ]
    if score:
        report["baseline_comparison"] = compare_cohort_baselines(
            list(training_dates.values()), list(holdout_dates.values())
        )
    if coverage_only:
        report["decision_feature_coverage"] = {
            name: {partition: _summarize_coverage(days) for partition, days in partitions.items()}
            for name, partitions in feature_coverage.items()
        }
        for name, partitions in matched_coverage.items():
            key = "quantitative_coverage" if name == "momentum" else f"matched_{name}_coverage"
            report[key] = {
                partition: _summarize_coverage(days) for partition, days in partitions.items()
            }
        if training_factors:
            readiness: dict[str, str] = {}
            for name, factors in training_factors.items():
                complete_dates = [
                    day for day, rows in matched_coverage[name]["training"].items() if all(rows)
                ]
                readiness[name] = matched_training_status(
                    len(complete_dates), (value for day in complete_dates for value in factors[day])
                )
            report["matched_training_readiness"] = readiness
    if demand_index is not None and not coverage_only:
        report["intelligence_comparison"] = compare_intelligence(
            list(intelligence_training.values()),
            list(intelligence_holdout.values()),
            costs=round_trip_costs if compare_demand_economics else None,
            economics_interval=matched_economics_interval and compare_demand_economics,
        )
    if compare_financial_ridge and not coverage_only:
        report["financial_ratio_comparison"] = compare_financial_ratio(
            list(financial_training.values()),
            list(financial_holdout.values()),
            costs=round_trip_costs if compare_financial_economics else None,
            economics_interval=matched_economics_interval and compare_financial_economics,
        )
    if economic_dates:
        report["holdout_economics"] = _summarize_economics(economic_dates)
    return report
