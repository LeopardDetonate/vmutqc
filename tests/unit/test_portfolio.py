# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
from decimal import Decimal, localcontext
from uuid import uuid4

import pytest

from quant_platform.domain.instruments import InstrumentId, Listing, ListingId
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashMovement, Fill, PortfolioAccumulator, replay

USD = Currency("USD")
CAD = Currency("CAD")


def listing() -> Listing:
    return Listing(ListingId(uuid4()), InstrumentId(uuid4()), "ABC", "XNYS", USD)


def usd(value: str) -> Money:
    return Money(Decimal(value), USD)


def test_cash_and_partial_sale() -> None:
    asset = listing()
    entries: list[CashMovement | Fill] = [
        CashMovement(uuid4(), usd("1000")),
        Fill(uuid4(), asset, Decimal("10.5"), usd("20"), usd("1")),
        Fill(uuid4(), asset, Decimal("-4.5"), usd("25"), usd("1")),
        CashMovement(uuid4(), usd("-50")),
    ]
    snapshot = replay(entries)
    assert snapshot.cash == {USD: usd("850.50")}
    assert snapshot.positions == {asset.listing_id: Decimal("6")}
    assert replay(entries) == snapshot


def test_separate_currencies_and_fee() -> None:
    asset = listing()
    result = replay(
        [
            CashMovement(uuid4(), Money(Decimal("100"), CAD)),
            Fill(uuid4(), asset, Decimal("1"), usd("10"), Money(Decimal("2"), CAD)),
        ]
    )
    assert result.cash == {CAD: Money(Decimal("98"), CAD), USD: usd("-10")}


def test_closed_position_omitted() -> None:
    asset = listing()
    result = replay(
        [
            Fill(uuid4(), asset, Decimal("1"), usd("10")),
            Fill(uuid4(), asset, Decimal("-1"), usd("11")),
        ]
    )
    assert result.positions == {}
    assert result.cash == {USD: usd("1")}


def test_short_position_is_accounted_not_authorized() -> None:
    asset = listing()
    result = replay([Fill(uuid4(), asset, Decimal("-2"), usd("10"))])
    assert result.positions == {asset.listing_id: Decimal("-2")}
    assert result.cash == {USD: usd("20")}


def test_duplicate_entry_rejected() -> None:
    entry = CashMovement(uuid4(), usd("1"))
    with pytest.raises(ValueError, match="Duplicate"):
        replay([entry, entry])


@pytest.mark.parametrize("quantity", ["0", "NaN", "Infinity"])
def test_invalid_quantity(quantity: str) -> None:
    with pytest.raises(ValueError, match="quantity"):
        Fill(uuid4(), listing(), Decimal(quantity), usd("10"))


@pytest.mark.parametrize("price", ["0", "-1"])
def test_invalid_price(price: str) -> None:
    with pytest.raises(ValueError, match="price"):
        Fill(uuid4(), listing(), Decimal("1"), usd(price))


def test_wrong_currency_and_negative_fee() -> None:
    with pytest.raises(ValueError, match="currency"):
        Fill(uuid4(), listing(), Decimal("1"), Money(Decimal("10"), CAD))
    with pytest.raises(ValueError, match="fee"):
        Fill(uuid4(), listing(), Decimal("1"), usd("10"), usd("-1"))


def test_replay_ignores_ambient_precision() -> None:
    asset = listing()
    entries = [
        Fill(uuid4(), asset, Decimal("123.45"), usd("2.01")),
        Fill(uuid4(), asset, Decimal("0.01"), usd("0.01")),
    ]
    with localcontext() as ambient:
        ambient.prec = 2
        result = replay(entries)
        assert result.positions == {asset.listing_id: Decimal("123.46")}
        assert result.cash == {USD: usd("-248.1346")}


def test_staged_accumulator_rejects_batch_without_consuming_ids() -> None:
    asset = listing()
    state = PortfolioAccumulator()
    deposit = CashMovement(uuid4(), usd("100"))
    state.append([deposit])
    fill = Fill(uuid4(), asset, Decimal("11"), usd("10"))
    assert not state.append([fill], accept=lambda snap: snap.cash[USD].amount >= 0)
    assert state.snapshot() == replay([deposit])
    assert state.append([fill])
    assert state.snapshot() == replay([deposit, fill])
    with pytest.raises(ValueError, match="Duplicate"):
        state.append([CashMovement(uuid4(), usd("5")), fill])
    assert state.snapshot() == replay([deposit, fill])


def test_staged_accumulator_preserves_closed_listing_identity() -> None:
    asset = listing()
    state = PortfolioAccumulator()
    state.append(
        [
            Fill(uuid4(), asset, Decimal("1"), usd("10")),
            Fill(uuid4(), asset, Decimal("-1"), usd("10")),
        ]
    )
    before = state.snapshot()
    assert not before.positions
    different = Listing(asset.listing_id, InstrumentId(uuid4()), "ABC", "XNYS", USD)
    with pytest.raises(ValueError, match="Conflicting listing"):
        state.append([Fill(uuid4(), different, Decimal("1"), usd("10"))])
    assert state.snapshot() == before
