# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
from uuid import uuid4

import pytest

from quant_platform.domain.instruments import (
    AssetClass,
    Instrument,
    InstrumentId,
    Listing,
    ListingId,
)
from quant_platform.domain.money import Currency


def test_instrument_can_have_multiple_listings() -> None:
    instrument = Instrument(InstrumentId(uuid4()), AssetClass.EQUITY)
    canadian = Listing(ListingId(uuid4()), instrument.instrument_id, "ABC", "XTSE", Currency("CAD"))
    american = Listing(ListingId(uuid4()), instrument.instrument_id, "ABC", "XNYS", Currency("USD"))
    assert canadian.instrument_id == american.instrument_id
    assert canadian.listing_id != american.listing_id
    assert canadian.currency != american.currency


@pytest.mark.parametrize("symbol", ["", " ABC", "ABC ", " "])
def test_invalid_symbol(symbol: str) -> None:
    with pytest.raises(ValueError):
        Listing(ListingId(uuid4()), InstrumentId(uuid4()), symbol, "XTSE", Currency("CAD"))


@pytest.mark.parametrize("mic", ["xtse", "TSX", "ABCDE", "X S E", "ÜTSE"])
def test_invalid_venue(mic: str) -> None:
    with pytest.raises(ValueError):
        Listing(ListingId(uuid4()), InstrumentId(uuid4()), "ABC", mic, Currency("CAD"))


def test_symbol_is_not_instrument_identity() -> None:
    first = Instrument(InstrumentId(uuid4()), AssetClass.EQUITY)
    second = Instrument(InstrumentId(uuid4()), AssetClass.ETF)
    old = Listing(ListingId(uuid4()), first.instrument_id, "ABC", "XTSE", Currency("CAD"))
    other = Listing(ListingId(uuid4()), second.instrument_id, "ABC", "XNYS", Currency("USD"))
    assert old.symbol == other.symbol
    assert old.instrument_id != other.instrument_id
