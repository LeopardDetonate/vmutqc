from datetime import UTC, datetime
from uuid import uuid4

import pytest

from quant_platform.data.alpha_vantage import parse_daily_csv
from quant_platform.domain.instruments import ListingId

HEADER = "timestamp,open,high,low,close,volume\n"
ROW = "2026-03-06,10,12,9,11,100\n"
OBSERVED = datetime(2026, 3, 10, 12, tzinfo=UTC)


def test_observed_snapshot() -> None:
    listing_id = ListingId(uuid4())
    bar = parse_daily_csv(HEADER + ROW, listing_id, OBSERVED)[0]
    assert bar.listing_id == listing_id
    assert bar.start == datetime(2026, 3, 6, 5, tzinfo=UTC)
    assert bar.end == datetime(2026, 3, 7, 5, tzinfo=UTC)
    assert bar.available_at == OBSERVED
    assert (bar.open, bar.high, bar.low, bar.close, bar.volume) == (10, 12, 9, 11, 100)


def test_dst_and_skip_current_day() -> None:
    rows = "2026-03-10,10,12,9,11,100\n2026-03-09,10,12,9,11,100\n"
    bars = parse_daily_csv(HEADER + rows, ListingId(uuid4()), OBSERVED)
    assert len(bars) == 1
    assert bars[0].start == datetime(2026, 3, 9, 4, tzinfo=UTC)
    assert bars[0].end == datetime(2026, 3, 10, 4, tzinfo=UTC)


@pytest.mark.parametrize(
    "payload",
    [
        '{"Information":"quota exceeded"}',
        HEADER,
        HEADER + ROW + ROW,
        HEADER + "2026-03-11,10,12,9,11,100\n",
        HEADER + "2026-03-06,10,12,9,11,1.5\n",
        HEADER + "2026-03-06,10,12,9,13,100\n",
        HEADER + "2026-03-10,10,12,9,11,100\n",
    ],
)
def test_reject_invalid_snapshot(payload: str) -> None:
    with pytest.raises(ValueError):
        parse_daily_csv(payload, ListingId(uuid4()), OBSERVED)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ('{"Information":"rate limit reached: SECRET"}', "request limit"),
        ('{"Note":"quota exceeded: SECRET"}', "request limit"),
        ('{"Information":"premium endpoint: SECRET"}', "restricted access"),
        ('{"Information":"invalid API key: SECRET"}', "API key or access"),
        ('{"Error Message":"SECRET"}', "verify the provider symbol"),
        ('{"other":"SECRET"}', "no usable daily CSV"),
    ],
)
def test_provider_diagnostics_do_not_expose_payload(payload: str, expected: str) -> None:
    with pytest.raises(ValueError, match=expected) as exc:
        parse_daily_csv(payload, ListingId(uuid4()), OBSERVED)
    assert "SECRET" not in str(exc.value)
