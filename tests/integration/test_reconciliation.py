from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from quant_platform.api import create_app
from quant_platform.data.portfolios import PortfolioStore
from quant_platform.domain.instruments import ListingId
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashMovement, PortfolioSnapshot
from quant_platform.reconciliation import reconcile

HEADERS = {"Origin": "http://127.0.0.1:5173", "X-Quant-Workspace": "1"}


def test_reconciliation_detects_missing_balances_and_preserves_precision() -> None:
    cad, usd = Currency("CAD"), Currency("USD")
    snapshot = PortfolioSnapshot({cad: Money(Decimal("10.01"), cad)}, {}, {})
    rows = reconcile(snapshot, "kind,key,balance\ncash,USD,2.01\n")
    assert [(r.key, r.difference) for r in rows] == [
        (cad.code, Decimal("-10.01")),
        (usd.code, Decimal("2.01")),
    ]
    assert reconcile(snapshot, "kind,key,balance\ncash,CAD,10.010")[0].difference == 0


def test_reconciliation_retains_small_exact_difference_after_cancellation() -> None:
    cad = Currency("CAD")
    balance = Decimal("10000000000000000000000000000000000000")
    snapshot = PortfolioSnapshot({cad: Money(balance, cad)}, {}, {})
    rows = reconcile(snapshot, f"kind,key,balance\ncash,CAD,{balance}.01")
    assert rows[0].difference == Decimal("0.01")


@pytest.mark.parametrize(
    "content",
    [
        "kind,key,balance\n",
        "kind,key,balance\ncash,CAD,NaN",
        "kind,key,balance\ncash,CAD,not-a-number",
        "kind,key,balance\ncash,CAD,1\ncash,CAD,2",
        "kind,key,balance\nposition,not-a-uuid,1",
        "bad,header\ncash,CAD,1",
    ],
)
def test_invalid_balance_csv(content: str) -> None:
    with pytest.raises(ValueError):
        reconcile(PortfolioSnapshot({}, {}, {}), content)


def test_compare_late_entries_at_statement_time_is_read_only(tmp_path: Path) -> None:
    store = PortfolioStore(tmp_path / "manual-portfolios.sqlite")
    book = store.create("Book")
    before = datetime.now(UTC) - timedelta(days=5)
    statement_at = before + timedelta(days=1)
    cad = Currency("CAD")
    store.record_many(
        book.portfolio_id,
        [
            (CashMovement(uuid4(), Money(Decimal("10.01"), cad)), before),
            (CashMovement(uuid4(), Money(Decimal("20"), cad)), before + timedelta(days=2)),
        ],
    )
    path = f"/api/portfolio/manual/{book.portfolio_id}/reconcile"
    body = {
        "statement_at": statement_at.isoformat(),
        "content": "kind,key,balance\ncash,CAD,10.01",
        "confirmed": True,
    }
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        report = client.post(path, headers=HEADERS, json=body).json()
        assert report["matched"] is True
        assert report["rows"][0]["ledger"] == "10.01"
        earlier = client.post(
            path, headers=HEADERS, json={**body, "as_of": statement_at.isoformat()}
        )
        assert earlier.json()["matched"] is False
        for amount in ("1e1000000", "1e-1000000"):
            response = client.post(
                path,
                headers=HEADERS,
                json={**body, "content": f"kind,key,balance\ncash,CAD,{amount}"},
            )
            assert response.status_code == 400
            assert response.json()["detail"] == (
                "Balance difference exceeds supported exact decimal range"
            )
        invalid = client.post(path, headers=HEADERS, json={**body, "as_of": before.isoformat()})
        assert invalid.status_code == 400
        assert (
            client.post(path, headers=HEADERS, json={**body, "confirmed": False}).status_code == 422
        )
    snapshot = store.snapshot(book.portfolio_id, as_of=datetime.now(UTC))
    assert snapshot.cash[cad].amount == Decimal("30.01")
    assert len(store.entries(book.portfolio_id, as_of=datetime.now(UTC))) == 2


def test_position_balances_are_matched_by_listing_id_not_symbol() -> None:
    listing = ListingId(uuid4())
    other = ListingId(uuid4())
    snapshot = PortfolioSnapshot({}, {listing: Decimal("2.50")}, {})
    report = reconcile(snapshot, f"kind,key,balance\nposition,{listing},2.5")
    assert len(report) == 1 and report[0].difference == 0
    report = reconcile(snapshot, f"kind,key,balance\nposition,{other},2.5")
    assert {row.key: row.difference for row in report} == {
        str(listing): Decimal("-2.5"),
        str(other): Decimal("2.5"),
    }
