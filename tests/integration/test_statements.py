# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
import csv
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from quant_platform.api import create_app
from quant_platform.backups import backup_local
from quant_platform.data.portfolios import PortfolioStore
from quant_platform.data.statements import HEADER, parse_statement
from quant_platform.domain.money import Currency, Money

HEADERS = {"Origin": "http://127.0.0.1:5173", "X-Quant-Workspace": "1"}


def csv_content(rows: list[list[str]]) -> str:
    stream = StringIO()
    writer = csv.writer(stream)
    writer.writerow(HEADER)
    writer.writerows(rows)
    return stream.getvalue()


def test_statement_preview_apply_retry_and_conflicts(tmp_path: Path) -> None:
    data = tmp_path / "data"
    artifacts = tmp_path / "artifacts"
    at = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    with TestClient(create_app(data, artifacts), base_url="http://127.0.0.1") as client:
        book = client.post(
            "/api/portfolio/manual", headers=HEADERS, json={"name": "Actual", "confirmed": True}
        ).json()
        path = f"/api/portfolio/manual/{book['id']}"
        id_ = str(uuid4())
        registration = {
            "listing_id": id_,
            "instrument_id": str(uuid4()),
            "symbol": "VCN",
            "venue": "XTSE",
            "currency": "CAD",
            "asset_class": "etf",
            "confirmed": True,
        }
        assert client.post("/api/registry", headers=HEADERS, json=registration).status_code == 200
        rows = [
            ["cash-1", at, "cash", "CAD", "1000", "", "", "", "", ""],
            ["trade-1", at, "fill", "CAD", "", id_, "2", "100", "1", "CAD"],
        ]
        body = {"source": "test-account", "content": csv_content(rows)}
        preview = client.post(path + "/statement-preview", headers=HEADERS, json=body).json()
        assert preview["new_entries"] == 2
        assert client.get(path + "/entries").json() == []
        assert not (data / "statements").exists()
        apply = {**body, "fingerprint": preview["fingerprint"], "confirmed": True}
        assert client.post(path + "/statement-import", json=apply).status_code == 403
        assert (
            client.post(
                path + "/statement-import", headers=HEADERS, json={**apply, "fingerprint": "0" * 64}
            ).status_code
            == 400
        )
        assert client.post(path + "/statement-import", headers=HEADERS, json=apply).json() == {
            "inserted": 2
        }
        entries = client.get(path + "/entries").json()
        assert client.post(path + "/statement-import", headers=HEADERS, json=apply).json() == {
            "inserted": 0
        }
        assert entries == client.get(path + "/entries").json()
        assert client.get(path).json()["cash"] == {"CAD": "799"}
        assert (
            client.post(path + "/statement-preview", headers=HEADERS, json=body).json()[
                "duplicates"
            ]
            == 2
        )
        fill_id = UUID(preview["rows"][1]["entry_id"])
        store = PortfolioStore(data / "manual-portfolios.sqlite")
        assert store.correct_fill(
            UUID(book["id"]),
            fill_id,
            uuid4(),
            replaces=fill_id,
            quantity=Decimal(3),
            price=Money(Decimal(100), Currency("CAD")),
            fee=Money(Decimal(0), Currency("CAD")),
            reference="revised synthetic statement",
        )
        assert client.post(path + "/statement-import", headers=HEADERS, json=apply).json() == {
            "inserted": 0
        }
        assert client.get(path).json()["cash"] == {"CAD": "700"}
        conflicting_fill = [rows[1].copy()]
        conflicting_fill[0][6:10] = ["3", "100", "", ""]
        assert (
            client.post(
                path + "/statement-preview",
                headers=HEADERS,
                json={**body, "content": csv_content(conflicting_fill)},
            ).status_code
            == 400
        )
        rows[0][4] = "500"
        assert (
            client.post(
                path + "/statement-preview",
                headers=HEADERS,
                json={**body, "content": csv_content(rows)},
            ).status_code
            == 400
        )
        assert len(list((data / "statements").glob("*.json"))) == 1
        backup = backup_local(data, artifacts)
        assert backup is not None
        assert len(list((data / "backups" / backup / "statements").glob("*.json"))) == 1


def test_invalid_statement_does_not_write_partial_entries(tmp_path: Path) -> None:
    at = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        book = client.post(
            "/api/portfolio/simulated", headers=HEADERS, json={"name": "Demo", "confirmed": True}
        ).json()
        path = f"/api/portfolio/simulated/{book['id']}"
        rows = [
            ["cash", at, "cash", "CAD", "1000", "", "", "", "", ""],
            ["bad", at, "fill", "CAD", "", str(uuid4()), "1", "100", "0", ""],
        ]
        assert (
            client.post(
                path + "/statement-preview",
                headers=HEADERS,
                json={"source": "test", "content": csv_content(rows)},
            ).status_code
            == 400
        )
        assert client.get(path + "/entries").json() == []


def test_empty_statement_has_no_header() -> None:
    with pytest.raises(ValueError, match="Statement header"):
        parse_statement("", "test", "simulated", uuid4(), {}, datetime.now(UTC))
