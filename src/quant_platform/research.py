# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Exploratory price histories, with explicit source and information cutoff."""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from math import isfinite

from quant_platform.data.bars import BarStore
from quant_platform.domain.instruments import ListingId
from quant_platform.domain.market_data import Bar, utc_timestamp


@dataclass(frozen=True, slots=True)
class PriceHistory:
    dataset: str
    listing_id: ListingId
    start: datetime
    end: datetime
    as_of: datetime
    bars: tuple[Bar, ...]

    def __post_init__(self) -> None:
        start, end, cutoff = map(utc_timestamp, (self.start, self.end, self.as_of))
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)
        object.__setattr__(self, "as_of", cutoff)
        if not self.dataset or self.dataset != self.dataset.strip() or start >= end:
            raise ValueError("Invalid history dataset or interval")
        if any(
            bar.listing_id != self.listing_id
            or not (start <= bar.start < bar.end <= end and bar.available_at <= cutoff)
            for bar in self.bars
        ):
            raise ValueError("Bar outside history identity, interval or cutoff")
        if any(a.end > b.start for a, b in zip(self.bars, self.bars[1:], strict=False)):
            raise ValueError("Overlapping bars or unordered bars in research dataset")

    def close_changes(self) -> tuple[float, ...]:
        """Fractional raw close changes between observed bars, not total returns."""
        changes = tuple(
            current.close / previous.close - 1
            for previous, current in zip(self.bars, self.bars[1:], strict=False)
        )
        if not all(isfinite(change) for change in changes):
            raise ValueError("Nonfinite price change")
        return changes


def price_history(
    store: BarStore,
    dataset: str,
    listing_id: ListingId,
    *,
    start: datetime,
    end: datetime,
    as_of: datetime,
) -> PriceHistory:
    """Load only observations known at the cutoff, preserving query metadata."""
    start, end, as_of = map(utc_timestamp, (start, end, as_of))
    bars = store.read(dataset, listing_id, start=start, end=end, as_of=as_of)
    return PriceHistory(dataset, listing_id, start, end, as_of, tuple(bars))


def replay_history(
    store: BarStore,
    dataset: str,
    listing_id: ListingId,
    *,
    start: datetime,
    end: datetime,
    cutoffs: Iterable[datetime],
) -> Iterator[PriceHistory]:
    """Replay successive information snapshots, without inferring availability."""
    previous: datetime | None = None
    for cutoff in cutoffs:
        cutoff = utc_timestamp(cutoff)
        if previous is not None and cutoff <= previous:
            raise ValueError("Replay cutoffs must be strictly increasing")
        yield price_history(store, dataset, listing_id, start=start, end=end, as_of=cutoff)
        previous = cutoff
