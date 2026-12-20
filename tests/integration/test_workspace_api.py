# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Exercise the migrated financial and research workflows through the local API."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
from pytest import MonkeyPatch

from quant_platform.api import create_app
from quant_platform.data import alpha_vantage
from quant_platform.data.alpha_vantage import AlphaVantage
from quant_platform.data.bars import BarStore
from quant_platform.data.imports import DailySnapshot
from quant_platform.domain.instruments import ListingId
from quant_platform.domain.market_data import Bar

_HEADERS = {"Origin": "http://127.0.0.1:5173", "X-Quant-Workspace": "1"}


def register(c: TestClient) -> str:
    id_ = str(uuid4())
    response = c.post(
        "/api/registry",
        headers=_HEADERS,
        json={
            "listing_id": id_,
            "instrument_id": str(uuid4()),
            "symbol": "VCN",
            "venue": "XTSE",
            "currency": "CAD",
            "asset_class": "etf",
            "confirmed": True,
        },
    )
    assert response.status_code == 200
    return id_


def test_manual_records_retry_and_history(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as c:
        body = {"name": "Actual", "confirmed": True}
        assert c.post("/api/portfolio/manual", json=body).status_code == 403
        book = c.post("/api/portfolio/manual", json=body, headers=_HEADERS).json()
        assert c.post("/api/portfolio/manual", json=body, headers=_HEADERS).json() == book
        path = f"/api/portfolio/manual/{book['id']}"
        before = datetime.now(UTC)
        effective = (before - timedelta(days=1)).isoformat()
        cash = {
            "entry_id": str(uuid4()),
            "effective_at": effective,
            "currency": "CAD",
            "amount": "1000.01",
            "confirmed": True,
        }
        assert c.post(path + "/cash", json=cash, headers=_HEADERS).json() == {"inserted": 1}
        assert c.post(path + "/cash", json=cash, headers=_HEADERS).json() == {"inserted": 0}
        assert (
            c.post(path + "/cash", json={**cash, "amount": "999"}, headers=_HEADERS).status_code
            == 400
        )
        fill = {
            "entry_id": str(uuid4()),
            "effective_at": effective,
            "listing_id": str(uuid4()),
            "quantity": "2.5",
            "price": "40.00",
            "fee": "1.01",
            "confirmed": True,
        }
        assert c.post(path + "/fill", json=fill, headers=_HEADERS).status_code == 400
        fill["listing_id"] = register(c)
        assert c.post(path + "/fill", json=fill, headers=_HEADERS).json() == {"inserted": 1}
        assert c.post(path + "/fill", json=fill, headers=_HEADERS).json() == {"inserted": 0}
        assert c.get(path).json()["cash"] == {"CAD": "899.000"}
        assert c.get(path).json()["positions"][0]["quantity"] == "2.5"
        entries = c.get(path + "/entries").json()
        assert len(entries) == 2
        assert c.get(path + "/entries", params={"as_of": before.isoformat()}).json() == []
        assert c.get(path, params={"as_of": before.isoformat()}).json()["cash"] == {}
        assert c.get(path.replace("manual", "simulated")).status_code == 404


def test_record_rejects_future_and_missing_confirmation(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as c:
        book = c.post(
            "/api/portfolio/simulated", headers=_HEADERS, json={"name": "Demo", "confirmed": True}
        ).json()
        path = f"/api/portfolio/simulated/{book['id']}/cash"
        cash = {
            "entry_id": str(uuid4()),
            "effective_at": "2099-01-01T00:00:00Z",
            "currency": "CAD",
            "amount": "10",
            "confirmed": True,
        }
        assert c.post(path, json=cash, headers=_HEADERS).status_code == 400
        cash["effective_at"] = datetime.now(UTC).isoformat()
        assert c.post(path, json={**cash, "confirmed": False}, headers=_HEADERS).status_code == 422
        assert c.post(path, json={**cash, "amount": "0"}, headers=_HEADERS).status_code == 400
        assert c.get(path.rsplit("/", 1)[0] + "/entries").json() == []


def test_download_uses_registry_and_shared_import(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    def fetch(_source: AlphaVantage, symbol: str, listing_id: ListingId) -> DailySnapshot:
        assert symbol == "VCN.TRT"
        now = datetime.now(UTC)
        end = now - timedelta(days=1)
        return DailySnapshot(
            "raw",
            now,
            [Bar(listing_id, end - timedelta(days=1), end, now, 10, 10, 10, 10, 5)],
            ".csv",
        )

    monkeypatch.setattr(AlphaVantage, "fetch", fetch)
    monkeypatch.delenv("ALPHA_VANTAGE_API_KEY", raising=False)
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as c:
        listing = register(c)
        body = {
            "provider": "alpha-vantage",
            "listing_id": listing,
            "symbol": "VCN.TRT",
            "confirmed": True,
        }
        assert c.post("/api/download", json=body, headers=_HEADERS).status_code == 400
        monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", "test-only")
        assert c.post("/api/download", json=body, headers=_HEADERS).json()["inserted"] == 1
        assert c.get("/api/market").json()[0]["provider_symbol"] == "VCN.TRT"
        response = c.post("/api/download", json={**body, "symbol": "OTHER"}, headers=_HEADERS)
        assert response.status_code == 400
        assert "already mapped" in response.json()["detail"]


def test_freeze_checks_exact_displayed_data(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    data = tmp_path / "data"
    data.mkdir()
    listing = ListingId(uuid4())
    end = datetime.now(UTC) - timedelta(days=3)
    start = end - timedelta(days=1)
    store = BarStore(data / "market.sqlite")
    store.write("test:raw", [Bar(listing, start, end, end, 10, 10, 10, 10, 5)])
    params = {
        "dataset": "test:raw",
        "listing_id": str(listing),
        "start": start.isoformat(),
        "end": end.isoformat(),
    }
    with TestClient(create_app(data, artifacts), base_url="http://127.0.0.1") as c:
        history = c.get("/api/history", params=params).json()
        body = {
            **params,
            "as_of": history["as_of"],
            "fingerprint": history["fingerprint"],
            "confirmed": True,
        }
        store.write(
            "test:raw", [Bar(listing, start, end, end + timedelta(days=1), 11, 11, 11, 11, 5)]
        )
        assert c.post("/api/experiments", json=body, headers=_HEADERS).status_code == 400
        assert c.get("/api/experiments").json() == []
        current = c.get("/api/history", params=params).json()
        body.update(as_of=current["as_of"], fingerprint=current["fingerprint"])
        result = c.post("/api/experiments", json=body, headers=_HEADERS)
        assert result.status_code == 200
        name = result.json()["name"]
        assert c.get("/api/experiments").json() == [name]
        store.write(
            "test:raw", [Bar(listing, start, end, end + timedelta(days=2), 12, 12, 12, 12, 5)]
        )
        assert c.get("/api/experiment", params={"name": name}).json() == current
        assert c.get("/api/experiment", params={"name": "../secret"}).status_code == 404
        result = c.get("/api/simulation/demo").json()
        assert result["synthetic"] is True
        assert result["points"] and result["attempts"]


def test_download_reports_provider_limit_without_payload(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    def fetch(_symbol: str, _key: str) -> tuple[str, datetime]:
        return '{"Information":"rate limit reached: SECRET"}', datetime.now(UTC)

    monkeypatch.setattr(alpha_vantage, "download_daily", fetch)
    monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", "SECRET")
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as c:
        listing = register(c)
        response = c.post(
            "/api/download",
            headers=_HEADERS,
            json={
                "provider": "alpha-vantage",
                "listing_id": listing,
                "symbol": "VCN.TRT",
                "confirmed": True,
            },
        )
        assert response.status_code == 400
        assert "request limit" in response.json()["detail"]
        assert "SECRET" not in response.text


def test_archive_mapping_discovery_and_adoption(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    original = str(uuid4())
    archive = tmp_path / "raw" / "alpha-vantage" / original
    archive.mkdir(parents=True)
    (archive / "symbol.txt").write_text("IBM\n", encoding="utf-8")
    calls: list[ListingId] = []

    def fetch(_source: AlphaVantage, symbol: str, listing_id: ListingId) -> DailySnapshot:
        assert symbol == "IBM"
        calls.append(listing_id)
        now = datetime.now(UTC)
        end = now - timedelta(days=1)
        return DailySnapshot(
            "raw",
            now,
            [Bar(listing_id, end - timedelta(days=1), end, now, 10, 10, 10, 10, 5)],
            ".csv",
        )

    monkeypatch.setattr(AlphaVantage, "fetch", fetch)
    monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", "test-only")
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as c:
        assert c.get("/api/market").json() == []
        assert c.get("/api/provider-mappings/alpha-vantage").json() == [
            {"listing_id": original, "symbol": "IBM"}
        ]
        assert c.get("/api/provider-mappings/unknown").status_code == 422
        assert not (tmp_path / "market.sqlite").exists()
        wrong = register(c)
        body = {
            "provider": "alpha-vantage",
            "listing_id": wrong,
            "symbol": "IBM",
            "confirmed": True,
        }
        rejected = c.post("/api/download", json=body, headers=_HEADERS)
        assert rejected.status_code == 400
        assert original in rejected.json()["detail"]
        assert not calls
        assert not (tmp_path / "operations.sqlite").exists()
        registered = c.post(
            "/api/registry",
            headers=_HEADERS,
            json={
                "listing_id": original,
                "instrument_id": str(uuid4()),
                "symbol": "IBM",
                "venue": "XNYS",
                "currency": "USD",
                "asset_class": "equity",
                "confirmed": True,
            },
        )
        assert registered.status_code == 200
        assert (
            c.post(
                "/api/download", json={**body, "listing_id": original}, headers=_HEADERS
            ).status_code
            == 200
        )
        assert [str(id_) for id_ in calls] == [original]
        assert c.get("/api/market").json()[0]["listing_id"] == original
        assert c.get("/api/provider-mappings/alpha-vantage").json() == [
            {"listing_id": original, "symbol": "IBM"}
        ]


def test_empty_mapping_read_is_nonmutating(tmp_path: Path) -> None:
    path = tmp_path / "data"
    with TestClient(create_app(path), base_url="http://127.0.0.1") as c:
        assert c.get("/api/provider-mappings/alpha-vantage").json() == []
    assert not path.exists()
