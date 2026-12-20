#!/usr/bin/env python3
# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Local, read-only point-in-time financial feature cohort; no prices or inference."""

import argparse
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from uuid import UUID

from quant_platform.company_features import (
    BATCH_VERSION,
    FEATURE_VERSION,
    MAX_BATCH_COMPANIES,
    financial_feature_batch,
    registered_equities,
)
from quant_platform.data.objective_sources import configurations
from quant_platform.domain.instruments import InstrumentId
from quant_platform.domain.market_data import utc_timestamp
from quant_platform.operations import Operations


def coverage_only(batch: dict[str, object]) -> dict[str, object]:
    """Summarize the existing projection without company IDs, values or evidence references."""
    companies = cast(dict[str, dict[str, object]], batch["companies"])
    statuses: Counter[str] = Counter()
    ratio_companies: Counter[str] = Counter()
    metric_companies: Counter[str] = Counter()
    companies_with_ratios = 0
    truncated_companies = 0
    for company in companies.values():
        statuses[cast(str, company["status"])] += 1
        periods = cast(list[dict[str, object]], company["periods"])
        ratios = {ratio for period in periods for ratio in cast(dict[str, float], period["ratios"])}
        ratio_companies.update(ratios)
        metric_companies.update(
            {
                metric
                for period in periods
                for metric in cast(dict[str, object], period["measurements"])
            }
        )
        companies_with_ratios += bool(ratios)
        truncated_companies += bool(company.get("has_more"))
    return {
        "method": batch["method"],
        "feature_method": batch["feature_method"],
        "as_of": batch["as_of"],
        "requested_companies": len(companies),
        "statuses": dict(statuses),
        "companies_with_any_ratio": companies_with_ratios,
        "companies_by_ratio": dict(sorted(ratio_companies.items())),
        "companies_by_measurement": dict(sorted(metric_companies.items())),
        "companies_with_truncated_periods": truncated_companies,
        "scope": "returned_periods_only_not_complete_feature_vectors",
    }


def registry_coverage(data: Path, as_of: datetime, offset: int = 0) -> dict[str, object]:
    """Bounded, count-only inspection of current equities; no implicit historical universe."""
    cutoff = utc_timestamp(as_of)
    if cutoff > datetime.now(UTC):
        raise ValueError("Information cutoff cannot be in the future")
    equities = registered_equities(data)
    if offset < 0 or (offset and offset >= len(equities)):
        raise ValueError("Offset outside the current equity registry")
    selected = equities[offset : offset + MAX_BATCH_COMPANIES]
    batch: dict[str, object] = (
        financial_feature_batch(data, selected, cutoff)
        if selected
        else {
            "method": BATCH_VERSION,
            "feature_method": FEATURE_VERSION,
            "as_of": cutoff.isoformat(),
            "companies": {},
        }
    )
    operations = data / "operations.sqlite"
    configured = (
        configurations(Operations(operations, read_only=True).settings())
        if operations.is_file()
        else {}
    )
    enabled = {row.entity for row in configured.values() if row.enabled and row.listing}
    return {
        **coverage_only(batch),
        "universe": "current_registry_id_order_not_historical",
        "registered_equities": len(equities),
        "offset": offset,
        "has_more": offset + len(selected) < len(equities),
        "registry_present": (data / "registry.sqlite").is_file(),
        "information_present": (data / "information.sqlite").is_file(),
        "operations_present": operations.is_file(),
        "current_equities_with_enabled_fact_schedule": sum(str(i) in enabled for i in equities),
        "selected_equities_with_enabled_fact_schedule": sum(str(i) in enabled for i in selected),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--as-of", type=datetime.fromisoformat)
    parser.add_argument("--instrument", type=UUID, action="append")
    parser.add_argument(
        "--coverage-only", action="store_true", help="Counts only, no IDs or values"
    )
    parser.add_argument("--offset", type=int, default=0, help="Current-registry coverage page")
    args = parser.parse_args()
    if not args.instrument and not args.coverage_only:
        parser.error("Use --coverage-only to inspect the registry, or supply --instrument UUID")
    if args.instrument and args.offset:
        parser.error("--offset is only for automatic registry coverage")
    try:
        if not args.instrument:
            result = registry_coverage(args.data, args.as_of or datetime.now(UTC), args.offset)
            print(json.dumps(result, indent=2, allow_nan=False))
            return
        result = financial_feature_batch(
            args.data,
            tuple(InstrumentId(item) for item in args.instrument),
            args.as_of or datetime.now(UTC),
        )
    except ValueError as exc:
        parser.error(str(exc))
    output = coverage_only(result) if args.coverage_only else result
    print(json.dumps(output, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
