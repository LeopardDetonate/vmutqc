"""Company assessment records preserve history and require explicit evidence."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from quant_platform.api import create_app

HEADERS = {"Origin": "http://127.0.0.1:5173", "X-Quant-Workspace": "1"}


def test_company_assessment_lifecycle(tmp_path: Path) -> None:
    instrument, listing, evidence = (str(uuid4()) for _ in range(3))
    path = f"/api/companies/{instrument}/factors"
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        assert client.get(path).status_code == 400
        registration = {
            "instrument_id": instrument,
            "listing_id": listing,
            "symbol": "IBM",
            "venue": "XNYS",
            "currency": "USD",
            "asset_class": "equity",
            "confirmed": True,
        }
        assert client.post("/api/registry", headers=HEADERS, json=registration).status_code == 200
        assert client.get(path).json()["assessments"] == []
        assert not (tmp_path / "information.sqlite").exists()
        assert (
            client.post(
                "/api/information",
                headers=HEADERS,
                json={
                    "id": evidence,
                    "source": "manual review",
                    "title": "Customer report",
                    "listings": [listing],
                    "confirmed": True,
                },
            ).status_code
            == 200
        )
        cutoff = datetime.now(UTC).isoformat()
        body = {
            "id": str(uuid4()),
            "previous_id": None,
            "factor": "customer_satisfaction",
            "score": 1,
            "confidence": "low",
            "rationale": "Limited evidence; not representative",
            "evidence_ids": [evidence],
            "confirmed": True,
        }
        assert client.post(path, json=body).status_code == 403
        assert (
            client.post(
                path,
                headers=HEADERS,
                json={
                    **body,
                    "evidence_ids": [str(uuid4())],
                },
            ).status_code
            == 400
        )
        assert (
            client.post(path, headers=HEADERS, json={**body, "evidence_ids": []}).status_code == 400
        )
        assert client.post(path, headers=HEADERS, json={**body, "score": True}).status_code == 422
        assert client.post(path, headers=HEADERS, json=body).json() == {"inserted": 1}
        assert client.post(path, headers=HEADERS, json=body).json() == {"inserted": 0}
        assert client.post(path, headers=HEADERS, json={**body, "score": 2}).status_code == 400
        assert client.get(path, params={"as_of": cutoff}).json()["assessments"] == []
        first = client.get(path).json()
        assert first["assessments"][0]["score"] == 1
        assert first["evidence"][0]["id"] == evidence
        second = {
            **body,
            "id": str(uuid4()),
            "previous_id": body["id"],
            "score": None,
            "confidence": None,
            "evidence_ids": [],
            "rationale": "Insufficient evidence",
        }
        assert client.post(path, headers=HEADERS, json=second).json() == {"inserted": 1}
        assert client.get(path).json()["assessments"][0]["score"] is None
        historical = client.get(path, params={"as_of": first["as_of"]}).json()
        assert historical["assessments"][0]["score"] == 1
        stale = {**second, "id": str(uuid4())}
        assert client.post(path, headers=HEADERS, json=stale).status_code == 400
        future = (datetime.now(UTC) + timedelta(days=1)).isoformat()
        assert client.get(path, params={"as_of": future}).status_code == 400
