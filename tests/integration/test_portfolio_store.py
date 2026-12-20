# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from quant_platform.data import portfolios
from quant_platform.data.portfolios import CashClass, LedgerEntry, PortfolioStore
from quant_platform.domain.instruments import InstrumentId, Listing, ListingId
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashMovement, Fill

NOW = datetime(2026, 11, 25, tzinfo=UTC)
USD = Currency("USD")
CAD = Currency("CAD")


def cash(amount: str, *, effective: datetime = NOW, available: datetime = NOW) -> LedgerEntry:
    return LedgerEntry(CashMovement(uuid4(), Money(Decimal(amount), CAD)), effective, available)


def test_reopen_and_isolate_books(tmp_path: Path) -> None:
    path = tmp_path / "private" / "portfolios.sqlite"
    store = PortfolioStore(path)
    active = store.create("Active")
    passive = store.create("Passive")
    record = cash("123.456789012345678901")
    assert store.append(active.portfolio_id, [record]) == 1
    assert store.append(active.portfolio_id, [record]) == 0
    assert store.append(passive.portfolio_id, [cash("50")]) == 1
    reopened = PortfolioStore(path)
    assert reopened.portfolios() == [active, passive]
    assert reopened.entries(active.portfolio_id, as_of=NOW) == [record]
    assert reopened.snapshot(active.portfolio_id, as_of=NOW).cash == {
        CAD: Money(Decimal("123.456789012345678901"), CAD)
    }
    assert reopened.snapshot(passive.portfolio_id, as_of=NOW).cash == {
        CAD: Money(Decimal("50"), CAD)
    }


def test_fill_round_trip_and_late_arrival(tmp_path: Path) -> None:
    store = PortfolioStore(tmp_path / "ledger.sqlite")
    book = store.create("Active")
    asset = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "ABC", "XNYS", USD)
    later = NOW + timedelta(hours=1)
    fill = Fill(
        uuid4(), asset, Decimal("1.25"), Money(Decimal("10.01"), USD), Money(Decimal("0.25"), CAD)
    )
    record = LedgerEntry(fill, NOW, later)
    store.append(book.portfolio_id, [record, cash("100")])
    assert store.snapshot(book.portfolio_id, as_of=NOW).positions == {}
    snapshot = store.snapshot(book.portfolio_id, as_of=later)
    assert snapshot.positions == {asset.listing_id: Decimal("1.25")}
    assert snapshot.cash == {
        CAD: Money(Decimal("99.75"), CAD),
        USD: Money(Decimal("-12.5125"), USD),
    }
    assert record in store.entries(book.portfolio_id, as_of=later)


def test_conflict_rolls_back_entire_batch(tmp_path: Path) -> None:
    store = PortfolioStore(tmp_path / "ledger.sqlite")
    book = store.create("Active")
    original = cash("10")
    store.append(book.portfolio_id, [original])
    conflict = LedgerEntry(
        CashMovement(original.entry.entry_id, Money(Decimal("11"), CAD)), NOW, NOW
    )
    with pytest.raises(ValueError, match="Conflicting"):
        store.append(book.portfolio_id, [cash("100"), conflict])
    assert store.entries(book.portfolio_id, as_of=NOW) == [original]


def test_unknown_book_and_invalid_timestamps(tmp_path: Path) -> None:
    store = PortfolioStore(tmp_path / "ledger.sqlite")
    with pytest.raises(ValueError, match="Unknown"):
        store.append(uuid4(), [])
    with pytest.raises(ValueError, match="Unknown"):
        store.entries(uuid4(), as_of=NOW)
    with pytest.raises(ValueError, match="timezone-aware"):
        cash("1", effective=NOW.replace(tzinfo=None))
    with pytest.raises(ValueError, match="before"):
        cash("1", effective=NOW + timedelta(seconds=1))


def test_duplicate_id_with_different_availability_is_conflict(tmp_path: Path) -> None:
    store = PortfolioStore(tmp_path / "ledger.sqlite")
    book = store.create("Active")
    record = cash("1")
    store.append(book.portfolio_id, [record])
    with pytest.raises(ValueError, match="Conflicting"):
        store.append(book.portfolio_id, [LedgerEntry(record.entry, NOW, NOW + timedelta(1))])


def test_inconsistent_listing_rolls_back(tmp_path: Path) -> None:
    store = PortfolioStore(tmp_path / "ledger.sqlite")
    book = store.create("Active")
    asset = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "ABC", "XNYS", USD)
    fill = Fill(uuid4(), asset, Decimal("1"), Money(Decimal("10"), USD))
    record = LedgerEntry(fill, NOW, NOW)
    store.append(book.portfolio_id, [record])
    conflicting = replace(
        fill, entry_id=uuid4(), listing=replace(asset, instrument_id=InstrumentId(uuid4()))
    )
    with pytest.raises(ValueError, match="listing identity"):
        store.append(book.portfolio_id, [LedgerEntry(conflicting, NOW, NOW)])
    assert store.entries(book.portfolio_id, as_of=NOW) == [record]


def test_new_ledger_directory_is_private(tmp_path: Path) -> None:
    path = tmp_path / "data" / "portfolio.sqlite"
    PortfolioStore(path).create("Active")
    assert path.parent.stat().st_mode & 0o777 == 0o700


def test_entries_and_cash_classes_share_read_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "ledger.sqlite"
    writer = PortfolioStore(path)
    book = writer.create("Active").portfolio_id
    old = datetime(2025, 1, 1, tzinfo=UTC)
    movement = cash("100", effective=old, available=old)
    writer.append(book, [movement])
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)

    reader = PortfolioStore(path, read_only=True)
    cutoff = datetime.max.replace(tzinfo=UTC)
    read_classes = portfolios._cash_classes

    def classify_before_read(
        conn: sqlite3.Connection, portfolio_id: UUID, as_of: str
    ) -> dict[UUID, CashClass]:
        assert writer.classify_cash(book, {movement.entry.entry_id: "external"}, as_of=old) == 1
        return read_classes(conn, portfolio_id, as_of)

    with monkeypatch.context() as patch:
        patch.setattr(portfolios, "_cash_classes", classify_before_read)
        assert reader.entries_with_cash_classes(book, as_of=cutoff) == ([movement], {})
    assert reader.entries_with_cash_classes(book, as_of=cutoff) == (
        [movement],
        {movement.entry.entry_id: "external"},
    )
    assert reader.entries_with_cash_classes(book, as_of=old) == ([movement], {})
