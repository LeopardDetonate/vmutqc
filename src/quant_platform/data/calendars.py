# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Calendar validation independent of data vendors; no inferred or filled bars."""

from collections.abc import Iterable, Sequence
from datetime import date, datetime, timedelta
from functools import lru_cache
from importlib import import_module
from typing import cast

from quant_platform.domain.market_data import Session, utc_timestamp


@lru_cache(maxsize=32)
def expected_sessions(venue: str, start: date, end: date) -> tuple[date, ...]:
    """Reuse immutable session labels for identical venue/range requests in this process."""
    if start > end:
        raise ValueError("Invalid calendar range")
    # The upstream package is untyped; keep its pandas objects at this boundary.
    calendar = import_module("exchange_calendars").get_calendar(
        venue,
        start=str(start - timedelta(days=7)),
        end=str(end + timedelta(days=7)),
    )
    labels = cast(Iterable[datetime], calendar.sessions_in_range(str(start), str(end)))
    return tuple(label.date() for label in labels)


def validate_sessions(sessions: Sequence[Session], expected: Sequence[date]) -> None:
    actual = tuple(session.day for session in sessions)
    if actual != tuple(expected):
        missing = sorted(set(expected) - set(actual))
        extra = sorted(set(actual) - set(expected))
        raise ValueError(
            f"History does not match exchange calendar: {len(missing)} missing, "
            f"{len(extra)} unexpected sessions; first missing: "
            f"{missing[0] if missing else 'none'}. Check date range and provider coverage."
        )


@lru_cache(maxsize=32)
def session_closes(venue: str, start: date, end: date) -> tuple[tuple[date, datetime], ...]:
    """Scheduled exchange closes, not provider receipts or observed execution times."""
    if start > end:
        raise ValueError("Invalid calendar range")
    calendar = import_module("exchange_calendars").get_calendar(
        venue,
        start=str(start - timedelta(days=7)),
        end=str(end + timedelta(days=7)),
    )
    labels = cast(Iterable[datetime], calendar.sessions_in_range(str(start), str(end)))
    # Use native datetimes so closes match the hash semantics of persisted timestamps.
    return tuple(
        (label.date(), utc_timestamp(cast(datetime, calendar.session_close(label).to_pydatetime())))
        for label in labels
    )


def next_nyse_session(after: datetime) -> tuple[datetime, datetime]:
    """Return the first scheduled regular-session interval opening strictly after a cutoff."""
    cutoff = utc_timestamp(after)
    day = cutoff.date()
    last = day + timedelta(days=7)
    calendar = import_module("exchange_calendars").get_calendar(
        "XNYS",
        start=str(day - timedelta(days=7)),
        end=str(last + timedelta(days=7)),
    )
    labels = cast(Iterable[datetime], calendar.sessions_in_range(str(day), str(last)))
    for label in labels:
        opens = utc_timestamp(cast(datetime, calendar.session_open(label).to_pydatetime()))
        if opens > cutoff:
            closes = utc_timestamp(cast(datetime, calendar.session_close(label).to_pydatetime()))
            return opens, closes
    raise ValueError("No scheduled NYSE session opens within the seven-day search window")
