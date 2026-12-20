# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from quant_platform.data.portfolios import LedgerEntry, PortfolioStore
from quant_platform.domain.instruments import InstrumentId, Listing, ListingId
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashMovement, Fill
from quant_platform.portfolio_cli import main


def test_manual_principal_evidence_preserves_trade_date_accounting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    trade = datetime.now(UTC) - timedelta(days=7)
    settle = trade + timedelta(days=2)
    cad, usd = Currency("CAD"), Currency("USD")
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "EX", "XTSE", cad)
    buy = Fill(uuid4(), listing, Decimal(2), Money(Decimal("10.25"), cad), Money(Decimal(1), usd))
    sell = Fill(uuid4(), listing, Decimal(-1), Money(Decimal("11.50"), cad))
    path = Path("data/manual-portfolios.sqlite")
    ledger = PortfolioStore(path)
    book = ledger.create("Example").portfolio_id
    ledger.append(
        book,
        [
            LedgerEntry(buy, trade, trade),
            LedgerEntry(sell, trade + timedelta(days=1), settle),
        ],
    )
    before = ledger.snapshot(book, as_of=settle)

    inspect = ["--ledger", "manual", "principal-settlements", "Example"]

    def report(through: datetime, as_of: datetime) -> dict:
        main([*inspect, "--through", through.isoformat(), "--as-of", as_of.isoformat()])
        return json.loads(capsys.readouterr().out)

    original = report(settle, settle)
    assert [row["status"] for row in original["fills"]] == ["unknown", "unknown"]
    assert Decimal(original["fills"][0]["principal"]) == Decimal("-20.50")
    assert Decimal(original["fills"][1]["principal"]) == Decimal("11.50")
    before_sell_receipt = settle - timedelta(microseconds=1)
    assert report(before_sell_receipt, before_sell_receipt)["fills"] == original["fills"][:1]
    with closing(sqlite3.connect(path)) as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='principal_settlements'"
            ).fetchone()
            is None
        )

    write = ["--ledger", "manual", "record-principal-settlement", "Example"]
    evidence = ["--settled-at", settle.isoformat(), "--reference", "synthetic statement"]
    main([*write, str(buy.entry_id), "-20.50", "CAD", *evidence, "--confirmed"])
    assert capsys.readouterr().out.strip() == "Recorded principal settlement"
    latest = datetime.now(UTC)
    assert report(settle, settle) == original
    earlier = report(trade, latest)["fills"]
    assert len(earlier) == 1
    assert earlier[0]["status"] == "settled_later"
    after = report(settle, latest)["fills"]
    assert [row["status"] for row in after] == ["settled", "unknown"]
    assert after[0]["reference"] == "synthetic statement"
    assert after[0]["settled_at"] == settle.isoformat()
    known_at = datetime.fromisoformat(after[0]["settlement_known_at"])
    assert settle < known_at <= latest
    assert report(settle, known_at)["fills"] == after
    assert report(settle, known_at - timedelta(microseconds=1))["fills"] == original["fills"]

    main([*write, str(buy.entry_id), "-20.500", "CAD", *evidence, "--confirmed"])
    assert capsys.readouterr().out.strip() == "Principal settlement recorded"
    assert report(settle, datetime.now(UTC))["fills"] == after
    assert ledger.snapshot(book, as_of=datetime.now(UTC)) == before


def test_settlement_rejects_mismatches_unconfirmed_writes_and_other_ledgers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    trade = datetime.now(UTC) - timedelta(days=7)
    settle = trade + timedelta(days=2)
    cad = Currency("CAD")
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "EX", "XTSE", cad)
    fill = Fill(uuid4(), listing, Decimal(-1), Money(Decimal(7), cad), Money(Decimal(1), cad))
    cash = CashMovement(uuid4(), Money(Decimal(3), cad))
    ledger = PortfolioStore(Path("data/manual-portfolios.sqlite"))
    book = ledger.create("Example").portfolio_id
    ledger.create("Other")
    ledger.append(book, [LedgerEntry(fill, trade, trade), LedgerEntry(cash, trade, trade)])

    def args(
        *,
        entry_id: UUID = fill.entry_id,
        amount: str = "7",
        currency: str = "CAD",
        at: datetime = settle,
        reference: str = "synthetic",
        name: str = "Example",
        ledger_name: str = "manual",
    ) -> list[str]:
        return [
            "--ledger",
            ledger_name,
            "record-principal-settlement",
            name,
            str(entry_id),
            amount,
            currency,
            "--settled-at",
            at.isoformat(),
            "--reference=" + reference,
        ]

    with pytest.raises(SystemExit) as missing_confirmation:
        main(args())
    assert missing_confirmation.value.code == 2
    bad_inputs = [
        args(entry_id=cash.entry_id),
        args(entry_id=uuid4()),
        args(name="Other"),
        args(amount="6"),
        args(amount="NaN"),
        args(amount="-7"),
        args(currency="USD"),
        args(at=trade - timedelta(seconds=1)),
        args(at=datetime.now(UTC) + timedelta(days=1)),
        args(at=settle.replace(tzinfo=None)),
        args(reference="synthetic\x1b[2J"),
        args(reference="x" * 201),
        args(ledger_name="simulated"),
    ]
    for command in bad_inputs:
        with pytest.raises(SystemExit) as invalid:
            main([*command, "--confirmed"])
        assert invalid.value.code == 1
    assert not Path("data/simulated-portfolios.sqlite").exists()
    assert "synthetic\x1b" not in capsys.readouterr().err
    before = ledger.principal_settlements(book, through=settle, as_of=datetime.now(UTC))
    assert len(before) == 1
    assert before[0].observation is None
    main([*args(), "--confirmed"])
    with pytest.raises(SystemExit) as conflict:
        main([*args(reference="different synthetic statement"), "--confirmed"])
    assert conflict.value.code == 1
    after = ledger.principal_settlements(book, through=settle, as_of=datetime.now(UTC))
    assert after[0].observation is not None
    assert after[0].observation.reference == "synthetic"


def test_principal_settlement_revisions_preserve_cutoffs_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    trade = datetime.now(UTC) - timedelta(days=7)
    settle = trade + timedelta(days=2)
    cad = Currency("CAD")
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "EX", "XTSE", cad)
    fill = Fill(uuid4(), listing, Decimal(1), Money(Decimal(10), cad))
    path = Path("data/manual-portfolios.sqlite")
    ledger = PortfolioStore(path)
    book = ledger.create("Example").portfolio_id
    ledger.append(book, [LedgerEntry(fill, trade, trade)])
    before = ledger.snapshot(book, as_of=settle)
    prefix = ["--ledger", "manual"]
    history_args = [*prefix, "principal-settlement-revisions", "Example", str(fill.entry_id)]
    main([*history_args, "--as-of", settle.isoformat()])
    assert json.loads(capsys.readouterr().out)["revisions"] == []
    first, second = uuid4(), uuid4()
    corrected_at = settle + timedelta(days=1)

    def correction(revision: UUID, predecessor: UUID, at: datetime, reference: str) -> list[str]:
        return [
            *prefix,
            "correct-principal-settlement",
            "Example",
            str(fill.entry_id),
            "--revision-id",
            str(revision),
            "--replaces",
            str(predecessor),
            "--settled-at",
            at.isoformat(),
            "--reference=" + reference,
        ]

    original_args = [
        *prefix,
        "record-principal-settlement",
        "Example",
        str(fill.entry_id),
        "-10",
        "CAD",
        "--settled-at",
        settle.isoformat(),
        "--reference",
        "original",
        "--confirmed",
    ]
    revise = correction(first, fill.entry_id, corrected_at, "corrected")
    with pytest.raises(SystemExit) as unconfirmed:
        main(revise)
    assert unconfirmed.value.code == 2
    with pytest.raises(SystemExit) as missing:
        main([*revise, "--confirmed"])
    assert missing.value.code == 1
    main(original_args)
    for rejected in (
        correction(first, fill.entry_id, trade - timedelta(seconds=1), "invalid date"),
        correction(first, fill.entry_id, datetime.now(UTC) + timedelta(days=1), "future"),
        correction(first, fill.entry_id, corrected_at, "invalid\u202e"),
    ):
        with pytest.raises(SystemExit) as invalid:
            main([*rejected, "--confirmed"])
        assert invalid.value.code == 1
    main([*revise, "--confirmed"])
    main(
        [
            *correction(second, first, corrected_at, "updated reference"),
            "--confirmed",
        ]
    )
    main([*revise, "--confirmed"])
    main(original_args)
    with pytest.raises(SystemExit) as stale:
        main([*correction(uuid4(), first, corrected_at, "stale"), "--confirmed"])
    assert stale.value.code == 1
    with pytest.raises(SystemExit) as conflict:
        main([*correction(first, fill.entry_id, settle, "different"), "--confirmed"])
    assert conflict.value.code == 1
    captured = capsys.readouterr()
    assert "Settlement correction exists" in captured.out
    assert "invalid\u202e" not in captured.err

    now = datetime.now(UTC)
    main([*history_args, "--as-of", now.isoformat()])
    rows = json.loads(capsys.readouterr().out)["revisions"]
    assert [row["revision_id"] for row in rows] == [str(fill.entry_id), str(first), str(second)]
    assert [row["reference"] for row in rows] == ["original", "corrected", "updated reference"]
    first_receipt = datetime.fromisoformat(rows[1]["available_at"])
    store = PortfolioStore(path, read_only=True)
    earlier = store.principal_settlements(
        book, through=settle, as_of=first_receipt - timedelta(microseconds=1)
    )
    revised = store.principal_settlements(book, through=settle, as_of=first_receipt)
    assert earlier[0].observation is not None
    assert earlier[0].observation.settled_at == settle
    assert revised[0].observation is not None
    assert revised[0].observation.settled_at == corrected_at
    assert revised[0].settlement_known_at == first_receipt
    main(
        [
            *prefix,
            "principal-settlements",
            "Example",
            "--through",
            settle.isoformat(),
            "--as-of",
            now.isoformat(),
        ]
    )
    assert json.loads(capsys.readouterr().out)["fills"][0]["status"] == "settled_later"
    assert ledger.snapshot(book, as_of=now) == before
