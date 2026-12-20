# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
from datetime import date, datetime

import pytest

from quant_platform.data.calendars import expected_sessions, next_nyse_session, validate_sessions
from quant_platform.domain.market_data import Session


def test_us_holiday_and_extraordinary_closure() -> None:
    # Carter national day of mourning (Jan 9, 2025); weekend excluded too.
    days = expected_sessions("XNYS", date(2025, 1, 7), date(2025, 1, 12))
    assert days == (date(2025, 1, 7), date(2025, 1, 8), date(2025, 1, 10))
    sessions = tuple(Session(day, 100, 101) for day in days)
    validate_sessions(sessions, days)
    with pytest.raises(ValueError, match="1 missing"):
        validate_sessions(sessions[1:], days)
    with pytest.raises(ValueError, match="unexpected"):
        validate_sessions((*sessions, Session(date(2025, 1, 11), 100, 101)), days)
    with pytest.raises(ValueError):
        validate_sessions(tuple(reversed(sessions)), days)


def test_reuses_only_identical_calendar_ranges() -> None:
    start, end = date(2025, 1, 7), date(2025, 1, 12)
    first = expected_sessions("XNYS", start, end)
    assert expected_sessions("XNYS", start, end) is first
    assert expected_sessions("XNYS", start, date(2025, 1, 8)) == first[:2]


def test_session_closes_respect_early_close_and_dst() -> None:
    from quant_platform.data.calendars import session_closes

    early = session_closes("XNYS", date(2025, 7, 3), date(2025, 7, 4))
    assert len(early) == 1
    assert early[0][1].isoformat() == "2025-07-03T17:00:00+00:00"
    winter = session_closes("XNYS", date(2025, 1, 8), date(2025, 1, 9))
    assert len(winter) == 1
    assert winter[0][1].isoformat() == "2025-01-08T21:00:00+00:00"


def test_session_close_matches_persisted_datetime_as_a_key() -> None:
    from quant_platform.data.calendars import session_closes

    day = date(2026, 1, 6)
    ((_, close),) = session_closes("XNYS", day, day)
    recorded_close = datetime.fromisoformat("2026-01-06T21:00:00+00:00")
    assert type(close) is datetime
    assert {close: day}[recorded_close] == day


def test_next_nyse_session_respects_early_close_and_excludes_open_at_submission() -> None:
    opens, closes = next_nyse_session(datetime.fromisoformat("2025-07-03T09:29:59-04:00"))
    assert type(opens) is datetime
    assert type(closes) is datetime
    assert opens.isoformat() == "2025-07-03T13:30:00+00:00"
    assert closes.isoformat() == "2025-07-03T17:00:00+00:00"
    next_open, next_close = next_nyse_session(opens)
    assert next_open.isoformat() == "2025-07-07T13:30:00+00:00"
    assert next_close.isoformat() == "2025-07-07T20:00:00+00:00"
