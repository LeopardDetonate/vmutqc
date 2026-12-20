# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Decision-time coverage for predeclared ALFRED series in a return cohort."""

from datetime import date, datetime
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from quant_platform.data.alfred import (
    MAX_CHECKS,
    MAX_RECEIPTS,
    VintageCheck,
    VintageSelection,
    select_vintage_observations,
    vintage_set_digest,
)
from quant_platform.domain.market_data import utc_timestamp

METHOD = "cohort_alfred_coverage_v1"
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class MacroDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    decision_at: datetime
    vintage: date
    period: date


class MacroSeries(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    series: str
    checks: Annotated[tuple[MacroDecision, ...], Field(min_length=1, max_length=MAX_CHECKS)]

    def ordered_checks(self) -> list[VintageCheck]:
        return sorted(
            (
                VintageCheck(self.series, row.vintage, row.period, row.decision_at)
                for row in self.checks
            ),
            key=lambda row: row.decision_at,
        )


class CohortMacro(MacroSeries):
    known_at: datetime
    receipts: Annotated[tuple[Digest, ...], Field(min_length=1, max_length=MAX_RECEIPTS)]
    set_digest: Digest
    include_observations: bool = False
    additional_series: Annotated[tuple[MacroSeries, ...], Field(max_length=1)] = Field(
        default=(), exclude_if=lambda series: not series
    )

    def plan(self, decisions: list[datetime]) -> dict[str, object]:
        known_at = utc_timestamp(self.known_at)
        series = (self, *self.additional_series)
        if len({item.series for item in series}) != len(series):
            raise ValueError("Duplicate cohort macro series")
        check_sets = [item.ordered_checks() for item in series]
        if sum(map(len, check_sets)) > MAX_CHECKS:
            raise ValueError("Too many cohort macro checks")
        for checks in check_sets:
            if [row.decision_at for row in checks] != decisions:
                raise ValueError("Require exactly one macro check per cohort decision and series")
            if any(
                row.decision_at > known_at or row.vintage > row.decision_at.date() for row in checks
            ):
                raise ValueError("Invalid cohort macro cutoff or vintage")
        if vintage_set_digest(list(self.receipts), known_at=known_at) != self.set_digest:
            raise ValueError("ALFRED receipt set digest mismatch")
        series_plans: list[dict[str, object]] = [
            {
                "series": item.series,
                "checks": [
                    {
                        "decision_at": row.decision_at.isoformat(),
                        "vintage": row.vintage.isoformat(),
                        "period": row.period.isoformat(),
                    }
                    for row in checks
                ],
            }
            for item, checks in zip(series, check_sets, strict=True)
        ]
        plan: dict[str, object] = {
            "method": METHOD,
            "known_at": known_at.isoformat(),
            "set_digest": self.set_digest,
            **series_plans[0],
        }
        if self.additional_series:
            plan["additional_series"] = series_plans[1:]
        if self.include_observations:
            plan["observation_method"] = "exact_decision_known_percent_v1"
        return plan

    def select(self, archive: Path) -> dict[datetime, list[tuple[VintageCheck, VintageSelection]]]:
        checks = sorted(
            (check for item in (self, *self.additional_series) for check in item.ordered_checks()),
            key=lambda row: (row.decision_at, row.series),
        )
        selections = select_vintage_observations(
            archive,
            list(self.receipts),
            known_at=self.known_at,
            set_digest=self.set_digest,
            checks=checks,
        )
        by_decision: dict[datetime, list[tuple[VintageCheck, VintageSelection]]] = {}
        for check, selection in zip(checks, selections, strict=True):
            by_decision.setdefault(check.decision_at, []).append((check, selection))
        return by_decision
