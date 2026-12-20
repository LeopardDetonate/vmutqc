# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Quota, independent acquisition, backups and local GUI API regressions."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from quant_platform.api import create_app
from quant_platform.artifacts import write_private
from quant_platform.backups import backup_local, backup_names
from quant_platform.data.alpha_vantage import AlphaVantage
from quant_platform.data.imports import DailySnapshot, import_daily
from quant_platform.data.registry import ReferenceListing, Registry
from quant_platform.domain.instruments import AssetClass, InstrumentId, Listing, ListingId
from quant_platform.domain.market_data import Bar
from quant_platform.domain.money import Currency
from quant_platform.operations import NotDue, Operations, QuotaExceeded
from quant_platform.worker import WATCHLIST_KEY, acquire_due, tick

_HEADERS = {"Origin": "http://127.0.0.1:5173", "X-Quant-Workspace": "1"}


class FakeSource:
    name = "alpha-vantage"
    dataset = "alpha-vantage:example"
    daily_limit = 2

    def __init__(self) -> None:
        self.calls = 0
        self.fail = False

    def fetch(self, symbol: str, listing_id: ListingId) -> DailySnapshot:
        self.calls += 1
        if self.fail:
            raise RuntimeError("private provider error")
        now = datetime.now(UTC)
        end = now - timedelta(days=1)
        return DailySnapshot(
            symbol,
            now,
            [Bar(listing_id, end - timedelta(days=1), end, now, 10, 10, 10, 10, 5)],
            ".csv",
        )


def test_quota_is_atomic_and_failed_attempts_count(tmp_path: Path) -> None:
    ops = Operations(tmp_path / "operations.sqlite")
    now = datetime.now(UTC)
    id_ = ListingId(uuid4())

    def reserve(_: int) -> str | None:
        try:
            return ops.reserve("example", id_, limit=2, now=now)
        except QuotaExceeded:
            return None

    with ThreadPoolExecutor(max_workers=5) as pool:
        ids = [id_ for id_ in pool.map(reserve, range(5)) if id_ is not None]
    assert len(ids) == 2
    ops.finish(ids[0], None)
    assert ops.used("example", now) == 2
    assert {r.status for r in ops.recent()} == {"reserved", "failed"}
    with pytest.raises(NotDue):
        ops.reserve("example", id_, limit=2, minimum_interval=timedelta(days=1), now=now)
    assert ops.used("example", now + timedelta(days=1)) == 0
    ops.reserve("example", id_, limit=2, now=now + timedelta(days=1))


def test_manual_and_worker_share_budget_and_mapping(tmp_path: Path) -> None:
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "IBM", "XNYS", Currency("USD"))
    missing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "ABC", "XNYS", Currency("USD"))
    registry = Registry(tmp_path / "registry.sqlite")
    for item in (listing, missing):
        registry.register(ReferenceListing(item, AssetClass.EQUITY))
        registry.set_member("Main", item.listing_id, included=True)
    source = FakeSource()
    db = tmp_path / "market.sqlite"
    import_daily(source, "IBM", listing.listing_id, db)
    ops = Operations(tmp_path / "operations.sqlite")
    ops.set_setting(WATCHLIST_KEY, "Main")
    assert acquire_due(tmp_path, source, "Main") == "0 succeeded, 0 failed, 1 unmapped"
    assert source.calls == 1  # Already requested today; never guess ABC's alias.
    source.fail = True
    with pytest.raises(RuntimeError, match="private provider error"):
        import_daily(source, "IBM", listing.listing_id, db)
    assert source.calls == 2
    assert acquire_due(tmp_path, source, "Main").startswith("Acquisition cooling down")
    with pytest.raises(QuotaExceeded):
        import_daily(source, "IBM", listing.listing_id, db)
    assert source.calls == 2
    assert ops.used(source.name, datetime.now(UTC)) == 2


def test_worker_can_run_without_key_or_schedule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ALPHA_VANTAGE_API_KEY", raising=False)
    data = tmp_path / "data"
    tick(data, tmp_path / "artifacts")
    ops = Operations(data / "operations.sqlite", read_only=True)
    assert ops.settings()["worker.status"] == "Acquisition paused"
    assert ops.settings()["worker.heartbeat"]
    assert len(backup_names(data)) == 1
    tick(data, tmp_path / "artifacts")
    assert len(backup_names(data)) == 1
    assert ops.recent() == []


def test_backup_contains_consistent_db_and_only_allowed_files(tmp_path: Path) -> None:
    data, artifacts = tmp_path / "data", tmp_path / "artifacts"
    ops = Operations(data / "operations.sqlite")
    ops.set_setting("demo", "before")
    raw = data / "raw" / "source" / str(uuid4())
    write_private(raw / "symbol.txt", "ABC")
    write_private(raw / "20260101T000000.000000Z.csv", "payload")
    write_private(raw / ".partial-secret", "not a snapshot")
    write_private(artifacts / "experiment-example.json", "{}")
    write_private(artifacts / "secret.txt", "private")
    write_private(data / ".env", "do not copy")
    name = backup_local(data, artifacts)
    assert name is not None
    backup = data / "backups" / name
    ops.set_setting("demo", "after")
    assert Operations(backup / "operations.sqlite", read_only=True).settings()["demo"] == "before"
    assert (backup / "raw" / raw.relative_to(data / "raw") / "symbol.txt").read_text() == "ABC"
    assert (backup / "artifacts" / "experiment-example.json").read_text() == "{}"
    assert not list(backup.rglob(".env")) and not list(backup.rglob("*secret*"))
    assert backup.stat().st_mode & 0o777 == 0o700
    with closing(sqlite3.connect(backup / "operations.sqlite")) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    assert backup_local(data, artifacts, minimum_interval=timedelta(days=1)) is None


def test_operations_api_read_only_and_confirmed_writes(tmp_path: Path) -> None:
    data = tmp_path / "data"
    with TestClient(create_app(data, tmp_path / "artifacts"), base_url="http://127.0.0.1") as c:
        status = c.get("/api/operations")
        assert status.status_code == 200 and status.json()["limit"] == AlphaVantage.daily_limit
        assert not data.exists()
        schedule = {"watchlist": "unknown", "confirmed": True}
        assert c.post("/api/operations/schedule", json=schedule).status_code == 403
        invalid = c.post("/api/operations/schedule", json=schedule, headers=_HEADERS)
        assert invalid.status_code == 400
        assert (
            c.post(
                "/api/operations/schedule", json={**schedule, "watchlist": ""}, headers=_HEADERS
            ).status_code
            == 200
        )
        assert c.get("/api/operations").json()["watchlist"] == ""
        result = c.post("/api/operations/backup", json={"confirmed": True}, headers=_HEADERS)
        assert result.status_code == 200
        assert c.get("/api/operations").json()["backups"] == [result.json()["name"]]


def test_worker_downloads_due_verified_listing(tmp_path: Path) -> None:
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "IBM", "XNYS", Currency("USD"))
    registry = Registry(tmp_path / "registry.sqlite")
    registry.register(ReferenceListing(listing, AssetClass.EQUITY))
    registry.set_member("Main", listing.listing_id, included=True)
    ops = Operations(tmp_path / "operations.sqlite")
    ops.set_setting(WATCHLIST_KEY, "Main")
    # A previously verified archived mapping is sufficient, even if storage failed.
    write_private(
        tmp_path / "raw" / "alpha-vantage" / str(listing.listing_id) / "symbol.txt", "IBM\n"
    )
    source = FakeSource()
    assert acquire_due(tmp_path, source, "Main") == "1 succeeded, 0 failed, 0 unmapped"
    assert acquire_due(tmp_path, source, "Main") == "0 succeeded, 0 failed, 0 unmapped"
    assert source.calls == 1
    assert ops.recent()[0].status == "success"
    assert (tmp_path / "market.sqlite").is_file()
    ops.set_setting(WATCHLIST_KEY, "")
    assert acquire_due(tmp_path, source, "Main") == "0 succeeded, 0 failed, 0 unmapped"
    assert source.calls == 1


def test_corrupt_database_does_not_publish_backup(tmp_path: Path) -> None:
    (tmp_path / "market.sqlite").write_bytes(b"not a database")
    with pytest.raises(sqlite3.DatabaseError):
        backup_local(tmp_path, tmp_path / "artifacts")
    assert backup_names(tmp_path) == []
