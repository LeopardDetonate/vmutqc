#!/usr/bin/env python3
"""Plan, review, assemble or score a pinned local return cohort."""

import argparse
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from uuid import UUID

from quant_platform.cohort_financials import FinancialRatioSelection, read_financial_capture
from quant_platform.cohort_intelligence import read_reviewed_demand
from quant_platform.data.alfred import DATABASE as ALFRED_DATABASE
from quant_platform.research_inputs import read_research_json
from quant_platform.return_baselines import MAX_DECISIONS
from quant_platform.return_cohort import MAX_LISTINGS, CohortDesign, plan_cohort, replay_cohort
from quant_platform.return_economics import RoundTripCosts
from quant_platform.return_labels import ReturnSeries, read_return_series


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--design", type=Path, required=True, help="Local CohortDesign JSON")
    parser.add_argument(
        "--series", type=Path, action="append", help="Local ReturnSeries JSON (repeat per listing)"
    )
    parser.add_argument("--alfred-data-dir", type=Path, help="Private directory for macro replay")
    parser.add_argument("--as-of", type=datetime.fromisoformat)
    parser.add_argument("--expect-plan-sha256")
    parser.add_argument(
        "--compare-baselines", action="store_true", help="Predeclare date-balanced baseline scoring"
    )
    parser.add_argument(
        "--round-trip-cost-bps",
        type=int,
        nargs=2,
        metavar=("ASSET", "BENCHMARK"),
        help="Predeclare one-way costs for the trailing-spread rule",
    )
    parser.add_argument(
        "--reviewed-demand",
        type=Path,
        help="Pin a local reviewed company demand factor JSON for matched ridge comparison",
    )
    parser.add_argument(
        "--compare-demand-economics",
        action="store_true",
        help="Compare matched ridge round trips using reviewed demand and predeclared costs",
    )
    parser.add_argument(
        "--financial-capture",
        type=Path,
        action="append",
        help="Pin an existing prospective financial snapshot JSON (repeat per decision day)",
    )
    parser.add_argument(
        "--financial-ratio",
        nargs=4,
        metavar=("RATIO", "UNIT", "MIN_DAYS", "MAX_DAYS"),
        help="Predeclare one captured ratio and inclusive reporting-period duration bounds",
    )
    parser.add_argument(
        "--compare-financial-ridge",
        action="store_true",
        help="Predeclare matched ridge scoring with the selected financial ratio",
    )
    parser.add_argument(
        "--compare-financial-economics",
        action="store_true",
        help="Compare matched financial ridge round trips with predeclared costs",
    )
    parser.add_argument(
        "--matched-economics-interval",
        action="store_true",
        help="Predeclare a paired net return interval for each enabled costed matched comparison",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan-only", action="store_true")
    mode.add_argument(
        "--coverage-only", action="store_true", help="Review joint coverage without unblinding"
    )
    mode.add_argument("--expect-input-sha256", help="Unblind using a reviewed input digest")
    args = parser.parse_args()
    paths: list[Path] = args.series or []
    if args.plan_only:
        if (
            paths
            or args.alfred_data_dir is not None
            or args.as_of is not None
            or args.expect_plan_sha256 is not None
        ):
            parser.error("--plan-only accepts the design and optional scoring settings")
    elif args.as_of is None or args.expect_plan_sha256 is None:
        parser.error("Coverage and dataset modes require --as-of and --expect-plan-sha256")
    if len(paths) > MAX_LISTINGS + 1:
        parser.error("Too many series files")

    financial_paths: list[Path] = args.financial_capture or []
    if len(financial_paths) > MAX_DECISIONS:
        parser.error("Too many financial captures")

    try:
        costs = RoundTripCosts(*args.round_trip_cost_bps) if args.round_trip_cost_bps else None
        raw, _ = read_research_json(args.design, max_bytes=512_000, input_name="cohort design")
        design = CohortDesign.model_validate_json(raw)
        demand = read_reviewed_demand(args.reviewed_demand) if args.reviewed_demand else None
        financial_captures = tuple(read_financial_capture(path) for path in financial_paths)
        financial_ratio = None
        if args.financial_ratio is not None:
            ratio, unit, min_days, max_days = args.financial_ratio
            financial_ratio = FinancialRatioSelection(ratio, unit, int(min_days), int(max_days))
        if args.plan_only:
            report = plan_cohort(
                design,
                compare_baselines=args.compare_baselines,
                round_trip_costs=costs,
                reviewed_demand=demand,
                compare_demand_economics=args.compare_demand_economics,
                financial_captures=financial_captures,
                financial_ratio=financial_ratio,
                compare_financial_ridge=args.compare_financial_ridge,
                compare_financial_economics=args.compare_financial_economics,
                matched_economics_interval=args.matched_economics_interval,
            )
        else:
            inputs: dict[UUID, tuple[ReturnSeries, str]] = {}
            for path in paths:
                series, digest = read_return_series(path)
                if series.listing_id in inputs:
                    raise ValueError("Duplicate input series")
                inputs[series.listing_id] = series, digest
            report = replay_cohort(
                design,
                inputs,
                as_of=args.as_of,
                macro_archive=(
                    args.alfred_data_dir / ALFRED_DATABASE
                    if args.alfred_data_dir is not None
                    else None
                ),
                expect_plan_sha256=args.expect_plan_sha256,
                expect_input_sha256=args.expect_input_sha256,
                compare_baselines=args.compare_baselines,
                round_trip_costs=costs,
                reviewed_demand=demand,
                compare_demand_economics=args.compare_demand_economics,
                financial_captures=financial_captures,
                financial_ratio=financial_ratio,
                compare_financial_ridge=args.compare_financial_ridge,
                compare_financial_economics=args.compare_financial_economics,
                matched_economics_interval=args.matched_economics_interval,
            )
    except (ValueError, OSError, OverflowError, sqlite3.Error):
        parser.error("Invalid cohort design, input files, cutoff, or digest")
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
