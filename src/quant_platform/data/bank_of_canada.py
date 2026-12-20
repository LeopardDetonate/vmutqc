# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Free Bank of Canada Valet daily USD/CAD observations (not live FX quotes)."""

import json
from datetime import UTC, date, datetime, time
from decimal import Decimal, DecimalException
from pathlib import Path
from typing import cast
from urllib.error import URLError
from urllib.request import urlopen
from zoneinfo import ZoneInfo

from quant_platform.artifacts import write_private
from quant_platform.data.fx import FxRate, FxStore
from quant_platform.domain.money import Currency

SOURCE = "bank-of-canada:daily-average"
URL = "https://www.bankofcanada.ca/valet/observations/FXUSDCAD/json?recent=5"


def parse_rates(raw: str, received: datetime) -> list[FxRate]:
    try:
        payload = cast(dict[str, object], json.loads(raw))
        observations = cast(list[dict[str, object]], payload["observations"])
        if not 1 <= len(observations) <= 5:
            raise ValueError("Invalid observation count")
        rates: list[FxRate] = []
        for row in observations:
            day = date.fromisoformat(str(row["d"]))
            # Conservative freshness anchor: start of observation date, not an
            # asserted publication time. Actual retrieval controls availability.
            at = datetime.combine(day, time.min, ZoneInfo("America/Toronto"))
            rate = Decimal(str(cast(dict[str, object], row["FXUSDCAD"])["v"]))
            rates.append(FxRate(SOURCE, Currency("USD"), rate, at, received))
        if len({r.at for r in rates}) != len(rates):
            raise ValueError("Duplicate dates")
        return rates
    except (ValueError, TypeError, KeyError, DecimalException, AttributeError):
        raise ValueError("Bank of Canada returned invalid daily FX data") from None


def fetch_rates(data_dir: Path) -> int:
    try:
        with urlopen(URL, timeout=15) as response:
            raw: bytes = response.read(262_145)
        if len(raw) > 262_144:
            raise ValueError("Bank of Canada response too large")
        text = raw.decode("utf-8")
    except (URLError, OSError, UnicodeError):
        raise ValueError("Bank of Canada FX request failed; retry later") from None
    received = datetime.now(UTC)
    rates = parse_rates(text, received)
    archive = data_dir / "raw" / "bank-of-canada" / "FXUSDCAD"
    write_private(archive / f"{received:%Y%m%dT%H%M%S.%fZ}.json", text)
    return FxStore(data_dir / "fx.sqlite").append(rates)
