# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from quant_platform.api import create_app
from quant_platform.domain.instruments import ListingId
from quant_platform.information import EvidenceReview, Information, InformationStore

HEADERS = {"Origin": "http://127.0.0.1:5173", "X-Quant-Workspace": "1"}


def test_review_history_and_retries(tmp_path: Path) -> None:
    path = tmp_path / "information.sqlite"
    before = datetime.now(UTC) - timedelta(days=1)
    item = Information(uuid4(), "feed", "Headline", "", "Original", None, before, (), "routine")
    store = InformationStore(path)
    store.append([item])
    listing = ListingId(uuid4())
    review = EvidenceReview(uuid4(), item.id, None, (listing,), "material", "Exposure assessment")
    assert store.review(review) == 1
    assert store.review(review) == 0
    cutoff = datetime.now(UTC)
    old = store.recent(before)[0]
    assert old["listings"] == [] and old["priority"] == "routine"
    reviewed = store.search(cutoff, query="assessment", listing_ids=(listing,))[0][0]
    assert reviewed["notes"] == "Original"
    assert reviewed["review_id"] == str(review.id)
    assert reviewed["priority"] == "material"
    assert store.search(cutoff, unlinked=True)[0] == []
    assert store.search(cutoff, reviewed=True)[0] == [reviewed]
    assert store.search(cutoff, reviewed=False)[0] == []
    assert store.search(before, reviewed=False)[0] == [old]
    assert store.append([item]) == 0  # Repeated ingestion never rewrites original evidence.
    with pytest.raises(ValueError, match="refresh"):
        store.review(EvidenceReview(uuid4(), item.id, None, (), "routine", "stale"))
    with pytest.raises(ValueError, match="Conflicting"):
        store.review(EvidenceReview(review.id, item.id, None, (), "routine", "changed"))
    newer = EvidenceReview(uuid4(), item.id, review.id, (), "routine", "Revised")
    assert store.review(newer) == 1
    assert store.recent(cutoff)[0] == reviewed
    assert store.recent(datetime.now(UTC))[0]["review_id"] == str(newer.id)
    assert store.references((listing,))  # Removed links remain protected from ID repair.


def test_read_old_database_without_migration(tmp_path: Path) -> None:
    path = tmp_path / "information.sqlite"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE information (id TEXT, available_at TEXT, payload TEXT)")
    assert InformationStore(path, read_only=True).recent(datetime.now(UTC)) == []
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [
            ("information",)
        ]


def test_review_api_requires_confirmation_and_registered_links(tmp_path: Path) -> None:
    item = Information(
        uuid4(),
        "feed",
        "Headline",
        "",
        "",
        None,
        datetime.now(UTC) - timedelta(days=1),
        (),
        "routine",
    )
    InformationStore(tmp_path / "information.sqlite").append([item])
    listing = str(uuid4())
    body = {"id": str(uuid4()), "listings": [listing], "priority": "urgent", "confirmed": True}
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        path = f"/api/information/{item.id}/review"
        assert client.post(path, json=body).status_code == 403
        assert client.post(path, headers=HEADERS, json=body).status_code == 400
        registration = {
            "listing_id": listing,
            "instrument_id": str(uuid4()),
            "symbol": "TEST",
            "venue": "XTSE",
            "currency": "CAD",
            "asset_class": "equity",
            "confirmed": True,
        }
        assert client.post("/api/registry", headers=HEADERS, json=registration).status_code == 200
        assert client.post(path, headers=HEADERS, json=body).json() == {"inserted": 1}
        assert client.post(path, headers=HEADERS, json=body).json() == {"inserted": 0}
        assert client.get("/api/information?priority=urgent").json()["items"][0]["listings"] == [
            listing
        ]
