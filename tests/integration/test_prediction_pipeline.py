"""Reputation only uses previously resolved events, with explicit identity and evidence."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from quant_platform import predictions
from quant_platform.api import create_app
from quant_platform.domain.instruments import ListingId
from quant_platform.information import Information, InformationStore
from quant_platform.predictions import ForecastStore, reliability

HEADERS = {"Origin": "http://127.0.0.1:5173", "X-Quant-Workspace": "1"}


def test_forecast_reputation_and_causal_cutoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    initial = datetime(2026, 1, 1, tzinfo=UTC)
    current = initial

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current

    monkeypatch.setattr(predictions, "datetime", Clock)
    instrument, listing = uuid4(), ListingId(uuid4())
    path = tmp_path / "information.sqlite"
    store = ForecastStore(path)

    def evidence(url: str, linked: bool = True) -> UUID:
        id_ = uuid4()
        InformationStore(path).append(
            (
                Information(
                    id_,
                    "source",
                    "Explicit forecast or outcome",
                    url,
                    "",
                    None,
                    current,
                    (listing,) if linked else (),
                    "routine",
                ),
            )
        )
        return id_

    earlier, target = uuid4(), uuid4()
    store.create(
        earlier,
        instrument,
        "demand_growth",
        "Growth reaches threshold A",
        initial + timedelta(days=4),
    )
    for author, p in (("author:a", 0.9), ("author:b", 0.1)):
        store.claim(
            uuid4(),
            earlier,
            author,
            p,
            evidence(f"https://example.org/{author}"),
            instrument,
            (listing,),
        )
    with pytest.raises(ValueError, match="after the declared deadline"):
        store.resolve(
            earlier, True, evidence("https://example.org/premature"), instrument, (listing,)
        )
    current = initial + timedelta(days=1)
    due = initial + timedelta(days=7)
    store.create(target, instrument, "demand_growth", "Growth reaches threshold B", due)
    with pytest.raises(ValueError, match="already exists"):
        store.create(uuid4(), instrument, "demand_growth", "Growth reaches threshold B", due)
    with pytest.raises(ValueError, match="unlinked"):
        store.claim(
            uuid4(),
            target,
            "author:c",
            0.7,
            evidence("https://example.org/unlinked", False),
            instrument,
            (listing,),
        )
    a = evidence("https://example.org/target/a")
    id_ = uuid4()
    assert store.claim(id_, target, "author:a", 0.8, a, instrument, (listing,)) == 1
    assert store.claim(id_, target, "author:a", 0.8, a, instrument, (listing,)) == 0
    store.claim(
        uuid4(),
        target,
        "author:b",
        0.2,
        evidence("https://example.org/target/b"),
        instrument,
        (listing,),
    )
    store.claim(uuid4(), target, "author:copy", 0.8, a, instrument, (listing,))
    before = initial + timedelta(days=2)
    result = store.aggregate(target, before, instrument)
    assert result["weighted_probability"] == pytest.approx(0.5)
    assert result["excluded_duplicates"] == 1
    current = initial + timedelta(days=5)
    resolved = evidence("https://example.org/resolution")
    assert store.resolve(earlier, True, resolved, instrument, (listing,)) == 1
    assert store.resolve(earlier, True, resolved, instrument, (listing,)) == 0
    assert store.aggregate(target, before, instrument) == result
    updated = store.aggregate(target, current + timedelta(seconds=1), instrument)
    assert updated["weighted_probability"] > 0.5
    assert all(x["reliability"]["samples"] == 1 for x in updated["claims"])
    current = due + timedelta(days=1)
    with pytest.raises(ValueError, match="deadline has passed"):
        store.claim(uuid4(), target, "author:a", 0.7, a, instrument, (listing,))
    with pytest.raises(ValueError, match="unlinked"):
        store.resolve(target, True, a, instrument, (listing,))
    store.resolve(target, False, evidence("https://example.org/final"), instrument, (listing,))
    final = store.aggregate(target, current + timedelta(days=1), instrument)
    assert final["weighted_probability"] == updated["weighted_probability"]
    assert store.events(instrument, before)[0]["outcome"] is None
    assert reliability([]).weight == pytest.approx(1)


def test_custom_factors_and_forecast_api(tmp_path: Path) -> None:
    instrument, listing, evidence = (str(uuid4()) for _ in range(3))
    root = f"/api/companies/{instrument}"
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:

        def post(path, body):
            return client.post(path, json={**body, "confirmed": True}, headers=HEADERS)

        registration = {
            "instrument_id": instrument,
            "listing_id": listing,
            "symbol": "IBM",
            "venue": "XNYS",
            "currency": "USD",
            "asset_class": "equity",
        }
        assert post("/api/registry", registration).status_code == 200
        cutoff = datetime.now(UTC).isoformat()
        definition = {"key": "retention", "description": "Renewal rate"}
        assert post("/api/company-factors/definitions", definition).status_code == 200
        definition["description"] = "Other"
        assert post("/api/company-factors/definitions", definition).status_code == 400
        historical = client.get(root + "/factors", params={"as_of": cutoff}).json()
        assert "retention" not in historical["definitions"]
        assert "retention" in client.get(root + "/factors").json()["definitions"]
        info = {"id": evidence, "source": "manual", "title": "Unlinked", "listings": []}
        assert post("/api/information", info).status_code == 200
        event = str(uuid4())
        body = {
            "id": event,
            "category": "retention",
            "question": "Renewal rate exceeds 90%",
            "due": (datetime.now(UTC) + timedelta(days=10)).isoformat(),
        }
        assert post(root + "/forecasts", body).status_code == 200
        assert len(client.get(root + "/forecasts").json()["events"]) == 1
        claim = {
            "id": str(uuid4()),
            "source": "author:verified",
            "probability": 0.7,
            "evidence": evidence,
        }
        assert post(root + f"/forecasts/{event}/claims", claim).status_code == 400
        assessment = {
            "id": str(uuid4()),
            "factor": "retention",
            "score": 1,
            "confidence": "low",
            "rationale": "Unlinked",
            "evidence_ids": [evidence],
        }
        assert post(root + "/factors", assessment).status_code == 400
        result = client.get(root + f"/forecasts/{event}/aggregate").json()
        assert result["weighted_probability"] is None


def test_daily_snapshot_is_frozen_and_evaluated_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = datetime(2026, 2, 1, tzinfo=UTC)
    current = start

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current

    monkeypatch.setattr(predictions, "datetime", Clock)
    path = tmp_path / "information.sqlite"
    store = ForecastStore(path)
    event, instrument, listing = uuid4(), uuid4(), ListingId(uuid4())
    due = start + timedelta(days=15)
    evidence = uuid4()
    InformationStore(path).append(
        (
            Information(
                evidence,
                "source",
                "Forecast",
                "",
                "",
                None,
                start,
                (listing,),
                "routine",
            ),
        )
    )
    store.create(event, instrument, "price_direction", "Raw close rises by deadline", due)
    store.claim(uuid4(), event, "author:a", 0.8, evidence, instrument, (listing,))
    current += timedelta(hours=1)
    assert store.capture_daily() == 1
    assert store.capture_daily() == 0
    snapshot = store.snapshots(event, current)[0]
    current += timedelta(days=1)
    store.claim(uuid4(), event, "author:a", 0.6, evidence, instrument, (listing,))
    current += timedelta(hours=1)
    assert store.capture_daily() == 1
    assert store.snapshots(event, current)[1] == snapshot
    assert store.evaluate(instrument, current)["samples"] == 0
    # Too-close snapshots are ineligible for the fixed 7-day-lead evaluation.
    current = due - timedelta(days=1)
    store.claim(uuid4(), event, "author:a", 0.99, evidence, instrument, (listing,))
    current += timedelta(hours=1)
    assert store.capture_daily() == 1
    current = due + timedelta(days=1)
    resolution = uuid4()
    InformationStore(path).append(
        (
            Information(
                resolution,
                "source",
                "Outcome",
                "",
                "",
                None,
                current,
                (listing,),
                "routine",
            ),
        )
    )
    store.resolve(event, True, resolution, instrument, (listing,))
    result = store.evaluate(instrument, current)
    assert result["samples"] == 1
    assert result["weighted_brier"] == pytest.approx(0.16)
    assert result["equal_brier"] == pytest.approx(0.16)
