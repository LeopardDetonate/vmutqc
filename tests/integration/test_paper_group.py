# free signals: https://194-242-56-10.sslip.io/m/gh
import json
import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from quant_platform import portfolio_cli, predictions
from quant_platform.backups import backup_local
from quant_platform.data import portfolios
from quant_platform.data.bars import BarStore
from quant_platform.data.portfolios import LedgerEntry, PaperIntent, PaperScenario, PortfolioStore
from quant_platform.data.registry import ReferenceListing, Registry
from quant_platform.domain.instruments import AssetClass, InstrumentId, Listing, ListingId
from quant_platform.domain.market_data import Bar
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashMovement, Fill
from quant_platform.information import Information, InformationStore
from quant_platform.portfolio_cli import main
from quant_platform.predictions import ForecastStore
from quant_platform.rehearsal import rehearse
from quant_platform.risk import RiskLimits


def test_group_costs_count_buys_and_sales_without_netting() -> None:
    cutoff = datetime(2026, 1, 6, 21, tzinfo=UTC)
    max_age = timedelta(days=1)
    currency = Currency("USD")
    sold = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "SELL", "XNYS", currency)
    bought = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "BUY", "XNYS", currency)
    bar = Bar(sold.listing_id, cutoff - timedelta(hours=6), cutoff, cutoff, 10, 10, 10, 10, 50)
    result = rehearse(
        (
            CashMovement(uuid4(), Money(Decimal(100), currency)),
            Fill(uuid4(), sold, Decimal(2), Money(Decimal(10), currency)),
        ),
        [(sold, Decimal("-1.5")), (bought, Decimal("0.5"))],
        {sold.listing_id: bar, bought.listing_id: replace(bar, listing_id=bought.listing_id)},
        fee=Money(Decimal("0.25"), currency),
        slippage_bps=100,
        as_of=cutoff,
        max_age=max_age,
        limits=RiskLimits(10_000, 0),
    )
    order_ids = [uuid4(), uuid4()]
    costs = portfolio_cli._paper_group_costs(result, order_ids, cutoff, max_age)
    assert Decimal(str(costs["gross_modeled_principal"])) == Decimal("19.90")
    assert Decimal(str(costs["slippage_cost"])) == Decimal("0.20")
    assert Decimal(str(costs["fees"])) == Decimal("0.50")
    assert Decimal(str(costs["total_modeled_cost"])) == Decimal("0.70")
    assert (result.before.equity - result.after.equity).amount == Decimal("0.70")


def test_pinned_coverage_freezes_window_and_cutoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime(2026, 1, 1, 18, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return now

    monkeypatch.setattr(portfolios, "datetime", Clock)
    monkeypatch.chdir(tmp_path)
    store = PortfolioStore(Path("data/simulated-portfolios.sqlite"))
    book = store.create("Example").portfolio_id
    store.create("Other")
    window_id = str(uuid4())
    pin = ["pin-paper-coverage", "Example", window_id]
    dates = ["--start", "2026-01-02", "--end", "2026-01-05"]
    cutoff = "2026-01-05T13:10:00-08:00"
    report = ["paper-group-coverage", "Example", "--window", window_id]

    def refused(args: list[str], message: str, code: int = 1) -> None:
        with pytest.raises(SystemExit, match=str(code)):
            main(args)
        captured = capsys.readouterr()
        assert message in captured.err
        assert not captured.out

    refused(report, "Unknown paper coverage window")
    refused([*pin, *dates, "--as-of", cutoff], "--confirmed", 2)
    refused(
        [*pin, *dates, "--as-of", "2026-01-05T21:10:00", "--confirmed"],
        "must be timezone-aware",
    )
    refused(
        [*pin, *dates, "--as-of", "2026-01-05T20:00:00Z", "--confirmed"],
        "must have closed by the cutoff",
    )
    command = [*pin, *dates, "--as-of", cutoff, "--confirmed"]
    main(command)
    declaration = json.loads(capsys.readouterr().out)
    assert declaration["recorded_at"] == now.isoformat()
    assert declaration["as_of"] == "2026-01-05T21:10:00+00:00"
    refused(report, "cutoff cannot be in the future")
    refused([*report, "--as-of", cutoff], "supplies its own dates and cutoff")
    refused([report[0], "Other", *report[2:]], "Unknown paper coverage window")

    now = datetime(2026, 1, 5, 21, 10, tzinfo=UTC)
    main([*pin, *dates, "--as-of", now.isoformat(), "--confirmed"])
    assert json.loads(capsys.readouterr().out) == declaration
    refused(
        [*pin, *dates, "--as-of", "2026-01-05T21:11:00Z", "--confirmed"],
        "Conflicting paper coverage window ID",
    )
    refused([*pin[:2], str(uuid4()), *command[3:]], "before its UTC start date")
    main(report)
    coverage = json.loads(capsys.readouterr().out)
    assert coverage["portfolio_id"] == str(book)
    assert coverage["coverage_window"] == {
        key: value for key, value in declaration.items() if key != "portfolio_id"
    }
    assert coverage["scheduled_sessions"] == coverage["counts"]["no_plan"] == 2
    assert [row["session"] for row in coverage["sessions"]] == ["2026-01-02", "2026-01-05"]
    assert coverage["receipt_schema"] == "paper-group-coverage-preview-v1"
    publish = ["--record-preview-sha256", coverage["preview_sha256"]]
    refused(
        ["paper-group-coverage", "Example", *dates, "--as-of", cutoff, *publish],
        "Recording coverage requires a pinned --window",
    )
    refused(
        [*report, "--record-preview-sha256", "0" * 64],
        "Paper preview digest mismatch",
    )
    assert not Path("artifacts").exists()
    assert store.entries(book, as_of=now) == []

    joint_args = [*report, "--joint-checks"]
    main(joint_args)
    joint = json.loads(capsys.readouterr().out)
    assert joint["receipt_schema"] == "paper-group-coverage-joint-preview-v1"
    assert joint["joint_check_counts"] == {
        "unreviewed": 2,
        "failed": 0,
        "incomplete": 0,
        "passed": 0,
    }
    assert [row["joint_check_status"] for row in joint["sessions"]] == ["unreviewed"] * 2
    refused([*joint_args, *publish], "Paper preview digest mismatch")
    joint_digest: str = joint["preview_sha256"]
    main([*joint_args, "--record-preview-sha256", joint_digest])
    assert json.loads(capsys.readouterr().out) == joint
    joint_path = Path("artifacts/paper-previews") / f"{joint_digest}.json"
    assert sha256(joint_path.read_bytes()).hexdigest() == joint_digest

    main([*report, *publish])
    assert json.loads(capsys.readouterr().out) == coverage
    receipt = Path("artifacts/paper-previews") / f"{publish[1]}.json"
    content = receipt.read_bytes()
    assert sha256(content).hexdigest() == publish[1]
    assert json.loads(content) == {
        key: value for key, value in coverage.items() if key != "preview_sha256"
    }
    inode = receipt.stat().st_ino
    main([*report, *publish])
    assert json.loads(capsys.readouterr().out) == coverage
    assert receipt.stat().st_ino == inode
    assert receipt.read_bytes() == content
    receipt.write_bytes(b"corrupted")
    refused([*report, *publish], "Existing paper preview receipt differs")
    assert receipt.read_bytes() == b"corrupted"
    assert store.entries(book, as_of=now) == []

    # A calendar change must never silently alter a declared denominator.
    changed = ((date(2026, 1, 2), datetime(2026, 1, 2, 21, tzinfo=UTC)),)
    monkeypatch.setattr(portfolios, "session_closes", lambda *_: changed)
    refused(report, "Current NYSE schedule differs")


def test_joint_checks_require_every_check_and_preserve_known_failures() -> None:
    outcome: portfolio_cli._PaperGroupCoverageOutcome = {
        "status": "reviewed",
        "risk_passed": True,
        "ordered_risk_passed": True,
        "historical_participation_passed": True,
        "opening_cash_funding_passed": None,
    }
    assert portfolio_cli._paper_group_joint_status(outcome) == "incomplete"
    outcome["historical_participation_passed"] = False
    assert portfolio_cli._paper_group_joint_status(outcome) == "failed"
    outcome["historical_participation_passed"] = True
    outcome["opening_cash_funding_passed"] = True
    assert portfolio_cli._paper_group_joint_status(outcome) == "passed"
    outcome["status"] = "review_blocked"
    assert portfolio_cli._paper_group_joint_status(outcome) == "unreviewed"


def test_group_review_at_one_cutoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cutoff = datetime(2026, 1, 6, 22, tzinfo=UTC)
    now = cutoff

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return now

    monkeypatch.setattr(portfolios, "datetime", Clock)
    monkeypatch.chdir(tmp_path)
    data = Path("data")
    store = PortfolioStore(data / "simulated-portfolios.sqlite")
    book = store.create("Example").portfolio_id
    deposit = LedgerEntry(
        CashMovement(uuid4(), Money(Decimal(1000), Currency("USD"))), cutoff, cutoff
    )
    assert store.append(book, [deposit]) == 1
    registry = Registry(data / "registry.sqlite")
    market = BarStore(data / "market.sqlite")
    currency = Currency("USD")
    scenario = PaperScenario("synthetic-raw", Decimal(1), 48, 100, 1000, RiskLimits(10_000, 0))
    orders: list[PaperIntent] = []
    revisions: list[Bar] = []
    for symbol, volume in (("AAA", 600), ("BBB", 599)):
        listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), symbol, "XNYS", currency)
        registry.register(ReferenceListing(listing, AssetClass.EQUITY))
        intent = PaperIntent(
            uuid4(), listing.listing_id, Decimal(60), cutoff + timedelta(hours=3), scenario
        )
        assert store.submit_paper_intent(book, intent)
        orders.append(intent)
        start = cutoff - timedelta(hours=7)
        bar = Bar(listing.listing_id, start, cutoff, cutoff, 10, 10, 10, 10, volume)
        late = replace(bar, available_at=cutoff + timedelta(minutes=1), volume=1000)
        revisions.extend((bar, late))

    args = ["review-paper-group", "Example", str(orders[0].order_id), str(orders[1].order_id)]
    cutoff_args = ["--as-of", cutoff.isoformat()]
    assert market.write(scenario.dataset, revisions[:2]) == 2
    assert market.write("other-source", revisions[2:]) == 2
    with pytest.raises(SystemExit, match="1"):
        main([*args, *cutoff_args])
    assert "Missing or mismatched mark" in capsys.readouterr().err
    assert market.write(scenario.dataset, revisions[2:]) == 2
    main([*args, *cutoff_args])
    raw_report = capsys.readouterr().out
    report = json.loads(raw_report)
    assert report["method"] == "paper-group-mark-rehearsal-v1"
    assert report["risk_passed"] is False
    assert report["before_breaches"] == []
    # Each proposal costs 607 in isolation, and the portfolio would spend 1214.
    assert Decimal(report["after_cash"]) == Decimal(-214)
    assert "negative cash" in report["after_breaches"]
    assert report["before_position_values"] == {}
    assert {key: Decimal(value) for key, value in report["after_position_values"].items()} == {
        str(order.listing_id): Decimal(600) for order in orders
    }
    assert report["ledger_entry_ids"] == [str(deposit.entry.entry_id)]
    assert report["historical_participation_passed"] is False
    by_order = {row["order_id"]: row for row in report["intents"]}
    assert by_order[str(orders[0].order_id)]["historical_participation_passed"] is True
    assert by_order[str(orders[1].order_id)]["historical_participation_passed"] is False
    assert all(Decimal(row["modeled_price"]) == Decimal("10.10") for row in by_order.values())
    assert not Path("artifacts").exists()

    late_cash = LedgerEntry(
        CashMovement(uuid4(), Money(Decimal(1000), Currency("USD"))),
        cutoff,
        cutoff + timedelta(minutes=1),
    )
    now = late_cash.available_at
    assert store.append(book, [late_cash]) == 1
    main([*args[:2], *reversed(args[2:]), *cutoff_args])
    assert capsys.readouterr().out == raw_report
    main([*args, "--as-of", now.isoformat()])
    current = json.loads(capsys.readouterr().out)
    assert current["risk_passed"] is True
    assert current["historical_participation_passed"] is True
    assert Decimal(current["after_cash"]) == Decimal(786)

    funding_args = [*args, "--in-order", "--opening-cash-budget", "1214"]
    with pytest.raises(SystemExit, match="1"):
        main([*funding_args, *cutoff_args])
    captured = capsys.readouterr()
    assert "exceeds trade-date cash" in captured.err
    assert captured.out == ""
    main([*funding_args, "--as-of", now.isoformat()])
    funding = json.loads(capsys.readouterr().out)["opening_cash_funding"]
    assert funding["passed"] is True
    assert Decimal(funding["steps"][-1]["remaining_budget"]) == 0

    assert store.cancel_paper_intent(book, orders[0].order_id)
    with pytest.raises(SystemExit, match="1"):
        main([*args, "--as-of", now.isoformat()])
    assert "requires pending intents" in capsys.readouterr().err
    main([*args, *cutoff_args])
    assert capsys.readouterr().out == raw_report
    assert store.entries(book, as_of=now) == [deposit, late_cash]
    assert store.paper_history(book) == []


def test_group_review_refuses_invalid_input_before_market_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    store = PortfolioStore(Path("data/simulated-portfolios.sqlite"))
    book = store.create("Example").portfolio_id
    other = store.create("Other").portfolio_id
    expiry = datetime.now(UTC) + timedelta(hours=3)
    scenario = PaperScenario("synthetic-raw", Decimal(1), 48, 100, 1000, RiskLimits(10_000, 0))
    first = PaperIntent(uuid4(), ListingId(uuid4()), Decimal(1), expiry, scenario)
    same_listing = replace(first, order_id=uuid4())
    different = replace(first, order_id=uuid4(), scenario=replace(scenario, fee=Decimal(2)))
    exclusive = replace(
        first, order_id=uuid4(), scenario=replace(scenario, require_exclusive_intent=True)
    )
    exclusive_peer = replace(exclusive, order_id=uuid4(), listing_id=ListingId(uuid4()))
    outside = replace(first, order_id=uuid4())
    for intent in (first, same_listing, different, exclusive, exclusive_peer):
        assert store.submit_paper_intent(book, intent)
    assert store.submit_paper_intent(other, outside)

    def refused(ids: list[PaperIntent], reason: str) -> None:
        args = ["review-paper-group", "Example", *[str(intent.order_id) for intent in ids]]
        with pytest.raises(SystemExit, match="1"):
            main([*args, "--as-of", datetime.now(UTC).isoformat()])
        captured = capsys.readouterr()
        assert reason in captured.err
        assert captured.out == ""

    refused([first, first], "2 to 20 distinct")
    refused([first] * 21, "2 to 20 distinct")
    refused([first, outside], "requires pending intents")
    refused([first, different], "identical pinned scenarios")
    refused([first, same_listing], "distinct target listings")
    refused([exclusive, exclusive_peer], "cannot combine exclusive")
    assert not Path("data/market.sqlite").exists()


def test_group_ordered_review_detects_intermediate_risk_breach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cutoff = datetime(2026, 1, 6, 22, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return cutoff

    monkeypatch.setattr(portfolios, "datetime", Clock)
    monkeypatch.chdir(tmp_path)
    data = Path("data")
    store = PortfolioStore(data / "simulated-portfolios.sqlite")
    book = store.create("Example").portfolio_id
    registry = Registry(data / "registry.sqlite")
    market = BarStore(data / "market.sqlite")
    currency = Currency("USD")
    price = Money(Decimal(10), currency)
    scenario = PaperScenario("synthetic-raw", Decimal(1), 48, 100, 1000, RiskLimits(6000, 1000))
    orders: list[PaperIntent] = []
    for symbol, quantity in (("SELL", Decimal(-60)), ("BUY", Decimal(60))):
        listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), symbol, "XNYS", currency)
        registry.register(ReferenceListing(listing, AssetClass.EQUITY))
        if quantity < 0:
            deposit = CashMovement(uuid4(), Money(Decimal(1100), currency))
            holding = Fill(uuid4(), listing, -quantity, price)
            entries = [
                LedgerEntry(deposit, cutoff - timedelta(days=2), cutoff),
                LedgerEntry(holding, cutoff - timedelta(days=1), cutoff),
            ]
            assert store.append(book, entries) == 2
        intent = PaperIntent(
            uuid4(), listing.listing_id, quantity, cutoff + timedelta(hours=3), scenario
        )
        assert store.submit_paper_intent(book, intent)
        orders.append(intent)
        bar = Bar(
            listing.listing_id, cutoff - timedelta(hours=7), cutoff, cutoff, 10, 10, 10, 10, 600
        )
        assert market.write(scenario.dataset, [bar]) == 1

    sell, buy = (str(order.order_id) for order in orders)
    args = ["review-paper-group", "Example"]
    cutoff_args = ["--as-of", cutoff.isoformat()]
    main([*args, buy, sell, *cutoff_args])
    combined = json.loads(capsys.readouterr().out)
    assert combined["risk_passed"] is True
    assert "ordered_risk" not in combined

    main([*args, buy, sell, *cutoff_args, "--in-order"])
    unsafe = json.loads(capsys.readouterr().out)
    assert unsafe["method"] == "paper-group-ordered-rehearsal-v1"
    assert unsafe["risk_passed"] is True
    assert unsafe["historical_participation_passed"] is True
    assert unsafe["ordered_risk_passed"] is False
    first, last = unsafe["ordered_risk"]
    assert first["order_id"] == buy
    assert Decimal(first["cash"]) == Decimal(-107)
    assert first["breaches"] == ["negative cash", "minimum cash reserve"]
    assert last["order_id"] == sell
    assert last["breaches"] == []

    main([*args, sell, buy, *cutoff_args, "--in-order"])
    safe = json.loads(capsys.readouterr().out)
    assert safe["ordered_risk_passed"] is True
    first, last = safe["ordered_risk"]
    assert first["order_id"] == sell
    assert Decimal(first["cash"]) == Decimal(1093)
    assert last["order_id"] == buy
    assert Decimal(last["cash"]) == Decimal(combined["after_cash"]) == Decimal(486)
    assert last["equity"] == combined["after_equity"]
    assert "opening_cash_funding" not in safe

    main([*args, sell, buy, *cutoff_args, "--in-order", "--opening-cash-budget", "500"])
    funded = json.loads(capsys.readouterr().out)
    assert funded["ordered_risk_passed"] is True
    funding = funded["opening_cash_funding"]
    assert funding["method"] == "opening-cash-no-sale-credit-v1"
    assert funding["passed"] is False
    first, last = funding["steps"]
    assert first["order_id"] == sell
    assert Decimal(first["modeled_debit"]) == 1
    assert Decimal(first["remaining_budget"]) == 499
    assert last["order_id"] == buy
    assert Decimal(last["modeled_debit"]) == 607
    assert Decimal(last["remaining_budget"]) == -108

    for invalid_budget in ("NaN", "sNaN", "Infinity", "-1"):
        with pytest.raises(SystemExit, match="1"):
            main(
                [
                    *args,
                    sell,
                    buy,
                    *cutoff_args,
                    "--in-order",
                    f"--opening-cash-budget={invalid_budget}",
                ]
            )
        captured = capsys.readouterr()
        assert "finite nonnegative amount" in captured.err
        assert captured.out == ""
    with pytest.raises(SystemExit, match="1"):
        main([*args, sell, buy, *cutoff_args, "--opening-cash-budget", "500"])
    captured = capsys.readouterr()
    assert "requires --in-order" in captured.err
    assert captured.out == ""
    assert len(store.entries(book, as_of=cutoff)) == 2
    assert store.paper_history(book) == []
    assert all(record.status == "pending" for record in store.paper_intents(book, as_of=cutoff))
    assert not Path("artifacts").exists()


@pytest.mark.parametrize(
    ("link_forecast", "fixed_cutoff", "cash_shortfall"),
    [
        (False, False, False),
        (True, False, False),
        (False, True, False),
        (True, True, False),
        (False, True, True),
    ],
)
def test_group_shared_session_uses_first_receipts_and_close_known_holdings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    link_forecast: bool,
    fixed_cutoff: bool,
    cash_shortfall: bool,
) -> None:
    submitted = datetime(2026, 1, 5, 22, tzinfo=UTC)
    opened = datetime(2026, 1, 6, 14, 30, tzinfo=UTC)
    close = datetime(2026, 1, 6, 21, tzinfo=UTC)
    latest_first = close + timedelta(minutes=5)
    lookup = close + timedelta(minutes=10)
    lookup_at = (latest_first if fixed_cutoff else lookup - timedelta(seconds=1)).isoformat()
    now = submitted

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return now

    monkeypatch.setattr(portfolios, "datetime", Clock)
    monkeypatch.setattr(portfolio_cli, "datetime", Clock)
    monkeypatch.setattr(predictions, "datetime", Clock)
    monkeypatch.chdir(tmp_path)
    data = Path("data")
    store = PortfolioStore(data / "simulated-portfolios.sqlite")
    book = store.create("Example").portfolio_id
    registry = Registry(data / "registry.sqlite")
    market = BarStore(data / "market.sqlite")
    currency = Currency("USD")
    scenario = PaperScenario(
        "synthetic-raw", Decimal(1), 48, 100, 1000, RiskLimits(10_000, 0), "close-marks"
    )
    window_id = str(uuid4())
    main(
        [
            "pin-paper-coverage",
            "Example",
            window_id,
            "--start",
            "2026-01-06",
            "--end",
            "2026-01-06",
            "--as-of",
            lookup.isoformat(),
            "--confirmed",
        ]
    )
    capsys.readouterr()

    def register(symbol: str) -> Listing:
        listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), symbol, "XNYS", currency)
        registry.register(ReferenceListing(listing, AssetClass.EQUITY))
        return listing

    holding = register("HELD")
    deposit = LedgerEntry(
        CashMovement(uuid4(), Money(Decimal(1000), currency)),
        submitted - timedelta(days=1),
        submitted,
    )
    held_fill = LedgerEntry(
        Fill(uuid4(), holding, Decimal(1), Money(Decimal(10), currency)),
        submitted,
        submitted,
    )
    assert store.append(book, [deposit, held_fill]) == 2
    target = register("AAA")
    first = PaperIntent(uuid4(), target.listing_id, Decimal(5), lookup, scenario)
    second = PaperIntent(uuid4(), register("BBB").listing_id, Decimal(5), lookup, scenario)
    assert store.submit_paper_intent(book, first)
    forecast_args: list[str] = []
    forecast_report: dict[str, object] = {}
    if link_forecast:
        now = submitted - timedelta(hours=2)
        event, evidence = uuid4(), uuid4()
        information = data / "information.sqlite"
        forecasts = ForecastStore(information)
        forecasts.create(event, target.instrument_id, "earnings", "Synthetic test", lookup)
        InformationStore(information).append(
            (
                Information(
                    evidence,
                    "fixture",
                    "Synthetic test",
                    "https://example.org/test",
                    "",
                    None,
                    now,
                    (target.listing_id,),
                    "routine",
                ),
            )
        )
        forecasts.claim(
            uuid4(), event, "fixture", 0.75, evidence, target.instrument_id, (target.listing_id,)
        )
        now = submitted
        assert forecasts.capture_daily() == 1
        day = now.date()
        snapshot = forecasts.snapshot_evidence(event, day, target.instrument_id, as_of=now)
        with pytest.raises(ValueError, match="No eligible frozen forecast"):
            forecasts.snapshot_evidence(
                event, day, target.instrument_id, as_of=now - timedelta(microseconds=1)
            )
        with pytest.raises(ValueError, match="No eligible frozen forecast"):
            forecasts.snapshot_evidence(
                event, day + timedelta(days=1), target.instrument_id, as_of=now
            )
        with closing(sqlite3.connect(information)) as conn, conn:
            payload = conn.execute("SELECT payload FROM forecast_snapshots").fetchone()[0]
            conn.execute(
                "UPDATE forecast_snapshots SET payload=?",
                ('{"weighted_probability": 0.75, "weighted_probability": 0.1}',),
            )
            conn.commit()
            with pytest.raises(ValueError, match="Duplicate frozen forecast JSON key"):
                forecasts.snapshot_evidence(event, day, target.instrument_id, as_of=now)
            conn.execute("UPDATE forecast_snapshots SET payload=?", (payload,))
        forecast_args = ["--forecast", str(first.order_id), str(event), day.isoformat()]
        forecast_report = {
            "forecast_snapshots": [
                {
                    "order_id": str(first.order_id),
                    "instrument_id": str(target.instrument_id),
                    "event_id": str(event),
                    "snapshot_day": day.isoformat(),
                    "captured_at": submitted.isoformat(),
                    "payload_sha256": snapshot.payload_sha256,
                    "weighted_probability": 0.75,
                    "equal_probability": 0.75,
                }
            ]
        }
    now = opened - timedelta(minutes=1)
    assert store.submit_paper_intent(book, second)
    short = replace(second, order_id=uuid4(), expires_at=latest_first)
    assert store.submit_paper_intent(book, short)
    plan_id = str(uuid4())
    pin = ["pin-paper-group", "Example", plan_id, str(second.order_id), str(first.order_id)]
    pin_options = ["--opening-cash-budget", "102", "--confirmed", *forecast_args]
    if fixed_cutoff:
        with pytest.raises(SystemExit, match="1"):
            main([*pin, *pin_options, "--receipt-cutoff", "2026-01-06T21:09:59"])
        assert "must be timezone-aware" in capsys.readouterr().err
        for invalid_cutoff in (opened.isoformat(), lookup.isoformat()):
            with pytest.raises(SystemExit, match="1"):
                main([*pin, *pin_options, "--receipt-cutoff", invalid_cutoff])
            assert "at or after close and before every expiry" in capsys.readouterr().err
        pin_options.extend(["--receipt-cutoff", lookup_at])
    review = ["review-pinned-paper-group", "Example", plan_id, "--as-of"]
    with pytest.raises(SystemExit, match="2"):
        main([*pin, "--opening-cash-budget", "102"])
    capsys.readouterr()
    with pytest.raises(SystemExit, match="1"):
        main([*pin[:3], str(first.order_id), str(first.order_id), *pin_options])
    assert "2 to 20 distinct" in capsys.readouterr().err
    with pytest.raises(SystemExit, match="1"):
        main([*pin, "--opening-cash-budget=NaN", "--confirmed"])
    assert "finite and nonnegative" in capsys.readouterr().err
    expires_at_close = replace(second, order_id=uuid4(), expires_at=close)
    assert store.submit_paper_intent(book, expires_at_close)
    with pytest.raises(SystemExit, match="1"):
        main([*pin[:3], str(expires_at_close.order_id), *pin[4:], *pin_options])
    assert "expiring after the close" in capsys.readouterr().err
    if forecast_args:
        with pytest.raises(SystemExit, match="1"):
            main([*pin, *pin_options[:3], "--forecast", str(second.order_id), *forecast_args[2:]])
        assert "No eligible frozen forecast" in capsys.readouterr().err
        with pytest.raises(SystemExit, match="1"):
            main([*pin, *pin_options, *forecast_args])
        assert "distinct forecast links" in capsys.readouterr().err
    main([*pin, *pin_options])
    declaration = capsys.readouterr().out
    assert json.loads(declaration) == {
        "portfolio_id": str(book),
        "plan_id": plan_id,
        "recorded_at": now.isoformat(),
        "session_open": opened.isoformat(),
        "session_close": close.isoformat(),
        "order_ids": [str(second.order_id), str(first.order_id)],
        "opening_cash_budget": "102",
        **({"receipt_cutoff": lookup_at} if fixed_cutoff else {}),
        **forecast_report,
    }
    with pytest.raises(SystemExit, match="1"):
        main([*review, (now - timedelta(seconds=1)).isoformat()])
    assert "Unknown paper group plan at cutoff" in capsys.readouterr().err
    if fixed_cutoff:
        with pytest.raises(SystemExit, match="1"):
            main([*review, lookup_at])
        assert "cutoff cannot be in the future" in capsys.readouterr().err
        with pytest.raises(SystemExit, match="1"):
            main([*pin, *pin_options[:-2]])
        assert "Conflicting paper group plan ID" in capsys.readouterr().err
    store.create("Other")
    with pytest.raises(SystemExit, match="1"):
        main(["review-pinned-paper-group", "Other", plan_id, "--as-of", now.isoformat()])
    assert "Unknown paper group plan at cutoff" in capsys.readouterr().err
    with pytest.raises(SystemExit, match="1"):
        main([*pin[:2], str(uuid4()), *pin[3:], *pin_options])
    assert "already exists for this book and session" in capsys.readouterr().err

    declaration_at = now
    declaration_review = ["review-pinned-paper-group", "Example", plan_id, "--at-declaration"]
    previous_open = opened - timedelta(days=1)
    previous_close = close - timedelta(days=1)
    prior_marks = [
        Bar(listing_id, previous_open, previous_close, previous_close, 9, 9, 9, 9, 5)
        for listing_id in (first.listing_id, second.listing_id, holding.listing_id)
    ]
    assert market.write(scenario.dataset, prior_marks[:2]) == 2
    assert market.write("other-source", prior_marks[2:]) == 1
    with pytest.raises(SystemExit, match="1"):
        main([*declaration_review, "--as-of", declaration_at.isoformat()])
    captured = capsys.readouterr()
    assert "Missing or mismatched mark" in captured.err
    assert not captured.out
    assert market.write(scenario.dataset, prior_marks[2:]) == 1
    main([*declaration_review, "--as-of", declaration_at.isoformat()])
    declaration_risk = json.loads(capsys.readouterr().out)
    assert declaration_risk["as_of"] == declaration_at.isoformat()
    assert declaration_risk["receipt_schema"] == "paper-group-declaration-preview-v1"
    assert declaration_risk["risk_passed"] is True
    assert declaration_risk["ordered_risk_passed"] is True
    assert declaration_risk["opening_cash_funding"]["passed"] is True
    assert "historical_participation_passed" not in declaration_risk
    assert [row["order_id"] for row in declaration_risk["intents"]] == pin[3:]
    assert [Decimal(row["indicative_price"]) for row in declaration_risk["intents"]] == [
        Decimal("9.09"),
        Decimal("9.09"),
    ]

    now = opened
    with pytest.raises(SystemExit, match="1"):
        main([*pin[:2], str(uuid4()), *pin[3:], *pin_options])
    assert "before the session opens" in capsys.readouterr().err
    next_day = replace(second, order_id=uuid4())
    assert store.submit_paper_intent(book, next_day)
    withdrawal: LedgerEntry | None = None
    if cash_shortfall:
        now = close
        withdrawal = LedgerEntry(
            CashMovement(uuid4(), Money(Decimal(-889), currency)), close, close
        )
        assert store.append(book, [withdrawal]) == 1
    now = lookup
    price = 9 if cash_shortfall else 10
    first_bar = Bar(first.listing_id, opened, close, close, price, price, price, price, 50)
    second_bar = replace(first_bar, listing_id=second.listing_id, available_at=latest_first)
    holding_bar = replace(first_bar, listing_id=holding.listing_id)
    revised = replace(first_bar, available_at=close + timedelta(minutes=1), volume=49)
    late_holding = replace(
        holding_bar, available_at=latest_first, open=20, high=20, low=20, close=20
    )
    incomplete = replace(second_bar, start=opened + timedelta(minutes=1))
    assert market.write(scenario.dataset, [first_bar, revised, holding_bar, incomplete]) == 4
    assert market.write("other-source", [second_bar]) == 1

    coverage = [
        "paper-group-coverage",
        "Example",
        "--start",
        "2026-01-03",
        "--end",
        "2026-01-06",
        "--as-of",
    ]
    with pytest.raises(SystemExit, match="1"):
        main([*coverage, opened.isoformat()])
    assert "must have closed" in capsys.readouterr().err
    main([*coverage, close.isoformat()])
    coverage_report = json.loads(capsys.readouterr().out)
    assert coverage_report["scheduled_sessions"] == 2
    assert coverage_report["sessions"][0] == {
        "session": "2026-01-05",
        "scheduled_close": "2026-01-05T21:00:00+00:00",
        "status": "no_plan",
    }
    no_review = "cutoff_pending" if fixed_cutoff else "no_fixed_cutoff"
    assert coverage_report["counts"][no_review] == 1
    assert sum(coverage_report["counts"].values()) == 2
    main([coverage[0], "Other", *coverage[2:], lookup.isoformat()])
    assert json.loads(capsys.readouterr().out)["counts"]["no_plan"] == 2

    args = ["review-paper-group", "Example", str(first.order_id)]
    options = ["--common-next-nyse-session", "--in-order", "--as-of"]

    def refused(order: PaperIntent, at: str, reason: str) -> None:
        with pytest.raises(SystemExit, match="1"):
            main([*args, str(order.order_id), *options, at])
        captured = capsys.readouterr()
        assert reason in captured.err
        assert captured.out == ""

    refused(next_day, lookup_at, "same next NYSE session")
    refused(second, lookup_at, "Exact group execution bar is unavailable")
    if fixed_cutoff:
        assert market.write(scenario.dataset, [replace(second_bar, available_at=lookup)]) == 1
        main([*coverage, lookup.isoformat()])
        assert json.loads(capsys.readouterr().out)["counts"]["missing_target_receipt"] == 1
        main([*coverage, lookup.isoformat(), "--compare-declaration"])
        comparison = json.loads(capsys.readouterr().out)
        assert comparison["declaration_counts"] == {
            "no_plan": 1,
            "review_blocked": 0,
            "reviewed": 1,
        }
        assert comparison["sessions"][1]["status"] == "missing_target_receipt"
        assert comparison["sessions"][1]["declaration_review"]["status"] == "reviewed"
        assert not any(
            count for tally in comparison["check_transitions"].values() for count in tally.values()
        )
        with pytest.raises(SystemExit, match="1"):
            main([*review, lookup_at])
        captured = capsys.readouterr()
        assert "Exact group execution bar is unavailable" in captured.err
        assert captured.out == ""
    assert market.write(scenario.dataset, [second_bar, late_holding]) == 2
    if withdrawal is not None:
        main([*review, lookup_at])
        shortfall_review = json.loads(capsys.readouterr().out)
        assert shortfall_review["risk_passed"] is True
        assert shortfall_review["ordered_risk_passed"] is True
        assert shortfall_review["historical_participation_passed"] is True
        funding = shortfall_review["opening_cash_funding"]
        assert funding["passed"] is False
        assert funding["failure_reason"] == "declared_budget_exceeds_opening_cash"
        assert Decimal(funding["opening_trade_date_cash"]) == 101
        assert Decimal(funding["opening_budget"]) == 102
        assert Decimal(funding["steps"][-1]["remaining_budget"]) > 0

        main(["paper-group-coverage", "Example", "--window", window_id, "--compare-declaration"])
        compared = json.loads(capsys.readouterr().out)
        assert compared["counts"]["reviewed"] == 1
        row = compared["sessions"][0]
        assert row["preview_sha256"] == shortfall_review["preview_sha256"]
        assert row["opening_cash_funding_passed"] is False
        assert row["declaration_review"]["opening_cash_funding_passed"] is True
        assert compared["check_transitions"]["opening_cash_funding_passed"]["pass_to_fail"] == 1
        assert store.entries(book, as_of=lookup) == [deposit, held_fill, withdrawal]
        assert store.paper_history(book) == []
        assert not Path("artifacts").exists()
        shortfall_digest: str = shortfall_review["preview_sha256"]
        main([*review, lookup_at, "--record-preview-sha256", shortfall_digest])
        assert json.loads(capsys.readouterr().out) == shortfall_review
        shortfall_receipt = Path("artifacts/paper-previews") / f"{shortfall_digest}.json"
        assert sha256(shortfall_receipt.read_bytes()).hexdigest() == shortfall_digest
        return

    refused(second, revised.available_at.isoformat(), "Exact group execution bar is unavailable")
    with pytest.raises(SystemExit, match="1"):
        main([*review, revised.available_at.isoformat()])
    expected_error = (
        "Review cutoff must match" if fixed_cutoff else "Exact group execution bar is unavailable"
    )
    assert expected_error in capsys.readouterr().err
    refused(short, lookup_at, "requires pending intents")
    main([*args, str(second.order_id), *options, lookup_at])
    raw = capsys.readouterr().out
    report = json.loads(raw)
    assert report["method"] == "paper-group-common-nyse-session-rehearsal-v1"
    assert report["as_of"] == latest_first.isoformat()
    assert report["execution_bar_lookup_as_of"] == lookup_at
    assert report["execution_session_start"] == opened.isoformat()
    assert report["execution_session_end"] == close.isoformat()
    assert report["ordered_risk_passed"] is True
    assert report["historical_participation_passed"] is True
    assert [row["historical_bar_volume"] for row in report["intents"]] == [50, 50]
    marks = {row["listing_id"]: row["available_at"] for row in report["marks"]}
    assert marks == {
        str(first.listing_id): str(close),
        str(second.listing_id): str(latest_first),
        str(holding.listing_id): str(close),
    }
    main([*review, lookup_at])
    pinned = json.loads(capsys.readouterr().out)
    assert pinned["method"] == "paper-group-pinned-nyse-session-rehearsal-v1"
    assert pinned["group_plan"] == {
        key: value for key, value in json.loads(declaration).items() if key != "portfolio_id"
    }
    assert [row["order_id"] for row in pinned["ordered_risk"]] == pin[3:]
    assert pinned["opening_cash_funding"]["passed"] is False
    expected_schema = "paper-group-preview-v2" if link_forecast else "paper-group-preview-v1"
    if fixed_cutoff:
        expected_schema = "paper-group-preview-v3"
    assert pinned["receipt_schema"] == expected_schema
    digest: str = pinned.pop("preview_sha256")
    main([*coverage, lookup.isoformat()])
    coverage_report = json.loads(capsys.readouterr().out)
    main(["paper-group-coverage", "Example", "--window", window_id])
    pinned_coverage = json.loads(capsys.readouterr().out)
    assert pinned_coverage["sessions"] == coverage_report["sessions"][1:]
    assert "preview_sha256" not in coverage_report
    if fixed_cutoff:
        assert coverage_report["counts"]["reviewed"] == 1
        assert coverage_report["sessions"][1] == {
            "session": "2026-01-06",
            "scheduled_close": close.isoformat(),
            "plan_id": plan_id,
            "receipt_cutoff": lookup_at,
            "status": "reviewed",
            "preview_sha256": digest,
            "risk_passed": True,
            "ordered_risk_passed": True,
            "historical_participation_passed": True,
            "opening_cash_funding_passed": False,
        }
    else:
        assert coverage_report["counts"]["no_fixed_cutoff"] == 1
    compare = ["paper-group-coverage", "Example", "--window", window_id, "--compare-declaration"]
    main(compare)
    comparison = json.loads(capsys.readouterr().out)
    assert comparison["receipt_schema"] == "paper-group-coverage-comparison-preview-v1"
    assert comparison["counts"] == pinned_coverage["counts"]
    assert comparison["declaration_counts"] == {"no_plan": 0, "review_blocked": 0, "reviewed": 1}
    assert comparison["sessions"] == [
        {
            **pinned_coverage["sessions"][0],
            "declaration_review": {
                "status": "reviewed",
                "preview_sha256": declaration_risk["preview_sha256"],
                "risk_passed": True,
                "ordered_risk_passed": True,
                "opening_cash_funding_passed": True,
            },
        }
    ]
    assert comparison["check_transitions"] == {
        check: {
            "pass_to_pass": int(fixed_cutoff and check != "opening_cash_funding_passed"),
            "pass_to_fail": int(fixed_cutoff and check == "opening_cash_funding_passed"),
            "fail_to_pass": 0,
            "fail_to_fail": 0,
        }
        for check in ("risk_passed", "ordered_risk_passed", "opening_cash_funding_passed")
    }
    main([*compare, "--joint-checks"])
    joint_comparison = json.loads(capsys.readouterr().out)
    joint_status = "failed" if fixed_cutoff else "unreviewed"
    assert joint_comparison["sessions"] == [
        {**comparison["sessions"][0], "joint_check_status": joint_status}
    ]
    assert joint_comparison["joint_check_counts"][joint_status] == 1
    assert joint_comparison["check_transitions"] == comparison["check_transitions"]
    directory = Path("artifacts/paper-previews")
    receipt = directory / f"{digest}.json"
    assert not directory.exists()

    publish = ["--record-preview-sha256", digest]
    with pytest.raises(SystemExit, match="1"):
        main([*review, lookup.isoformat(), *publish])
    expected_error = "Review cutoff must match" if fixed_cutoff else "Paper preview digest mismatch"
    assert expected_error in capsys.readouterr().err
    assert not directory.exists()

    directory.mkdir(parents=True)
    os.mkfifo(receipt)
    with pytest.raises(SystemExit, match="1"):
        main([*review, lookup_at, *publish])
    assert "Invalid existing paper preview receipt" in capsys.readouterr().err
    assert receipt.is_fifo()
    receipt.unlink()

    main([*review, lookup_at, *publish])
    assert json.loads(capsys.readouterr().out) == {**pinned, "preview_sha256": digest}
    content = receipt.read_bytes()
    assert sha256(content).hexdigest() == digest
    assert json.loads(content) == pinned
    inode = receipt.stat().st_ino
    main([*review, lookup_at, *publish])
    capsys.readouterr()
    assert receipt.stat().st_ino == inode
    assert receipt.read_bytes() == content
    balance_receipt: Path | None = None
    if fixed_cutoff and not link_forecast:
        scenario_file = tmp_path / "before.csv"
        post_file = tmp_path / "after.csv"
        header = "kind,key,balance\n"
        holding_row = f"position,{holding.listing_id},1\n"
        target_rows = f"position,{first.listing_id},5\nposition,{second.listing_id},5\n"
        scenario_file.write_text(header + "cash,USD,990\n" + holding_row, encoding="utf-8")
        expected_post = header + "cash,USD,887\n" + holding_row + target_rows
        post_file.write_text(expected_post, encoding="utf-8")
        before_args = ["--scenario-balances", str(scenario_file)]
        balance_args = [*before_args, "--post-fill-balances", str(post_file)]
        for invalid in (before_args, [*balance_args, "--at-declaration"]):
            with pytest.raises(SystemExit, match="1"):
                main([*review, lookup_at, *invalid])
            assert "Supply both balance files for a modeled-close group" in capsys.readouterr().err
        checked_review = [*review, lookup_at, *balance_args]
        main(checked_review)
        checked = json.loads(capsys.readouterr().out)
        assert checked["receipt_schema"] == "paper-group-balance-preview-v1"
        assert checked["opening_cash_funding"]["passed"] is False
        assert "modeled_execution_costs" not in checked
        for comparison_row in checked["balance_checks"].values():
            assert comparison_row["matched"] is True
            assert comparison_row["statement_at"] == close.isoformat()
            assert comparison_row["as_of"] == latest_first.isoformat()
        with pytest.raises(SystemExit, match="1"):
            main([*review, lookup_at, "--at-declaration", "--include-costs"])
        assert "--include-costs requires a modeled-close group review" in capsys.readouterr().err
        checked_review.append("--include-costs")
        with pytest.raises(SystemExit, match="1"):
            main([*checked_review, "--record-preview-sha256", checked["preview_sha256"]])
        assert "Paper preview digest mismatch" in capsys.readouterr().err
        main(checked_review)
        costed = json.loads(capsys.readouterr().out)
        assert costed["receipt_schema"] == "paper-group-cost-preview-v1"
        assert costed["balance_checks"] == checked["balance_checks"]
        costs = costed["modeled_execution_costs"]
        assert Decimal(costs["total_modeled_cost"]) == 3
        assert [
            (
                step["order_id"],
                Decimal(step["gross_modeled_principal"]),
                Decimal(step["slippage_cost"]),
                Decimal(step["fee"]),
            )
            for step in costs["steps"]
        ] == [(order_id, Decimal("50.5"), Decimal("0.5"), 1) for order_id in pin[3:]]
        checked = costed
        balance_digest: str = checked["preview_sha256"]
        assert balance_digest != digest
        balance_receipt = directory / f"{balance_digest}.json"
        confirm_balances = ["--record-preview-sha256", balance_digest]
        balance_fifo = tmp_path / "after.fifo"
        os.mkfifo(balance_fifo)
        with pytest.raises(SystemExit, match="1"):
            main(
                [
                    *review,
                    lookup_at,
                    *before_args,
                    "--post-fill-balances",
                    str(balance_fifo),
                    "--include-costs",
                    *confirm_balances,
                ]
            )
        assert "Balance CSV must be a regular file" in capsys.readouterr().err
        post_file.write_text(expected_post + "cash,USD,887\n", encoding="utf-8")
        with pytest.raises(SystemExit, match="1"):
            main([*checked_review, *confirm_balances])
        assert "Duplicate balance key" in capsys.readouterr().err
        post_file.write_text(expected_post.replace("887", "888"), encoding="utf-8")
        with pytest.raises(SystemExit, match="3"):
            main([*checked_review, *confirm_balances])
        mismatch = json.loads(capsys.readouterr().out)
        assert mismatch["balance_checks"]["scenario"]["matched"] is True
        assert mismatch["balance_checks"]["post_fill"]["matched"] is False
        assert "preview_sha256" not in mismatch
        assert not balance_receipt.exists()
        post_file.write_text(expected_post, encoding="utf-8")
        main([*checked_review, *confirm_balances])
        assert json.loads(capsys.readouterr().out) == checked
        assert sha256(balance_receipt.read_bytes()).hexdigest() == balance_digest
        assert store.entries(book, as_of=lookup) == [deposit, held_fill]
        assert store.paper_history(book) == []
    coverage_digest: str = pinned_coverage["preview_sha256"]
    publish_coverage = [
        "paper-group-coverage",
        "Example",
        "--window",
        window_id,
        "--record-preview-sha256",
        coverage_digest,
    ]
    main(publish_coverage)
    assert json.loads(capsys.readouterr().out) == pinned_coverage
    coverage_receipt = directory / f"{coverage_digest}.json"
    coverage_content = coverage_receipt.read_bytes()
    with pytest.raises(SystemExit, match="1"):
        main([*compare, "--record-preview-sha256", coverage_digest])
    assert "Paper preview digest mismatch" in capsys.readouterr().err
    comparison_digest: str = comparison["preview_sha256"]
    comparison_receipt = directory / f"{comparison_digest}.json"
    assert not comparison_receipt.exists()
    main([*compare, "--record-preview-sha256", comparison_digest])
    assert json.loads(capsys.readouterr().out) == comparison
    backup = backup_local(data, directory.parent)
    assert backup is not None
    backup_root = data / "backups" / backup
    saved = backup_root / receipt
    assert saved.read_bytes() == content
    saved_coverage = backup_root / coverage_receipt
    assert saved_coverage.read_bytes() == coverage_content
    if balance_receipt is not None:
        assert (backup_root / balance_receipt).read_bytes() == balance_receipt.read_bytes()
    main(
        [
            "verify-paper-preview",
            str(backup_root / comparison_receipt),
            "--sha256",
            comparison_digest,
        ]
    )
    assert json.loads(capsys.readouterr().out) == {
        "preview_sha256": comparison_digest,
        "digest_matches": True,
    }
    main(["verify-paper-preview", str(saved_coverage), "--sha256", coverage_digest])
    assert json.loads(capsys.readouterr().out) == {
        "preview_sha256": coverage_digest,
        "digest_matches": True,
    }
    restored = PortfolioStore(backup_root / store.path.name, read_only=True)
    main(["paper-group-coverage", "Example", "--window", window_id])
    assert json.loads(capsys.readouterr().out) == pinned_coverage
    assert restored.paper_coverage_window(book, UUID(window_id)) == store.paper_coverage_window(
        book, UUID(window_id)
    )
    main(["verify-paper-preview", str(saved), "--sha256", digest])
    assert json.loads(capsys.readouterr().out) == {
        "preview_sha256": digest,
        "digest_matches": True,
    }

    main([*pin, *pin_options])
    assert capsys.readouterr().out == declaration
    with pytest.raises(SystemExit, match="1"):
        main([*pin[:3], *reversed(pin[3:]), *pin_options])
    assert "Conflicting paper group plan ID" in capsys.readouterr().err
    with pytest.raises(SystemExit, match="1"):
        main([*pin, "--opening-cash-budget", "103", "--confirmed"])
    assert "Conflicting paper group plan ID" in capsys.readouterr().err

    assert Decimal(report["before_position_values"][str(holding.listing_id)]) == 10
    assert report["ledger_entry_ids"] == [
        str(deposit.entry.entry_id),
        str(held_fill.entry.entry_id),
    ]

    after_review = LedgerEntry(CashMovement(uuid4(), Money(Decimal(1), currency)), close, lookup)
    assert store.append(book, [after_review]) == 1
    main([*args, str(second.order_id), *options, lookup_at])
    assert capsys.readouterr().out == raw
    main([*args, str(second.order_id), *options, lookup.isoformat()])
    replayed = json.loads(capsys.readouterr().out)
    assert replayed == {**report, "execution_bar_lookup_as_of": lookup.isoformat()}

    late_ledger = LedgerEntry(
        CashMovement(uuid4(), Money(Decimal(1), currency)), close, latest_first
    )
    assert store.append(book, [late_ledger]) == 1
    late_revision = replace(prior_marks[0], available_at=lookup, open=99, high=99, low=99, close=99)
    assert market.write(scenario.dataset, [late_revision]) == 1
    declaration_digest: str = declaration_risk["preview_sha256"]
    main([*declaration_review, "--as-of", lookup.isoformat()])
    assert json.loads(capsys.readouterr().out) == declaration_risk
    with pytest.raises(SystemExit, match="1"):
        main([*declaration_review, "--as-of", lookup.isoformat(), *publish])
    assert "Paper preview digest mismatch" in capsys.readouterr().err
    main(
        [
            *declaration_review,
            "--as-of",
            lookup.isoformat(),
            "--record-preview-sha256",
            declaration_digest,
        ]
    )
    assert json.loads(capsys.readouterr().out) == declaration_risk
    declaration_receipt = directory / f"{declaration_digest}.json"
    assert sha256(declaration_receipt.read_bytes()).hexdigest() == declaration_digest
    refused(second, lookup_at, "Group ledger contains entries or revisions after the modeled close")

    with pytest.raises(SystemExit, match="1"):
        main([*review, lookup_at, *publish])
    captured = capsys.readouterr()
    assert "Group ledger contains entries or revisions after the modeled close" in captured.err
    assert captured.out == ""
    if fixed_cutoff:
        main([*coverage, lookup.isoformat()])
        captured = capsys.readouterr()
        assert captured.err == ""
        assert json.loads(captured.out)["counts"]["review_blocked"] == 1
        main(compare)
        blocked_comparison = json.loads(capsys.readouterr().out)
        assert blocked_comparison["sessions"][0]["status"] == "review_blocked"
        assert (
            blocked_comparison["sessions"][0]["declaration_review"]
            == comparison["sessions"][0]["declaration_review"]
        )
        assert (
            blocked_comparison["check_transitions"]["opening_cash_funding_passed"]["pass_to_fail"]
            == 0
        )
        with pytest.raises(SystemExit, match="1"):
            main(publish_coverage)
        captured = capsys.readouterr()
        assert "Paper preview digest mismatch" in captured.err
        assert captured.out == ""
    assert store.paper_history(book) == []
    assert store.entries(book, as_of=lookup) == [deposit, held_fill, late_ledger, after_review]
    expected_receipts = {
        receipt,
        coverage_receipt,
        declaration_receipt,
        comparison_receipt,
    }
    if balance_receipt is not None:
        expected_receipts.add(balance_receipt)
    assert set(directory.iterdir()) == expected_receipts
    assert receipt.read_bytes() == content
    assert coverage_receipt.read_bytes() == coverage_content
