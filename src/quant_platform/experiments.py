"""Versioned, self-contained exploratory price-history artifacts."""

import json
from datetime import datetime
from pathlib import Path
from typing import TypedDict, cast
from uuid import UUID

from quant_platform.artifacts import write_private
from quant_platform.domain.instruments import ListingId
from quant_platform.domain.market_data import Bar
from quant_platform.research import PriceHistory


class _BarData(TypedDict):
    start: str
    end: str
    available_at: str
    open: float
    high: float
    low: float
    close: float
    volume: int


class _Experiment(TypedDict):
    format_version: int
    dataset: str
    listing_id: str
    start: str
    end: str
    as_of: str
    bars: list[_BarData]


def save_experiment(path: Path, history: PriceHistory) -> None:
    """Freeze the exact input observations, not only the database query."""
    payload: _Experiment = {
        "format_version": 1,
        "dataset": history.dataset,
        "listing_id": str(history.listing_id),
        "start": history.start.isoformat(),
        "end": history.end.isoformat(),
        "as_of": history.as_of.isoformat(),
        "bars": [
            {
                "start": bar.start.isoformat(),
                "end": bar.end.isoformat(),
                "available_at": bar.available_at.isoformat(),
                "open": bar.open,
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
                "volume": bar.volume,
            }
            for bar in history.bars
        ],
    }
    write_private(path, json.dumps(payload, indent=2, allow_nan=False) + "\n")


def load_experiment(path: Path) -> PriceHistory:
    """Reload a local artifact without reading a market database."""
    payload = cast(_Experiment, json.loads(path.read_text(encoding="utf-8")))
    if payload["format_version"] != 1:
        raise ValueError("Unsupported experiment format")
    listing = ListingId(UUID(payload["listing_id"]))
    bars = tuple(
        Bar(
            listing,
            datetime.fromisoformat(bar["start"]),
            datetime.fromisoformat(bar["end"]),
            datetime.fromisoformat(bar["available_at"]),
            bar["open"],
            bar["high"],
            bar["low"],
            bar["close"],
            bar["volume"],
        )
        for bar in payload["bars"]
    )
    return PriceHistory(
        payload["dataset"],
        listing,
        datetime.fromisoformat(payload["start"]),
        datetime.fromisoformat(payload["end"]),
        datetime.fromisoformat(payload["as_of"]),
        bars,
    )
