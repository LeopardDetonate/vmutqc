# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Financial instruments and their exchange listings."""

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import NewType
from uuid import UUID

from quant_platform.domain.money import Currency

InstrumentId = NewType("InstrumentId", UUID)
ListingId = NewType("ListingId", UUID)


class AssetClass(StrEnum):
    EQUITY = "equity"
    ETF = "etf"


@dataclass(frozen=True, slots=True)
class Instrument:
    """An instrument with a stable, internally assigned identifier."""

    instrument_id: InstrumentId
    asset_class: AssetClass


@dataclass(frozen=True, slots=True)
class Listing:
    """A venue-specific listing; currency is the quoted trading currency."""

    listing_id: ListingId
    instrument_id: InstrumentId
    symbol: str
    venue_mic: str
    currency: Currency

    def __post_init__(self) -> None:
        if not self.symbol or self.symbol != self.symbol.strip():
            raise ValueError("Symbol must be nonempty and have no surrounding whitespace")
        if re.fullmatch(r"[A-Z0-9]{4}", self.venue_mic) is None:
            raise ValueError("Venue MIC must contain four uppercase ASCII letters or digits")
