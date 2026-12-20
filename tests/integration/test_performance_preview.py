# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from quant_platform.api import create_app
from quant_platform.data.portfolios import PortfolioStore
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashMovement

HEADERS = {"Origin": "http://127.0.0.1:5173", "X-Quant-Workspace": "1"}


def test_cash_flow_preview_has_fixed_cutoff_and_never_writes(tmp_path: Path) -> None:
    start = datetime.now(UTC) - timedelta(days=10)
    end = start + timedelta(days=8)
    store = PortfolioStore(tmp_path / "manual-portfolios.sqlite")
    book = store.create("Example")
    cad = Currency("CAD")
    ids = [uuid4() for _ in range(3)]
    store.record_many(
        book.portfolio_id,
        [
            (CashMovement(id_, Money(Decimal(amount), cad)), at)
            for id_, amount, at in zip(
                ids, [100, 100, 15], [start, start + timedelta(days=4), end], strict=True
            )
        ],
    )
    path = f"/api/portfolio/manual/{book.portfolio_id}"
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        response = client.get(
            f"{path}/performance-flows",
            params={
                "start": start.isoformat(),
                "end": end.isoformat(),
            },
        )
        assert response.status_code == 200
        preview = response.json()
        assert [row["id"] for row in preview["rows"]] == [str(id_) for id_ in ids[1:]]
        body = {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "as_of": preview["as_of"],
            "currency": "CAD",
            "dataset": "cash-only",
            "max_age_hours": 0,
            "external_ids": [str(ids[1])],
            "internal_ids": [str(ids[2])],
        }
        # A late entry does not leak into the fixed classification/knowledge cutoff.
        store.record(book.portfolio_id, CashMovement(uuid4(), Money(Decimal(7), cad)), end)
        report = client.post(f"{path}/performance-preview", headers=HEADERS, json=body)
        assert report.status_code == 200, report.text
        assert Decimal(report.json()["return_fraction"]) == Decimal("0.1")
        assert (
            client.post(
                f"{path}/performance-preview", headers=HEADERS, json={**body, "as_of": None}
            ).status_code
            == 400
        )
    assert len(store.entries(book.portfolio_id, as_of=datetime.now(UTC))) == 4


def test_saved_classification_is_versioned_and_never_changes_balances(tmp_path: Path) -> None:
    start = datetime.now(UTC) - timedelta(days=5)
    end = start + timedelta(days=2)
    store = PortfolioStore(tmp_path / "manual-portfolios.sqlite")
    book = store.create("Classify")
    cad = Currency("CAD")
    id_ = uuid4()
    store.record_many(
        book.portfolio_id,
        [
            (CashMovement(uuid4(), Money(Decimal(100), cad)), start),
            (CashMovement(id_, Money(Decimal(10), cad)), end),
        ],
    )
    path = f"/api/portfolio/manual/{book.portfolio_id}"
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        params = {"start": start.isoformat(), "end": end.isoformat()}
        before = client.get(f"{path}/performance-flows", params=params).json()
        assert before["rows"][0]["classification"] == ""
        body = {
            "as_of": before["as_of"],
            "classifications": {str(id_): "external"},
            "confirmed": True,
        }
        url = f"{path}/cash-classifications"
        assert client.post(url, json=body).status_code == 403
        assert client.post(url, headers=HEADERS, json=body).json() == {"inserted": 1}
        assert client.post(url, headers=HEADERS, json=body).json() == {"inserted": 0}
        stale = {**body, "classifications": {str(id_): "internal"}}
        assert client.post(url, headers=HEADERS, json=stale).status_code == 400
        after = client.get(f"{path}/performance-flows", params=params).json()
        assert after["rows"][0]["classification"] == "external"
        stale["as_of"] = after["as_of"]
        assert client.post(url, headers=HEADERS, json=stale).json() == {"inserted": 1}
        revised = client.get(f"{path}/performance-flows", params=params).json()
        assert revised["rows"][0]["classification"] == "internal"
        unknown = {**stale, "classifications": {str(uuid4()): "external"}}
        assert client.post(url, headers=HEADERS, json=unknown).status_code == 400
    old = datetime.fromisoformat(before["as_of"])
    saved = datetime.fromisoformat(after["as_of"])
    assert store.cash_classes(book.portfolio_id, as_of=old) == {}
    assert store.cash_classes(book.portfolio_id, as_of=saved) == {id_: "external"}
    assert store.snapshot(book.portfolio_id, as_of=datetime.now(UTC)).cash[cad].amount == 110
