from decimal import ROUND_DOWN, Decimal, Inexact, localcontext
from typing import cast

import pytest

from quant_platform.domain.money import Currency, Money


@pytest.mark.parametrize("code", ["usd", "US", "USDD", "U1D", " USD", "ÜSD"])
def test_invalid_currency(code: str) -> None:
    with pytest.raises(ValueError):
        Currency(code)


@pytest.mark.parametrize("amount", ["NaN", "sNaN", "Infinity", "-Infinity"])
def test_nonfinite_money(amount: str) -> None:
    with pytest.raises(ValueError):
        Money(Decimal(amount), Currency("CAD"))


def test_same_currency_arithmetic() -> None:
    cad = Currency("CAD")
    first = Money(Decimal("0.10"), cad)
    second = Money(Decimal("0.20"), cad)
    assert first + second == Money(Decimal("0.30"), cad)
    assert first - second == Money(Decimal("-0.10"), cad)


def test_cross_currency_arithmetic_rejected() -> None:
    cad = Money(Decimal("10"), Currency("CAD"))
    usd = Money(Decimal("10"), Currency("USD"))
    with pytest.raises(ValueError):
        _ = cad + usd
    with pytest.raises(ValueError):
        _ = cad - usd


def test_non_decimal_amount_rejected() -> None:
    with pytest.raises(TypeError):
        Money(cast(Decimal, 0.1), Currency("CAD"))


def test_arithmetic_ignores_ambient_context() -> None:
    cad = Currency("CAD")
    first = Money(Decimal("12345.67"), cad)
    second = Money(Decimal("0.08"), cad)
    with localcontext() as ambient:
        ambient.prec = 2
        ambient.rounding = ROUND_DOWN
        ambient.traps[Inexact] = False
        assert first + second == Money(Decimal("12345.75"), cad)
        assert first - second == Money(Decimal("12345.59"), cad)
        assert ambient.prec == 2
        assert not ambient.flags[Inexact]


@pytest.mark.parametrize("subtract", [False, True])
def test_inexact_arithmetic_rejected(subtract: bool) -> None:
    cad = Currency("CAD")
    large = Money(Decimal("1e38"), cad)
    small = Money(Decimal("-0.01" if subtract else "0.01"), cad)
    with pytest.raises(Inexact):
        _ = large - small if subtract else large + small
