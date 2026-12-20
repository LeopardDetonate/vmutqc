# free signals: https://194-242-56-10.sslip.io/m/gh
"""Entitlement-gated transient research; no persistence or execution endpoint."""

import json
import os
from dataclasses import asdict
from datetime import UTC, date, datetime
from itertools import combinations, product
from pathlib import Path
from typing import Literal, cast

from fastapi import FastAPI
from pydantic import BaseModel, Field

from quant_platform.data.massive import fetch_sessions
from quant_platform.domain.market_data import Session
from quant_platform.mean_reversion import Parameters
from quant_platform.mean_sweep import MAX_CONFIGURATIONS, run_sweep

ETF = Literal["SPY", "IVV", "VOO", "VTI", "ITOT", "SCHB"]


class SweepRequest(BaseModel):
    confirmed: Literal[True]
    symbols: list[ETF] = Field(min_length=1, max_length=6)
    start: date
    end: date
    split: date
    windows: list[int] = Field(min_length=1, max_length=6)
    thresholds: list[float] = Field(min_length=1, max_length=5)
    holds: list[int] = Field(min_length=1, max_length=5)
    cost_bps: float = 5
    hurdle: float = 0.05
    min_samples: int = 10
    weighted: bool = True
    reference_z: float = 1.5
    reference_hold: int = 10


def configurations(body: SweepRequest) -> tuple[tuple[Parameters, ...], Parameters]:
    windows = tuple(body.windows)
    reference = Parameters(
        windows, body.reference_z, body.reference_hold, body.cost_bps, body.hurdle, body.min_samples
    )
    if not body.start < body.split < body.end or len(set(body.symbols)) != len(body.symbols):
        raise ValueError("Choose unique ETFs and a chronological evaluation boundary")
    features: list[tuple[tuple[int, ...], tuple[float, ...]]] = [(windows, ())]
    features.extend(((w,), ()) for w in windows)
    features.extend((pair, ()) for pair in combinations(windows, 2))
    if body.weighted and len(windows) > 1:
        features.extend(
            (windows, weights)
            for weights in (
                tuple(float(i + 1) for i in range(len(windows))),
                tuple(float(i + 1) for i in reversed(range(len(windows)))),
            )
        )
    features = list(dict.fromkeys(features))
    grid = tuple(
        dict.fromkeys(
            Parameters(w, z, hold, body.cost_bps, body.hurdle, body.min_samples, weights)
            for (w, weights), z, hold in product(features, body.thresholds, body.holds)
        )
    )
    if len(grid) > MAX_CONFIGURATIONS:
        raise ValueError("Reduce the grid to at most 150 configurations")
    return grid, reference


def register_sweep(app: FastAPI) -> None:
    @app.get("/api/research/mean-sweep/preset")
    def preset() -> dict[str, object]:
        path = Path("research/experiments/002-etf-basket-sweep.json")
        if not path.is_file():
            raise ValueError("Start the application from the repository root")
        return cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))

    @app.post("/api/research/mean-sweep")
    def sweep(body: SweepRequest) -> dict[str, object]:
        grid, reference = configurations(body)
        histories: dict[str, tuple[Session, ...]] = {}
        retrieved: dict[str, str] = {}
        for symbol in body.symbols:
            sessions, at = fetch_sessions(symbol, body.start, body.end)
            histories[symbol] = sessions
            retrieved[symbol] = at.isoformat()
        result = run_sweep(histories, grid, body.split, reference)
        expiry = os.environ.get("MASSIVE_RESEARCH_UNTIL")
        if expiry and datetime.now(UTC).date() >= date.fromisoformat(expiry):
            raise ValueError("Temporary Massive research access has ended")
        return {
            "source": "massive:retrospective:raw",
            "retrieved_at": retrieved,
            "expires_on": expiry,
            "study": asdict(result),
            "point_in_time_verified": False,
        }
