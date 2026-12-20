# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Compare explicitly selected price histories without substituting observations."""

from dataclasses import dataclass
from decimal import Context, Decimal

from quant_platform.domain.market_data import Bar
from quant_platform.research import PriceHistory


@dataclass(frozen=True, slots=True)
class CloseComparison:
    reference: Bar | None
    candidate: Bar | None
    difference_bps: Decimal | None


def compare_closes(reference: PriceHistory, candidate: PriceHistory) -> list[CloseComparison]:
    """Match exact intervals, report unmatched bars and signed close differences.

    Dataset suffixes are declared conventions, not proof of vendor equivalence.
    Neither series is changed or declared correct by this diagnostic.
    """
    source, separator, convention = reference.dataset.partition(":")
    other_source, _, other_convention = candidate.dataset.partition(":")
    if (
        not source
        or not other_source
        or not separator
        or not convention
        or convention != other_convention
        or source == other_source
    ):
        raise ValueError("Choose different sources with the same declared bar convention")
    if (
        reference.listing_id != candidate.listing_id
        or reference.start != candidate.start
        or reference.end != candidate.end
        or reference.as_of != candidate.as_of
    ):
        raise ValueError("Comparison requires the same listing, interval and information cutoff")
    left = {(bar.start, bar.end): bar for bar in reference.bars}
    right = {(bar.start, bar.end): bar for bar in candidate.bars}
    context = Context(prec=28)
    result: list[CloseComparison] = []
    for interval in sorted(left.keys() | right.keys()):
        a, b = left.get(interval), right.get(interval)
        difference = None
        if a is not None and b is not None:
            base, observed = Decimal(str(a.close)), Decimal(str(b.close))
            difference = context.multiply(
                context.divide(context.subtract(observed, base), base), Decimal(10000)
            )
        result.append(CloseComparison(a, b, difference))
    return result
