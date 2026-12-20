#!/usr/bin/env python3
# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Evaluate supplied rights-cleared total-return levels locally; no network or writes."""

import argparse
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from quant_platform.data.registry import Registry
from quant_platform.domain.instruments import AssetClass, ListingId
from quant_platform.domain.market_data import utc_timestamp
from quant_platform.return_baselines import plan_return_baselines, replay_return_baselines
from quant_platform.return_economics import RoundTripCosts
from quant_platform.return_labels import HORIZONS, forward_return_label, read_return_series


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--asset", type=Path, help="Local ReturnSeries JSON")
    parser.add_argument("--benchmark", type=Path, help="Local ReturnSeries JSON")
    parser.add_argument("--plan-only", action="store_true", help="Plan without return files")
    parser.add_argument("--asset-listing", type=UUID, help="Asset listing ID for --plan-only")
    parser.add_argument(
        "--benchmark-listing", type=UUID, help="Benchmark listing ID for --plan-only"
    )
    parser.add_argument("--dataset", help="Exact total-return dataset for --plan-only")
    parser.add_argument("--expect-plan-sha256", help="Require the predeclared design for replay")
    parser.add_argument(
        "--decision-at", type=datetime.fromisoformat, action="append", required=True
    )
    parser.add_argument("--holdout-start", type=datetime.fromisoformat)
    parser.add_argument(
        "--include-momentum", action="store_true", help="Compare trailing 21-session spread"
    )
    parser.add_argument(
        "--fit-momentum",
        action="store_true",
        help="Evaluate a fixed ridge model of trailing spread",
    )
    parser.add_argument(
        "--include-uncertainty",
        action="store_true",
        help="Estimate paired holdout MAE gain uncertainty for the ridge model",
    )
    parser.add_argument(
        "--round-trip-cost-bps",
        type=int,
        nargs=2,
        metavar=("ASSET", "BENCHMARK"),
        help="One-way cost assumptions for independent index round trips",
    )
    parser.add_argument("--as-of", type=datetime.fromisoformat)
    output = parser.add_mutually_exclusive_group()
    output.add_argument(
        "--coverage-only", action="store_true", help="Inspect forward windows without scoring"
    )
    output.add_argument(
        "--dataset-only", action="store_true", help="Emit pinned feature and label rows"
    )
    parser.add_argument("--horizon", type=int, choices=HORIZONS, required=True)
    pin = parser.add_mutually_exclusive_group()
    pin.add_argument(
        "--fingerprint-inputs", action="store_true", help="Fingerprint files during coverage review"
    )
    pin.add_argument("--expect-input-sha256", help="Require the reviewed replay inputs")
    args = parser.parse_args()
    pin_inputs = args.fingerprint_inputs or args.expect_input_sha256 is not None
    if pin_inputs and (args.expect_plan_sha256 is None or args.as_of is None):
        parser.error("Input fingerprinting requires --expect-plan-sha256 and explicit --as-of")
    if args.fingerprint_inputs and not args.coverage_only:
        parser.error("--fingerprint-inputs requires --coverage-only")
    if args.coverage_only and args.plan_only:
        parser.error("--coverage-only requires supplied observation files")
    if args.dataset_only:
        if args.plan_only or not (args.include_momentum or args.fit_momentum):
            parser.error("--dataset-only requires observation files and a momentum design")
        if args.expect_input_sha256 is None:
            parser.error("--dataset-only requires --expect-input-sha256")
    if args.include_momentum and args.holdout_start is None:
        parser.error("--include-momentum requires --holdout-start")
    if args.fit_momentum and args.holdout_start is None:
        parser.error("--fit-momentum requires --holdout-start")
    if args.round_trip_cost_bps is not None:
        if not args.fit_momentum:
            parser.error("--round-trip-cost-bps requires --fit-momentum")
        if not (args.plan_only or args.coverage_only) and args.expect_input_sha256 is None:
            parser.error("--round-trip-cost-bps requires --expect-input-sha256 for unblinding")
    if args.include_uncertainty:
        if not args.fit_momentum:
            parser.error("--include-uncertainty requires --fit-momentum")
        if not (args.plan_only or args.coverage_only) and args.expect_input_sha256 is None:
            parser.error("--include-uncertainty requires --expect-input-sha256 for unblinding")
    if args.plan_only:
        if not (
            args.asset_listing and args.benchmark_listing and args.dataset and args.holdout_start
        ):
            parser.error("--plan-only requires both listing IDs, --dataset and --holdout-start")
        if args.asset or args.benchmark or args.as_of or args.expect_plan_sha256 is not None:
            parser.error("--plan-only accepts listing IDs and design options only")
    else:
        if not (args.asset and args.benchmark):
            parser.error("--asset and --benchmark are required for evaluation")
        if args.asset_listing or args.benchmark_listing or args.dataset is not None:
            parser.error("Listing ID and dataset arguments require --plan-only")
        if args.expect_plan_sha256 is not None and args.holdout_start is None:
            parser.error("--expect-plan-sha256 requires --holdout-start")
    try:
        costs = (
            RoundTripCosts(*args.round_trip_cost_bps)
            if args.round_trip_cost_bps is not None
            else None
        )
        a = b = None
        asset_sha256 = benchmark_sha256 = None
        if args.plan_only:
            asset_id, benchmark_id = args.asset_listing, args.benchmark_listing
            dataset = args.dataset
        else:
            a, asset_sha256 = read_return_series(args.asset)
            b, benchmark_sha256 = read_return_series(args.benchmark)
            asset_id, benchmark_id, dataset = a.listing_id, b.listing_id, a.dataset
        registry = Registry(args.data / "registry.sqlite", read_only=True)
        listings = {row.listing.listing_id: row for row in registry.listings()}
        asset = listings.get(ListingId(asset_id))
        benchmark = listings.get(ListingId(benchmark_id))
        if asset is None or benchmark is None or asset.asset_class != AssetClass.EQUITY:
            raise ValueError("Require registered equity asset and explicit registered benchmark")
        as_of = args.as_of or datetime.now(UTC)
        checked_digest = None
        if args.plan_only or args.expect_plan_sha256 is not None:
            plan, checked_digest = plan_return_baselines(
                asset.listing,
                benchmark.listing,
                dataset=dataset,
                decisions=args.decision_at,
                holdout_start=args.holdout_start,
                horizon=args.horizon,
                include_momentum=args.include_momentum,
                fit_momentum=args.fit_momentum,
                include_uncertainty=args.include_uncertainty,
                round_trip_costs=costs,
            )
            if args.plan_only:
                print(json.dumps({**plan, "plan_sha256": checked_digest}, indent=2))
                return
            if args.expect_plan_sha256 != checked_digest:
                parser.error("Replay design does not match --expect-plan-sha256")
        assert a is not None and b is not None  # Plan-only mode has returned.
        input_sha256 = None
        if pin_inputs:
            # Bind the exact bytes parsed above, even if a file changes after the read.
            manifest = {
                "method": "return_replay_inputs_v1",
                "plan_sha256": checked_digest,
                "as_of": utc_timestamp(as_of).isoformat(),
                "asset_file_sha256": asset_sha256,
                "benchmark_file_sha256": benchmark_sha256,
            }
            encoded = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
            input_sha256 = hashlib.sha256(encoded.encode()).hexdigest()
            if args.expect_input_sha256 is not None and args.expect_input_sha256 != input_sha256:
                parser.error("Replay inputs do not match --expect-input-sha256")
        if args.holdout_start is not None:
            report = replay_return_baselines(
                asset.listing,
                benchmark.listing,
                a,
                b,
                decisions=args.decision_at,
                holdout_start=args.holdout_start,
                horizon=args.horizon,
                as_of=as_of,
                include_momentum=args.include_momentum,
                fit_momentum=args.fit_momentum,
                include_uncertainty=args.include_uncertainty,
                round_trip_costs=costs,
                coverage_only=args.coverage_only,
                dataset_only=args.dataset_only,
            )
            if checked_digest is not None:
                report["plan_sha256"] = checked_digest
        elif len(args.decision_at) == 1:
            report = forward_return_label(
                asset.listing,
                benchmark.listing,
                a,
                b,
                decision_at=args.decision_at[0],
                horizon=args.horizon,
                as_of=as_of,
                coverage_only=args.coverage_only,
            )
        else:
            raise ValueError("Multiple decisions require an explicit holdout start")
    except (ValueError, OSError, OverflowError):
        parser.error("Invalid input, registry, timestamps, or total-return series; check protocol")
    if input_sha256 is not None:
        report["input_sha256"] = input_sha256
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
