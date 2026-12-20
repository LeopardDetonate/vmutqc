# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Verify and join existing prospective financial captures in offline research."""

import hashlib
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated, Literal, Self, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from quant_platform.company_features import (
    BATCH_VERSION,
    FEATURE_VERSION,
    FINANCIAL_RATIOS,
    MAX_BATCH_COMPANIES,
    financial_content_sha256,
    financial_ratio,
)
from quant_platform.domain.market_data import utc_timestamp
from quant_platform.feature_snapshots import METHOD as CAPTURE_METHOD
from quant_platform.objective_metrics import SEC_METRICS
from quant_platform.research_inputs import read_research_json

MAX_SNAPSHOT_BYTES = 2_000_000
JOIN_METHOD = "same_utc_cutoff_day_predecision_financial_capture_v1"
_DURATION = {metric: duration for _, metric, duration in SEC_METRICS.values()}


class _CaptureModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class FinancialMeasurement(_CaptureModel):
    value: FiniteFloat
    known: datetime
    source: Annotated[str, Field(min_length=1)]
    evidence: Annotated[str, Field(min_length=1)]


class FinancialPeriod(_CaptureModel):
    start: date
    end: date
    unit: Literal["usd_millions", "cad_millions"]
    measurements: Annotated[
        dict[str, FinancialMeasurement], Field(min_length=1, max_length=len(_DURATION))
    ]
    ratios: Annotated[dict[str, FiniteFloat], Field(max_length=len(FINANCIAL_RATIOS))]


class CompanyFinancials(_CaptureModel):
    method: str
    as_of: datetime
    status: Literal["complete", "no_measurements", "capacity_exceeded"]
    conflicts: Annotated[int, Field(ge=0)]
    has_more: bool = False
    periods: Annotated[tuple[FinancialPeriod, ...], Field(max_length=24)]


@dataclass(frozen=True)
class FinancialRatioSelection:
    ratio: str
    unit: str
    min_days: int
    max_days: int

    def __post_init__(self) -> None:
        if self.ratio not in FINANCIAL_RATIOS or self.unit not in {
            "usd_millions",
            "cad_millions",
        }:
            raise ValueError("Unsupported financial ratio or unit")
        if not 2 <= self.min_days <= self.max_days:
            raise ValueError("Invalid financial duration bounds")

    def design(self) -> dict[str, object]:
        return {
            "method": "unique_latest_matching_period_v1",
            "ratio": self.ratio,
            "unit": self.unit,
            "min_days": self.min_days,
            "max_days": self.max_days,
        }

    def select(self, company: CompanyFinancials) -> FinancialPeriod | None:
        if company.conflicts:
            return None
        candidates = [
            period
            for period in company.periods
            if period.unit == self.unit
            and self.min_days <= (period.end - period.start).days <= self.max_days
        ]
        if not candidates:
            return None
        latest_end = max(period.end for period in candidates)
        if company.has_more:
            ends = [period.end for period in company.periods]
            # The writer keeps the newest periods first. An omitted period could
            # share the oldest retained period's end date.
            if ends != sorted(ends, reverse=True) or latest_end == ends[-1]:
                return None
        latest = [period for period in candidates if period.end == latest_end]
        if len(latest) != 1 or self.ratio not in latest[0].ratios:
            return None
        return latest[0]


class FinancialBatch(_CaptureModel):
    method: str
    feature_method: str
    as_of: datetime
    requested_at: datetime
    content_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    universe: Literal["explicit_current_registry_not_historical"]
    companies: Annotated[
        dict[UUID, CompanyFinancials], Field(min_length=1, max_length=MAX_BATCH_COMPANIES)
    ]


class FinancialCapture(_CaptureModel):
    method: str
    captured_at: datetime
    batch: FinancialBatch

    @model_validator(mode="after")
    def validate_capture(self) -> Self:
        batch = self.batch
        cutoff = utc_timestamp(batch.as_of)
        requested = utc_timestamp(batch.requested_at)
        captured = utc_timestamp(self.captured_at)
        if (
            self.method != CAPTURE_METHOD
            or batch.method != BATCH_VERSION
            or batch.feature_method not in {"exact-period-ratios-v1", FEATURE_VERSION}
            or not cutoff <= requested <= captured <= datetime.now(UTC)
        ):
            raise ValueError("Invalid financial capture method or timestamps")
        for company in batch.companies.values():
            if (
                company.method != batch.feature_method
                or utc_timestamp(company.as_of) != cutoff
                or bool(company.periods) != (company.status == "complete")
            ):
                raise ValueError("Inconsistent company financial projection")
            keys = {(p.start, p.end, p.unit) for p in company.periods}
            if len(keys) != len(company.periods):
                raise ValueError("Duplicate financial reporting period")
            for period in company.periods:
                if period.start >= period.end or period.end > cutoff.date():
                    raise ValueError("Invalid financial reporting period")
                duration = (period.end - period.start).days > 1
                for metric, measurement in period.measurements.items():
                    if (
                        _DURATION.get(metric) != duration
                        or (
                            batch.feature_method == "exact-period-ratios-v1"
                            and metric == "reported_revenues"
                        )
                        or utc_timestamp(measurement.known) > cutoff
                    ):
                        raise ValueError("Invalid captured financial measurement")
                for name, value in period.ratios.items():
                    operands = FINANCIAL_RATIOS.get(name)
                    if operands is None or (
                        batch.feature_method == "exact-period-ratios-v1"
                        and operands[1] == "reported_revenues"
                    ):
                        raise ValueError("Unsupported captured financial ratio")
                    a, b = (period.measurements.get(metric) for metric in operands)
                    if (
                        a is None
                        or b is None
                        or financial_ratio(a.value, b.value, a.source, b.source) != value
                    ):
                        raise ValueError("Financial ratio disagrees with captured operands")

        return self


def read_financial_capture(path: Path) -> tuple[FinancialCapture, str]:
    raw, parsed = read_research_json(
        path, max_bytes=MAX_SNAPSHOT_BYTES, input_name="financial capture"
    )
    capture = FinancialCapture.model_validate_json(raw)
    # The schema has validated the envelope and batch. Hash the original
    # fields with the writer’s canonicalization before schema normalization.
    batch = cast(dict[str, object], cast(dict[str, object], parsed)["batch"])
    companies = cast(dict[str, object], batch["companies"])
    if set(companies) != {str(instrument) for instrument in capture.batch.companies}:
        raise ValueError("Require canonical financial instrument IDs")
    payload = {
        key: value for key, value in batch.items() if key not in {"requested_at", "content_sha256"}
    }
    if financial_content_sha256(payload) != capture.batch.content_sha256:
        raise ValueError("Financial capture content digest mismatch")
    return capture, hashlib.sha256(raw).hexdigest()
