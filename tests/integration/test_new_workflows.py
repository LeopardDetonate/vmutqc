# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pytest import MonkeyPatch

from quant_platform import public_sources
from quant_platform.api import create_app
from quant_platform.backups import backup_local
from quant_platform.data.bars import BarStore
from quant_platform.data.portfolios import PortfolioStore
from quant_platform.data.press_feed import parse_feed
from quant_platform.domain.instruments import InstrumentId, Listing, ListingId
from quant_platform.domain.market_data import Bar
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashMovement, Fill
from quant_platform.information import InformationStore
from quant_platform.operations import Operations
from quant_platform.worker import tick

HEADERS = {"Origin": "http://127.0.0.1:5173", "X-Quant-Workspace": "1"}


def test_cad_api_and_cross_book_report(tmp_path: Path) -> None:
    data = tmp_path / "data"
    store = PortfolioStore(data / "manual-portfolios.sqlite")
    books = [store.create("A"), store.create("B")]
    for book, code in zip(books, ["USD", "CAD"], strict=True):
        store.record(
            book.portfolio_id,
            CashMovement(uuid4(), Money(Decimal(100), Currency(code))),
            datetime.now(UTC) - timedelta(days=1),
        )
    with TestClient(create_app(data), base_url="http://127.0.0.1") as client:
        path = f"/api/portfolio/manual/{books[0].portfolio_id}"
        params = {
            "dataset": "test:raw",
            "max_age_hours": 72,
            "fx_source": "manual:test",
            "fx_max_age_hours": 72,
        }
        response = client.get(path, params=params).json()
        assert response["valuation"]["totals"] == {"USD": "100"}
        assert "fx_error" in response and "cad_valuation" not in response
        at = datetime.now(UTC) - timedelta(hours=1)
        body = {
            "source": "test",
            "currency": "USD",
            "rate": "1.40",
            "at": at.isoformat(),
            "confirmed": True,
        }
        assert client.post("/api/fx", json=body).status_code == 403
        assert client.post("/api/fx", json=body, headers=HEADERS).status_code == 200
        response = client.get(path, params=params).json()
        assert Decimal(response["cad_valuation"]["total"]) == 140
        summary = client.get(
            "/api/portfolio-summary/manual",
            params={**params, "books": ",".join(str(b.portfolio_id) for b in books)},
        ).json()
        assert Decimal(summary["cad_valuation"]["total"]) == 240
        duplicate = f"{books[0].portfolio_id},{books[0].portfolio_id}"
        assert (
            client.get(
                "/api/portfolio-summary/manual", params={**params, "books": duplicate}
            ).status_code
            == 400
        )
        assert client.get(path, params={**params, "fx_max_age_hours": 0}).json()["fx_error"]
    backup = backup_local(data, tmp_path / "artifacts")
    assert backup is not None and (data / "backups" / backup / "fx.sqlite").is_file()


def test_info_retries_and_feed_dedup(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    rss = b"""<rss><channel><item><title>Test</title>
    <link>https://www.bankofcanada.ca/test/</link>
    <pubDate>Mon, 05 Jan 2026 14:00:00 +0000</pubDate></item></channel></rss>"""
    data = tmp_path / "data"
    store = InformationStore(data / "information.sqlite")
    assert store.append(parse_feed(rss, now)) == 1
    assert store.append(parse_feed(rss, now + timedelta(seconds=1))) == 0
    assert store.recent(now - timedelta(seconds=1)) == []
    with TestClient(create_app(data), base_url="http://127.0.0.1") as client:
        body = {
            "id": str(uuid4()),
            "source": "note",
            "title": "Example",
            "url": "",
            "notes": "uncertain",
            "listings": [],
            "confirmed": True,
        }
        assert client.post("/api/information", json=body, headers=HEADERS).json() == {"inserted": 1}
        assert client.post("/api/information", json=body, headers=HEADERS).json() == {"inserted": 0}
        assert (
            client.post(
                "/api/information", json={**body, "notes": "different"}, headers=HEADERS
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/information",
                json={**body, "id": str(uuid4()), "url": "javascript:alert(1)"},
                headers=HEADERS,
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/information",
                json={**body, "id": str(uuid4()), "listings": [str(uuid4())]},
                headers=HEADERS,
            ).status_code
            == 400
        )
        assert len(client.get("/api/information").json()["items"]) == 2


def test_public_schedules_are_opt_in_and_share_cooldown(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    data = tmp_path / "data"
    calls: list[str] = []
    monkeypatch.setattr(public_sources, "fetch_rates", lambda _: calls.append("fx") or 1)
    monkeypatch.setattr(public_sources, "fetch_press", lambda _: calls.append("press") or 1)
    tick(data, tmp_path / "artifacts")
    assert calls == []
    with TestClient(create_app(data), base_url="http://127.0.0.1") as client:
        assert (
            client.post(
                "/api/operations/public-schedule",
                headers=HEADERS,
                json={"source": "boc-press", "enabled": True, "confirmed": True},
            ).status_code
            == 200
        )
        tick(data, tmp_path / "artifacts")
        tick(data, tmp_path / "artifacts")
        assert calls == ["press"]
        assert (
            client.post(
                "/api/information/bank-of-canada", headers=HEADERS, json={"confirmed": True}
            ).status_code
            == 429
        )
        assert (
            client.post(
                "/api/fx/bank-of-canada", headers=HEADERS, json={"confirmed": True}
            ).status_code
            == 200
        )
        assert calls == ["press", "fx"]
    settings = Operations(data / "operations.sqlite").settings()
    assert settings["public.boc-press.status"].startswith("Success")


def test_formal_run_saves_failure_and_demo_has_metrics(tmp_path: Path) -> None:
    data = tmp_path / "data"
    artifacts = tmp_path / "artifacts"
    with TestClient(create_app(data, artifacts), base_url="http://127.0.0.1") as client:
        assert client.get("/api/simulation/portfolio-demo").json()["synthetic"] is True
        body = {
            "experiments": ["not-a-real-file"],
            "initial_cash": "1000",
            "quantity": "1",
            "threshold": "10",
            "fee": "0",
            "slippage_bps": 0,
            "max_wait_hours": 48,
            "confirmed": True,
        }
        result = client.post("/api/research/run", headers=HEADERS, json=body).json()
        assert result["status"] == "failed"
        assert client.get("/api/research/runs").json() == [result["name"]]
        assert client.get("/api/research/run", params={"name": result["name"]}).json()["error"]
        assert client.get("/api/research/run", params={"name": "../../secret"}).status_code == 404


def test_formal_success_and_backup(tmp_path: Path) -> None:
    from uuid import UUID

    from quant_platform.domain.instruments import ListingId
    from quant_platform.domain.market_data import Bar
    from quant_platform.experiments import save_experiment
    from quant_platform.research import PriceHistory

    data = tmp_path / "data"
    artifacts = tmp_path / "artifacts"
    start = datetime(2026, 1, 5, 14, tzinfo=UTC)
    with TestClient(create_app(data, artifacts), base_url="http://127.0.0.1") as client:
        files = []
        for index in range(2):
            id_ = ListingId(uuid4())
            registration = {
                "listing_id": str(id_),
                "instrument_id": str(uuid4()),
                "symbol": f"DEMO{index}",
                "venue": "XTSE",
                "currency": "CAD",
                "asset_class": "equity",
                "confirmed": True,
            }
            assert (
                client.post("/api/registry", headers=HEADERS, json=registration).status_code == 200
            )
            bars = tuple(
                Bar(
                    id_,
                    at,
                    at + timedelta(hours=6),
                    at + timedelta(hours=6),
                    10.0,
                    10.0,
                    10.0,
                    10.0,
                    100,
                )
                for day in range(3)
                for at in [start + timedelta(days=day)]
            )
            history = PriceHistory(
                "synthetic:test",
                ListingId(UUID(str(id_))),
                start,
                bars[-1].end,
                bars[-1].available_at,
                bars,
            )
            name = f"experiment-{index}.json"
            save_experiment(artifacts / name, history)
            files.append(name)
        body = {
            "experiments": files,
            "initial_cash": "1000",
            "quantity": "2",
            "threshold": "10",
            "fee": "1",
            "slippage_bps": 0,
            "max_wait_hours": 48,
            "confirmed": True,
        }
        result = client.post("/api/research/run", headers=HEADERS, json=body).json()
        assert result["status"] == "complete"
        assert result["synthetic"] is True
        assert len(result["inputs"]) == 2
        assert Decimal(result["strategy"]["points"][-1]["equity"]) == 998
        assert result["strategy"] == result["benchmark"]
        saved = client.get("/api/research/run", params={"name": result["name"]}).json()
        assert saved["status"] == "complete"
        backup = backup_local(data, artifacts)
        assert backup is not None
        assert (data / "backups" / backup / "artifacts" / result["name"]).is_file()
        assert not (data / "manual-portfolios.sqlite").exists()


def test_press_rejects_xml_entities() -> None:
    with pytest.raises(ValueError, match="Invalid Bank of Canada RSS"):
        parse_feed(b'<!DOCTYPE rss [<!ENTITY x "text">]><rss/>', datetime.now(UTC))


def test_portfolio_price_shock_uses_validated_marks_and_fx(tmp_path: Path) -> None:
    store = PortfolioStore(tmp_path / "manual-portfolios.sqlite")
    book = store.create("Test")
    usd = Currency("USD")
    now = datetime.now(UTC)
    at = now - timedelta(days=1)
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "TEST", "XNYS", usd)
    store.record_many(
        book.portfolio_id,
        [
            (CashMovement(uuid4(), Money(Decimal(100), usd)), at),
            (Fill(uuid4(), listing, Decimal(2), Money(Decimal(20), usd)), at),
        ],
    )
    BarStore(tmp_path / "market.sqlite").write(
        "test:raw", [Bar(listing.listing_id, at - timedelta(days=1), at, now, 25, 25, 25, 25, 100)]
    )
    path = f"/api/portfolio/manual/{book.portfolio_id}"
    params = {
        "dataset": "test:raw",
        "max_age_hours": 72,
        "shock_bps": -2000,
        "fx_source": "manual:test",
        "fx_max_age_hours": 72,
    }
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        rate = {
            "source": "test",
            "currency": "USD",
            "rate": "1.4",
            "at": at.isoformat(),
            "confirmed": True,
        }
        assert client.post("/api/fx", headers=HEADERS, json=rate).status_code == 200
        result = client.get(path, params=params).json()
        assert Decimal(result["valuation"]["totals"]["USD"]) == 110
        assert Decimal(result["stress"]["totals"]["USD"]) == 100
        assert Decimal(result["cad_valuation"]["stress"]["change"]) == -14
        assert client.get(path, params={**params, "max_age_hours": 0}).status_code == 400
        assert client.get(path, params={"shock_bps": -2000}).status_code == 400
        assert client.get(path, params={**params, "shock_bps": -10001}).status_code == 422
