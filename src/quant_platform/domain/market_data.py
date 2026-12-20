# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Completed market price bars and retrospective session observations."""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from math import isfinite

from quant_platform.domain.instruments import ListingId


def utc_timestamp(timestamp: datetime) -> datetime:
    """Normalize an aware timestamp to UTC; reject ambiguous naive times."""
    if timestamp.utcoffset() is None:
        raise ValueError("Market timestamps must be timezone-aware")
    return timestamp.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class Bar:
    """OHLCV in the listing's currency over [start, end), with data availability."""

    listing_id: ListingId
    start: datetime
    end: datetime
    available_at: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "start", utc_timestamp(self.start))
        object.__setattr__(self, "end", utc_timestamp(self.end))
        object.__setattr__(self, "available_at", utc_timestamp(self.available_at))
        if not self.start < self.end <= self.available_at:
            raise ValueError("Bar must start before end and be available no earlier than end")
        if not all(
            isfinite(price) and price > 0 for price in (self.open, self.high, self.low, self.close)
        ):
            raise ValueError("Bar prices must be finite and positive")
        if not (self.low <= self.open <= self.high and self.low <= self.close <= self.high):
            raise ValueError("Bar open and close must be within its low and high")
        if type(self.volume) is not int or self.volume < 0:
            raise ValueError("Bar volume must be a nonnegative integer")


@dataclass(frozen=True, slots=True)
class Session:
    """Retrospective session, not a claim about historical information availability."""

    day: date
    open: float
    close: float
    dividend: float = 0.0  # Cash entitlement per share on the ex-date, not spendable cash.

    def __post_init__(self) -> None:
        if not all(isfinite(x) and x > 0 for x in (self.open, self.close)):
            raise ValueError("Invalid session prices")
        if not isfinite(self.dividend) or self.dividend < 0:
            raise ValueError("Invalid distribution")
