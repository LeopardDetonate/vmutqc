# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Cash-flow-free simulation metrics. Not appropriate for funded live ledgers."""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Context, Decimal


@dataclass(frozen=True, slots=True)
class Performance:
    total_return: Decimal
    max_drawdown: Decimal
    drawdowns: tuple[Decimal, ...]


def performance(initial: Decimal, values: Sequence[Decimal]) -> Performance:
    if not initial.is_finite() or initial <= 0 or not values:
        raise ValueError("Positive initial capital and nonempty equity required")
    if any(not value.is_finite() or value < 0 for value in values):
        raise ValueError("Equity must be finite and nonnegative")
    ctx = Context(prec=28)
    peak = initial
    drawdowns: list[Decimal] = []
    for value in values:
        peak = max(peak, value)
        drawdowns.append(ctx.subtract(Decimal(1), ctx.divide(value, peak)))
    return Performance(
        ctx.subtract(ctx.divide(values[-1], initial), Decimal(1)),
        max(drawdowns),
        tuple(drawdowns),
    )
