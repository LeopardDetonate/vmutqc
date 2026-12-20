# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from quant_platform.dashboard import render_dashboard
from quant_platform.data.bars import BarStore
from quant_platform.data.portfolios import LedgerEntry, PortfolioStore
from quant_platform.domain.instruments import ListingId
from quant_platform.domain.market_data import Bar
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashMovement
from quant_platform.experiments import load_experiment, save_experiment
from quant_platform.research import price_history


def test_frozen_history_survives_later_import(tmp_path: Path) -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = start + timedelta(days=1)
    cutoff = end + timedelta(days=1)
    listing = ListingId(uuid4())
    bar = Bar(listing, start, end, end, 10, 12, 9, 10, 100)
    store = BarStore(tmp_path / "market.sqlite")
    store.write("source", [bar])
    history = price_history(store, "source", listing, start=start, end=end, as_of=cutoff)
    artifact = tmp_path / "experiment.json"
    save_experiment(artifact, history)
    store.write("source", [replace(bar, close=11, available_at=cutoff)])
    assert price_history(store, "source", listing, start=start, end=end, as_of=cutoff) != history
    assert load_experiment(artifact) == history
    assert artifact.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        save_experiment(artifact, history)


def test_history_rejects_future_bars(tmp_path: Path) -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = start + timedelta(days=1)
    listing = ListingId(uuid4())
    store = BarStore(tmp_path / "market.sqlite")
    bar = Bar(listing, start, end, end, 10, 12, 9, 10, 100)
    store.write("source", [bar])
    history = price_history(store, "source", listing, start=start, end=end, as_of=end)
    with pytest.raises(ValueError, match="cutoff"):
        replace(history, as_of=start)


def test_read_only_stores_and_catalog(tmp_path: Path) -> None:
    import sqlite3

    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = start + timedelta(days=1)
    listing = ListingId(uuid4())
    bar = Bar(listing, start, end, end, 10, 12, 9, 10, 100)
    market_path = tmp_path / "market.sqlite"
    BarStore(market_path).write("source", [bar])
    market = BarStore(market_path, read_only=True)
    assert market.catalog(as_of=start) == []
    assert market.catalog(as_of=end) == [("source", listing, end)]
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        market.write("other", [bar])
    portfolio_path = tmp_path / "simulated-portfolios.sqlite"
    PortfolioStore(portfolio_path).create("Demo")
    portfolios = PortfolioStore(portfolio_path, read_only=True)
    assert len(portfolios.portfolios()) == 1
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        portfolios.create("Other")
    missing = tmp_path / "missing.sqlite"
    with pytest.raises(FileNotFoundError):
        BarStore(missing, read_only=True)
    with pytest.raises(FileNotFoundError):
        PortfolioStore(missing, read_only=True)
    assert not missing.exists()


def test_dashboard_isolated_escaped_and_nonmutating(tmp_path: Path) -> None:
    now = datetime(2026, 1, 2, tzinfo=UTC)
    path = tmp_path / "simulated-portfolios.sqlite"
    store = PortfolioStore(path)
    book = store.create("<script>unsafe</script>")
    entry = CashMovement(uuid4(), Money(Decimal("12.34"), Currency("CAD")))
    store.append(book.portfolio_id, [LedgerEntry(entry, now, now)])
    manual_path = tmp_path / "manual-portfolios.sqlite"
    PortfolioStore(manual_path).create("Private manual book")
    before = path.read_bytes(), manual_path.read_bytes()
    html = render_dashboard(tmp_path, ledger="simulated", as_of=now)
    assert "&lt;script&gt;unsafe&lt;/script&gt;" in html
    assert "<script>" not in html
    assert "12.34" in html
    assert "Private manual book" not in html
    assert "not live" in html
    assert "No market database" in html
    assert before == (path.read_bytes(), manual_path.read_bytes())
    assert not (tmp_path / "market.sqlite").exists()


def test_dashboard_frozen_chart_and_cutoff(tmp_path: Path) -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = start + timedelta(days=1)
    last = end + timedelta(days=1)
    listing = ListingId(uuid4())
    first = Bar(listing, start, end, end, 10, 12, 9, 10, 100)
    second = Bar(listing, end, last, last, 10, 12, 9, 11, 100)
    store = BarStore(tmp_path / "market.sqlite")
    store.write("source", [first, second])
    history = price_history(store, "source", listing, start=start, end=last, as_of=last)
    html = render_dashboard(tmp_path, ledger="simulated", as_of=last, history=history)
    assert "<polyline" in html
    assert "not total returns" in html.lower()
    assert str(listing) in html
    with pytest.raises(ValueError, match="cutoff"):
        render_dashboard(tmp_path, ledger="simulated", as_of=end, history=history)


def test_dashboard_valuation_is_explicit_and_fails_closed(tmp_path: Path) -> None:
    from quant_platform.domain.instruments import InstrumentId, Listing
    from quant_platform.domain.portfolio import Fill

    now = datetime(2026, 1, 5, tzinfo=UTC)
    store = PortfolioStore(tmp_path / "simulated-portfolios.sqlite")
    book = store.create("Demo")
    usd = Currency("USD")
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "ABC", "XNYS", usd)
    cash = CashMovement(uuid4(), Money(Decimal(100), usd))
    fill = Fill(uuid4(), listing, Decimal(2), Money(Decimal(10), usd))
    store.append(book.portfolio_id, [LedgerEntry(cash, now, now), LedgerEntry(fill, now, now)])
    market = BarStore(tmp_path / "market.sqlite")
    start, end = now - timedelta(days=2), now - timedelta(days=1)
    market.write("first", [Bar(listing.listing_id, start, end, end, 15, 15, 15, 15, 10)])
    market.write("second", [Bar(listing.listing_id, start, end, end, 20, 20, 20, 20, 10)])
    before = market.path.read_bytes(), store.path.read_bytes()
    html = render_dashboard(
        tmp_path, ledger="simulated", as_of=now, dataset="first", max_age=timedelta(days=2)
    )
    assert "USD marked value</span><strong>110" in html
    assert "Bar age" in html
    stale = render_dashboard(
        tmp_path, ledger="simulated", as_of=now, dataset="first", max_age=timedelta(hours=1)
    )
    assert "Valuation unavailable: Stale mark" in stale
    assert "USD marked value" not in stale
    with pytest.raises(ValueError, match="together"):
        render_dashboard(tmp_path, ledger="simulated", as_of=now, dataset="first")
    assert before == (market.path.read_bytes(), store.path.read_bytes())


def test_shared_valuation_returns_the_exact_selected_marks(tmp_path: Path) -> None:
    from quant_platform.data.valuation import stored_valuation, stored_value
    from quant_platform.domain.instruments import InstrumentId, Listing
    from quant_platform.domain.portfolio import Fill, replay

    cutoff = datetime(2026, 1, 5, tzinfo=UTC)
    start, end = cutoff - timedelta(days=2), cutoff - timedelta(days=1)
    currency = Currency("USD")
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "ABC", "XNYS", currency)
    snapshot = replay(
        [
            CashMovement(uuid4(), Money(Decimal(100), currency)),
            Fill(uuid4(), listing, Decimal(2), Money(Decimal(10), currency)),
        ]
    )
    market = BarStore(tmp_path / "market.sqlite")
    bar = Bar(listing.listing_id, start, end, end, 15, 15, 15, 15, 10)
    market.write("first", [bar, replace(bar, close=15, available_at=cutoff + timedelta(1))])
    market.write("second", [replace(bar, open=20, high=20, low=20, close=20)])
    totals, marks = stored_valuation(
        snapshot, market, dataset="first", as_of=cutoff, max_age=timedelta(days=2)
    )
    assert marks == {listing.listing_id: bar}
    assert totals == {currency: Money(Decimal(110), currency)}
    assert (
        stored_value(snapshot, market, dataset="first", as_of=cutoff, max_age=timedelta(days=2))
        == totals
    )
    with pytest.raises(ValueError, match="Stale mark"):
        stored_valuation(snapshot, market, dataset="first", as_of=cutoff, max_age=timedelta(0))
