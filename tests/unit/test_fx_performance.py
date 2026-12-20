# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from quant_platform.data.bank_of_canada import SOURCE, parse_rates
from quant_platform.data.fx import CAD, FxRate, FxStore, consolidate
from quant_platform.data.portfolios import LedgerEntry
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashMovement
from quant_platform.ledger_performance import (
    DietzResult,
    PerformanceFx,
    PerformanceInputs,
    ledger_performance_with_inputs,
)
from quant_platform.performance import performance

NOW = datetime(2026, 1, 5, 20, tzinfo=UTC)
USD = Currency("USD")


def rate(value: str, at: datetime = NOW, known: datetime = NOW) -> FxRate:
    return FxRate("test", USD, Decimal(value), at, known)


def test_fx_preserves_revisions_and_exact_retry(tmp_path: Path) -> None:
    store = FxStore(tmp_path / "fx.sqlite")
    original = rate("1.40")
    revised = rate("1.45", known=NOW + timedelta(hours=1))
    assert store.append([original, original, revised]) == 2
    assert store.rates("test", NOW) == [original]
    assert store.rates("test", NOW + timedelta(hours=1)) == [revised]
    assert store.rates("other", NOW) == []
    with pytest.raises(ValueError, match="Conflicting"):
        store.append([rate("1.6", NOW - timedelta(days=1)), rate("1.5")])
    assert store.rates("test", NOW - timedelta(hours=1)) == []


def test_conversion_requires_fresh_explicit_source() -> None:
    amounts = {USD: Money(Decimal("100.01"), USD), CAD: Money(Decimal("20"), CAD)}
    total, used = consolidate(
        amounts, [rate("1.4")], source="test", as_of=NOW, max_age=timedelta(hours=1)
    )
    assert total == Money(Decimal("160.014"), CAD)
    assert len(used) == 1
    for rates, source, at in [
        ([], "test", NOW),
        ([rate("1.4")], "other", NOW),
        ([rate("1.4")], "test", NOW - timedelta(seconds=1)),
        ([rate("1.4")], "test", NOW + timedelta(days=1)),
    ]:
        with pytest.raises(ValueError):
            consolidate(amounts, rates, source=source, as_of=at, max_age=timedelta(hours=1))


def test_no_fx_needed_for_cad_or_zero_foreign_balance() -> None:
    total, used = consolidate(
        {USD: Money(Decimal(0), USD), CAD: Money(Decimal(5), CAD)},
        [],
        source="cad-only",
        as_of=NOW,
        max_age=timedelta(0),
    )
    assert total.amount == 5
    assert used == []


@pytest.mark.parametrize("value", ["0", "-1", "NaN", "Infinity"])
def test_invalid_fx_rate(value: str) -> None:
    with pytest.raises(ValueError):
        rate(value)


def test_boc_parser_does_not_backdate_availability() -> None:
    rates = parse_rates('{"observations":[{"d":"2026-01-02","FXUSDCAD":{"v":"1.3870"}}]}', NOW)
    assert rates[0].source == SOURCE
    assert rates[0].rate == Decimal("1.3870")
    assert rates[0].at == datetime(2026, 1, 2, 5, tzinfo=UTC)
    assert rates[0].available_at == NOW
    with pytest.raises(ValueError):
        parse_rates('{"observations":[{"d":"2027-01-02","FXUSDCAD":{"v":"1.2"}}]}', NOW)
    with pytest.raises(ValueError):
        parse_rates('{"observations":[{}]}', NOW)


def test_performance_includes_initial_capital_in_peak() -> None:
    result = performance(Decimal(100), [Decimal(80), Decimal(120), Decimal(90)])
    assert result.total_return == Decimal("-0.1")
    assert result.max_drawdown == Decimal("0.25")
    assert result.drawdowns == (Decimal("0.2"), Decimal(0), Decimal("0.25"))
    with pytest.raises(ValueError):
        performance(Decimal(100), [Decimal("NaN")])


def test_fx_latest_per_currency_ignores_late_old_revisions(tmp_path: Path) -> None:
    store = FxStore(tmp_path / "fx.sqlite")
    original = rate("1.4")
    correction = rate("1.5", NOW - timedelta(days=1), NOW + timedelta(days=1))
    eur = FxRate("test", Currency("EUR"), Decimal("1.6"), NOW, NOW)
    future = FxRate("test", Currency("GBP"), Decimal("1.8"), NOW, NOW + timedelta(days=2))
    other = FxRate("other", USD, Decimal("2"), NOW, NOW)
    store.append([original, correction, eur, future, other])
    assert set(store.rates("test", NOW)) == {original, eur}
    assert set(store.rates("test", NOW + timedelta(days=1))) == {original, eur}
    assert set(store.rates("test", NOW + timedelta(days=2))) == {original, eur, future}
    assert store.rates("other", NOW) == [other]


def test_cad_performance_uses_one_fx_snapshot_during_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FxStore(tmp_path / "fx.sqlite")
    with closing(sqlite3.connect(store.path)) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    start, flow_at, end = (NOW + timedelta(hours=hour) for hour in (1, 2, 3))
    original = rate("1.25")
    revised = rate("1.50", known=start)
    later = rate("2.00", at=end, known=end)
    store.record(original)
    reader = FxStore(store.path, read_only=True)
    opening = LedgerEntry(CashMovement(uuid4(), Money(Decimal(100), USD)), start, start)
    deposit = LedgerEntry(CashMovement(uuid4(), Money(Decimal(20), USD)), flow_at, flow_at)

    def calculate() -> tuple[DietzResult, PerformanceInputs]:
        return ledger_performance_with_inputs(
            [opening, deposit],
            None,
            currency=CAD,
            dataset="cash-only",
            start=start,
            end=end,
            as_of=end,
            max_age=timedelta(hours=3),
            external_ids={deposit.entry.entry_id},
            internal_ids=set(),
            fx=PerformanceFx("test", timedelta(hours=3), reader),
        )

    read_rates = FxStore._rates
    imported = False

    def import_after_read(conn: sqlite3.Connection, source: str, stamp: str) -> list[FxRate]:
        nonlocal imported
        rates = read_rates(conn, source, stamp)
        if not imported:
            assert store.append([revised, later]) == 2
            imported = True
        return rates

    with monkeypatch.context() as patch:
        patch.setattr(FxStore, "_rates", staticmethod(import_after_read))
        result, inputs = calculate()

    assert imported
    assert inputs.opening.fx_rates == inputs.closing.fx_rates == (original,)
    assert inputs.external_flows[0].fx_rates == (original,)
    assert (result.opening, result.closing, result.external, result.gain) == (125, 150, 25, 0)

    result, inputs = calculate()
    assert inputs.opening.fx_rates == (revised,)
    assert inputs.external_flows[0].fx_rates == (revised,)
    assert inputs.closing.fx_rates == (later,)
    assert (result.opening, result.closing, result.external, result.gain) == (150, 240, 30, 60)
