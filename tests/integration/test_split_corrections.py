import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from quant_platform.data.portfolios import LedgerEntry, PortfolioStore
from quant_platform.domain.instruments import InstrumentId, Listing, ListingId
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashDividend, CashInLieu, Fill, StockSplit
from quant_platform.portfolio_cli import main
from quant_platform.reconciliation import reconciliation_report

CAD = Currency("CAD")
OPEN = datetime(2025, 1, 1, tzinfo=UTC)
SPLIT = OPEN + timedelta(days=1)


def test_split_correction_restates_shares_and_cash_at_knowledge_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    store = PortfolioStore(Path("data/manual-portfolios.sqlite"))
    book = store.create("Example").portfolio_id
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "EX", "XTSE", CAD)
    buy = Fill(uuid4(), listing, Decimal(5), Money(Decimal(5), CAD))
    sale = Fill(uuid4(), listing, Decimal(-1), Money(Decimal(5), CAD))
    dividend = CashDividend(
        uuid4(), listing, Money(Decimal(1), CAD), Money(Decimal(0), CAD), "original dividend"
    )
    split = StockSplit(
        uuid4(),
        listing,
        SPLIT,
        1,
        2,
        "original split",
        CashInLieu(Decimal("0.5"), Money(Decimal(2), CAD)),
    )
    store.append(
        book,
        [
            LedgerEntry(buy, OPEN, OPEN),
            LedgerEntry(sale, SPLIT, SPLIT),
            LedgerEntry(split, SPLIT, SPLIT),
            LedgerEntry(dividend, SPLIT, SPLIT),
        ],
    )
    store.correct_dividend(
        book,
        dividend.entry_id,
        uuid4(),
        replaces=dividend.entry_id,
        gross=Money(Decimal(2), CAD),
        withholding=dividend.withholding,
        reference="corrected dividend",
    )
    first, second = uuid4(), uuid4()
    write = [
        "--ledger",
        "manual",
        "correct-split",
        "Example",
        str(split.entry_id),
        "3",
        "2",
        "--disposed-shares",
        "0.5",
        "--cash-in-lieu-currency",
        "CAD",
    ]
    initial = [
        *write,
        "--revision-id",
        str(first),
        "--replaces",
        str(split.entry_id),
        "--cash-in-lieu",
        "4",
    ]
    with pytest.raises(SystemExit) as missing:
        main([*initial, "--reference=statement --confirmed"])
    assert missing.value.code == 2
    with pytest.raises(SystemExit) as invalid:
        main([*initial, "--reference=statement\x1b[2J", "--confirmed"])
    assert invalid.value.code == 1
    assert "\x1b" not in capsys.readouterr().err
    main([*initial, "--reference=statement", "--confirmed"])
    assert capsys.readouterr().out.strip() == "Recorded split correction"
    main(
        [
            *write,
            "--revision-id",
            str(second),
            "--replaces",
            str(first),
            "--cash-in-lieu",
            "5",
            "--reference=later statement",
            "--confirmed",
        ]
    )
    capsys.readouterr()
    main([*initial, "--reference=statement", "--confirmed"])
    assert capsys.readouterr().out.strip() == "Split correction exists"

    main(["--ledger", "manual", "split-revisions", "Example", str(split.entry_id)])
    history = json.loads(capsys.readouterr().out)
    assert history["listing_id"] == str(listing.listing_id)
    assert history["effective_at"] == SPLIT.isoformat()
    rows = history["revisions"]
    assert [row["revision_id"] for row in rows] == [str(split.entry_id), str(first), str(second)]
    assert [row["cash_in_lieu"] for row in rows] == ["2", "4", "5"]
    first_known = datetime.fromisoformat(rows[1]["available_at"])
    second_known = datetime.fromisoformat(rows[2]["available_at"])
    reader = PortfolioStore(store.path, read_only=True)
    for cutoff, quantity, cash in [
        (first_known - timedelta(microseconds=1), 1, -16),
        (first_known, 6, -14),
        (second_known, 6, -13),
    ]:
        report = reconciliation_report(
            reader,
            book,
            f"kind,key,balance\ncash,CAD,{cash}\nposition,{listing.listing_id},{quantity}\n",
            statement_at=SPLIT,
            as_of=cutoff,
        )
        assert report["matched"] is True
        entries = reader.entries(book, as_of=cutoff)
        assert [row.entry.entry_id for row in entries[:2]] == [buy.entry_id, split.entry_id]
        assert len(entries) == 4
    assert reader.snapshot(book, as_of=second_known, effective_through=OPEN).positions == {
        listing.listing_id: Decimal(5)
    }
    assert store.record(book, split, SPLIT) == 0


def test_split_correction_rejects_invalid_replay_and_stale_predecessor(tmp_path: Path) -> None:
    store = PortfolioStore(tmp_path / "manual-portfolios.sqlite")
    book = store.create("Example").portfolio_id
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "EX", "XTSE", CAD)
    buy = Fill(uuid4(), listing, Decimal(2), Money(Decimal(5), CAD))
    payment = CashInLieu(Decimal("0.5"), Money(Decimal(1), CAD))
    split = StockSplit(uuid4(), listing, SPLIT, 1, 2, "original", payment)
    store.append(book, [LedgerEntry(buy, OPEN, OPEN), LedgerEntry(split, SPLIT, SPLIT)])

    first = uuid4()
    with pytest.raises(ValueError, match="exceeds the post-split long position"):
        store.correct_split(
            book,
            split.entry_id,
            first,
            replaces=split.entry_id,
            new_shares=1,
            old_shares=8,
            reference="statement",
            cash_in_lieu=payment,
        )
    assert len(store.split_revisions(book, split.entry_id, as_of=datetime.now(UTC))) == 1
    assert store.correct_split(
        book,
        split.entry_id,
        first,
        replaces=split.entry_id,
        new_shares=3,
        old_shares=2,
        reference="statement",
        cash_in_lieu=payment,
    )
    for revision_id, error in [(uuid4(), "revision changed"), (first, "Conflicting entry")]:
        with pytest.raises(ValueError, match=error):
            store.correct_split(
                book,
                split.entry_id,
                revision_id,
                replaces=split.entry_id,
                new_shares=5,
                old_shares=2,
                reference="statement",
                cash_in_lieu=payment,
            )
    assert len(store.split_revisions(book, split.entry_id, as_of=datetime.now(UTC))) == 2


def test_pure_split_correction_preserves_payment_shape(tmp_path: Path) -> None:
    store = PortfolioStore(tmp_path / "manual-portfolios.sqlite")
    book = store.create("Example").portfolio_id
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "EX", "XTSE", CAD)
    buy = Fill(uuid4(), listing, Decimal(2), Money(Decimal(5), CAD))
    split = StockSplit(uuid4(), listing, SPLIT, 2, 1, "original")
    store.append(book, [LedgerEntry(buy, OPEN, OPEN), LedgerEntry(split, SPLIT, SPLIT)])

    revision = uuid4()
    with pytest.raises(ValueError, match="cannot add or remove cash in lieu"):
        store.correct_split(
            book,
            split.entry_id,
            revision,
            replaces=split.entry_id,
            new_shares=3,
            old_shares=1,
            reference="statement",
            cash_in_lieu=CashInLieu(Decimal("0.5"), Money(Decimal(1), CAD)),
        )
    assert store.correct_split(
        book,
        split.entry_id,
        revision,
        replaces=split.entry_id,
        new_shares=3,
        old_shares=1,
        reference="statement",
    )
    snapshot = store.snapshot(book, as_of=datetime.now(UTC))
    assert snapshot.positions == {listing.listing_id: Decimal(6)}
    assert snapshot.cash == {CAD: Money(Decimal(-10), CAD)}
