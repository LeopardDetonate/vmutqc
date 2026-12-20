"""Small, trusted Python strategy functions; no uploaded code execution."""

from collections.abc import Mapping
from decimal import Decimal

from quant_platform.domain.instruments import ListingId
from quant_platform.domain.market_data import Bar


def threshold_targets(
    bars: Mapping[ListingId, Bar],
    quantity: Decimal,
    threshold: Decimal,
) -> dict[ListingId, Decimal]:
    return {
        id_: quantity if Decimal(str(bar.close)) >= threshold else Decimal(0)
        for id_, bar in bars.items()
    }
