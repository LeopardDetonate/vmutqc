"""Local API integration, no external requests or permanent licensed data."""

from datetime import UTC, date, datetime, timedelta
from math import sin
from pathlib import Path

from fastapi.testclient import TestClient
from pytest import MonkeyPatch

from quant_platform import sweep_api
from quant_platform.api import create_app
from quant_platform.data import catalog_intake
from quant_platform.data.source_catalog import seeds
from quant_platform.domain.market_data import Session

HEADERS = {"Origin": "http://127.0.0.1:5173", "X-Quant-Workspace": "1"}


def test_catalog_api_and_acquisition(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    source = next(s for s in seeds() if s.provider == "statcan")
    raw = (
        b"<rss><channel><item><title>Release</title>"
        b"<link>https://example.org/1</link></item></channel></rss>"
    )
    monkeypatch.setattr(catalog_intake, "fetch_bytes", lambda *a, **kw: raw)
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        result = client.get("/api/sources?provider=sec&limit=10").json()
        assert result["matched"] == 1000 and len(result["sources"]) == 10
        assert not (tmp_path / "operations.sqlite").exists()
        path = f"/api/sources/{source.id}/refresh"
        assert client.post(path, json={"confirmed": True}).status_code == 403
        assert client.post(path, headers=HEADERS, json={"confirmed": True}).json()["inserted"] == 1
        assert client.post(path, headers=HEADERS, json={"confirmed": True}).status_code == 429
        assert client.get("/api/information").json()["items"][0]["title"] == "Release"
        attempts = client.get(f"/api/sources/{source.id}/attempts").json()["attempts"]
        assert len(attempts) == 1
        assert attempts[0]["status"] == "success"
        assert attempts[0]["received"] == attempts[0]["inserted"] == 1
        assert (
            client.post(
                "/api/sources/schedule",
                headers=HEADERS,
                json={"ids": [source.id], "confirmed": True},
            ).status_code
            == 200
        )


def test_sweep_fetches_each_symbol_once_without_storage(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    calls: list[str] = []

    def fetch(symbol: str, start: date, end: date) -> tuple[tuple[Session, ...], datetime]:
        calls.append(symbol)
        return tuple(
            Session(start + timedelta(days=i), 100 + sin(i), 100 + sin(i))
            for i in range((end - start).days + 1)
        ), datetime.now(UTC)

    monkeypatch.setattr(sweep_api, "fetch_sessions", fetch)
    with TestClient(
        create_app(tmp_path / "data", tmp_path / "artifacts"), base_url="http://127.0.0.1"
    ) as client:
        body = {
            "symbols": ["SPY", "VTI"],
            "start": "2020-01-01",
            "end": "2020-06-30",
            "split": "2020-04-15",
            "windows": [5, 20],
            "thresholds": [1, 1.5],
            "holds": [5, 10],
            "confirmed": True,
        }
        response = client.post("/api/research/mean-sweep", headers=HEADERS, json=body)
        assert response.status_code == 200, response.text
        payload = response.json()
        assert len(payload["study"]["rows"]) == 20
        assert calls == ["SPY", "VTI"]
        assert payload["point_in_time_verified"] is False
        assert list(tmp_path.iterdir()) == []


def test_built_workspace_serves_only_frontend_and_keeps_api_guard(tmp_path: Path) -> None:
    dist = tmp_path / "frontend"
    dist.mkdir()
    (dist / "index.html").write_text("<html>workspace</html>")
    (tmp_path / ".env").write_text("not served")
    with TestClient(
        create_app(tmp_path / "data", frontend_dist=dist), base_url="http://127.0.0.1:5173"
    ) as client:
        assert client.get("/").text == "<html>workspace</html>"
        assert client.get("/.env").status_code == 404
        assert client.get("/api/overview").status_code == 200
        assert (
            client.post("/api/sources/schedule", json={"confirmed": True, "ids": []}).status_code
            == 403
        )


def test_catalog_status_filters(tmp_path: Path) -> None:
    from quant_platform.operations import Operations

    sources = seeds()
    good, bad = sources[:2]
    ops = Operations(tmp_path / "operations.sqlite")
    ops.set_setting(f"public.catalog.source.{good.id}.status", "Success: 0 new, 0 invalid records")
    ops.set_setting(f"public.catalog.source.{bad.id}.status", "Preview failed")
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        result = client.get("/api/sources?state=success").json()
        assert result["matched"] == 1
        assert result["sources"][0]["id"] == good.id
        assert result["status_counts"]["failed"] == 1
        assert result["status_counts"]["untried"] == len(sources) - 2
        failed = client.get("/api/sources?state=failed").json()
        assert failed["sources"][0]["id"] == bad.id
        assert client.get("/api/sources?state=scheduled").json()["matched"] == 0


def test_issuer_candidate_search_prioritizes_literal_tickers(tmp_path: Path) -> None:
    from quant_platform.data.source_catalog import Catalog, parse_sec_catalog

    # Bundled seed ticker and a discovered title with multiple listed tickers.
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        result = client.get("/api/sources?provider=sec&q=A&limit=1").json()
        assert result["sources"][0]["title"] == "A"
        assert result["sources"][0]["exact_issuer_ticker"] is True
        assert result["sources"][0]["objective_route_status"] == "route_missing"
        assert result["sources"][0]["objective_configured"] is False
        assert list(tmp_path.iterdir()) == []
        catalog = Catalog(tmp_path / "sources.sqlite")
        catalog.add(
            parse_sec_catalog(
                b'{"0":{"cik_str":123,"ticker":"ZZTEST","title":"Example Corp"},'
                b'"1":{"cik_str":123,"ticker":"ZZT","title":"Example Corp"}}'
            )
        )
        result = client.get("/api/sources?provider=sec&q=ZZT&limit=1").json()
        assert result["sources"][0]["exact_issuer_ticker"] is True
        assert result["sources"][0]["title"] == "Example Corp (ZZT, ZZTEST)"
        assert not (tmp_path / "operations.sqlite").exists()
        assert not (tmp_path / "information.sqlite").exists()
