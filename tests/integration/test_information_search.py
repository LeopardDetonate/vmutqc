# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Search full evidence history without changing records or revealing later information."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from quant_platform.api import create_app
from quant_platform.domain.instruments import ListingId
from quant_platform.information import Information, InformationStore


def test_search_before_pagination_and_cutoff(tmp_path: Path) -> None:
    store = InformationStore(tmp_path / "information.sqlite")
    cutoff = datetime.now(UTC) - timedelta(days=1)
    listing = ListingId(uuid4())
    old = Information(
        uuid4(),
        "source",
        "Économie",
        "",
        "historic release",
        None,
        cutoff - timedelta(days=2),
        (listing,),
        "material",
    )
    noise = [
        Information(
            uuid4(),
            "source",
            f"Noise {i}",
            "",
            "",
            None,
            cutoff - timedelta(hours=1),
            (),
            "routine",
        )
        for i in range(210)
    ]
    later = Information(
        uuid4(),
        "source",
        "Économie later",
        "",
        "",
        None,
        cutoff + timedelta(hours=1),
        (listing,),
        "material",
    )
    store.append([old, *noise, later])
    assert str(old.id) not in {row["id"] for row in store.recent(cutoff)}
    rows, more = store.search(cutoff, query="ÉCONOMIE", priority="material", limit=1)
    assert [r["id"] for r in rows] == [str(old.id)] and not more
    assert store.search(cutoff, listing_ids=())[0] == []
    assert store.search(cutoff, listing_ids=(listing,))[0] == rows
    assert store.search(cutoff, unlinked=True, limit=1)[1]
    first, more = store.search(cutoff, limit=1)
    second, _ = store.search(cutoff, limit=1, offset=1)
    assert more and first[0]["id"] != second[0]["id"]
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        params = {"as_of": cutoff.isoformat(), "q": "économie", "priority": "material"}
        result = client.get("/api/information", params=params).json()
        assert result["items"] == rows
        assert result["has_more"] is False
        assert client.get("/api/information?relevance=manual").json()["items"] == []
        assert (
            client.get("/api/information?relevance=watchlist&watchlist=missing").json()["items"]
            == []
        )
        assert client.get("/api/information?offset=-1").status_code == 422
        assert client.get("/api/information?limit=201").status_code == 422
