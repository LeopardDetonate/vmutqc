from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pytest import MonkeyPatch

from quant_platform import api
from quant_platform.data import massive
from quant_platform.domain.market_data import Session

HEADERS = {"Origin": "http://127.0.0.1:5173", "X-Quant-Workspace": "1"}


def test_expiry_blocks_network(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("MASSIVE_API_KEY", "private")
    monkeypatch.setenv("MASSIVE_RESEARCH_UNTIL", "2000-01-01")
    monkeypatch.setattr(massive, "_rows", lambda *args: pytest.fail("network called"))
    with pytest.raises(ValueError, match="ended"):
        massive.fetch_sessions("SPY", date(1999, 1, 1), date(1999, 2, 1))


def test_parse_actions_and_split_guard() -> None:
    start = date(2025, 1, 2)
    t = int(datetime(2025, 1, 2, 5, tzinfo=UTC).timestamp() * 1000)
    bars: list[dict[str, object]] = [{"t": t, "o": 100, "c": 101, "v": 1000}]
    dividends: list[dict[str, object]] = [
        {"id": "1", "ex_dividend_date": str(start), "cash_amount": 1, "currency": "USD"}
    ]
    result = massive.parse_sessions(bars, dividends, [], start, start)
    assert result == (Session(start, 100, 101, 1),)
    with pytest.raises(ValueError, match="Split"):
        massive.parse_sessions(bars, dividends, [{"id": "2"}], start, start)
    with pytest.raises(ValueError, match="duplicate"):
        massive.parse_sessions(bars, dividends * 2, [], start, start)


def test_research_api_is_transient(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    start = date(2025, 1, 1)
    sessions = tuple(
        Session(start + timedelta(days=i), price, price)
        for i, price in enumerate([100, 101, 90, 95, 110, 100, 90, 94, 110, 100])
    )
    monkeypatch.setattr(api, "fetch_sessions", lambda *_: (sessions, datetime.now(UTC)))
    monkeypatch.setenv("MASSIVE_RESEARCH_UNTIL", "2027-01-01")
    with TestClient(
        api.create_app(tmp_path / "data", tmp_path / "artifacts"), base_url="http://127.0.0.1"
    ) as client:
        body = {
            "symbol": "SPY",
            "start": str(start),
            "end": str(start + timedelta(days=9)),
            "windows": [2, 3],
            "entry_z": 0.5,
            "max_hold": 3,
            "cost_bps": 5,
            "hurdle": 0.05,
            "confirmed": True,
        }
        assert client.post("/api/research/mean-reversion", json=body).status_code == 403
        response = client.post("/api/research/mean-reversion", json=body, headers=HEADERS)
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["result"]["trades"]
        assert not list(tmp_path.iterdir())


def test_fetch_requests_explicit_raw_and_actions(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("MASSIVE_API_KEY", "private")
    monkeypatch.setenv("MASSIVE_RESEARCH_UNTIL", "2099-01-01")
    start, end = date(2025, 1, 2), date(2025, 1, 3)
    calls: list[tuple[str, dict[str, str], str | None]] = []

    def rows(
        path: str, params: dict[str, str], key: str, *, raw_ticker: str | None = None
    ) -> list[dict[str, object]]:
        assert key == "private"
        calls.append((path, params, raw_ticker))
        if raw_ticker:
            return [
                {
                    "t": int(datetime(2025, 1, d, 5, tzinfo=UTC).timestamp() * 1000),
                    "o": 100,
                    "c": 101,
                    "v": 1000,
                }
                for d in (2, 3)
            ]
        return []

    monkeypatch.setattr(massive, "_rows", rows)
    sessions, observed = massive.fetch_sessions("SPY", start, end)
    assert len(sessions) == 2 and observed.tzinfo is UTC
    assert calls[0][1]["adjusted"] == "false" and calls[0][2] == "SPY"
    assert calls[1][1]["ex_dividend_date.gte"] == str(start)
    assert calls[2][1]["execution_date.lte"] == str(end)


def test_key_only_and_calendar_missing_session(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("MASSIVE_API_KEY", "private")
    monkeypatch.delenv("MASSIVE_RESEARCH_UNTIL", raising=False)
    start, end = date(2025, 1, 2), date(2025, 1, 3)
    days = [2, 3]

    def rows(
        path: str, params: dict[str, str], key: str, *, raw_ticker: str | None = None
    ) -> list[dict[str, object]]:
        if raw_ticker:
            return [
                {
                    "t": int(datetime(2025, 1, day, 5, tzinfo=UTC).timestamp() * 1000),
                    "o": 100,
                    "c": 101,
                    "v": 1000,
                }
                for day in days
            ]
        return []

    monkeypatch.setattr(massive, "_rows", rows)
    assert len(massive.fetch_sessions("SPY", start, end)[0]) == 2
    days.pop()
    with pytest.raises(ValueError, match="1 missing"):
        massive.fetch_sessions("SPY", start, end)


def test_preset_and_comparison_api(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    start = date(2025, 1, 1)
    sessions = tuple(
        Session(start + timedelta(days=i), p, p)
        for i, p in enumerate([100, 101, 90, 95, 110, 100] * 20)
    )
    monkeypatch.setattr(api, "fetch_sessions", lambda *_: (sessions, datetime.now(UTC)))
    monkeypatch.delenv("MASSIVE_RESEARCH_UNTIL", raising=False)
    with TestClient(
        api.create_app(tmp_path / "data", tmp_path / "artifacts"), base_url="http://127.0.0.1"
    ) as client:
        preset = client.get("/api/research/mean-reversion/preset")
        assert preset.status_code == 200
        assert preset.json()["windows"] == [5, 20, 60]
        body = {
            **preset.json(),
            "start": str(start),
            "end": str(sessions[-1].day),
            "split": str(sessions[60].day),
            "windows": [2, 3],
            "entry_z": 0.5,
            "confirmed": True,
        }
        response = client.post("/api/research/mean-reversion", json=body, headers=HEADERS)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["expires_on"] is None and len(result["comparisons"]) == 3
        assert result["result"]["start"] == body["split"]
        assert not list(tmp_path.iterdir())
