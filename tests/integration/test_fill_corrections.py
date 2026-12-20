# free signals: https://194-242-56-10.sslip.io/m/gh
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from quant_platform.data.portfolios import LedgerEntry, PortfolioStore, PrincipalSettlement
from quant_platform.domain.instruments import InstrumentId, Listing, ListingId
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashInLieu, Fill, StockSplit
from quant_platform.portfolio_cli import main
from quant_platform.reconciliation import reconciliation_report

CAD = Currency("CAD")
USD = Currency("USD")
TRADE = datetime(2025, 1, 1, tzinfo=UTC)
SETTLED = TRADE + timedelta(days=1)


def test_confirmed_fill_corrections_and_settlement_use_known_revisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("data").mkdir()
    store = PortfolioStore(Path("data/manual-portfolios.sqlite"))
    book = store.create("Example").portfolio_id
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "EX", "XTSE", CAD)
    fill = Fill(uuid4(), listing, Decimal(2), Money(Decimal(5), CAD))
    later_fill = Fill(uuid4(), listing, Decimal(1), Money(Decimal(5), CAD))
    store.append(
        book,
        [
            LedgerEntry(fill, TRADE, TRADE),
            LedgerEntry(later_fill, TRADE, TRADE + timedelta(microseconds=1)),
        ],
    )
    first, second = uuid4(), uuid4()
    prefix = ["--ledger", "manual", "correct-fill", "Example", str(fill.entry_id)]
    initial = [
        *prefix,
        "3",
        "6",
        "CAD",
        "--fee",
        "1.5",
        "--fee-currency",
        "USD",
        "--revision-id",
        str(first),
        "--replaces",
        str(fill.entry_id),
    ]
    with pytest.raises(SystemExit) as unconfirmed:
        main([*initial, "--reference=statement --confirmed"])
    assert unconfirmed.value.code == 2
    with pytest.raises(SystemExit) as invalid_reference:
        main([*initial, "--reference=statement\x1b[2J", "--confirmed"])
    assert invalid_reference.value.code == 1
    assert "\x1b" not in capsys.readouterr().err

    main([*initial, "--reference=statement", "--confirmed"])
    assert capsys.readouterr().out.strip() == "Recorded fill correction"

    wrong = PrincipalSettlement(SETTLED, Money(Decimal(-10), CAD), "settlement")
    observed = PrincipalSettlement(SETTLED, Money(Decimal(-18), CAD), "settlement")
    with pytest.raises(ValueError, match="principal does not match"):
        store.record_principal_settlement(book, fill.entry_id, wrong)
    assert store.record_principal_settlement(book, fill.entry_id, observed)

    with pytest.raises(ValueError, match="conflicts with recorded settlement principal"):
        store.correct_fill(
            book,
            fill.entry_id,
            second,
            replaces=first,
            quantity=Decimal(4),
            price=Money(Decimal(6), CAD),
            fee=None,
            reference="attempted mismatch",
        )
    main(
        [
            *prefix,
            "3",
            "6",
            "CAD",
            "--no-fee",
            "--revision-id",
            str(second),
            "--replaces",
            str(first),
            "--reference=fee corrected",
            "--confirmed",
        ]
    )
    capsys.readouterr()
    main([*initial, "--reference=statement", "--confirmed"])
    assert capsys.readouterr().out.strip() == "Fill correction exists"
    with pytest.raises(SystemExit) as conflict:
        main([*initial, "--reference=another statement", "--confirmed"])
    assert conflict.value.code == 1
    assert "Conflicting entry revision ID" in capsys.readouterr().err
    assert not store.record_principal_settlement(book, fill.entry_id, observed)

    main(["--ledger", "manual", "fill-revisions", "Example", str(fill.entry_id)])
    history = json.loads(capsys.readouterr().out)
    assert history["effective_at"] == TRADE.isoformat()
    rows = history["revisions"]
    assert [row["revision_id"] for row in rows] == [str(fill.entry_id), str(first), str(second)]
    assert [row["fee"] for row in rows] == [None, "1.5", None]
    assert [row["fee_currency"] for row in rows] == [None, "USD", None]
    assert [row["reference"] for row in rows] == [None, "statement", "fee corrected"]
    first_known = datetime.fromisoformat(rows[1]["available_at"])
    second_known = datetime.fromisoformat(rows[2]["available_at"])
    reader = PortfolioStore(store.path, read_only=True)
    for cutoff, quantity, cad_cash, other_cash in [
        (first_known - timedelta(microseconds=1), 3, -15, ""),
        (first_known, 4, -23, "cash,USD,-1.5\n"),
        (second_known, 4, -23, ""),
    ]:
        csv = (
            f"kind,key,balance\ncash,CAD,{cad_cash}\n"
            f"{other_cash}position,{listing.listing_id},{quantity}\n"
        )
        report = reconciliation_report(reader, book, csv, statement_at=TRADE, as_of=cutoff)
        assert report["matched"] is True
        assert [row.entry.entry_id for row in reader.entries(book, as_of=cutoff)] == [
            fill.entry_id,
            later_fill.entry_id,
        ]
    earlier = reader.principal_settlements(book, through=SETTLED, as_of=first_known)
    assert earlier[0].observation is None
    current = reader.principal_settlements(book, through=SETTLED, as_of=second_known)
    assert current[0].observation == observed
    assert store.record(book, fill, TRADE) == 0


def test_fill_correction_rolls_back_if_later_split_cannot_replay(tmp_path: Path) -> None:
    store = PortfolioStore(tmp_path / "manual-portfolios.sqlite")
    book = store.create("Example").portfolio_id
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "EX", "XTSE", CAD)
    fill = Fill(uuid4(), listing, Decimal(2), Money(Decimal(5), CAD))
    split = StockSplit(
        uuid4(),
        listing,
        SETTLED,
        1,
        2,
        "statement",
        CashInLieu(Decimal("0.5"), Money(Decimal(2), CAD)),
    )
    store.append(book, [LedgerEntry(fill, TRADE, TRADE), LedgerEntry(split, SETTLED, SETTLED)])
    revision = uuid4()

    def correct(quantity: str) -> bool:
        return store.correct_fill(
            book,
            fill.entry_id,
            revision,
            replaces=fill.entry_id,
            quantity=Decimal(quantity),
            price=fill.price,
            fee=None,
            reference="statement",
        )

    with pytest.raises(ValueError, match="cannot change the trade side"):
        correct("-2")
    with pytest.raises(ValueError, match="exceeds the post-split long position"):
        correct("0.5")
    assert len(store.fill_revisions(book, fill.entry_id, as_of=datetime.now(UTC))) == 1
    assert correct("3")
    with pytest.raises(ValueError, match="revision changed"):
        store.correct_fill(
            book,
            fill.entry_id,
            uuid4(),
            replaces=fill.entry_id,
            quantity=Decimal(4),
            price=fill.price,
            fee=None,
            reference="stale statement",
        )
    snapshot = store.snapshot(book, as_of=datetime.now(UTC))
    assert snapshot.positions == {listing.listing_id: Decimal(1)}
    assert snapshot.cash == {CAD: Money(Decimal(-13), CAD)}
