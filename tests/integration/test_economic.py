# free signals: https://194-242-56-10.sslip.io/m/gh
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pytest import MonkeyPatch

from quant_platform.api import create_app
from quant_platform.backups import backup_local
from quant_platform.data import catalog_intake
from quant_platform.data.economic import ARCHIVE_SERIES, EconomicObservation, EconomicStore
from quant_platform.data.source_catalog import seeds

HEADERS = {"Origin": "http://127.0.0.1:5173", "X-Quant-Workspace": "1"}


def test_economic_versions_and_atomic_conflicts(tmp_path: Path) -> None:
    store = EconomicStore(tmp_path / "economic.sqlite")
    day = date(2024, 1, 2)
    first = datetime(2024, 2, 1, tzinfo=UTC)
    later = first + timedelta(days=1)
    old = EconomicObservation(ARCHIVE_SERIES, day, first, Decimal("5"))
    revised = EconomicObservation(ARCHIVE_SERIES, day, later, Decimal("4.75"))
    assert store.append([old]) == 1
    assert store.append([old]) == 0
    assert store.append([revised]) == 1
    assert store.read(ARCHIVE_SERIES, as_of=first) == [old]
    assert store.read(ARCHIVE_SERIES, as_of=later) == [revised]
    assert store.read(ARCHIVE_SERIES, as_of=later, history=True) == [revised, old]
    with pytest.raises(ValueError, match="Conflicting"):
        store.append(
            [
                EconomicObservation(
                    ARCHIVE_SERIES, day + timedelta(days=1), later, Decimal("4.75")
                ),
                EconomicObservation(ARCHIVE_SERIES, day, later, None),
            ]
        )
    assert store.read(ARCHIVE_SERIES, as_of=later) == [revised]
    with pytest.raises(ValueError, match="Duplicate"):
        store.append([old, old])
    name = backup_local(tmp_path, tmp_path / "artifacts")
    assert name is not None
    assert EconomicStore(tmp_path / "backups" / name / "economic.sqlite", read_only=True).read(
        ARCHIVE_SERIES, as_of=later
    ) == [revised]


def test_archive_is_explicit_and_restricted(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    source = next(s for s in seeds() if s.url.endswith(f"/{ARCHIVE_SERIES}"))
    other = next(s for s in seeds() if s.kind == "valet" and s.id != source.id)
    raw = json.dumps(
        {
            "seriesDetail": {ARCHIVE_SERIES: {}},
            "observations": [
                {"d": "2024-01-02", ARCHIVE_SERIES: {"v": "5.00"}},
                {"d": "2024-01-03", ARCHIVE_SERIES: {"v": None}},
            ],
        }
    ).encode()
    monkeypatch.setattr(catalog_intake, "fetch_bytes", lambda *a, **kw: raw)
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        assert client.get("/api/economic/policy-rate").json()["observations"] == []
        assert not list(tmp_path.iterdir())
        denied = client.post(
            f"/api/sources/{other.id}/preview",
            headers=HEADERS,
            json={"confirmed": True, "archive": True},
        )
        assert denied.status_code == 400
        assert not list(tmp_path.iterdir())
        path = f"/api/sources/{source.id}/preview"
        assert client.post(path, json={"confirmed": True, "archive": True}).status_code == 403
        response = client.post(path, headers=HEADERS, json={"confirmed": True, "archive": True})
        assert response.status_code == 200, response.text
        assert response.json()["inserted"] == 2
        rows = client.get("/api/economic/policy-rate").json()["observations"]
        assert [r["value"] for r in rows] == [None, "5.00"]
        past = client.get("/api/economic/policy-rate", params={"as_of": "2025-01-01T00:00:00Z"})
        assert past.json()["observations"] == []
        assert (
            client.post(
                path, headers=HEADERS, json={"confirmed": True, "archive": True}
            ).status_code
            == 429
        )
