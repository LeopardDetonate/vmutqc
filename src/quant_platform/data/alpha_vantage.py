# free signals: https://194-242-56-10.sslip.io/m/gh
"""Import observed daily OHLCV snapshots from Alpha Vantage."""

import argparse
import csv
import json
import os
from datetime import UTC, date, datetime, time, timedelta
from io import StringIO
from pathlib import Path
from typing import cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen
from uuid import UUID
from zoneinfo import ZoneInfo

from quant_platform.data.imports import DailySnapshot, ImportRejected, import_daily
from quant_platform.domain.instruments import ListingId
from quant_platform.domain.market_data import Bar, utc_timestamp

DATASET = "alpha-vantage:daily:raw:eastern-calendar-day"
_EASTERN = ZoneInfo("America/New_York")
_HEADER = ["timestamp", "open", "high", "low", "close", "volume"]


def _response_error(payload: str) -> ImportRejected:
    """Classify known provider responses without returning provider text or URLs."""
    try:
        decoded: object = json.loads(payload)
    except ValueError:
        decoded = None
    if isinstance(decoded, dict):
        fields = cast(dict[str, object], decoded)
        message = " ".join(
            str(fields.get(key, "")) for key in ("Note", "Information", "Error Message")
        ).lower()
        limit_terms = ("rate limit", "call frequency", "requests per day", "quota exceeded")
        if any(term in message for term in limit_terms):
            return ImportRejected("Alpha Vantage reports a request limit; pause and retry later.")
        if "premium" in message and ("endpoint" in message or "subscription" in message):
            return ImportRejected("Alpha Vantage reports restricted access; check your plan.")
        if "api key" in message or "apikey" in message:
            return ImportRejected("Alpha Vantage reports an API key or access issue; check .env.")
        if "Error Message" in fields:
            return ImportRejected("Alpha Vantage rejected the request; verify the provider symbol.")
    return ImportRejected("Alpha Vantage returned no usable daily CSV; check provider access.")


def parse_daily_csv(payload: str, listing_id: ListingId, observed_at: datetime) -> list[Bar]:
    """Use local calendar-day intervals, not inferred exchange session times."""
    observed_at = utc_timestamp(observed_at)
    today = observed_at.astimezone(_EASTERN).date()
    rows = csv.reader(StringIO(payload), strict=True)
    if next(rows, None) != _HEADER:
        raise _response_error(payload)
    bars: list[Bar] = []
    seen: set[date] = set()
    for day_text, open_, high, low, close, volume in rows:
        day = date.fromisoformat(day_text)
        if day in seen or day > today:
            raise ValueError("Duplicate or future trading date")
        seen.add(day)
        if day == today:
            continue  # The calendar-day interval is not yet complete.
        start = datetime.combine(day, time.min, _EASTERN)
        end = datetime.combine(day + timedelta(days=1), time.min, _EASTERN)
        bars.append(
            Bar(
                listing_id,
                start,
                end,
                observed_at,
                float(open_),
                float(high),
                float(low),
                float(close),
                int(volume),
            )
        )
    if not bars:
        raise ValueError("No completed daily bars returned")
    return bars


def download_daily(symbol: str, api_key: str) -> tuple[str, datetime]:
    """Fetch one compact response; do not expose credentials in error messages."""
    query = urlencode(
        {
            "function": "TIME_SERIES_DAILY",
            "symbol": symbol,
            "outputsize": "compact",
            "datatype": "csv",
            "apikey": api_key,
        }
    )
    try:
        with urlopen(f"https://www.alphavantage.co/query?{query}", timeout=30) as response:
            payload: bytes = response.read(1_000_001)
    except HTTPError as exc:
        if exc.code == 429:
            raise ImportRejected("Alpha Vantage HTTP 429; pause and retry later.") from None
        if exc.code in (401, 403):
            raise ImportRejected("Alpha Vantage denied access; check your key and plan.") from None
        raise ImportRejected("Alpha Vantage returned an HTTP error; retry later.") from None
    except (URLError, TimeoutError):
        raise ImportRejected("Alpha Vantage connection failed; check network access.") from None
    observed_at = datetime.now(UTC)
    if len(payload) > 1_000_000:
        raise ValueError("Unexpectedly large API response")
    return payload.decode("utf-8-sig"), observed_at


class AlphaVantage:
    name = "alpha-vantage"
    dataset = DATASET
    daily_limit = 25  # Local conservative cap; requests outside this platform are unknown.

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key

    def fetch(self, symbol: str, listing_id: ListingId) -> DailySnapshot:
        payload, observed_at = download_daily(symbol, self._api_key)
        return DailySnapshot(
            payload, observed_at, parse_daily_csv(payload, listing_id, observed_at), ".csv"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("symbol", help="Provider symbol (e.g. IBM or SHOP.TRT)")
    parser.add_argument("listing_id", type=UUID, help="Existing stable listing UUID")
    parser.add_argument("--db", type=Path, default=Path("data/market.sqlite"))
    args = parser.parse_args()
    symbol = cast(str, args.symbol)
    listing_id = ListingId(cast(UUID, args.listing_id))
    db = cast(Path, args.db)
    api_key = os.environ.get("ALPHA_VANTAGE_API_KEY")
    if not api_key:
        parser.error("Set ALPHA_VANTAGE_API_KEY in the environment")
    try:
        inserted, observed_at = import_daily(AlphaVantage(api_key), symbol, listing_id, db)
    except ImportRejected as exc:
        parser.exit(1, f"{exc}\n")
    except (ValueError, RuntimeError, csv.Error, OSError) as exc:
        # Provider error payloads and URL details are intentionally not logged.
        parser.exit(1, f"Import failed ({type(exc).__name__}); check API access and input.\n")
    print(f"Stored {inserted} observed bars for {symbol}; cutoff {observed_at.isoformat()}")


if __name__ == "__main__":
    main()
