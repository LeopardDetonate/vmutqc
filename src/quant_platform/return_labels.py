# free signals: https://194-242-56-10.sslip.io/m/gh
"""Read-only research labels from explicitly entitled, observed total-return levels."""

import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from importlib.metadata import version
from math import isfinite
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from quant_platform.data.calendars import session_closes
from quant_platform.domain.instruments import Listing
from quant_platform.domain.market_data import utc_timestamp
from quant_platform.research_inputs import read_research_json

METHOD = "forward_gross_total_return_spread_v1"
HORIZONS = (21, 63, 126)
LABEL_FREEZE_DELAY = timedelta(days=7)
_VENUES = {"XNYS", "XNAS", "XTSE"}


class ReturnObservation(BaseModel):
    """One actual received version, not a reconstructed historical receipt."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    session: date
    available_at: datetime
    level: Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
    evidence: Annotated[str, Field(min_length=1, max_length=250)]
    index_basis: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$")] | None = (
        Field(default=None, exclude_if=lambda basis: basis is None)
    )
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")] | None = Field(
        default=None, exclude_if=lambda currency: currency is None
    )


class ReturnSeries(BaseModel):
    """Caller-supplied convention/coverage evidence; never inferred from raw OHLCV."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    listing_id: UUID
    dataset: Annotated[str, Field(min_length=1, max_length=120)]
    convention: Literal["gross_total_return_index"]
    coverage_reference: Annotated[str, Field(min_length=1, max_length=250)]
    observations: Annotated[tuple[ReturnObservation, ...], Field(max_length=5000)]


def read_return_series(path: Path) -> tuple[ReturnSeries, str]:
    """Parse a bounded local input and fingerprint the same bytes."""
    raw, _ = read_research_json(path, max_bytes=4_000_000, input_name="return series")
    return ReturnSeries.model_validate_json(raw), hashlib.sha256(raw).hexdigest()


def _versions(
    series: ReturnSeries, closes: dict[date, datetime], freeze: datetime, now: datetime
) -> tuple[list[ReturnObservation], list[str], list[str]]:
    """Select one latest unambiguous version for each required session."""
    versions: dict[date, list[ReturnObservation]] = {}
    first, last = min(closes), max(closes)
    for row in series.observations:
        available = utc_timestamp(row.available_at)
        if available > now or not row.evidence.strip():
            raise ValueError("Invalid receipt timestamp or evidence reference")
        if row.session not in closes:
            if first <= row.session <= last:
                raise ValueError("Unexpected non-session observation in label window")
            continue
        if available < closes[row.session]:
            raise ValueError("Return level receipt precedes exchange close")
        if available <= freeze:
            versions.setdefault(row.session, []).append(
                row.model_copy(update={"available_at": available})
            )
    selected: list[ReturnObservation] = []
    missing: list[str] = []
    conflicts: list[str] = []
    for day in closes:
        candidates: list[ReturnObservation] = versions.get(day, [])
        if not candidates:
            missing.append(day.isoformat())
            continue
        latest = max(row.available_at for row in candidates)
        tied = [row for row in candidates if row.available_at == latest]
        if len({(row.level, row.evidence, row.index_basis, row.currency) for row in tied}) != 1:
            conflicts.append(day.isoformat())
            continue
        selected.append(tied[0])
    return selected, missing, conflicts


def _mixed_index_basis(asset: list[ReturnObservation], benchmark: list[ReturnObservation]) -> bool:
    # Each return divides levels within its own series. The benchmark can
    # have a different basis, and an entirely untagged leg remains supported.
    return any(len({row.index_basis for row in leg}) > 1 for leg in (asset, benchmark))


def _currency_mismatch(observations: list[ReturnObservation], expected: str) -> bool:
    # Legacy legs can be fully untagged. A tagged leg must declare the
    # listing currency for every selected session.
    currencies = {row.currency for row in observations}
    return currencies != {None} and currencies != {expected}


def _return_spread(
    asset: list[ReturnObservation], benchmark: list[ReturnObservation]
) -> tuple[float, float, float] | None:
    ar = asset[-1].level / asset[0].level - 1
    br = benchmark[-1].level / benchmark[0].level - 1
    spread = ar - br
    # Positive endpoints cannot represent a total loss. A return rounded
    # to -1 would also erase the exit value in round-trip cost calculations.
    if min(ar, br) <= -1 or not all(isfinite(value) for value in (ar, br, spread)):
        return None
    return ar, br, spread


def validate_return_listings(asset: Listing, benchmark: Listing) -> None:
    if (
        asset.instrument_id == benchmark.instrument_id
        or asset.listing_id == benchmark.listing_id
        or asset.currency != benchmark.currency
        or asset.venue_mic not in _VENUES
        or benchmark.venue_mic not in _VENUES
    ):
        raise ValueError("Require distinct matched listings, currency and supported venues")


def _validate_pair(
    asset: Listing,
    benchmark: Listing,
    asset_series: ReturnSeries,
    benchmark_series: ReturnSeries,
) -> None:
    validate_return_listings(asset, benchmark)
    if (
        asset.listing_id != asset_series.listing_id
        or benchmark.listing_id != benchmark_series.listing_id
        or asset_series.dataset != benchmark_series.dataset
    ):
        raise ValueError("Require distinct matched listings, currency and total-return dataset")
    for series in (asset_series, benchmark_series):
        if not series.dataset.strip() or not series.coverage_reference.strip():
            raise ValueError("Explicit dataset and coverage evidence are required")


def trailing_return_spread(
    asset: Listing,
    benchmark: Listing,
    asset_series: ReturnSeries,
    benchmark_series: ReturnSeries,
    *,
    decision: datetime,
    coverage_only: bool = False,
) -> tuple[float | None, dict[str, object]]:
    """Inspect the 21-session spread known at decision time."""
    decision = utc_timestamp(decision)
    now = datetime.now(UTC)
    if decision > now:
        raise ValueError("Decision cutoff is in the future")
    _validate_pair(asset, benchmark, asset_series, benchmark_series)
    first = decision.date() - timedelta(days=60)
    sessions = tuple(
        row for row in session_closes(asset.venue_mic, first, decision.date()) if row[1] <= decision
    )[-22:]
    other = tuple(
        row
        for row in session_closes(benchmark.venue_mic, first, decision.date())
        if row[1] <= decision
    )[-22:]
    if len(sessions) != 22 or sessions != other:
        return None, {"status": "unmatched_history_calendar"}
    closes = dict(sessions)
    a, missing_a, conflicts_a = _versions(asset_series, closes, decision, now)
    b, missing_b, conflicts_b = _versions(benchmark_series, closes, decision, now)
    returns = None
    if conflicts_a or conflicts_b:
        status = "conflicting_versions"
    elif missing_a or missing_b:
        status = "incomplete_coverage"
    elif _currency_mismatch(a, asset.currency.code) or _currency_mismatch(
        b, benchmark.currency.code
    ):
        status = "return_currency_mismatch"
    elif _mixed_index_basis(a, b):
        status = "mixed_index_basis"
    else:
        returns = _return_spread(a, b)
        status = "available" if returns is not None else "unrepresentable_return"
    report: dict[str, object] = {
        "status": status,
        "decision_at": decision.isoformat(),
        "first_close": sessions[0][1].isoformat(),
        "last_close": sessions[-1][1].isoformat(),
        "asset_missing": missing_a,
        "benchmark_missing": missing_b,
        "asset_conflicts": conflicts_a,
        "benchmark_conflicts": conflicts_b,
    }
    if coverage_only:
        return None, report
    spread = returns[2] if returns is not None else None
    return spread, {
        **report,
        "asset_observations": [row.model_dump(mode="json") for row in a],
        "benchmark_observations": [row.model_dump(mode="json") for row in b],
        "return_spread": spread,
    }


def forward_return_sessions(
    asset: Listing, benchmark: Listing, *, decision_at: datetime, horizon: int
) -> tuple[tuple[date, datetime], ...]:
    """Calculate the forward label schedule independently of observations."""
    validate_return_listings(asset, benchmark)
    decision = utc_timestamp(decision_at)
    if horizon not in HORIZONS:
        raise ValueError("Unsupported return horizon")
    # A deliberately conservative UTC-date rule excludes the decision day.
    first = decision.date() + timedelta(days=1)
    last = first + timedelta(days=365)
    sessions = session_closes(asset.venue_mic, first, last)[: horizon + 1]
    other = session_closes(benchmark.venue_mic, first, last)[: horizon + 1]
    if len(sessions) != horizon + 1 or sessions != other:
        raise ValueError("Require identical complete exchange-session schedules")
    return sessions


def forward_return_label(
    asset: Listing,
    benchmark: Listing,
    asset_series: ReturnSeries,
    benchmark_series: ReturnSeries,
    *,
    decision_at: datetime,
    horizon: int,
    as_of: datetime,
    coverage_only: bool = False,
) -> dict[str, object]:
    """Evaluate a fixed next-session close-to-close spread, not an executed trade.

    Only complete same-calendar, same-currency, same-dataset gross total-return
    levels are eligible. Coverage/rights and source semantics must be verified
    by the caller; this kernel cannot establish them from a supplied reference.
    """
    decision, cutoff = map(utc_timestamp, (decision_at, as_of))
    now = datetime.now(UTC)
    if not decision <= cutoff <= now or horizon not in HORIZONS:
        raise ValueError("Invalid decision/evaluation cutoff or unsupported horizon")
    _validate_pair(asset, benchmark, asset_series, benchmark_series)
    sessions = forward_return_sessions(asset, benchmark, decision_at=decision, horizon=horizon)
    closes = dict(sessions)
    freeze = sessions[-1][1] + LABEL_FREEZE_DELAY
    report: dict[str, object] = {
        "method": METHOD,
        "calendar_version": version("exchange-calendars"),
        "input_status": "caller_supplied_not_independently_verified",
        "decision_status": "requested_cutoff_not_proof_of_prediction",
        "decision_at": decision.isoformat(),
        "horizon_sessions": horizon,
        "entry_close": sessions[0][1].isoformat(),
        "exit_close": sessions[-1][1].isoformat(),
        "label_freeze": freeze.isoformat(),
        "asset_listing_id": str(asset.listing_id),
        "asset_instrument_id": str(asset.instrument_id),
        "asset_venue": asset.venue_mic,
        "benchmark_listing_id": str(benchmark.listing_id),
        "benchmark_instrument_id": str(benchmark.instrument_id),
        "benchmark_venue": benchmark.venue_mic,
        "currency": asset.currency.code,
        "registry_status": "current_reference_not_historical_universe",
        "dataset": asset_series.dataset,
        "convention": asset_series.convention,
        "asset_coverage_reference": asset_series.coverage_reference,
        "benchmark_coverage_reference": benchmark_series.coverage_reference,
        "asset_return": None,
        "benchmark_return": None,
        "return_spread": None,
    }
    if cutoff < freeze:
        return {**report, "as_of": cutoff.isoformat(), "status": "pending_freeze"}
    a, missing_a, conflicts_a = _versions(asset_series, closes, freeze, now)
    b, missing_b, conflicts_b = _versions(benchmark_series, closes, freeze, now)
    report.update(
        asset_missing=missing_a,
        benchmark_missing=missing_b,
        asset_conflicts=conflicts_a,
        benchmark_conflicts=conflicts_b,
    )
    if conflicts_a or conflicts_b:
        report["status"] = "conflicting_versions"
    elif missing_a or missing_b:
        report["status"] = "incomplete_coverage"
    elif _currency_mismatch(a, asset.currency.code) or _currency_mismatch(
        b, benchmark.currency.code
    ):
        report["status"] = "return_currency_mismatch"
    elif _mixed_index_basis(a, b):
        report["status"] = "mixed_index_basis"
    else:
        returns = _return_spread(a, b)
        if returns is None:
            report["status"] = "unrepresentable_return"
        elif coverage_only:
            report["status"] = "complete_coverage"
        else:
            ar, br, spread = returns
            report.update(
                status="resolved", asset_return=ar, benchmark_return=br, return_spread=spread
            )
    if coverage_only:
        return {
            **report,
            "as_of": cutoff.isoformat(),
            "asset_late_only": _late_sessions(asset_series, missing_a, cutoff),
            "benchmark_late_only": _late_sessions(benchmark_series, missing_b, cutoff),
        }
    report.update(
        asset_observations=[row.model_dump(mode="json") for row in a],
        benchmark_observations=[row.model_dump(mode="json") for row in b],
    )
    # Fixed-vintage content should be identical on repeated inspection after freeze.
    content = json.dumps(report, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return {
        **report,
        "as_of": cutoff.isoformat(),
        "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
    }


def _late_sessions(series: ReturnSeries, missing: list[str], cutoff: datetime) -> list[str]:
    if not missing:
        return []
    missing_days = {date.fromisoformat(day) for day in missing}
    received = {
        row.session
        for row in series.observations
        if row.session in missing_days and utc_timestamp(row.available_at) <= cutoff
    }
    return [day.isoformat() for day in sorted(received)]
