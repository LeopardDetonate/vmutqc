# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Currency identifiers and monetary values."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal, Inexact, InvalidOperation, Overflow

# Provisional arithmetic envelope; ledger rounding is a separate policy.
_MONEY_CONTEXT = Context(
    prec=38,
    rounding=ROUND_HALF_EVEN,
    Emin=-999_999,
    Emax=999_999,
    clamp=0,
    flags=[],
    traps=[InvalidOperation, Overflow, Inexact],
)


def exact_context() -> Context:
    """Return an independent context for exact financial arithmetic."""
    return _MONEY_CONTEXT.copy()


def _validate_amount(amount: object) -> None:
    if not isinstance(amount, Decimal):
        raise TypeError("Monetary amount must be a Decimal")
    if not amount.is_finite():
        raise ValueError("Monetary amount must be finite")


@dataclass(frozen=True, slots=True)
class Currency:
    """A three-letter currency code; registry membership is not checked here."""

    code: str

    def __post_init__(self) -> None:
        if re.fullmatch(r"[A-Z]{3}", self.code) is None:
            raise ValueError("Currency code must contain three uppercase ASCII letters")


@dataclass(frozen=True, slots=True)
class Money:
    """A finite decimal monetary amount in one currency."""

    amount: Decimal
    currency: Currency

    def __post_init__(self) -> None:
        _validate_amount(self.amount)

    def __add__(self, other: Money) -> Money:
        self._require_same_currency(other)
        return Money(exact_context().add(self.amount, other.amount), self.currency)

    def __sub__(self, other: Money) -> Money:
        self._require_same_currency(other)
        return Money(exact_context().subtract(self.amount, other.amount), self.currency)

    def __mul__(self, factor: Decimal) -> Money:
        _validate_amount(factor)
        return Money(exact_context().multiply(self.amount, factor), self.currency)

    def _require_same_currency(self, other: Money) -> None:
        if self.currency != other.currency:
            raise ValueError("Cannot combine amounts in different currencies")
