# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pytest import MonkeyPatch

from quant_platform.api import create_app
from quant_platform.data import catalog_intake
from quant_platform.data.source_catalog import seeds
from quant_platform.operations import NotDue, Operations

HEADERS = {"Origin": "http://127.0.0.1:5173", "X-Quant-Workspace": "1"}


def test_old_database_history_read_does_not_create_table(tmp_path: Path) -> None:
    path = tmp_path / "operations.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    assert Operations(path, read_only=True).catalog_attempts("example") == []
    with sqlite3.connect(path) as conn:
        assert (
            conn.execute("SELECT name FROM sqlite_master WHERE name='catalog_attempts'").fetchone()
            is None
        )


def test_atomic_catalog_cooldown_and_late_completion(tmp_path: Path) -> None:
    ops = Operations(tmp_path / "operations.sqlite")
    now = datetime.now(UTC) - timedelta(hours=2)
    wait = timedelta(minutes=30)
    first = ops.claim_catalog("a", "host", wait, now=now)
    with pytest.raises(NotDue):
        ops.claim_catalog("a", "host", wait, now=now + timedelta(seconds=16))
    # Rejected source reservation must not consume the host cooldown.
    ops.claim_catalog("b", "host", wait, now=now + timedelta(seconds=16))
    second = ops.claim_catalog("a", "host", wait, now=now + wait)
    ops.finish_catalog("a", second, "success", "Success: new", received=2, inserted=1, rejected=0)
    ops.finish_catalog("a", first, "failed", "Failed: older")
    assert ops.settings()["public.catalog.source.a.status"] == "Success: new"
    attempts = ops.catalog_attempts("a")
    assert [(row.status, row.received) for row in attempts] == [("success", 2), ("failed", None)]
    assert ops.catalog_attempts("b")[0].status == "pending"


def test_catalog_api_records_outcomes_without_storing_raw_data(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    source = next(s for s in seeds() if s.kind == "feed")
    monkeypatch.setattr(catalog_intake, "fetch_bytes", lambda *args, **kwargs: b"invalid feed")
    path = f"/api/sources/{source.id}"
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        assert client.get(f"{path}/attempts").json()["attempts"] == []
        assert not (tmp_path / "operations.sqlite").exists()
        response = client.post(f"{path}/refresh", headers=HEADERS, json={"confirmed": True})
        assert response.status_code == 400
        rows = client.get(f"{path}/attempts").json()["attempts"]
        assert len(rows) == 1 and rows[0]["status"] == "failed"
        assert rows[0]["received"] is None
        response = client.post(f"{path}/refresh", headers=HEADERS, json={"confirmed": True})
        assert response.status_code == 429
        assert len(client.get(f"{path}/attempts").json()["attempts"]) == 1


def test_missing_sec_contact_does_not_reserve_or_starve_other_feeds(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from quant_platform.data.catalog_jobs import configure, refresh_catalog_due
    from quant_platform.data.source_catalog import SecContactRequired, discover

    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    sec = next(s for s in seeds() if s.kind == "sec")
    feed = next(s for s in seeds() if s.provider == "statcan")
    with pytest.raises(SecContactRequired):
        discover(tmp_path, "sec")
    assert list(tmp_path.iterdir()) == []
    calls: list[str] = []

    def fetch(url: str, **_: object) -> bytes:
        calls.append(url)
        return (
            b"<rss><channel><item><title>Release</title>"
            b"<link>https://example.org/1</link></item></channel></rss>"
        )

    monkeypatch.setattr(catalog_intake, "fetch_bytes", fetch)
    with pytest.raises(SecContactRequired):
        catalog_intake.refresh_source(tmp_path, sec.id)
    ops = Operations(tmp_path / "operations.sqlite")
    assert not ops.catalog_attempts(sec.id)
    assert "public.catalog.host.sec.attempt" not in ops.settings()
    configure(tmp_path, [sec.id, feed.id])
    refresh_catalog_due(tmp_path, ops)
    assert calls == [feed.url]
    assert not ops.catalog_attempts(sec.id)
    assert ops.catalog_attempts(feed.id)[0].status == "success"
    assert "public.catalog.host.sec.attempt" not in ops.settings()
