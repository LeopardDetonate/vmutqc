# free signals: https://194-242-56-10.sslip.io/m/gh
import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from quant_platform.backups import backup_local
from quant_platform.data import portfolios
from quant_platform.data.bars import BarInterval, BarStore
from quant_platform.data.portfolios import (
    LedgerEntry,
    PaperIntent,
    PaperIntentRecord,
    PortfolioStore,
)
from quant_platform.data.registry import ReferenceListing, Registry
from quant_platform.domain.instruments import AssetClass, InstrumentId, Listing, ListingId
from quant_platform.domain.market_data import Bar
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashMovement, Fill, StockSplit
from quant_platform.paper_preview import preview_paper_intent
from quant_platform.portfolio_cli import main
from quant_platform.risk import RiskLimits


def test_paper_intent_lifecycle_survives_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    now = start

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return now

    monkeypatch.setattr(portfolios, "datetime", Clock)
    path = tmp_path / "simulated-portfolios.sqlite"
    store = PortfolioStore(path)
    book = store.create("Example").portfolio_id
    other = store.create("Other").portfolio_id
    expiry = start + timedelta(hours=2)
    intent = PaperIntent(uuid4(), ListingId(uuid4()), Decimal("1.25"), expiry)
    reader = PortfolioStore(path, read_only=True)
    assert reader.paper_intent(book, intent.order_id, as_of=start) is None

    with ThreadPoolExecutor(max_workers=2) as pool:
        submitted = list(pool.map(lambda _: store.submit_paper_intent(book, intent), range(2)))
    assert sorted(submitted) == [False, True]
    with pytest.raises(ValueError, match="Conflicting paper intent ID"):
        store.submit_paper_intent(book, replace(intent, quantity=Decimal("2")))
    with pytest.raises(ValueError, match="Conflicting paper intent ID"):
        store.submit_paper_intent(other, intent)
    with pytest.raises(ValueError, match="Unknown paper intent"):
        store.cancel_paper_intent(other, intent.order_id)
    assert reader.paper_intent(book, intent.order_id, as_of=start - timedelta(seconds=1)) is None
    assert reader.paper_intent(other, intent.order_id, as_of=start) is None
    pending = reader.paper_intent(book, intent.order_id, as_of=start)
    assert pending is not None and pending.status == "pending"
    assert pending.submitted_at == start and pending.intent == intent
    expiring = replace(intent, order_id=uuid4())
    assert store.submit_paper_intent(book, expiring)

    now += timedelta(hours=1)
    assert PortfolioStore(path).cancel_paper_intent(book, intent.order_id)
    historical = reader.paper_intent(book, intent.order_id, as_of=start)
    assert historical is not None and historical == pending and historical.cancelled_at is None
    cancelled = reader.paper_intent(book, intent.order_id, as_of=now)
    assert cancelled is not None and cancelled.status == "cancelled"
    assert cancelled.cancelled_at == now

    now = expiry
    assert not store.cancel_paper_intent(book, intent.order_id)
    assert not store.submit_paper_intent(book, replace(intent, quantity=Decimal("1.250")))
    expired = reader.paper_intent(book, expiring.order_id, as_of=now)
    assert expired is not None and expired.status == "expired"
    assert expired.cancelled_at is None
    assert reader.paper_intent(book, intent.order_id, as_of=now) == cancelled
    with pytest.raises(ValueError, match="has expired"):
        store.cancel_paper_intent(book, expiring.order_id)
    with pytest.raises(ValueError, match="after submission"):
        store.submit_paper_intent(book, replace(expiring, order_id=uuid4()))
    assert reader.entries(book, as_of=now) == []
    assert reader.paper_history(book) == []


def test_reviewed_simulated_split_preserves_knowledge_and_blocks_ambiguous_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    opened = datetime(2026, 1, 1, tzinfo=UTC)
    effective = opened + timedelta(hours=1)
    submitted = effective + timedelta(hours=1)
    received = submitted + timedelta(hours=1)
    now = submitted

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return now

    monkeypatch.setattr(portfolios, "datetime", Clock)
    monkeypatch.chdir(tmp_path)
    data = Path("data")
    currency = Currency("USD")
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "EX", "XNYS", currency)
    Registry(data / "registry.sqlite").register(ReferenceListing(listing, AssetClass.EQUITY))
    path = data / "simulated-portfolios.sqlite"
    store = PortfolioStore(path)
    book = store.create("Example").portfolio_id
    fill = Fill(uuid4(), listing, Decimal(3), Money(Decimal(10), currency))
    assert store.append(book, [LedgerEntry(fill, opened, opened)]) == 1
    intent = PaperIntent(uuid4(), listing.listing_id, Decimal(-2), received + timedelta(days=1))
    assert store.submit_paper_intent(book, intent)
    now = received
    entry_id = uuid4()
    args = [
        "record-simulated-split",
        "Example",
        str(listing.listing_id),
        "2",
        "1",
        "--entry-id",
        str(entry_id),
        "--at",
        effective.isoformat(),
        "--reference",
        "Synthetic split notice",
    ]
    with pytest.raises(SystemExit, match="2"):
        main(args)
    with pytest.raises(SystemExit, match="1"):
        main(["--ledger", "manual", *args, "--confirmed"])
    assert "require --ledger simulated" in capsys.readouterr().err
    unknown = args.copy()
    unknown[2] = str(uuid4())
    with pytest.raises(SystemExit, match="1"):
        main([*unknown, "--confirmed"])
    assert not (data / "manual-portfolios.sqlite").exists()
    assert store.entries(book, as_of=received) == [LedgerEntry(fill, opened, opened)]

    main([*args, "--confirmed"])
    reader = PortfolioStore(path, read_only=True)
    rows = reader.entries(book, as_of=received)
    split_row = rows[-1]
    assert split_row.entry.entry_id == entry_id
    assert split_row.effective_at == effective and split_row.available_at == received
    assert reader.snapshot(book, as_of=submitted).positions == {listing.listing_id: Decimal(3)}
    after = reader.snapshot(book, as_of=received)
    assert after.positions == {listing.listing_id: Decimal(6)}
    assert after.cash == reader.snapshot(book, as_of=submitted).cash
    before_receipt = received - timedelta(microseconds=1)
    _, scenario, _ = reader.paper_preview_inputs(
        book, intent.order_id, as_of=before_receipt, check_submission=False
    )
    assert scenario == rows[:1]
    with pytest.raises(ValueError, match="Target split learned after submission"):
        reader.paper_preview_inputs(book, intent.order_id, as_of=received, check_submission=False)
    bar_start = submitted + timedelta(minutes=1)
    bar = Bar(listing.listing_id, bar_start, received, received, 5, 5, 5, 5, 100)
    assert BarStore(data / "market.sqlite").write("synthetic-raw", [bar]) == 1
    with pytest.raises(SystemExit, match="1"):
        main(
            [
                "preview-paper-intent",
                "Example",
                str(intent.order_id),
                "--as-of",
                received.isoformat(),
                "--dataset",
                "synthetic-raw",
                "--unadjusted",
                "--max-age-hours",
                "1",
                "--fee",
                "0",
                "--slippage-bps",
                "0",
                "--max-participation-bps",
                "10000",
                "--max-position-bps",
                "10000",
                "--min-cash-bps",
                "0",
            ]
        )
    assert "Target split learned after submission" in capsys.readouterr().err

    now += timedelta(minutes=1)
    main([*args, "--confirmed"])
    conflict = args.copy()
    conflict[3] = "3"
    with pytest.raises(SystemExit, match="1"):
        main([*conflict, "--confirmed"])
    assert "Conflicting portfolio entry" in capsys.readouterr().err
    duplicate = args.copy()
    duplicate[6] = str(uuid4())
    with pytest.raises(SystemExit, match="1"):
        main([*duplicate, "--confirmed"])
    assert "Duplicate or out-of-order split" in capsys.readouterr().err
    assert reader.entries(book, as_of=now) == rows
    fresh = replace(intent, order_id=uuid4())
    assert store.submit_paper_intent(book, fresh)
    _, scenario, submission = reader.paper_preview_inputs(
        book, fresh.order_id, as_of=now, check_submission=True
    )
    assert scenario == submission == rows
    assert reader.paper_history(book) == []


def test_paper_intent_inventory_is_book_scoped_and_historical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    started = datetime(2026, 1, 1, tzinfo=UTC)
    now = started

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return now

    monkeypatch.setattr(portfolios, "datetime", Clock)
    monkeypatch.chdir(tmp_path)
    Path("data").mkdir()
    path = Path("data/simulated-portfolios.sqlite")
    store = PortfolioStore(path)
    book = store.create("Example").portfolio_id
    other = store.create("Other").portfolio_id
    command = ["paper-intents", "Example"]
    before = path.read_bytes()
    main([*command, "--as-of", started.isoformat()])
    assert json.loads(capsys.readouterr().out)["intents"] == []
    assert path.read_bytes() == before

    listing_id = ListingId(uuid4())
    deadline = started + timedelta(hours=2)
    cancelled = PaperIntent(UUID(int=1), listing_id, Decimal("-1.25"), deadline)
    expired = replace(cancelled, order_id=UUID(int=2))
    assert store.submit_paper_intent(book, expired)
    assert store.submit_paper_intent(book, cancelled)
    assert store.submit_paper_intent(other, replace(cancelled, order_id=UUID(int=3)))
    cancelled_at = started + timedelta(hours=1)
    now = cancelled_at
    assert store.cancel_paper_intent(book, cancelled.order_id)
    pending = replace(cancelled, order_id=UUID(int=4), expires_at=deadline + timedelta(hours=1))
    assert store.submit_paper_intent(book, pending)
    now = deadline

    before = path.read_bytes()
    main([*command, "--as-of", started.isoformat()])
    historical = json.loads(capsys.readouterr().out)
    assert historical["portfolio_id"] == str(book)
    assert historical["as_of"] == started.isoformat()
    assert [row["order_id"] for row in historical["intents"]] == [
        str(cancelled.order_id),
        str(expired.order_id),
    ]
    assert all(row["status"] == "pending" for row in historical["intents"])
    assert all(row["cancelled_at"] is None for row in historical["intents"])
    main(["paper-intent", "Example", str(cancelled.order_id), "--as-of", started.isoformat()])
    assert json.loads(capsys.readouterr().out) == historical["intents"][0]

    main([*command, "--as-of", deadline.isoformat()])
    current = json.loads(capsys.readouterr().out)["intents"]
    assert [row["status"] for row in current] == ["cancelled", "expired", "pending"]
    assert current[0]["cancelled_at"] == cancelled_at.isoformat()
    main([*command, "--as-of", deadline.isoformat(), "--pending-only"])
    assert json.loads(capsys.readouterr().out)["intents"] == current[2:]
    assert current[2]["order_id"] == str(pending.order_id)
    assert path.read_bytes() == before

    with pytest.raises(SystemExit, match="1"):
        main([*command, "--as-of", pending.expires_at.isoformat()])
    assert "cutoff cannot be in the future" in capsys.readouterr().err
    with pytest.raises(SystemExit, match="1"):
        main(["--ledger", "manual", *command])
    assert "require --ledger simulated" in capsys.readouterr().err
    assert not Path("data/manual-portfolios.sqlite").exists()


def test_paper_preview_inputs_share_one_ledger_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    submitted = datetime(2026, 1, 1, tzinfo=UTC)
    cutoff = submitted + timedelta(hours=1)
    now = submitted

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return now

    monkeypatch.setattr(portfolios, "datetime", Clock)
    path = tmp_path / "simulated-portfolios.sqlite"
    writer = PortfolioStore(path)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    book = writer.create("Example").portfolio_id
    intent = PaperIntent(uuid4(), ListingId(uuid4()), Decimal(1), cutoff + timedelta(hours=1))
    assert writer.submit_paper_intent(book, intent)
    now = cutoff
    deposit = LedgerEntry(
        CashMovement(uuid4(), Money(Decimal(100), Currency("USD"))), submitted, submitted
    )
    read_entries = portfolios._entries
    committed = False

    def read_during_commit(
        conn: sqlite3.Connection,
        portfolio_id: UUID,
        at: str,
        *,
        originals: dict[UUID, LedgerEntry] | None = None,
    ) -> list[LedgerEntry]:
        nonlocal committed
        if not committed:
            committed = True
            assert writer.append(book, [deposit]) == 1
            assert writer.cancel_paper_intent(book, intent.order_id)
        return read_entries(conn, portfolio_id, at, originals=originals)

    monkeypatch.setattr(portfolios, "_entries", read_during_commit)
    reader = PortfolioStore(path, read_only=True)
    record, execution, submission = reader.paper_preview_inputs(
        book, intent.order_id, as_of=cutoff, check_submission=True
    )
    assert record.status == "pending"
    assert execution == submission == []
    assert committed
    assert reader.entries(book, as_of=submitted) == [deposit]
    with pytest.raises(ValueError, match="requires a pending intent"):
        reader.paper_preview_inputs(book, intent.order_id, as_of=cutoff, check_submission=True)


@pytest.mark.parametrize(
    ("other_start", "other_end", "cancel", "same_book", "overlap"),
    [
        (-2, 0, False, True, False),  # Expired exactly at target submission.
        (-2, 0, True, True, False),  # Cancelled exactly at target submission.
        (-2, 1, False, True, True),  # Expired before receipt, but shared the book.
        (1, 2, True, True, True),  # Cancelled before receipt.
        (1, 1, True, True, False),  # Never pending at a visible cutoff.
        (3, 4, False, True, True),  # Submitted exactly at first receipt.
        (4, 5, False, True, False),  # Submitted after first receipt.
        (1, 4, False, False, False),  # Separate simulated book.
    ],
)
def test_paper_preview_exclusive_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    other_start: int,
    other_end: int,
    cancel: bool,
    same_book: bool,
    overlap: bool,
) -> None:
    submitted = datetime(2026, 1, 1, tzinfo=UTC)
    now = submitted

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return now

    monkeypatch.setattr(portfolios, "datetime", Clock)
    path = tmp_path / "simulated-portfolios.sqlite"
    writer = PortfolioStore(path)
    book = writer.create("Example").portfolio_id
    other_book = book if same_book else writer.create("Other").portfolio_id
    listing_id = ListingId(uuid4())
    target = PaperIntent(uuid4(), listing_id, Decimal(1), submitted + timedelta(hours=6))
    other_end_at = submitted + timedelta(hours=other_end)
    other = PaperIntent(
        uuid4(),
        ListingId(uuid4()),
        Decimal(-1),
        other_end_at + timedelta(hours=int(cancel)),
    )
    for hour in sorted({0, other_start, other_end}):
        now = submitted + timedelta(hours=hour)
        if hour == 0:
            assert writer.submit_paper_intent(book, target)
        if hour == other_start:
            assert writer.submit_paper_intent(other_book, other)
        if cancel and hour == other_end:
            assert writer.cancel_paper_intent(other_book, other.order_id)
    now = submitted + timedelta(hours=5)
    receipt = submitted + timedelta(hours=3)
    reader = PortfolioStore(path, read_only=True)
    if overlap:
        with pytest.raises(ValueError, match="Another paper intent was pending"):
            reader.paper_preview_inputs(
                book,
                target.order_id,
                as_of=receipt,
                check_submission=True,
                require_exclusive_intent=True,
            )
    else:
        result = reader.paper_preview_inputs(
            book,
            target.order_id,
            as_of=receipt,
            check_submission=True,
            require_exclusive_intent=True,
        )
        assert result[0].intent == target
    assert (
        reader.paper_preview_inputs(book, target.order_id, as_of=receipt, check_submission=True)[
            0
        ].intent
        == target
    )


@pytest.mark.parametrize("quantity", ["NaN", "Infinity", "-0"])
def test_rejects_invalid_paper_intent_quantity(quantity: str) -> None:
    with pytest.raises(ValueError, match="finite and nonzero"):
        PaperIntent(uuid4(), ListingId(uuid4()), Decimal(quantity), datetime.now(UTC))


def test_paper_intent_cli_requires_confirmation_and_registered_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    data = Path("data")
    Registry(data / "registry.sqlite")
    store = PortfolioStore(data / "simulated-portfolios.sqlite")
    book = store.create("Example").portfolio_id
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "EX", "XNYS", Currency("USD"))
    order_id = str(uuid4())
    expiry = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    submit = [
        "submit-paper-intent",
        "Example",
        order_id,
        str(listing.listing_id),
        "-2.5",
        "--expires-at",
        expiry,
    ]
    with pytest.raises(SystemExit, match="2"):
        main(submit)
    with pytest.raises(SystemExit, match="1"):
        main([*submit, "--confirmed"])
    assert "Unknown registered listing ID" in capsys.readouterr().err

    Registry(data / "registry.sqlite").register(ReferenceListing(listing, AssetClass.EQUITY))
    with pytest.raises(SystemExit, match="1"):
        main(["--ledger", "manual", *submit, "--confirmed"])
    assert not (data / "manual-portfolios.sqlite").exists()
    main([*submit, "--confirmed"])
    assert capsys.readouterr().out == "Submitted paper intent\n"
    main(["paper-intent", "Example", order_id])
    report = json.loads(capsys.readouterr().out)
    assert report["portfolio_id"] == str(book)
    assert report["listing_id"] == str(listing.listing_id)
    assert report["quantity"] == "-2.5"
    assert report["status"] == "pending"

    cancel = ["cancel-paper-intent", "Example", order_id]
    with pytest.raises(SystemExit, match="2"):
        main(cancel)
    main([*cancel, "--confirmed"])
    assert capsys.readouterr().out == "Cancelled paper intent\n"


def test_paper_preview_only_uses_eligible_bar_versions_and_does_not_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    submitted = datetime(2026, 1, 1, tzinfo=UTC)
    now = submitted

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return now

    monkeypatch.setattr(portfolios, "datetime", Clock)
    monkeypatch.chdir(tmp_path)
    data = Path("data")
    currency = Currency("USD")
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "EX", "XNYS", currency)
    Registry(data / "registry.sqlite").register(ReferenceListing(listing, AssetClass.EQUITY))
    store = PortfolioStore(data / "simulated-portfolios.sqlite")
    book = store.create("Example").portfolio_id
    order = uuid4()
    expiry = submitted + timedelta(hours=4)
    assert store.submit_paper_intent(
        book, PaperIntent(order, listing.listing_id, Decimal("10"), expiry)
    )
    now = submitted + timedelta(minutes=30)
    deposit = LedgerEntry(CashMovement(uuid4(), Money(Decimal(1_000), currency)), submitted, now)
    assert store.append(book, [deposit]) == 1
    market = BarStore(data / "market.sqlite")
    cutoff = submitted + timedelta(hours=2)
    now = cutoff
    bar = Bar(
        listing.listing_id,
        submitted + timedelta(hours=1),
        cutoff - timedelta(minutes=5),
        cutoff,
        10,
        10,
        10,
        10,
        100,
    )
    preview = [
        "preview-paper-intent",
        "Example",
        str(order),
        "--as-of",
        cutoff.isoformat(),
        "--dataset",
        "synthetic-raw",
        "--unadjusted",
        "--max-age-hours",
        "1",
        "--fee",
        "1",
        "--slippage-bps",
        "100",
        "--max-position-bps",
        "1000",
        "--min-cash-bps",
        "0",
    ]
    assert market.write("synthetic-raw", [replace(bar, start=submitted)]) == 1
    assert market.write("other-source", [bar]) == 1
    saturated = [*preview, "--max-participation-bps", "1000"]
    exact = [*saturated, "--execution-bar", bar.start.isoformat(), bar.end.isoformat()]
    with pytest.raises(SystemExit, match="1"):
        main(exact)
    assert "Exact execution bar is unavailable" in capsys.readouterr().err
    with pytest.raises(SystemExit, match="1"):
        main([*exact, "--at-first-receipt"])
    assert "Exact execution bar is unavailable" in capsys.readouterr().err
    with pytest.raises(SystemExit, match="1"):
        main(saturated)
    assert "requires a bar starting after submission" in capsys.readouterr().err
    assert (
        market.write(
            "synthetic-raw",
            [
                bar,
                replace(bar, close=9, low=9, available_at=cutoff + timedelta(minutes=1)),
            ],
        )
        == 2
    )
    with pytest.raises(SystemExit, match="1"):
        main([*preview, "--max-participation-bps", "999"])
    assert "volume participation cap" in capsys.readouterr().err

    main([*preview, "--max-participation-bps", "1000"])
    report = json.loads(capsys.readouterr().out)
    assert Decimal(report["price"]) == Decimal("10.10")
    assert Decimal(report["after_cash"]) == Decimal("898")
    assert Decimal(report["after_equity"]) == Decimal("998")
    assert report["marks"][0]["close"] == 10
    assert report["before_breaches"] == []
    assert report["after_breaches"] == [f"maximum position: {listing.listing_id}"]
    assert report["ledger_entry_ids"] == [str(deposit.entry.entry_id)]
    assert report["ledger_entry_versions"] == [
        {
            "entry_id": str(deposit.entry.entry_id),
            "effective_at": submitted.isoformat(),
            "available_at": deposit.available_at.isoformat(),
        }
    ]
    assert "submission_risk" not in report
    main(exact)
    pinned = json.loads(capsys.readouterr().out)
    assert pinned["execution_bar_selection"] == "exact-interval"
    assert pinned["marks"] == report["marks"]
    assert Decimal(pinned["price"]) == Decimal("10.10")

    both_cutoffs = [*preview, "--max-participation-bps", "1000", "--check-submission-risk"]
    both_cutoffs[both_cutoffs.index("--max-position-bps") + 1] = "10000"
    decision_bar = Bar(
        listing.listing_id,
        submitted - timedelta(hours=1),
        submitted,
        submitted,
        8,
        8,
        8,
        8,
        1,
    )
    late_revision = replace(
        decision_bar, high=9, close=9, available_at=submitted + timedelta(minutes=1)
    )
    assert market.write("synthetic-raw", [late_revision]) == 1
    with pytest.raises(SystemExit, match="1"):
        main(both_cutoffs)
    assert "Missing or mismatched mark" in capsys.readouterr().err

    assert market.write("synthetic-raw", [decision_bar]) == 1
    main(both_cutoffs)
    report = json.loads(capsys.readouterr().out)
    decision = report["submission_risk"]
    assert decision["as_of"] == submitted.isoformat()
    assert decision["ledger_entry_ids"] == decision["ledger_entry_versions"] == []
    assert decision["marks"][0]["close"] == 8
    assert Decimal(decision["price"]) == Decimal("8.08")
    assert "negative cash" in decision["after_breaches"]
    assert report["before_breaches"] == report["after_breaches"] == []
    assert report["risk_passed_at_both_cutoffs"] is False
    main([*exact, "--check-submission-risk"])
    pinned = json.loads(capsys.readouterr().out)
    assert pinned["submission_risk"] == decision
    assert store.entries(book, as_of=cutoff) == [deposit]
    assert store.paper_history(book) == []

    now = cutoff + timedelta(hours=1, minutes=1)
    stale = preview.copy()
    stale[stale.index("--as-of") + 1] = now.isoformat()
    with pytest.raises(SystemExit, match="1"):
        main([*stale, "--max-participation-bps", "1000"])
    assert "Stale mark" in capsys.readouterr().err

    later = cutoff + timedelta(minutes=30)
    newer = replace(bar, start=cutoff, end=later, available_at=later)
    assert market.write("synthetic-raw", [newer]) == 1
    for command in (saturated, exact):
        command[command.index("--as-of") + 1] = later.isoformat()
    main(saturated)
    latest = json.loads(capsys.readouterr().out)
    assert latest["marks"][0]["start"] == str(cutoff)
    assert Decimal(latest["price"]) == Decimal("10.10")
    main(exact)
    pinned = json.loads(capsys.readouterr().out)
    assert Decimal(pinned["price"]) == Decimal("9.09")
    assert pinned["marks"][0]["available_at"] == str(cutoff + timedelta(minutes=1))
    assert store.entries(book, as_of=later) == [deposit]
    assert store.paper_history(book) == []

    first_receipt = [*exact, "--at-first-receipt", "--check-submission-risk"]
    too_early = first_receipt.copy()
    too_early[too_early.index("--as-of") + 1] = bar.end.isoformat()
    with pytest.raises(SystemExit, match="1"):
        main(too_early)
    assert "Exact execution bar is unavailable" in capsys.readouterr().err
    with pytest.raises(SystemExit, match="1"):
        main([*saturated, "--at-first-receipt"])
    assert "--at-first-receipt requires --execution-bar" in capsys.readouterr().err

    now = later
    late_cash = LedgerEntry(CashMovement(uuid4(), Money(Decimal(500), currency)), submitted, now)
    assert store.append(book, [late_cash]) == 1
    assert store.cancel_paper_intent(book, order)
    main(first_receipt)
    initial = json.loads(capsys.readouterr().out)
    assert initial["execution_bar_selection"] == "exact-interval-first-receipt"
    assert initial["execution_bar_lookup_as_of"] == later.isoformat()
    assert initial["as_of"] == cutoff.isoformat()
    assert initial["marks"][0]["available_at"] == str(cutoff)
    assert Decimal(initial["price"]) == Decimal("10.10")
    assert initial["ledger_entry_ids"] == [str(deposit.entry.entry_id)]
    assert initial["submission_risk"] == decision
    assert store.entries(book, as_of=later) == [deposit, late_cash]
    assert store.paper_history(book) == []

    now = cutoff + timedelta(hours=1, minutes=1)
    with pytest.raises(SystemExit, match="1"):
        main([*stale, "--max-participation-bps", "1000"])
    assert "requires a pending intent" in capsys.readouterr().err


def test_nyse_preview_requires_first_scheduled_interval_in_selected_dataset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    submitted = datetime(2025, 7, 3, 13, tzinfo=UTC)
    now = submitted

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return now

    monkeypatch.setattr(portfolios, "datetime", Clock)
    monkeypatch.chdir(tmp_path)
    data = Path("data")
    currency = Currency("USD")
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "EX", "XNYS", currency)
    Registry(data / "registry.sqlite").register(ReferenceListing(listing, AssetClass.EQUITY))
    store = PortfolioStore(data / "simulated-portfolios.sqlite")
    book = store.create("Example").portfolio_id
    deposit = LedgerEntry(
        CashMovement(uuid4(), Money(Decimal(1_000), currency)), submitted, submitted
    )
    assert store.append(book, [deposit]) == 1
    order = uuid4()
    assert store.submit_paper_intent(
        book, PaperIntent(order, listing.listing_id, Decimal(1), submitted + timedelta(days=5))
    )
    opens = datetime(2025, 7, 3, 13, 30, tzinfo=UTC)
    closes = datetime(2025, 7, 3, 17, tzinfo=UTC)
    receipt = closes + timedelta(minutes=15)
    first = Bar(listing.listing_id, opens, closes, receipt, 10, 10, 10, 10, 100)
    monday_open = opens + timedelta(days=4)
    monday_close = monday_open + timedelta(hours=6, minutes=30)
    now = monday_close
    market = BarStore(data / "market.sqlite")
    assert market.write("other-source", [first]) == 1
    midnight = datetime(2025, 7, 3, 4, tzinfo=UTC)
    calendar_day = replace(
        first, start=midnight, end=midnight + timedelta(days=1), available_at=now
    )
    monday = replace(first, start=monday_open, end=monday_close, available_at=now)
    assert market.write("synthetic-raw", [calendar_day, monday]) == 2
    preview = [
        "preview-paper-intent",
        "Example",
        str(order),
        "--as-of",
        now.isoformat(),
        "--dataset",
        "synthetic-raw",
        "--next-nyse-session",
        "--unadjusted",
        "--max-age-hours",
        "1",
        "--fee",
        "0",
        "--slippage-bps",
        "0",
        "--max-participation-bps",
        "100",
        "--max-position-bps",
        "10000",
        "--min-cash-bps",
        "0",
    ]
    with pytest.raises(SystemExit, match="1"):
        main(preview)
    assert "Exact execution bar is unavailable" in capsys.readouterr().err
    revised = replace(first, available_at=now, close=9, low=9)
    assert market.write("synthetic-raw", [first, revised]) == 2
    before_receipt = preview.copy()
    before_receipt[before_receipt.index("--as-of") + 1] = closes.isoformat()
    with pytest.raises(SystemExit, match="1"):
        main(before_receipt)
    assert "Exact execution bar is unavailable" in capsys.readouterr().err
    main(preview)
    report = json.loads(capsys.readouterr().out)
    assert report["execution_bar_selection"] == "next-nyse-session-first-receipt"
    assert report["execution_bar_lookup_as_of"] == now.isoformat()
    assert report["as_of"] == receipt.isoformat()
    assert report["marks"][0]["start"] == str(opens)
    assert report["marks"][0]["end"] == str(closes)
    assert Decimal(report["price"]) == Decimal(10)
    assert store.entries(book, as_of=now) == [deposit]
    assert store.paper_history(book) == []

    prior_open = opens - timedelta(days=1)
    prior_close = prior_open + timedelta(hours=6, minutes=30)
    prior = replace(first, start=prior_open, end=prior_close, available_at=prior_close)
    assert market.write("synthetic-raw", [prior]) == 1
    reviewed = [*preview, "--check-submission-risk"]
    reviewed[reviewed.index("--max-age-hours") + 1] = "24"
    reviewed[reviewed.index("--max-position-bps") + 1] = "0"
    main(reviewed)
    review = json.loads(capsys.readouterr().out)
    assert review["risk_passed_at_both_cutoffs"] is False
    digest: str = review.pop("preview_sha256")
    artifacts = Path("artifacts")
    directory = artifacts / "paper-previews"
    path = directory / f"{digest}.json"
    assert not directory.exists()

    exclusive = [*reviewed, "--require-exclusive-intent"]
    with pytest.raises(SystemExit, match="1"):
        main([*preview, "--require-exclusive-intent"])
    assert "requires a dual-cutoff NYSE preview" in capsys.readouterr().err
    main(exclusive)
    exclusive_report = json.loads(capsys.readouterr().out)
    assert exclusive_report["receipt_schema"] == "paper-preview-v7"
    assert exclusive_report["exclusive_intent_window"] == {
        "from": submitted.isoformat(),
        "through": receipt.isoformat(),
    }
    exclusive_digest: str = exclusive_report["preview_sha256"]
    with pytest.raises(SystemExit, match="1"):
        main([*reviewed, "--record-preview-sha256", exclusive_digest])
    assert "digest mismatch" in capsys.readouterr().err
    assert not directory.exists()

    with pytest.raises(SystemExit, match="1"):
        main([*preview, "--record-preview-sha256", digest])
    assert "Recording requires" in capsys.readouterr().err
    record = [*reviewed, "--record-preview-sha256", digest]
    changed = record.copy()
    changed[changed.index("--fee") + 1] = "1"
    with pytest.raises(SystemExit, match="1"):
        main(changed)
    assert "digest mismatch" in capsys.readouterr().err
    assert not directory.exists()

    main(record)
    content = path.read_bytes()
    assert sha256(content).hexdigest() == digest
    assert json.loads(content) == review
    inode = path.stat().st_ino
    main(record)
    assert path.stat().st_ino == inode
    assert path.read_bytes() == content
    assert store.entries(book, as_of=now) == [deposit]
    assert store.paper_history(book) == []
    intent = store.paper_intent(book, order, as_of=now)
    assert intent is not None and intent.status == "pending"

    (directory / "unrelated.json").write_text("{}", encoding="utf-8")
    backup = backup_local(data, artifacts)
    assert backup is not None
    saved = data / "backups" / backup / path
    assert saved.read_bytes() == content
    assert list(saved.parent.iterdir()) == [saved]
    capsys.readouterr()
    # Verify a restored copy from a directory with no active data or artifacts.
    isolated = tmp_path / "restore-check"
    isolated.mkdir()
    restored = isolated / "restored.json"
    restored.write_bytes(saved.read_bytes())
    with monkeypatch.context() as restore:
        restore.chdir(isolated)
        main(["verify-paper-preview", restored.name, "--sha256", digest])
        assert json.loads(capsys.readouterr().out) == {
            "preview_sha256": digest,
            "digest_matches": True,
        }
        assert list(isolated.iterdir()) == [restored]

    altered = content.replace(b"\n", b"\r\n")
    path.write_bytes(altered)
    with pytest.raises(SystemExit, match="1"):
        main(record)
    assert "Existing paper preview receipt differs" in capsys.readouterr().err
    assert path.read_bytes() == altered

    # A deposit known between submission and receipt belongs only to the later check.
    later_deposit = LedgerEntry(
        CashMovement(uuid4(), Money(Decimal(50), currency)), closes, receipt
    )
    lookup_deposit = LedgerEntry(CashMovement(uuid4(), Money(Decimal(100), currency)), now, now)
    assert store.append(book, [later_deposit, lookup_deposit]) == 2
    submission_file = tmp_path / "submission.csv"
    submission_file.write_text("kind,key,balance\ncash,USD,1000\n", encoding="utf-8")
    scenario_file = tmp_path / "scenario.csv"
    scenario_file.write_text("kind,key,balance\ncash,USD,1000\n", encoding="utf-8")
    submission_args = ["--submission-balances", str(submission_file)]
    balance_args = [*submission_args, "--scenario-balances", str(scenario_file)]

    with pytest.raises(SystemExit, match="1"):
        main([*reviewed, *submission_args])
    assert "together" in capsys.readouterr().err
    with pytest.raises(SystemExit, match="1"):
        main([*preview, *balance_args])
    assert "require --check-submission-risk" in capsys.readouterr().err
    fifo = tmp_path / "balances.fifo"
    os.mkfifo(fifo)
    with pytest.raises(SystemExit, match="1"):
        main([*reviewed, *submission_args, "--scenario-balances", str(fifo)])
    assert "Balance CSV must be a regular file" in capsys.readouterr().err

    checked = [*reviewed, *balance_args]
    with pytest.raises(SystemExit, match="3"):
        main([*checked, "--record-preview-sha256", digest])
    mismatch = json.loads(capsys.readouterr().out)
    assert set(mismatch) == {"balance_checks"}
    assert mismatch["balance_checks"]["submission"]["matched"] is True
    scenario = mismatch["balance_checks"]["scenario"]
    assert scenario["matched"] is False
    assert scenario["statement_at"] == receipt.isoformat()
    assert scenario["rows"][0]["difference"] == "-50"
    assert set(directory.iterdir()) == {path, directory / "unrelated.json"}

    scenario_file.write_text("kind,key,balance\ncash,USD,1050\n", encoding="utf-8")
    main(checked)
    checked_report = json.loads(capsys.readouterr().out)
    assert checked_report["receipt_schema"] == "paper-preview-v2"
    assert checked_report["balance_checks"]["scenario"]["matched"] is True
    checked_digest: str = checked_report.pop("preview_sha256")
    with pytest.raises(SystemExit, match="1"):
        main([*reviewed, "--record-preview-sha256", checked_digest])
    assert "digest mismatch" in capsys.readouterr().err
    main([*checked, "--record-preview-sha256", checked_digest])
    assert json.loads(capsys.readouterr().out) == {
        **checked_report,
        "preview_sha256": checked_digest,
    }
    saved_checked = directory / f"{checked_digest}.json"
    assert sha256(saved_checked.read_bytes()).hexdigest() == checked_digest
    assert json.loads(saved_checked.read_bytes()) == checked_report

    post_file = tmp_path / "post.csv"
    post_args = ["--post-fill-balances", str(post_file)]
    with pytest.raises(SystemExit, match="1"):
        main([*reviewed, *post_args])
    assert "require both pre-fill balance files" in capsys.readouterr().err
    post_command = [*checked, *post_args]
    post_command[post_command.index("--fee") + 1] = "2"
    post_command[post_command.index("--slippage-bps") + 1] = "100"
    before_post = set(directory.iterdir())
    post_file.write_text("kind,key,balance\ncash,USD,1040\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="3"):
        main([*post_command, "--record-preview-sha256", checked_digest])
    mismatch = json.loads(capsys.readouterr().out)["balance_checks"]
    assert mismatch["submission"]["matched"] and mismatch["scenario"]["matched"]
    assert mismatch["post_fill"]["matched"] is False
    assert mismatch["post_fill"]["as_of"] == receipt.isoformat()
    assert mismatch["post_fill"]["statement_at"] == receipt.isoformat()
    assert [Decimal(row["difference"]) for row in mismatch["post_fill"]["rows"]] == [
        Decimal("2.10"),
        Decimal("-1"),
    ]
    assert set(directory.iterdir()) == before_post

    expected_post = f"kind,key,balance\ncash,USD,1037.90\nposition,{listing.listing_id},1\n"
    post_file.write_text(expected_post + "cash,USD,1037.90\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="1"):
        main(post_command)
    assert "Duplicate balance key" in capsys.readouterr().err
    post_file.write_text(expected_post, encoding="utf-8")
    main(post_command)
    post_report = json.loads(capsys.readouterr().out)
    assert post_report["receipt_schema"] == "paper-preview-v3"
    assert post_report["balance_checks"]["post_fill"]["matched"] is True
    assert post_report["risk_passed_at_both_cutoffs"] is False
    post_digest: str = post_report.pop("preview_sha256")
    with pytest.raises(SystemExit, match="1"):
        main([*post_command[:-2], "--record-preview-sha256", post_digest])
    assert "digest mismatch" in capsys.readouterr().err
    assert set(directory.iterdir()) == before_post
    main([*post_command, "--record-preview-sha256", post_digest])
    assert json.loads(capsys.readouterr().out) == {
        **post_report,
        "preview_sha256": post_digest,
    }
    saved_post = directory / f"{post_digest}.json"
    assert sha256(saved_post.read_bytes()).hexdigest() == post_digest
    assert json.loads(saved_post.read_bytes()) == post_report
    assert store.paper_intent(book, order, as_of=now) == intent

    earliest = closes + timedelta(minutes=5)
    lookup = BarStore.first_interval_availability

    def import_between_market_reads(
        reader: BarStore,
        dataset: str,
        listing_id: ListingId,
        interval: BarInterval,
        *,
        as_of: datetime,
    ) -> datetime | None:
        observed = lookup(reader, dataset, listing_id, interval, as_of=as_of)
        assert observed == receipt
        assert market.write(dataset, [replace(first, available_at=earliest)]) == 1
        return observed

    before_retry = set(directory.iterdir())
    with monkeypatch.context() as race:
        race.setattr(BarStore, "first_interval_availability", import_between_market_reads)
        with pytest.raises(SystemExit, match="1"):
            main([*checked, "--record-preview-sha256", checked_digest])
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "First execution bar receipt changed" in captured.err
    assert set(directory.iterdir()) == before_retry
    assert sha256(saved_checked.read_bytes()).hexdigest() == checked_digest

    main(reviewed)
    replayed = json.loads(capsys.readouterr().out)
    assert replayed["as_of"] == earliest.isoformat()
    assert replayed["ledger_entry_ids"] == [str(deposit.entry.entry_id)]
    assert replayed["preview_sha256"] != digest
    assert store.entries(book, as_of=now) == [deposit, later_deposit, lookup_deposit]
    assert store.paper_history(book) == []

    with pytest.raises(SystemExit, match="1"):
        main([*preview, "--require-close-ledger"])
    assert "requires a dual-cutoff NYSE preview" in capsys.readouterr().err

    close_deposit = LedgerEntry(CashMovement(uuid4(), Money(Decimal(5), currency)), closes, closes)
    assert store.append(book, [close_deposit]) == 1
    guarded = [*reviewed, "--require-close-ledger"]
    main(guarded)
    report = json.loads(capsys.readouterr().out)
    assert report["receipt_schema"] == "paper-preview-v4"
    assert report["ledger_known_and_effective_at_close"] == closes.isoformat()
    assert report["ledger_entry_ids"] == [
        str(deposit.entry.entry_id),
        str(close_deposit.entry.entry_id),
    ]
    assert report["as_of"] == earliest.isoformat()
    guarded_digest: str = report.pop("preview_sha256")
    with pytest.raises(SystemExit, match="1"):
        main([*reviewed, "--record-preview-sha256", guarded_digest])
    assert "digest mismatch" in capsys.readouterr().err
    confirmed = [*guarded, "--record-preview-sha256", guarded_digest]
    main(confirmed)
    capsys.readouterr()
    saved_guarded = directory / f"{guarded_digest}.json"
    saved_guarded_bytes = saved_guarded.read_bytes()
    assert sha256(saved_guarded_bytes).hexdigest() == guarded_digest
    assert json.loads(saved_guarded_bytes) == report

    late_backdate = LedgerEntry(
        CashMovement(uuid4(), Money(Decimal(100), currency)), closes, earliest
    )
    assert store.append(book, [late_backdate]) == 1
    before_failed_retry = set(directory.iterdir())
    with pytest.raises(SystemExit, match="1"):
        main(confirmed)
    failed = capsys.readouterr()
    assert failed.out == ""
    assert "ledger contains entries or revisions after the modeled close" in failed.err
    assert str(late_backdate.entry.entry_id) not in failed.err
    assert set(directory.iterdir()) == before_failed_retry
    assert saved_guarded.read_bytes() == saved_guarded_bytes
    assert store.entries(book, as_of=earliest) == [deposit, close_deposit, late_backdate]
    assert store.paper_intent(book, order, as_of=now) == intent
    assert store.paper_history(book) == []

    main(exclusive)
    exclusive_report = json.loads(capsys.readouterr().out)
    final_digest: str = exclusive_report.pop("preview_sha256")
    main([*exclusive, "--record-preview-sha256", final_digest])
    final_path = directory / f"{final_digest}.json"
    assert sha256(final_path.read_bytes()).hexdigest() == final_digest
    assert json.loads(final_path.read_bytes()) == exclusive_report
    capsys.readouterr()
    assert store.submit_paper_intent(
        book,
        PaperIntent(uuid4(), listing.listing_id, Decimal(1), now + timedelta(days=1)),
    )
    main([*exclusive, "--record-preview-sha256", final_digest])
    assert json.loads(capsys.readouterr().out)["preview_sha256"] == final_digest
    assert store.paper_history(book) == []


@pytest.mark.parametrize("receipt_delay", [0, 15])
def test_paper_close_marks_exclude_late_holdings_versions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    receipt_delay: int,
) -> None:
    submitted = datetime(2025, 7, 3, 13, tzinfo=UTC)
    opens = submitted + timedelta(minutes=30)
    closes = submitted + timedelta(hours=4)
    receipt = closes + timedelta(minutes=receipt_delay)
    now = closes + timedelta(hours=1)
    current_time = submitted

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return current_time

    monkeypatch.setattr(portfolios, "datetime", Clock)
    monkeypatch.chdir(tmp_path)
    data = Path("data")
    currency = Currency("USD")
    target = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "EX", "XNYS", currency)
    holding = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "OTHER", "XNYS", currency)
    registry = Registry(data / "registry.sqlite")
    for listing in (target, holding):
        registry.register(ReferenceListing(listing, AssetClass.EQUITY))
    store = PortfolioStore(data / "simulated-portfolios.sqlite")
    book = store.create("Example").portfolio_id
    funded = submitted - timedelta(minutes=1)
    entries = [
        LedgerEntry(CashMovement(uuid4(), Money(Decimal(1_000), currency)), funded, funded),
        LedgerEntry(
            Fill(uuid4(), holding, Decimal(1), Money(Decimal(20), currency)),
            submitted,
            submitted,
        ),
    ]
    assert store.append(book, entries) == 2
    order = uuid4()
    assert store.submit_paper_intent(
        book, PaperIntent(order, target.listing_id, Decimal(1), now + timedelta(days=1))
    )
    current_time = now
    market = BarStore(data / "market.sqlite")
    prior_end = closes - timedelta(hours=25)
    execution = Bar(target.listing_id, opens, closes, receipt, 10, 10, 10, 10, 100)
    at_close = Bar(holding.listing_id, opens, closes, closes, 20, 20, 20, 20, 100)
    dataset = "synthetic-raw"
    inserted = market.write(
        dataset,
        [
            execution,
            replace(
                execution,
                start=prior_end - timedelta(hours=6),
                end=prior_end,
                available_at=prior_end,
            ),
            replace(
                at_close,
                start=prior_end - timedelta(hours=6),
                end=prior_end,
                available_at=prior_end,
            ),
        ],
    )
    assert inserted == 3
    review = [
        "preview-paper-intent",
        "Example",
        str(order),
        "--as-of",
        now.isoformat(),
        "--dataset",
        dataset,
        "--next-nyse-session",
        "--check-submission-risk",
        "--unadjusted",
        "--max-age-hours",
        "24",
        "--fee",
        "0",
        "--slippage-bps",
        "0",
        "--max-participation-bps",
        "100",
        "--max-position-bps",
        "10000",
        "--min-cash-bps",
        "0",
    ]
    with pytest.raises(SystemExit, match="1"):
        main([*review, "--use-close-marks"])
    assert "requires --require-close-ledger" in capsys.readouterr().err
    ledger_review = [*review, "--require-close-ledger"]
    guarded = [*ledger_review, "--use-close-marks"]
    if receipt_delay:
        late = replace(at_close, available_at=receipt, high=200, close=200)
        assert market.write(dataset, [late]) == 1
        main(ledger_review)
        assert Decimal(json.loads(capsys.readouterr().out)["before_equity"]) == Decimal(1180)
    with pytest.raises(SystemExit, match="1"):
        main(guarded)
    assert "Stale" in capsys.readouterr().err
    assert market.write(dataset, [at_close]) == 1
    main(guarded)
    report = json.loads(capsys.readouterr().out)
    assert report["receipt_schema"] == "paper-preview-v5"
    assert report["scenario_holdings_mark_cutoff"] == closes.isoformat()
    assert report["as_of"] == receipt.isoformat()
    marks = {mark["listing_id"]: mark for mark in report["marks"]}
    assert marks[str(holding.listing_id)]["available_at"] == str(closes)
    assert marks[str(target.listing_id)]["available_at"] == str(receipt)
    assert Decimal(report["before_equity"]) == Decimal(1000)
    digest: str = report.pop("preview_sha256")
    with pytest.raises(SystemExit, match="1"):
        main([*ledger_review, "--record-preview-sha256", digest])
    assert "digest mismatch" in capsys.readouterr().err
    confirmed = [*guarded, "--record-preview-sha256", digest]
    main(confirmed)
    assert json.loads(capsys.readouterr().out) == {**report, "preview_sha256": digest}
    saved = Path("artifacts") / "paper-previews" / f"{digest}.json"
    assert sha256(saved.read_bytes()).hexdigest() == digest
    assert market.write(dataset, [replace(at_close, available_at=now, low=2, close=2)]) == 1
    main(confirmed)
    assert json.loads(capsys.readouterr().out) == {**report, "preview_sha256": digest}
    assert sha256(saved.read_bytes()).hexdigest() == digest
    assert store.entries(book, as_of=now) == entries
    assert store.paper_history(book) == []
    intent = store.paper_intent(book, order, as_of=now)
    assert intent is not None and intent.status == "pending"


@pytest.mark.parametrize("exclusive", [False, True])
@pytest.mark.parametrize(
    ("knowledge", "flags"),
    [
        (None, ()),
        ("receipt", ()),
        ("close-ledger", ("--require-close-ledger",)),
        ("close-marks", ("--require-close-ledger", "--use-close-marks")),
    ],
)
def test_pinned_paper_scenario_rejects_hindsight_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    knowledge: str | None,
    flags: tuple[str, ...],
    exclusive: bool,
) -> None:
    submitted = datetime(2025, 7, 3, 13, tzinfo=UTC)
    now = submitted

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return now

    monkeypatch.setattr(portfolios, "datetime", Clock)
    monkeypatch.chdir(tmp_path)
    data = Path("data")
    path = data / "simulated-portfolios.sqlite"
    currency = Currency("USD")
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "EX", "XNYS", currency)
    Registry(data / "registry.sqlite").register(ReferenceListing(listing, AssetClass.EQUITY))
    store = PortfolioStore(path)
    book = store.create("Example").portfolio_id
    deposit = LedgerEntry(
        CashMovement(uuid4(), Money(Decimal(1_000), currency)), submitted, submitted
    )
    assert store.append(book, [deposit]) == 1
    order_id = str(uuid4())
    submit = [
        "submit-paper-intent",
        "Example",
        order_id,
        str(listing.listing_id),
        "1",
        "--expires-at",
        (submitted + timedelta(days=1)).isoformat(),
        "--confirmed",
    ]
    inputs = [
        "--dataset",
        "synthetic-raw",
        "--unadjusted",
        "--fee",
        "1.25",
        "--max-age-hours",
        "24",
        "--slippage-bps",
        "10",
        "--max-participation-bps",
        "100",
        "--max-position-bps",
        "10000",
        "--min-cash-bps",
        "0",
    ]
    with pytest.raises(SystemExit, match="1"):
        main([*submit, "--pin-scenario", "--dataset", "synthetic-raw"])
    assert "Provide all scenario inputs" in capsys.readouterr().err
    assert store.paper_intents(book, as_of=now) == []

    policy_args = [] if knowledge is None else ["--scenario-knowledge", knowledge]
    if knowledge is not None:
        with pytest.raises(SystemExit, match="1"):
            main([*submit, *policy_args])
        assert "Scenario inputs on submission require" in capsys.readouterr().err
    exclusive_args = ["--require-exclusive-intent"] if exclusive else []
    if exclusive:
        with pytest.raises(SystemExit, match="1"):
            main([*submit, *exclusive_args])
        assert "Scenario inputs on submission require" in capsys.readouterr().err
    policy_args.extend(exclusive_args)
    main([*submit, "--pin-scenario", *inputs, *policy_args])
    assert capsys.readouterr().out == "Submitted paper intent\n"
    main([*submit, "--pin-scenario", *inputs, *policy_args])
    assert capsys.readouterr().out == "Paper intent already submitted\n"
    with pytest.raises(SystemExit, match="1"):
        main(submit)
    assert "Conflicting paper intent ID" in capsys.readouterr().err
    changed_exclusivity = [arg for arg in policy_args if arg != "--require-exclusive-intent"]
    if not exclusive:
        changed_exclusivity.append("--require-exclusive-intent")
    with pytest.raises(SystemExit, match="1"):
        main([*submit, "--pin-scenario", *inputs, *changed_exclusivity])
    assert "Conflicting paper intent ID" in capsys.readouterr().err
    if knowledge is not None:
        with pytest.raises(SystemExit, match="1"):
            main([*submit, "--pin-scenario", *inputs, *exclusive_args])
        assert "Conflicting paper intent ID" in capsys.readouterr().err
        different = "receipt" if knowledge != "receipt" else "close-ledger"
        with pytest.raises(SystemExit, match="1"):
            changed_policy = ["--scenario-knowledge", different]
            main([*submit, "--pin-scenario", *inputs, *exclusive_args, *changed_policy])
        assert "Conflicting paper intent ID" in capsys.readouterr().err

    main(["paper-intents", "Example", "--as-of", submitted.isoformat()])
    [intent] = json.loads(capsys.readouterr().out)["intents"]
    assert intent["submitted_at"] == submitted.isoformat()
    assert intent["pinned_scenario"] == {
        "dataset": "synthetic-raw",
        "fee": "1.25",
        "max_age_hours": 24,
        "slippage_bps": 10,
        "max_participation_bps": 100,
        "limits": {"max_position_bps": 10_000, "min_cash_bps": 0},
        **({"knowledge": knowledge} if knowledge is not None else {}),
        **({"require_exclusive_intent": True} if exclusive else {}),
    }

    opens = submitted + timedelta(minutes=30)
    closes = opens + timedelta(hours=3, minutes=30)
    now = closes + timedelta(minutes=15)
    prior_open = opens - timedelta(days=1)
    prior_close = prior_open + timedelta(hours=6, minutes=30)
    bar = Bar(listing.listing_id, opens, closes, now, 10, 10, 10, 10, 100)
    prior = replace(bar, start=prior_open, end=prior_close, available_at=prior_close)
    market = BarStore(data / "market.sqlite")
    assert market.write("synthetic-raw", [prior, bar]) == 2
    assert market.write("alternative", [prior, bar]) == 2

    preview = ["preview-paper-intent", "Example", order_id, "--as-of", now.isoformat()]
    with pytest.raises(SystemExit, match="1"):
        main([*preview, *inputs, "--next-nyse-session"])
    assert "Pinned scenarios require" in capsys.readouterr().err
    base_selection = ["--next-nyse-session", "--check-submission-risk"]
    if knowledge is not None:
        alternative = () if flags else ("--require-close-ledger",)
        with pytest.raises(SystemExit, match="1"):
            main([*preview, *base_selection, *alternative, *inputs])
        assert "inputs differ from the submitted scenario" in capsys.readouterr().err
    selection = [*base_selection, *flags]
    for flag, value in (("--dataset", "alternative"), ("--fee", "0"), ("--min-cash-bps", "1")):
        changed = inputs.copy()
        changed[changed.index(flag) + 1] = value
        with pytest.raises(SystemExit, match="1"):
            main([*preview, *selection, *changed])
        assert "inputs differ from the submitted scenario" in capsys.readouterr().err
    assert not Path("artifacts").exists()

    main([*preview, *selection, *inputs])
    report = json.loads(capsys.readouterr().out)
    assert report["scenario_inputs_fixed_at"] == submitted.isoformat()
    if exclusive:
        assert report["receipt_schema"] == "paper-preview-v8"
        assert report["exclusive_intent_required_at_submission"] is True
        assert report["exclusive_intent_window"] == {
            "from": submitted.isoformat(),
            "through": now.isoformat(),
        }
    else:
        assert report["receipt_schema"] == (
            "paper-preview-v1" if knowledge is None else "paper-preview-v6"
        )
    assert report.get("scenario_knowledge_policy") == knowledge
    assert report["risk_passed_at_both_cutoffs"] is True
    assert Decimal(report["price"]) == Decimal("10.01")
    digest: str = report.pop("preview_sha256")
    equivalent = inputs.copy()
    equivalent[equivalent.index("--fee") + 1] = "1.250"
    main([*preview, *selection, *equivalent, "--record-preview-sha256", digest])
    receipt = Path("artifacts/paper-previews") / f"{digest}.json"
    assert json.loads(receipt.read_bytes()) == report
    assert store.entries(book, as_of=now) == [deposit]
    assert store.paper_history(book) == []
    [stored] = store.paper_intents(book, as_of=now)
    assert stored.status == "pending"
    if exclusive:
        with pytest.raises(ValueError, match="require submission risk checks"):
            store.paper_preview_inputs(book, UUID(order_id), as_of=now, check_submission=False)
        competing = PaperIntent(uuid4(), listing.listing_id, Decimal(1), now + timedelta(hours=1))
        assert store.submit_paper_intent(book, competing)
        with pytest.raises(ValueError, match="Another paper intent was pending"):
            store.paper_preview_inputs(book, UUID(order_id), as_of=now, check_submission=True)
        with pytest.raises(SystemExit, match="1"):
            main([*preview, *selection, *inputs, "--record-preview-sha256", digest])
        assert "Another paper intent was pending" in capsys.readouterr().err
        assert sha256(receipt.read_bytes()).hexdigest() == digest
        assert store.entries(book, as_of=now) == [deposit]


def test_verify_paper_preview_rejects_changed_bytes_and_nonregular_paths(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    expected = sha256(b'{"receipt_schema":"paper-preview-v1"}\n').hexdigest()
    changed = tmp_path / "changed.json"
    changed.write_bytes(b"untrusted receipt contents\n")
    symlink = tmp_path / "linked.json"
    symlink.symlink_to(changed)
    fifo = tmp_path / "receipt.fifo"
    os.mkfifo(fifo)

    for path, digest, message in (
        (changed, expected, "digest mismatch"),
        (changed, "../invalid", "Expected a lowercase SHA-256 digest"),
        (symlink, expected, "Cannot read paper preview receipt"),
        (fifo, expected, "must be a regular file"),
        (tmp_path / "missing.json", expected, "Cannot read paper preview receipt"),
    ):
        with pytest.raises(SystemExit, match="1"):
            main(["verify-paper-preview", str(path), "--sha256", digest])
        captured = capsys.readouterr()
        assert captured.out == ""
        assert message in captured.err
        assert "untrusted receipt contents" not in captured.err


@pytest.mark.parametrize("split_after_submission", [False, True])
def test_paper_preview_rejects_incompatible_share_units(split_after_submission: bool) -> None:
    submitted = datetime(2026, 1, 1, tzinfo=UTC)
    cutoff = submitted + timedelta(hours=4)
    currency = Currency("USD")
    target = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "EX", "XNYS", currency)
    holding = (
        target
        if split_after_submission
        else Listing(ListingId(uuid4()), InstrumentId(uuid4()), "HOLD", "XNYS", currency)
    )
    intent = PaperIntent(uuid4(), target.listing_id, Decimal(1), cutoff + timedelta(hours=1))
    record = PaperIntentRecord(intent, submitted, None, "pending")
    start = submitted + timedelta(hours=1)
    split_at = start + timedelta(hours=1)
    bars = {
        listing.listing_id: Bar(listing.listing_id, start, cutoff, cutoff, 10, 10, 10, 10, 100)
        for listing in (target, holding)
    }
    with pytest.raises(
        ValueError,
        match="Split since submission" if split_after_submission else "after the latest split",
    ):
        preview_paper_intent(
            record,
            target,
            [
                Fill(uuid4(), holding, Decimal(1), Money(Decimal(10), currency)),
                StockSplit(uuid4(), holding, split_at, 2, 1, "Synthetic statement"),
            ],
            bars,
            as_of=cutoff,
            max_age=timedelta(hours=1),
            fee=Money(Decimal(0), currency),
            slippage_bps=0,
            max_participation_bps=100,
            limits=RiskLimits(10_000, 0),
        )
