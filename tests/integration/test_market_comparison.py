# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Compare independent sources at one information cutoff without mutating them."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from quant_platform.api import create_app
from quant_platform.data.bars import BarStore
from quant_platform.domain.instruments import ListingId
from quant_platform.domain.market_data import Bar


def test_compare_sources_preserves_revisions_and_unmatched_intervals(tmp_path: Path) -> None:
    store = BarStore(tmp_path / "market.sqlite")
    listing = ListingId(uuid4())
    start = datetime.now(UTC) - timedelta(days=10)
    cutoff = start + timedelta(days=4)

    def bar(day: int, close: float, known: datetime | None = None) -> Bar:
        begin = start + timedelta(days=day)
        end = begin + timedelta(days=1)
        return Bar(listing, begin, end, known or end, close, close, close, close, 1)

    store.write("first:raw:daily", [bar(0, 100), bar(1, 100), bar(2, 100)])
    store.write("second:raw:daily", [bar(0, 101), bar(1, 100), bar(3, 102)])
    store.write("second:raw:daily", [bar(0, 100, cutoff + timedelta(days=1))])
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        query = {
            "reference": "first:raw:daily",
            "candidate": "second:raw:daily",
            "listing_id": str(listing),
            "start": start.isoformat(),
            "end": cutoff.isoformat(),
            "as_of": cutoff.isoformat(),
            "threshold_bps": "50",
        }
        response = client.get("/api/market/compare", params=query)
        assert response.status_code == 200
        rows = response.json()["rows"]
        assert len(rows) == 4
        assert float(rows[0]["difference_bps"]) == 100
        assert rows[0]["flagged"] is True
        assert rows[1]["flagged"] is False
        assert rows[2]["candidate_close"] is None
        assert rows[3]["reference_close"] is None
        assert rows[2]["difference_bps"] is None
        assert rows[3]["flagged"] is False
        for candidate in ("first:raw:daily", "other:adjusted:daily"):
            assert (
                client.get(
                    "/api/market/compare", params={**query, "candidate": candidate}
                ).status_code
                == 400
            )
        assert (
            client.get("/api/market/compare", params={**query, "threshold_bps": "-1"}).status_code
            == 400
        )
    mark = store.latest("second:raw:daily", listing, as_of=cutoff)
    assert mark is not None and mark.close == 102
    bars = store.read("second:raw:daily", listing, start=start, end=cutoff, as_of=cutoff)
    assert bars[0].close == 101
