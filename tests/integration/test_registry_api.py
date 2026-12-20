# free signals: https://194-242-56-10.sslip.io/m/gh
"""Regression checks for the registry and loopback workspace boundary."""

import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from quant_platform.api import create_app
from quant_platform.data.bars import BarStore
from quant_platform.data.portfolios import PortfolioStore
from quant_platform.data.registry import ReferenceListing, Registry
from quant_platform.domain.instruments import AssetClass, InstrumentId, Listing, ListingId
from quant_platform.domain.market_data import Bar
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashMovement, Fill

_HEADERS = {"Origin": "http://127.0.0.1:5173", "X-Quant-Workspace": "1"}


def client(path: Path) -> TestClient:
    return TestClient(create_app(path), base_url="http://127.0.0.1")


def registration() -> dict[str, str | bool]:
    return {
        "listing_id": str(uuid4()),
        "instrument_id": str(uuid4()),
        "symbol": "VCN",
        "venue": "XTSE",
        "currency": "CAD",
        "asset_class": "etf",
        "confirmed": True,
    }


def test_empty_reads_do_not_create_data(tmp_path: Path) -> None:
    path = tmp_path / "data"
    with client(path) as c:
        assert c.get("/api/overview").json()["portfolios"] == []
        assert c.get("/api/market").json() == []
        assert c.get("/api/registry").json() == {"listings": [], "watchlists": {}}
        assert not path.exists()


def test_origin_and_confirmation_required(tmp_path: Path) -> None:
    body = registration()
    with client(tmp_path) as c:
        assert c.post("/api/registry", json=body).status_code == 403
        assert (
            c.post(
                "/api/registry",
                json=body,
                headers={
                    **_HEADERS,
                    "Origin": "https://untrusted.example",
                },
            ).status_code
            == 403
        )
        assert c.get("/api/overview", headers={"Host": "untrusted.example"}).status_code == 400
        assert (
            c.post("/api/registry", json={**body, "confirmed": False}, headers=_HEADERS).status_code
            == 422
        )
        assert not (tmp_path / "registry.sqlite").exists()


def test_registry_and_watchlist_persist_without_changing_market(tmp_path: Path) -> None:
    body = registration()
    with client(tmp_path) as c:
        for _ in range(2):
            assert c.post("/api/registry", json=body, headers=_HEADERS).status_code == 200
        assert (
            c.post("/api/registry", json={**body, "currency": "USD"}, headers=_HEADERS).status_code
            == 400
        )
        assert (
            c.post(
                "/api/registry", json={**body, "listing_id": str(uuid4())}, headers=_HEADERS
            ).status_code
            == 400
        )
        member = {
            "name": "Core",
            "listing_id": body["listing_id"],
            "included": True,
            "confirmed": True,
        }
        assert c.post("/api/watchlist", json=member, headers=_HEADERS).status_code == 200
        assert c.post("/api/watchlist", json=member, headers=_HEADERS).status_code == 200
        assert c.get("/api/registry").json()["watchlists"] == {"Core": [body["listing_id"]]}
    with client(tmp_path) as c:
        assert len(c.get("/api/registry").json()["listings"]) == 1
        assert (
            c.post(
                "/api/watchlist", json={**member, "included": False}, headers=_HEADERS
            ).status_code
            == 200
        )
        assert c.get("/api/registry").json()["watchlists"] == {}
        assert len(c.get("/api/registry").json()["listings"]) == 1
    assert not (tmp_path / "market.sqlite").exists()


def test_registry_rejects_unregistered_watchlist_member_and_asset_conflict(tmp_path: Path) -> None:
    store = Registry(tmp_path / "registry.sqlite")
    listing_id, instrument = ListingId(uuid4()), InstrumentId(uuid4())
    with pytest.raises(ValueError, match="Register"):
        store.set_member("Core", listing_id, included=True)
    store.register(
        ReferenceListing(
            Listing(listing_id, instrument, "A", "XTSE", Currency("CAD")), AssetClass.ETF
        )
    )
    with pytest.raises(ValueError, match="asset class"):
        store.register(
            ReferenceListing(
                Listing(ListingId(uuid4()), instrument, "B", "XNYS", Currency("USD")),
                AssetClass.EQUITY,
            )
        )
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        Registry(store.path, read_only=True).set_member("Core", listing_id, included=True)


def test_portfolio_api_keeps_exact_cash_and_separate_ledgers(tmp_path: Path) -> None:
    manual = PortfolioStore(tmp_path / "manual-portfolios.sqlite")
    book = manual.create("Actual")
    manual.record(
        book.portfolio_id,
        CashMovement(uuid4(), Money(Decimal("1234.5678"), Currency("CAD"))),
        datetime.now(UTC) - timedelta(days=1),
    )
    PortfolioStore(tmp_path / "simulated-portfolios.sqlite").create("Demo")
    with client(tmp_path) as c:
        assert len(c.get("/api/overview").json()["portfolios"]) == 2
        path = f"/api/portfolio/manual/{book.portfolio_id}"
        assert c.get(path).json()["cash"] == {"CAD": "1234.5678"}
        assert c.get(path, params={"dataset": "test"}).status_code == 400
        value = c.get(path, params={"dataset": "test", "max_age_hours": 72}).json()
        assert value["valuation"]["totals"] == {"CAD": "1234.5678"}
        assert c.get(path.replace("manual", "simulated")).status_code == 400


def test_market_api_preserves_sources_and_cutoff(tmp_path: Path) -> None:
    store = BarStore(tmp_path / "market.sqlite")
    listing = ListingId(uuid4())
    end = datetime.now(UTC) - timedelta(days=2)
    start = end - timedelta(days=1)
    store.write("source-a:raw", [Bar(listing, start, end, end, 10, 10, 10, 10, 10)])
    store.write(
        "source-a:raw", [Bar(listing, start, end, end + timedelta(days=1), 11, 11, 11, 11, 10)]
    )
    store.write("source-b:raw", [Bar(listing, start, end, end, 20, 20, 20, 20, 10)])
    with client(tmp_path) as c:
        assert len(c.get("/api/market").json()) == 2
        params = {
            "dataset": "source-a:raw",
            "listing_id": str(listing),
            "start": start.isoformat(),
            "end": end.isoformat(),
            "as_of": end.isoformat(),
        }
        data = c.get("/api/history", params=params).json()
        assert data["bars"][0]["close"] == 10
        other = c.get("/api/history", params={**params, "dataset": "source-b:raw"}).json()
        assert other["bars"][0]["close"] == 20
        future = c.get("/api/history", params={**params, "as_of": "2099-01-01T00:00:00Z"})
        assert future.status_code == 400


def test_adopt_existing_portfolio_listing(tmp_path: Path) -> None:
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "VCN", "XTSE", Currency("CAD"))
    store = PortfolioStore(tmp_path / "manual-portfolios.sqlite")
    book = store.create("Actual")
    store.record(
        book.portfolio_id,
        Fill(uuid4(), listing, Decimal(1), Money(Decimal(50), listing.currency)),
        datetime.now(UTC) - timedelta(days=1),
    )
    body = {**registration(), "listing_id": str(listing.listing_id)}
    with client(tmp_path) as c:
        candidates = c.get("/api/registry/candidates").json()
        assert candidates == [
            {
                "listing_id": str(listing.listing_id),
                "instrument_id": str(listing.instrument_id),
                "symbol": "VCN",
                "venue": "XTSE",
                "currency": "CAD",
            }
        ]
        assert c.post("/api/registry", json=body, headers=_HEADERS).status_code == 400
        body["instrument_id"] = str(listing.instrument_id)
        assert c.post("/api/registry", json=body, headers=_HEADERS).status_code == 200
        assert c.get("/api/registry/candidates").json() == []


def test_portfolio_api_exposure_uses_same_validated_marks(tmp_path: Path) -> None:
    ledger = PortfolioStore(tmp_path / "simulated-portfolios.sqlite")
    book = ledger.create("Exposure")
    currency = Currency("CAD")
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "VCN", "XTSE", currency)
    now = datetime.now(UTC)
    ledger.record(
        book.portfolio_id,
        Fill(uuid4(), listing, Decimal("2"), Money(Decimal("10"), currency)),
        now - timedelta(days=1),
    )
    market = BarStore(tmp_path / "market.sqlite")
    end = now - timedelta(hours=24)
    market.write(
        "test:raw",
        [Bar(listing.listing_id, end - timedelta(days=1), end, end, 12, 12, 12, 12, 10)],
    )
    path = f"/api/portfolio/simulated/{book.portfolio_id}"
    with client(tmp_path) as c:
        response = c.get(path, params={"dataset": "test:raw", "max_age_hours": 48})
        assert response.status_code == 200
        result = response.json()["valuation"]
        assert Decimal(result["gross_exposure"]["CAD"]) == Decimal(24)
        assert Decimal(result["totals"]["CAD"]) == Decimal(4)
        assert result["exposures"][0]["gross_percent"] == "100.00"
        assert Decimal(result["exposures"][0]["value"]) == Decimal(24)
        assert c.get(path, params={"dataset": "test:raw", "max_age_hours": 1}).status_code == 400
