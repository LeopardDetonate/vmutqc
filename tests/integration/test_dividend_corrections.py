# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal, Inexact
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from quant_platform.data.portfolios import LedgerEntry, PortfolioStore
from quant_platform.domain.instruments import InstrumentId, Listing, ListingId
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashDividend, CashMovement
from quant_platform.ledger_performance import ledger_performance
from quant_platform.portfolio_cli import main
from quant_platform.reconciliation import reconciliation_report

CAD = Currency("CAD")
START = datetime(2025, 1, 1, tzinfo=UTC)
PAID = START + timedelta(days=2)


def _book(store: PortfolioStore) -> tuple[UUID, CashDividend, CashMovement]:
    book = store.create("Example").portfolio_id
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "EX", "XTSE", CAD)
    dividend = CashDividend(
        uuid4(), listing, Money(Decimal(12), CAD), Money(Decimal(2), CAD), "original"
    )
    opening = CashMovement(uuid4(), Money(Decimal(100), CAD))
    store.append(book, [LedgerEntry(opening, START, START), LedgerEntry(dividend, PAID, PAID)])
    return book, dividend, opening


def test_confirmed_dividend_revisions_restate_reconciliation_and_performance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    store = PortfolioStore(Path("data/manual-portfolios.sqlite"))
    book, paid, _ = _book(store)
    entry_id = paid.entry_id
    read = ["--ledger", "manual", "dividend-revisions", "Example", str(entry_id)]
    write = ["--ledger", "manual", "correct-dividend", "Example", str(entry_id)]
    first, second = uuid4(), uuid4()
    correction = [
        *write,
        "15",
        "3",
        "CAD",
        "--revision-id",
        str(first),
        "--replaces",
        str(entry_id),
        "--reference",
        "statement A",
    ]

    main([*read, "--as-of", PAID.isoformat()])
    original = json.loads(capsys.readouterr().out)
    assert [row["revision_id"] for row in original["revisions"]] == [str(entry_id)]
    main([*correction, "--confirmed"])
    assert capsys.readouterr().out.strip() == "Recorded dividend correction"

    main(
        [
            *write,
            "17",
            "4",
            "CAD",
            "--revision-id",
            str(second),
            "--replaces",
            str(first),
            "--reference",
            "statement B",
            "--confirmed",
        ]
    )
    capsys.readouterr()
    main([*correction, "--confirmed"])
    assert capsys.readouterr().out.strip() == "Dividend correction exists"

    main(read)
    report = json.loads(capsys.readouterr().out)
    assert report["effective_at"] == PAID.isoformat()
    assert report["listing_id"] == str(paid.listing.listing_id)
    rows = report["revisions"]
    assert [row["revision_id"] for row in rows] == [str(entry_id), str(first), str(second)]
    assert [row["reference"] for row in rows] == ["original", "statement A", "statement B"]
    first_known = datetime.fromisoformat(rows[1]["available_at"])
    second_known = datetime.fromisoformat(rows[2]["available_at"])
    assert PAID < first_known < second_known <= datetime.now(UTC)
    reader = PortfolioStore(store.path, read_only=True)
    for cutoff, gain in [
        (first_known - timedelta(microseconds=1), 10),
        (first_known, 12),
        (second_known, 13),
    ]:
        records, labels = reader.entries_with_cash_classes(book, as_of=cutoff)
        assert labels == {}
        dividends = [row.entry for row in records if isinstance(row.entry, CashDividend)]
        assert [dividend.entry_id for dividend in dividends] == [entry_id]
        result = ledger_performance(
            records,
            None,
            currency=CAD,
            dataset="cash-only",
            start=START,
            end=PAID,
            as_of=cutoff,
            max_age=timedelta(0),
            external_ids=set(),
            internal_ids=set(),
        )
        assert result.external == 0
        assert result.gain == gain
        assert result.return_fraction == Decimal(gain) / 100
        comparison = reconciliation_report(
            reader,
            book,
            f"kind,key,balance\ncash,CAD,{100 + gain}\n",
            statement_at=PAID,
            as_of=cutoff,
        )
        assert comparison["matched"] is True
    opening = reader.snapshot(book, as_of=second_known, effective_through=START)
    assert opening.cash[CAD].amount == 100
    assert store.record(book, paid, PAID) == 0
    assert reader.entries(book, as_of=second_known)[-1].available_at == second_known


def test_dividend_correction_refuses_unauthorized_invalid_and_stale_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    store = PortfolioStore(Path("data/manual-portfolios.sqlite"))
    book, paid, opening = _book(store)
    store.create("Other")
    revision = uuid4()

    def command(
        *,
        ledger: str = "manual",
        name: str = "Example",
        target: UUID = paid.entry_id,
        revision_id: UUID = revision,
        replaces: UUID = paid.entry_id,
        gross: str = "15",
        currency: str = "CAD",
        reference: str = "synthetic",
    ) -> list[str]:
        return [
            "--ledger",
            ledger,
            "correct-dividend",
            name,
            str(target),
            gross,
            "2",
            currency,
            "--revision-id",
            str(revision_id),
            "--replaces",
            str(replaces),
            "--reference=" + reference,
        ]

    with pytest.raises(SystemExit) as exc:
        main(command(reference="synthetic --confirmed"))
    assert exc.value.code == 2
    for invalid in [
        command(ledger="simulated"),
        command(name="Other"),
        command(target=opening.entry_id),
        command(currency="USD"),
        command(gross="NaN"),
        command(gross="1"),
        command(reference="synthetic\x1b[2J"),
        command(reference="x" * 201),
    ]:
        with pytest.raises(SystemExit) as exc:
            main([*invalid, "--confirmed"])
        assert exc.value.code == 1
    assert "\x1b" not in capsys.readouterr().err
    assert not Path("data/simulated-portfolios.sqlite").exists()
    assert len(store.dividend_revisions(book, paid.entry_id, as_of=datetime.now(UTC))) == 1

    with pytest.raises(Inexact):
        store.correct_dividend(
            book,
            paid.entry_id,
            revision,
            replaces=paid.entry_id,
            gross=Money(Decimal("1e40"), CAD),
            withholding=Money(Decimal(2), CAD),
            reference="synthetic",
        )
    main([*command(), "--confirmed"])
    for invalid in [command(gross="14"), command(revision_id=uuid4())]:
        with pytest.raises(SystemExit) as exc:
            main([*invalid, "--confirmed"])
        assert exc.value.code == 1
    assert len(store.dividend_revisions(book, paid.entry_id, as_of=datetime.now(UTC))) == 2
    assert store.snapshot(book, as_of=datetime.now(UTC)).cash[CAD].amount == 113
