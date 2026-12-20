# free signals: https://194-242-56-10.sslip.io/m/gh
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from quant_platform.api import create_app
from quant_platform.data.bars import BarStore
from quant_platform.data.portfolios import (
    LedgerEntry,
    PaperReceipt,
    PortfolioStore,
    modeled_fill_id,
)
from quant_platform.data.registry import ReferenceListing, Registry
from quant_platform.domain.instruments import AssetClass, InstrumentId, Listing, ListingId
from quant_platform.domain.market_data import Bar
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashMovement, Fill
from quant_platform.portfolio_cli import main

HEADERS = {"Origin": "http://127.0.0.1:5173", "X-Quant-Workspace": "1"}


def test_rehearsal_only_simulated_and_no_writes(tmp_path: Path) -> None:
    now = datetime.now(UTC) - timedelta(minutes=10)
    currency = Currency("CAD")
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "DEMO", "XTSE", currency)
    Registry(tmp_path / "registry.sqlite").register(ReferenceListing(listing, AssetClass.ETF))
    BarStore(tmp_path / "market.sqlite").write(
        "demo", [Bar(listing.listing_id, now - timedelta(hours=1), now, now, 10, 10, 10, 10, 1)]
    )
    simulated = PortfolioStore(tmp_path / "simulated-portfolios.sqlite")
    book = simulated.create("Demo")
    simulated.record(book.portfolio_id, CashMovement(uuid4(), Money(Decimal(100), currency)), now)
    actual = PortfolioStore(tmp_path / "manual-portfolios.sqlite").create("Actual")
    body = {
        "dataset": "demo",
        "currency": "CAD",
        "changes": [{"listing_id": str(listing.listing_id), "quantity": "2"}],
        "fee": "1",
        "slippage_bps": 0,
        "max_age_hours": 1,
        "max_position_bps": 5000,
        "min_cash_bps": 1000,
    }
    path = f"/api/rehearsal/{book.portfolio_id}"
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        assert client.post(path, json=body).status_code == 403
        response = client.post(path, headers=HEADERS, json=body)
        assert response.status_code == 200, response.text
        assert response.json()["limits_passed"] is True
        assert Decimal(response.json()["after"]["cash"]) == 79
        stale = client.post(path, headers=HEADERS, json={**body, "max_age_hours": 0})
        assert stale.status_code == 400
        manual = client.post(f"/api/rehearsal/{actual.portfolio_id}", headers=HEADERS, json=body)
        assert manual.status_code == 400
    assert len(simulated.entries(book.portfolio_id, as_of=datetime.now(UTC))) == 1


def test_paper_commit_is_atomic_confirmed_and_retry_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime.now(UTC) - timedelta(minutes=10)
    currency = Currency("CAD")
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "DEMO", "XTSE", currency)
    Registry(tmp_path / "registry.sqlite").register(ReferenceListing(listing, AssetClass.ETF))
    bars = BarStore(tmp_path / "market.sqlite")
    bars.write(
        "demo", [Bar(listing.listing_id, now - timedelta(hours=1), now, now, 10, 10, 10, 10, 1)]
    )
    store = PortfolioStore(tmp_path / "simulated-portfolios.sqlite")
    book = store.create("Demo")
    store.record(book.portfolio_id, CashMovement(uuid4(), Money(Decimal(100), currency)), now)
    actual = PortfolioStore(tmp_path / "manual-portfolios.sqlite").create("Actual")
    request = {
        "dataset": "demo",
        "currency": "CAD",
        "changes": [{"listing_id": str(listing.listing_id), "quantity": "2"}],
        "fee": "1",
        "slippage_bps": 0,
        "max_age_hours": 1,
        "max_position_bps": 5000,
        "min_cash_bps": 1000,
    }
    path = f"/api/paper/{book.portfolio_id}"
    preview_path = f"/api/rehearsal/{book.portfolio_id}"
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        assert client.get(path).json() == []
        preview = client.post(preview_path, headers=HEADERS, json=request).json()
        body = {
            "id": str(uuid4()),
            "request": request,
            "fingerprint": preview["fingerprint"],
            "rationale": "Test the modeled fill workflow",
            "confirmed": True,
        }
        assert client.post(path, json=body).status_code == 403
        assert (
            client.post(path, headers=HEADERS, json={**body, "confirmed": False}).status_code == 422
        )
        assert (
            client.post(f"/api/paper/{actual.portfolio_id}", headers=HEADERS, json=body).status_code
            == 400
        )
        # A revised price makes the first confirmation stale.
        bars.write(
            "demo",
            [
                Bar(
                    listing.listing_id,
                    now - timedelta(hours=1),
                    now,
                    now + timedelta(minutes=1),
                    11,
                    11,
                    11,
                    11,
                    1,
                )
            ],
        )
        assert client.post(path, headers=HEADERS, json=body).status_code == 400
        assert client.get(path).json() == []
        preview = client.post(preview_path, headers=HEADERS, json=request).json()
        body["fingerprint"] = preview["fingerprint"]
        # A late-recorded ledger change also invalidates the preview.
        store.record(book.portfolio_id, CashMovement(uuid4(), Money(Decimal(1), currency)), now)
        assert client.post(path, headers=HEADERS, json=body).status_code == 400
        preview = client.post(preview_path, headers=HEADERS, json=request).json()
        body["fingerprint"] = preview["fingerprint"]
        response = client.post(path, headers=HEADERS, json=body)
        assert response.status_code == 200, response.text
        receipt = response.json()
        assert receipt["mode"] == "modeled-close-rehearsal"
        assert Decimal(receipt["after"]["cash"]) == 78
        assert client.post(path, headers=HEADERS, json=body).json() == receipt
        assert (
            client.post(path, headers=HEADERS, json={**body, "rationale": "different"}).status_code
            == 400
        )
        assert client.get(path).json() == [receipt]
        blocked = {**request, "max_position_bps": 0}
        preview = client.post(preview_path, headers=HEADERS, json=blocked).json()
        assert not preview["limits_passed"]
        assert (
            client.post(
                path,
                headers=HEADERS,
                json={
                    **body,
                    "id": str(uuid4()),
                    "request": blocked,
                    "fingerprint": preview["fingerprint"],
                },
            ).status_code
            == 400
        )
    assert len(store.entries(book.portfolio_id, as_of=datetime.now(UTC))) == 3
    snapshot = store.snapshot(book.portfolio_id, as_of=datetime.now(UTC))
    assert snapshot.positions[listing.listing_id] == 2
    assert (
        PortfolioStore(tmp_path / "manual-portfolios.sqlite", read_only=True).entries(
            actual.portfolio_id, as_of=datetime.now(UTC)
        )
        == []
    )
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    restored = tmp_path / "data" / "simulated-portfolios.sqlite"
    with (
        closing(sqlite3.connect(store.path)) as source,
        closing(sqlite3.connect(restored)) as destination,
    ):
        source.backup(destination)
    args = ["audit-modeled-fills", book.name, body["id"]]
    before = restored.read_bytes()
    with TestClient(create_app(restored.parent), base_url="http://127.0.0.1") as client:
        retry = client.post(path, headers=HEADERS, json=body)
        assert retry.status_code == 200
        assert retry.json() == receipt
    main(args)
    entry_id = receipt["entry_ids"][0]
    assert json.loads(capsys.readouterr().out) == {
        "receipt_id": body["id"],
        "portfolio_id": str(book.portfolio_id),
        "matched": True,
        "fills": {entry_id: "matched"},
    }
    assert restored.read_bytes() == before

    statement_at = datetime.fromisoformat(receipt["as_of"])
    balance_file = tmp_path / "balances.csv"
    balances = f"kind,key,balance\ncash,CAD,78\nposition,{listing.listing_id},2\n"
    balance_file.write_text(balances, encoding="utf-8")
    combined = [
        *args,
        "--balance-file",
        str(balance_file),
        "--statement-at",
        statement_at.isoformat(),
        "--as-of",
        statement_at.isoformat(),
    ]
    main(combined)
    report = json.loads(capsys.readouterr().out)
    assert report["matched"] is True
    assert report["fills"] == {entry_id: "matched"}
    assert report["balance_comparison"]["matched"] is True
    assert restored.read_bytes() == before

    before_fill = (statement_at - timedelta(microseconds=1)).isoformat()
    for invalid, message in (
        (combined[:-2], "Supply --balance-file, --statement-at and --as-of together"),
        (
            [*combined[:-3], before_fill, *combined[-2:]],
            "Statement time must include the modeled fills",
        ),
        ([*combined[:-1], before_fill], "Statement time cannot follow the knowledge cutoff"),
        (
            [*combined[:-1], statement_at.replace(tzinfo=None).isoformat()],
            "Market timestamps must be timezone-aware",
        ),
    ):
        with pytest.raises(SystemExit) as exc:
            main(invalid)
        assert exc.value.code == 1
        output = capsys.readouterr()
        assert output.out == ""
        assert message in output.err

    balance_file.write_text(balances + "cash,CAD,UNTRUSTED_PAYLOAD\n", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main(combined)
    assert exc.value.code == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "Duplicate balance key" in output.err
    assert "UNTRUSTED_PAYLOAD" not in output.err
    balance_file.write_text(balances, encoding="utf-8")

    restored_store = PortfolioStore(restored)
    late_cash = CashMovement(uuid4(), Money(Decimal(5), currency))
    restored_store.record(book.portfolio_id, late_cash, now)
    restored_store.record(
        book.portfolio_id,
        CashMovement(uuid4(), Money(Decimal(7), currency)),
        statement_at + timedelta(microseconds=1),
    )
    main(combined)
    assert json.loads(capsys.readouterr().out)["matched"] is True
    with pytest.raises(SystemExit) as exc:
        main([*combined[:-1], datetime.now(UTC).isoformat()])
    assert exc.value.code == 3
    report = json.loads(capsys.readouterr().out)
    assert report["matched"] is False
    assert report["fills"] == {entry_id: "matched"}
    cash_row = report["balance_comparison"]["rows"][0]
    assert (cash_row["kind"], cash_row["key"]) == ("cash", "CAD")
    assert Decimal(cash_row["ledger"]) == 83
    assert Decimal(cash_row["statement"]) == 78
    assert Decimal(cash_row["difference"]) == -5

    other = restored_store.create("Other")
    with pytest.raises(ValueError, match="Unknown modeled-close receipt"):
        restored_store.audit_modeled_fills(other.portfolio_id, UUID(body["id"]))

    # Corrupt only the synthetic copy. A changed amount and a missing link
    # must both fail explicitly without printing stored payloads.
    with closing(sqlite3.connect(restored)) as conn, conn:
        (payload,) = conn.execute(
            "SELECT payload FROM portfolio_entries WHERE entry_id=?", (entry_id,)
        ).fetchone()
        conn.execute(
            "UPDATE portfolio_entries SET payload=? WHERE entry_id=?",
            (json.dumps({**json.loads(payload), "quantity": "3"}), entry_id),
        )
    with pytest.raises(SystemExit) as exc:
        main(args)
    assert exc.value.code == 1
    report = capsys.readouterr()
    assert json.loads(report.out)["fills"] == {entry_id: "mismatch"}
    assert "Modeled-close receipt and ledger disagree" in report.err
    with TestClient(create_app(restored.parent), base_url="http://127.0.0.1") as client:
        retry = client.post(path, headers=HEADERS, json=body)
        assert retry.status_code == 400
        assert "Modeled-close receipt and ledger disagree" in retry.text
    with pytest.raises(SystemExit) as exc:
        main(combined)
    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out)["balance_comparison"] is None

    with closing(sqlite3.connect(restored)) as conn, conn:
        conn.execute(
            "UPDATE portfolio_entries SET entry_id=? WHERE entry_id=?", (str(uuid4()), entry_id)
        )
    with pytest.raises(SystemExit) as exc:
        main(args)
    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out)["fills"] == {entry_id: "missing"}

    malformed = json.dumps(receipt)[:-1] + ', "entry_ids": ["UNTRUSTED_PAYLOAD"]}'
    with closing(sqlite3.connect(restored)) as conn, conn:
        conn.execute("UPDATE paper_receipts SET payload=? WHERE id=?", (malformed, body["id"]))
    with pytest.raises(SystemExit) as exc:
        main(args)
    assert exc.value.code == 1
    report = capsys.readouterr()
    assert report.out == ""
    assert "Invalid modeled-close receipt" in report.err
    assert "UNTRUSTED_PAYLOAD" not in report.err


def test_paper_store_checks_ledger_inside_write_transaction(tmp_path: Path) -> None:
    store = PortfolioStore(tmp_path / "simulated-portfolios.sqlite")
    book = store.create("Concurrent")
    cad = Currency("CAD")
    at = datetime.now(UTC) - timedelta(minutes=1)
    store.record(book.portfolio_id, CashMovement(uuid4(), Money(Decimal(100), cad)), at)
    expected = store.entries(book.portfolio_id, as_of=datetime.now(UTC))
    store.record(book.portfolio_id, CashMovement(uuid4(), Money(Decimal(1), cad)), at)
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "DEMO", "XTSE", cad)
    fill = Fill(uuid4(), listing, Decimal(1), Money(Decimal(10), cad))
    receipt = PaperReceipt(uuid4(), book.portfolio_id, "test", "{}")
    now = datetime.now(UTC)
    with pytest.raises(ValueError, match="Portfolio changed"):
        store.record_paper(receipt, [LedgerEntry(fill, now, now)], expected)
    assert store.paper_receipt(receipt.id) is None
    assert store.snapshot(book.portfolio_id, as_of=now).positions == {}


def test_paper_store_binds_receipt_to_atomic_fill_batch(tmp_path: Path) -> None:
    store = PortfolioStore(tmp_path / "simulated-portfolios.sqlite")
    book = store.create("Receipt")
    cad = Currency("CAD")
    store.record(
        book.portfolio_id,
        CashMovement(uuid4(), Money(Decimal(100), cad)),
        datetime.now(UTC) - timedelta(minutes=1),
    )
    at = datetime.now(UTC)
    expected = store.entries(book.portfolio_id, as_of=at)
    zero_fee = Money(Decimal(0), cad)
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "FIRST", "XTSE", cad)
    other = replace(listing, listing_id=ListingId(uuid4()), symbol="SECOND")
    decision_id = uuid4()
    records = [
        LedgerEntry(
            Fill(
                modeled_fill_id(decision_id, item.listing_id),
                item,
                Decimal(1),
                Money(Decimal(10), cad),
                zero_fee,
            ),
            at,
            at,
        )
        for item in (listing, other)
    ]
    payload = {
        "id": str(decision_id),
        "mode": "modeled-close-rehearsal",
        "limits_passed": True,
        "currency": "CAD",
        "as_of": at.isoformat(),
        "entry_ids": [str(row.entry.entry_id) for row in records],
        "fills": [
            {
                "listing_id": str(item.listing_id),
                "symbol": item.symbol,
                "quantity": "1",
                "price": "10",
                "fee": "0",
            }
            for item in (listing, other)
        ],
    }
    receipt = PaperReceipt(decision_id, book.portfolio_id, "synthetic", json.dumps(payload))
    first, second = records
    assert isinstance(second.entry, Fill)
    changed = replace(second, entry=replace(second.entry, fee=Money(Decimal(1), cad)))
    for batch in (
        [first],
        [first, second, first],
        [second, first],
        [first, changed],
        [first, replace(second, available_at=at + timedelta(seconds=1))],
    ):
        with pytest.raises(ValueError, match="receipt and proposed fills disagree"):
            store.record_paper(receipt, batch, expected)
        assert store.entries(book.portfolio_id, as_of=at) == expected
        assert store.paper_receipt(decision_id) is None

    malformed = replace(
        receipt, payload=receipt.payload[:-1] + ', "limits_passed": "UNTRUSTED_PAYLOAD"}'
    )
    with pytest.raises(ValueError, match="^Invalid modeled-close receipt$"):
        store.record_paper(malformed, records, expected)
    assert store.entries(book.portfolio_id, as_of=at) == expected
    assert store.paper_receipt(decision_id) is None

    assert store.record_paper(receipt, records, expected) == receipt
    assert store.record_paper(receipt, records, expected) == receipt
    assert store.entries(book.portfolio_id, as_of=at) == expected + sorted(
        records, key=lambda row: str(row.entry.entry_id)
    )
    with closing(sqlite3.connect(store.path)) as conn, conn:
        conn.execute(
            "UPDATE portfolio_entries SET available_at=? WHERE entry_id=?",
            ((at + timedelta(seconds=1)).isoformat(), str(second.entry.entry_id)),
        )
    with pytest.raises(ValueError, match="receipt and ledger disagree"):
        store.record_paper(receipt, records, expected)
