# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Conservative calendar/number candidates, never automatic claim acceptance."""

import re
from datetime import date, datetime, timedelta
from math import isfinite

from quant_platform.domain.market_data import utc_timestamp

NORMALIZATION_VERSION = "quoted-candidates-v2"
_CURRENCY = r"(USD|CAD)\s+([+-]?\d+(?:\.\d+)?)\s+(million|billion)\b"
_RATE = r"[+-]?\d+(?:\.\d+)?\s*(?:%|percentage points?\b|percent\b|bps\b|basis points?\b)"


def numeric_spans(text: str) -> list[str]:
    """Explicit lexical spans for model context, not parsed claims or units inferred from prose."""
    pattern = rf"(?<![\w.])(?:{_CURRENCY}|{_RATE})"
    return [match.group(0) for match in re.finditer(pattern, text, re.I)][:6]


_MONTHS = {
    name: i
    for i, name in enumerate(
        (
            "january",
            "february",
            "march",
            "april",
            "may",
            "june",
            "july",
            "august",
            "september",
            "october",
            "november",
            "december",
        ),
        1,
    )
}


def period_candidate(text: str, published: datetime | None = None) -> dict[str, str] | None:
    """Explicit calendar dates/quarters and month/year candidates; fiscal periods abstain."""
    phrase = text.strip().casefold()
    year: int
    month: int | None = None
    months = 1
    basis = "explicit calendar period; confirm meaning"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", phrase):
        try:
            start = date.fromisoformat(phrase)
        except ValueError:
            return None
        if not 1900 <= start.year < 9999:
            return None
        return {
            "start": start.isoformat(),
            "end": (start + timedelta(days=1)).isoformat(),
            "basis": basis,
        }
    match = re.fullmatch(r"(\d{4})(?:-(\d{2}))?", phrase)
    if match:
        year = int(match[1])
        month = int(match[2]) if match[2] else None
    elif quarter := re.fullmatch(r"calendar q([1-4]) (\d{4})", phrase):
        year, month = int(quarter[2]), 3 * (int(quarter[1]) - 1) + 1
        months = 3
    elif named := re.fullmatch(r"([a-z]+) (\d{4})", phrase):
        if named[1] not in _MONTHS:
            return None
        month, year = _MONTHS[named[1]], int(named[2])
    elif relative := re.fullmatch(r"(last|this|next) (?:calendar )?(month|year)", phrase):
        if published is None:
            return None
        anchor = utc_timestamp(published).date()
        shift = {"last": -1, "this": 0, "next": 1}[relative[1]]
        year = anchor.year
        if relative[2] == "year":
            year += shift
        else:
            year, zero = divmod(year * 12 + anchor.month - 1 + shift, 12)
            month = zero + 1
        basis = "calendar assumption from reported publication time; verify speaker and calendar"
    else:
        return None
    if not 1900 <= year < 9999 or (month is not None and not 1 <= month <= 12):
        return None
    start = date(year, month or 1, 1)
    if month is None:
        end = date(year + 1, 1, 1)
    else:
        end_year, end_month = divmod(year * 12 + month - 1 + months, 12)
        end = date(end_year, end_month + 1, 1)
    return {"start": start.isoformat(), "end": end.isoformat(), "basis": basis}


def numeric_candidate(text: str) -> dict[str, float | str] | None:
    """Explicit units and currency scales only; no inferred level/change or metric."""
    currency = re.fullmatch(_CURRENCY, text.strip(), re.I)
    if currency:
        value = float(currency[2]) * (1000 if currency[3].casefold() == "billion" else 1)
        if not isfinite(value) or abs(value) > 1e12:
            return None
        return {
            "value": value,
            "unit": currency[1].casefold() + "_millions",
            "basis": "explicit currency and scale converted to millions; verify metric and period",
        }
    match = re.fullmatch(
        r"([+-]?\d+(?:\.\d+)?)(?:\s*(%|percent|percentage points?|bps|basis points?))?",
        text.strip().casefold(),
    )
    if not match:
        return None
    value = float(match[1])
    if not isfinite(value) or abs(value) > 1e12:
        return None
    suffix = match[2] or ""
    unit = (
        "percent"
        if suffix in ("%", "percent")
        else "percentage_points"
        if suffix.startswith("percentage point")
        else "basis_points"
        if suffix
        else "unspecified"
    )
    return {"value": value, "unit": unit, "basis": "quoted number; verify metric and meaning"}


# Small explicit lexicon, not geopolitical inference. Short codes are case-sensitive.
_REGION_NAMES = re.compile(
    r"\b(?:United States|United Kingdom|South Korea|New Zealand|European Union|"
    r"eurozone|Canada|Japan|China|India|Germany|France|Italy|Spain|Australia|Brazil|"
    r"Mexico|Switzerland|Sweden|Norway|Denmark|Indonesia|Taiwan|Singapore)\b",
    re.I,
)
_REGION_CODES = re.compile(r"\b(?:US|UK|EU)\b")
_REPORT_PREFIX = re.compile(
    r"^(?P<speaker>[\w][\w .’'-]{0,79}?)\s+"
    r"(?:expects?|forecasts?|projects?|predicts?|reports?|says?|said)\s+",
    re.I,
)


def identity_candidates(quote: str, scope: str, entity: str) -> dict[str, str]:
    """Review-only literal candidates; no account identification or identity merging."""
    result: dict[str, str] = {}
    if scope == "global":
        regions = {
            match.group(0).casefold(): match.group(0)
            for pattern in (_REGION_NAMES, _REGION_CODES)
            for match in pattern.finditer(quote)
        }
        if len(regions) == 1:
            result["region"] = next(iter(regions.values()))
    prefix = _REPORT_PREFIX.match(quote)
    if prefix is not None:
        speaker = prefix["speaker"].strip()
        if speaker.casefold() != entity.casefold():
            result["reporting_prefix"] = speaker
    return result
