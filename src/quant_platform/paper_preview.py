# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Read-only execution scenarios for pending simulated intents."""

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta

from quant_platform.data.portfolios import PaperIntentRecord
from quant_platform.domain.instruments import Listing, ListingId
from quant_platform.domain.market_data import Bar, utc_timestamp
from quant_platform.domain.money import Money
from quant_platform.domain.portfolio import PortfolioEntry, StockSplit
from quant_platform.rehearsal import Rehearsal, rehearse
from quant_platform.risk import RiskLimits
from quant_platform.risk import within_participation as within_participation


def preview_paper_intent(
    record: PaperIntentRecord,
    listing: Listing,
    entries: Sequence[PortfolioEntry],
    bars: Mapping[ListingId, Bar],
    *,
    as_of: datetime,
    max_age: timedelta,
    fee: Money,
    slippage_bps: int,
    max_participation_bps: int,
    limits: RiskLimits,
) -> Rehearsal:
    """Scenario at the knowledge cutoff using one caller-selected raw dataset."""
    cutoff = utc_timestamp(as_of)
    intent = record.intent
    if (
        record.status != "pending"
        or record.cancelled_at is not None
        or not record.submitted_at <= cutoff < intent.expires_at
    ):
        raise ValueError("Paper preview requires a pending intent at the cutoff")
    if listing.listing_id != intent.listing_id:
        raise ValueError("Paper preview listing does not match the intent")
    if any(
        isinstance(entry, StockSplit)
        and entry.listing.listing_id == intent.listing_id
        and entry.effective_at >= record.submitted_at
        for entry in entries
    ):
        raise ValueError("Split since submission makes intent share units ambiguous")
    bar = bars.get(intent.listing_id)
    if bar is None or bar.start <= record.submitted_at:
        raise ValueError("Paper preview requires a bar starting after submission")
    if not within_participation(intent.quantity, bar, max_participation_bps):
        raise ValueError("Intent exceeds the scenario volume participation cap")
    return rehearse(
        entries,
        [(listing, intent.quantity)],
        bars,
        fee=fee,
        slippage_bps=slippage_bps,
        as_of=cutoff,
        max_age=max_age,
        limits=limits,
    )
