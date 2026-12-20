# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from typing import cast
from uuid import uuid4

import pytest

from quant_platform.domain.instruments import ListingId
from quant_platform.domain.market_data import Bar


@pytest.fixture
def bar() -> Bar:
    start = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    end = start + timedelta(hours=6, minutes=30)
    return Bar(ListingId(uuid4()), start, end, end, 100.0, 110.0, 95.0, 105.0, 1000)


def test_valid_bar(bar: Bar) -> None:
    assert bar.low <= bar.close <= bar.high
    assert bar.end == bar.available_at
    assert replace(bar, volume=0).volume == 0


def test_normalizes_timestamps(bar: Bar) -> None:
    eastern = timezone(timedelta(hours=-5))
    assert (
        replace(
            bar,
            start=bar.start.astimezone(eastern),
            end=bar.end.astimezone(eastern),
            available_at=bar.available_at.astimezone(eastern),
        )
        == bar
    )
    assert replace(bar, start=bar.start.astimezone(eastern)).start.tzinfo is UTC


@pytest.mark.parametrize("field", ["start", "end", "available_at"])
def test_naive_timestamp_rejected(bar: Bar, field: str) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        replace(bar, **{field: bar.start.replace(tzinfo=None)})


def test_invalid_interval_rejected(bar: Bar) -> None:
    with pytest.raises(ValueError, match="start before"):
        replace(bar, start=bar.end)
    with pytest.raises(ValueError, match="start before"):
        replace(bar, start=bar.end + timedelta(seconds=1))


def test_premature_availability_rejected(bar: Bar) -> None:
    with pytest.raises(ValueError, match="available no earlier"):
        replace(bar, available_at=bar.end - timedelta(microseconds=1))


def test_late_availability_allowed(bar: Bar) -> None:
    later = bar.end + timedelta(days=2)
    assert replace(bar, available_at=later).available_at == later


@pytest.mark.parametrize("field", ["open", "high", "low", "close"])
@pytest.mark.parametrize("price", [0.0, -1.0, float("nan"), float("inf"), -float("inf")])
def test_invalid_price_rejected(bar: Bar, field: str, price: float) -> None:
    with pytest.raises(ValueError, match="finite and positive"):
        replace(bar, **{field: price})


@pytest.mark.parametrize("field", ["open", "close"])
@pytest.mark.parametrize("price", [94.0, 111.0])
def test_price_outside_range_rejected(bar: Bar, field: str, price: float) -> None:
    with pytest.raises(ValueError, match="within its low and high"):
        replace(bar, **{field: price})


def test_reversed_range_rejected(bar: Bar) -> None:
    with pytest.raises(ValueError, match="within its low and high"):
        replace(bar, low=120.0)


@pytest.mark.parametrize("volume", [-1, 1.5, True])
def test_invalid_volume_rejected(bar: Bar, volume: object) -> None:
    with pytest.raises(ValueError, match="nonnegative integer"):
        replace(bar, volume=cast(int, volume))
