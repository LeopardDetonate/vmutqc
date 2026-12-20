"""Bounded SEC Company Facts extraction, preserving exact concepts and filing lineage."""

import json
import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import cast

from quant_platform.objective_metrics import SEC_METRICS

FORMS = frozenset({"10-K", "10-K/A", "10-Q", "10-Q/A"})
MAX_BYTES = 12_000_000


@dataclass(frozen=True, slots=True)
class FinancialFact:
    concept: str
    factor: str
    metric: str
    currency: str
    start: date
    end: date  # exclusive
    value: Decimal  # original currency units
    filed: date
    accession: str
    form: str


def object_fields(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("Invalid Company Facts response object")
    return cast(dict[str, object], value)


def parse_company_facts(raw: bytes, cik: int, today: date) -> list[FinancialFact]:
    """Select latest unambiguous filed observation per exact concept/unit/period.

    Bounded to periods ending in the preceding 400 days; no inferred quarters,
    currencies, filing release timestamps or fiscal-calendar conversions.
    """
    if len(raw) > MAX_BYTES:
        raise ValueError("Company Facts response exceeds configured limit")
    payload = object_fields(json.loads(raw, parse_float=Decimal))
    if type(payload.get("cik")) is not int or payload.get("cik") != cik:
        raise ValueError("Company Facts issuer identity mismatch")
    facts = object_fields(object_fields(payload.get("facts")).get("us-gaap", {}))
    grouped: dict[tuple[str, str, date, date], list[FinancialFact]] = {}
    for concept, (factor, metric, duration) in SEC_METRICS.items():
        if concept not in facts:
            continue
        units = object_fields(object_fields(facts[concept]).get("units"))
        for currency in ("USD", "CAD"):
            values = units.get(currency, [])
            if not isinstance(values, list):
                raise ValueError("Invalid Company Facts units")
            for value in cast(list[object], values):
                row = object_fields(value)
                form = row.get("form")
                accession = row.get("accn")
                if not isinstance(form, str) or form not in FORMS:
                    continue
                if not isinstance(accession, str) or not re.fullmatch(
                    r"\d{10}-\d{2}-\d{6}", accession
                ):
                    continue
                try:
                    end_day = date.fromisoformat(str(row.get("end")))
                    filed = date.fromisoformat(str(row.get("filed")))
                    if not today - timedelta(days=400) <= end_day < today:
                        continue
                    if not end_day <= filed <= today:
                        continue
                    if duration != ("start" in row):
                        continue
                    start = date.fromisoformat(str(row["start"])) if duration else end_day
                    end = end_day + timedelta(days=1)
                    if not 1 <= (end - start).days <= 400:
                        continue
                except (ValueError, OverflowError):
                    continue
                number = row.get("val")
                if isinstance(number, bool) or not isinstance(number, (int, Decimal)):
                    continue
                amount = Decimal(number)
                if not amount.is_finite() or abs(amount) > Decimal("1e18"):
                    continue
                item = FinancialFact(
                    concept, factor, metric, currency, start, end, amount, filed, accession, form
                )
                grouped.setdefault((concept, currency, start, end), []).append(item)
    result: list[FinancialFact] = []
    for rows in grouped.values():
        latest = max(row.filed for row in rows)
        current = [row for row in rows if row.filed == latest]
        # Company Facts has filing dates, not intraday order. Abstain if the
        # newest date contains conflicting values; never fall back to older data.
        if len({row.value for row in current}) == 1:
            result.append(max(current, key=lambda row: row.accession))
    if len(result) > 160:
        raise ValueError("Company Facts target count exceeds bounded extraction limit")
    return sorted(result, key=lambda row: (row.end, row.concept, row.currency, row.start))
