# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Temporary, in-memory US daily ETF research from Massive (no archive or ledger)."""

import json
import os
import re
from datetime import UTC, date, datetime, timedelta
from typing import cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from quant_platform.data.calendars import expected_sessions, validate_sessions
from quant_platform.domain.market_data import Session

_EASTERN = ZoneInfo("America/New_York")


def _rows(
    path: str,
    parameters: dict[str, str],
    key: str,
    *,
    raw_ticker: str | None = None,
) -> list[dict[str, object]]:
    # Fixed host, key in header (not URL), bounded response, no pagination assumptions.
    request = Request(
        f"https://api.massive.com{path}?{urlencode(parameters)}",
        headers={"Accept": "application/json"},
    )
    request.add_unredirected_header("Authorization", f"Bearer {key}")
    try:
        with urlopen(request, timeout=30) as response:
            raw: bytes = response.read(4_000_001)
    except HTTPError as exc:
        if exc.code in (401, 403):
            raise ValueError("Massive denied access; verify key, plan and history range") from None
        if exc.code == 429:
            raise ValueError("Massive rate limit; retry later") from None
        raise ValueError("Massive HTTP request failed") from None
    except (URLError, TimeoutError, OSError):
        raise ValueError("Massive network request failed") from None
    if len(raw) > 4_000_000:
        raise ValueError("Massive response exceeds research limit")
    try:
        payload: object = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError
        obj = cast(dict[str, object], payload)
        if obj.get("status") not in ("OK", "DELAYED") or obj.get("next_url"):
            raise ValueError
        if raw_ticker is not None and (
            obj.get("ticker") != raw_ticker or obj.get("adjusted") is not False
        ):
            raise ValueError
        results = obj.get("results")
        if not isinstance(results, list) or any(
            not isinstance(row, dict) for row in cast(list[object], results)
        ):
            raise ValueError
        return cast(list[dict[str, object]], results)
    except (ValueError, UnicodeError):
        raise ValueError(
            "Massive response invalid or paginated; shorten range or check access"
        ) from None


def _number(row: dict[str, object], key: str) -> float:
    value = row.get(key)
    if type(value) not in (float, int):
        raise ValueError("Missing or invalid numeric field in Massive response")
    return float(cast(float | int, value))


def parse_sessions(
    bars: list[dict[str, object]],
    dividends: list[dict[str, object]],
    splits: list[dict[str, object]],
    start: date,
    end: date,
) -> tuple[Session, ...]:
    """Reject splits rather than silently model share conversions incorrectly."""
    if splits:
        raise ValueError("Split or stock distribution in range; choose a split-free history")
    amounts: dict[date, float] = {}
    seen: set[str] = set()
    for row in dividends:
        identity = row.get("id")
        if not isinstance(identity, str) or identity in seen:
            raise ValueError("Missing or duplicate distribution identity")
        seen.add(identity)
        day = date.fromisoformat(str(row.get("ex_dividend_date")))
        amount = _number(row, "cash_amount")
        if not start <= day <= end or not 0 <= amount < float("inf"):
            raise ValueError("Invalid dividend date or amount")
        currency = row.get("currency")
        if currency is not None and currency != "USD":
            raise ValueError("Non-USD distribution is not supported")
        amounts[day] = amounts.get(day, 0.0) + amount
    sessions: list[Session] = []
    for row in bars:
        day = datetime.fromtimestamp(_number(row, "t") / 1000, UTC).astimezone(_EASTERN).date()
        if not start <= day <= end or day.weekday() >= 5 or _number(row, "v") <= 0:
            raise ValueError("Unexpected date or nontrading bar in Massive response")
        sessions.append(Session(day, _number(row, "o"), _number(row, "c"), amounts.pop(day, 0)))
    if (
        not sessions
        or amounts
        or any(a.day >= b.day for a, b in zip(sessions, sessions[1:], strict=False))
    ):
        raise ValueError("Missing sessions, unordered bars or unmatched distributions")
    if (sessions[0].day - start).days > 7 or (end - sessions[-1].day).days > 7:
        raise ValueError("Daily history does not cover requested range")
    if any((b.day - a.day).days > 7 for a, b in zip(sessions, sessions[1:], strict=False)):
        raise ValueError("Large gap in daily observations; verify coverage")
    return tuple(sessions)


def fetch_sessions(symbol: str, start: date, end: date) -> tuple[tuple[Session, ...], datetime]:
    """Explicit research request only; deliberately outside persistent import/backups."""
    now = datetime.now(UTC)
    key = os.environ.get("MASSIVE_API_KEY")
    expiry = os.environ.get("MASSIVE_RESEARCH_UNTIL")
    if not key:
        raise ValueError("Set MASSIVE_API_KEY in .env and restart the platform")
    cutoff = date.fromisoformat(expiry) if expiry else None
    if cutoff is not None and now.date() >= cutoff:
        raise ValueError("Temporary Massive research access has ended; review your entitlement")
    if re.fullmatch(r"[A-Z][A-Z0-9.]{0,9}", symbol) is None:
        raise ValueError("Enter a verified US-listed ETF symbol")
    if (
        not timedelta(0) < end - start <= timedelta(days=1826)
        or end >= now.astimezone(_EASTERN).date()
    ):
        raise ValueError("Use a completed daily range of at most five years")
    bars = _rows(
        f"/v2/aggs/ticker/{symbol}/range/1/day/{start}/{end}",
        {"adjusted": "false", "sort": "asc", "limit": "5000"},
        key,
        raw_ticker=symbol,
    )
    dividends = _rows(
        "/stocks/v1/dividends",
        {
            "ticker": symbol,
            "ex_dividend_date.gte": str(start),
            "ex_dividend_date.lte": str(end),
            "limit": "1000",
        },
        key,
    )
    splits = _rows(
        "/stocks/v1/splits",
        {
            "ticker": symbol,
            "execution_date.gte": str(start),
            "execution_date.lte": str(end),
            "limit": "1000",
        },
        key,
    )
    if any(row.get("ticker") != symbol for row in dividends + splits):
        raise ValueError("Corporate action does not match requested symbol")
    observed = datetime.now(UTC)
    if cutoff is not None and observed.date() >= cutoff:
        raise ValueError("Temporary Massive research access has ended")
    sessions = parse_sessions(bars, dividends, splits, start, end)
    # These US broad-market ETFs share the XNYS regular-session calendar.
    validate_sessions(sessions, expected_sessions("XNYS", start, end))
    return sessions, observed
