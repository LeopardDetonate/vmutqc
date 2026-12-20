# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from quant_platform.data.bars import BarStore
from quant_platform.data.fx import FxRate, FxStore
from quant_platform.data.portfolios import LedgerEntry, PortfolioStore
from quant_platform.domain.instruments import InstrumentId, Listing, ListingId
from quant_platform.domain.market_data import Bar
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashDividend, CashMovement, Fill
from quant_platform.portfolio_cli import main


def test_cad_performance_uses_event_time_fx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    mid = start + timedelta(days=1)
    end = mid + timedelta(days=1)
    cad, usd = Currency("CAD"), Currency("USD")
    ledger = PortfolioStore(Path("data/manual-portfolios.sqlite"))
    book = ledger.create("Example").portfolio_id
    deposit = CashMovement(uuid4(), Money(Decimal(40), usd))
    listing = Listing(ListingId(uuid4()), InstrumentId(uuid4()), "EX", "XNYS", usd)
    buy = Fill(uuid4(), listing, Decimal(2), Money(Decimal(20), usd))
    sell = Fill(uuid4(), listing, Decimal("-0.5"), Money(Decimal("16.25"), usd))
    dividend = CashDividend(
        uuid4(), listing, Money(Decimal(6), usd), Money(Decimal(1), usd), "synthetic payment"
    )
    ledger.append(
        book,
        [
            LedgerEntry(CashMovement(uuid4(), Money(Decimal(100), cad)), start, start),
            LedgerEntry(CashMovement(uuid4(), Money(Decimal(100), usd)), start, start),
            LedgerEntry(buy, start, start),
            LedgerEntry(deposit, mid, end),
            LedgerEntry(dividend, end, end),
            LedgerEntry(sell, end, end),
        ],
    )
    ledger.classify_cash(book, {deposit.entry_id: "external"}, as_of=end)
    as_of = datetime.now(UTC)
    market = BarStore(Path("data/market.sqlite"))
    market.write(
        "synthetic-raw",
        [
            Bar(listing.listing_id, start - timedelta(hours=1), start, start, 20, 20, 20, 20, 1),
            Bar(listing.listing_id, start - timedelta(hours=1), start, mid, 99, 99, 99, 99, 1),
            Bar(listing.listing_id, mid, end, end, 16.25, 16.25, 16.25, 16.25, 1),
        ],
    )
    fx = FxStore(Path("data/fx.sqlite"))
    fx.append(
        [
            FxRate("test", usd, Decimal(1), start, start),
            FxRate("test", usd, Decimal("1.5"), mid, mid),
            FxRate("test", usd, Decimal(9), mid, end),
            FxRate("test", usd, Decimal(2), end, end),
            FxRate("other", usd, Decimal(3), start, start),
            FxRate("other", usd, Decimal(3), end, end),
        ]
    )
    args = [
        "--ledger",
        "manual",
        "performance",
        "Example",
        "--start",
        start.isoformat(),
        "--end",
        end.isoformat(),
        "--as-of",
        as_of.isoformat(),
        "--currency",
        "CAD",
        "--dataset",
        "synthetic-raw",
        "--max-age-hours",
        "0",
    ]
    main([*args, "--fx-source", "test", "--fx-max-age-hours", "0"])
    output = capsys.readouterr().out
    # Opening: 100 + (60 cash + 2 × 20 shares) × 1 = 200 CAD.
    # Closing: 100 + (113.125 cash + 1.5 × 16.25 shares) × 2 = 375 CAD.
    # The midpoint deposit adds 60 CAD with half weight. Gain is 115 on 230.
    assert "CAD Modified Dietz estimate" in output
    report = dict(
        line.strip().split(": ", 1) for line in output.splitlines() if line.startswith("  ")
    )
    assert Decimal(report["opening"]) == 200
    assert Decimal(report["closing"]) == 375
    assert Decimal(report["external"]) == 60
    assert Decimal(report["weighted_external"]) == 30
    assert Decimal(report["gain"]) == 115
    assert Decimal(report["return_fraction"]) == Decimal("0.5")
    assert "inputs" not in report

    main([*args, "--fx-source", "test", "--fx-max-age-hours", "0", "--show-inputs"])
    output = capsys.readouterr().out
    inputs_line = next(line for line in output.splitlines() if line.startswith("  inputs: "))
    inputs = json.loads(inputs_line.removeprefix("  inputs: "))
    assert inputs["portfolio_id"] == str(book)
    assert inputs["as_of"] == as_of.isoformat()
    assert inputs["dataset"] == "synthetic-raw"
    assert inputs["fx_source"] == "test"
    opening, closing = inputs["opening"], inputs["closing"]
    assert opening["cutoff"] == start.isoformat()
    assert opening["marks"][0]["listing_id"] == str(listing.listing_id)
    assert opening["marks"][0]["close"] == 20
    assert opening["marks"][0]["available_at"] == start.isoformat()
    assert closing["marks"][0]["close"] == 16.25
    assert Decimal(opening["fx_rates"][0]["rate"]) == 1
    assert Decimal(closing["fx_rates"][0]["rate"]) == 2
    for endpoint, usd_cash, shares, usd_total in (
        (opening, "60", "2", "100"),
        (closing, "113.125", "1.5", "137.50"),
    ):
        cash = {item["currency"]["code"]: Decimal(item["amount"]) for item in endpoint["cash"]}
        assert cash == {"CAD": Decimal(100), "USD": Decimal(usd_cash)}
        (position,) = endpoint["positions"]
        assert position["listing_id"] == endpoint["marks"][0]["listing_id"]
        assert position["currency"]["code"] == "USD"
        assert isinstance(position["quantity"], str)
        quantity = Decimal(position["quantity"])
        assert quantity == Decimal(shares)
        marked_usd = cash["USD"] + quantity * Decimal(str(endpoint["marks"][0]["close"]))
        native = {
            item["currency"]["code"]: Decimal(item["amount"]) for item in endpoint["native_values"]
        }
        assert native == {"CAD": cash["CAD"], "USD": marked_usd}
        assert marked_usd == Decimal(usd_total)
    (flow,) = inputs["external_flows"]
    assert flow["entry_id"] == str(deposit.entry_id)
    assert flow["effective_at"] == mid.isoformat()
    assert flow["available_at"] == end.isoformat()
    assert Decimal(flow["reporting_amount"]) == 60
    assert flow["fx_rates"][0]["available_at"] == mid.isoformat()
    assert Decimal(flow["fx_rates"][0]["rate"]) == Decimal("1.5")

    statement = tmp_path / "balances.csv"
    statement.write_text(
        f"kind,key,balance\ncash,CAD,100\ncash,USD,113.125\nposition,{listing.listing_id},1.5\n",
        encoding="utf-8",
    )
    main(
        [
            "--ledger",
            "manual",
            "reconcile",
            "Example",
            str(statement),
            "--statement-at",
            end.isoformat(),
            "--as-of",
            as_of.isoformat(),
        ]
    )
    assert json.loads(capsys.readouterr().out)["matched"] is True
    opening_statement = tmp_path / "opening.csv"
    opening_statement.write_text(
        f"kind,key,balance\ncash,CAD,100\ncash,USD,60\nposition,{listing.listing_id},2\n",
        encoding="utf-8",
    )
    check_args = [*args, "--fx-source", "test", "--fx-max-age-hours", "0"]
    opening_args = [*check_args, "--opening-balances", str(opening_statement)]
    with pytest.raises(SystemExit) as exc:
        main(opening_args)
    assert exc.value.code == 1
    assert "Provide --opening-balances and --closing-balances together" in capsys.readouterr().err

    paired_args = [*opening_args, "--closing-balances", str(statement)]
    main(paired_args)
    checked = capsys.readouterr().out
    line = next(line for line in checked.splitlines() if line.startswith("  balance_checks: "))
    comparisons = json.loads(line.removeprefix("  balance_checks: "))
    assert comparisons["opening"]["statement_at"] == start.isoformat()
    assert comparisons["closing"]["statement_at"] == end.isoformat()
    assert comparisons["opening"]["matched"] and comparisons["closing"]["matched"]
    assert "return_fraction: 0.5" in checked

    missing_fx_args = [*args, "--fx-source", "other", "--fx-max-age-hours", "0", "--show-inputs"]
    with pytest.raises(SystemExit) as exc:
        main(
            [
                *missing_fx_args,
                "--opening-balances",
                str(opening_statement),
                "--closing-balances",
                str(opening_statement),
            ]
        )
    assert exc.value.code == 3
    rejected = capsys.readouterr().out
    line = next(line for line in rejected.splitlines() if line.startswith("  balance_checks: "))
    comparisons = json.loads(line.removeprefix("  balance_checks: "))
    assert comparisons["opening"]["matched"] and not comparisons["closing"]["matched"]
    assert {row["key"]: Decimal(row["difference"]) for row in comparisons["closing"]["rows"]} == {
        "CAD": Decimal(0),
        "USD": Decimal("-53.125"),
        str(listing.listing_id): Decimal("0.5"),
    }
    assert "return_fraction" not in rejected
    assert "  inputs: " not in rejected
    with pytest.raises(SystemExit) as exc:
        main(
            [
                *missing_fx_args,
                "--opening-balances",
                str(opening_statement),
                "--closing-balances",
                str(statement),
            ]
        )
    assert exc.value.code == 1
    failed = capsys.readouterr()
    assert "Missing or stale USD/CAD rate from other" in failed.err
    line = next(line for line in failed.out.splitlines() if line.startswith("  balance_checks: "))
    comparisons = json.loads(line.removeprefix("  balance_checks: "))
    assert comparisons["opening"]["matched"] and comparisons["closing"]["matched"]
    assert "return_fraction" not in failed.out
    assert "  inputs: " not in failed.out
    with pytest.raises(SystemExit) as exc:
        main([*args, "--fx-source", "test"])
    assert exc.value.code == 1
    assert "Provide --fx-source and --fx-max-age-hours together" in capsys.readouterr().err


def test_manual_and_simulated_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    main(["create", "Active"])
    main(["--ledger", "manual", "create", "Active"])
    at = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    entry_id = str(uuid4())
    cash = ["cash", "Active", "1000", "CAD", "--at", at, "--entry-id", entry_id]
    main(cash)
    main(cash)
    assert "Already recorded" in capsys.readouterr().out
    listing_id, instrument_id = uuid4(), uuid4()
    main(
        [
            "fill",
            "Active",
            str(listing_id),
            str(instrument_id),
            "ABC",
            "XTSE",
            "2.5",
            "100",
            "CAD",
            "--at",
            at,
            "--fee",
            "1",
            "--fee-currency",
            "USD",
        ]
    )
    main(["show", "Active"])
    output = capsys.readouterr().out
    assert "CAD: 750.0" in output
    assert "USD: -1" in output
    assert "ABC XTSE: 2.5" in output
    main(["entries", "Active"])
    assert entry_id in capsys.readouterr().out
    main(["list"])
    assert "Active" in capsys.readouterr().out
    store = PortfolioStore(Path("data/simulated-portfolios.sqlite"))
    book = store.portfolios()[0]
    now = datetime.now(UTC)
    snapshot = store.snapshot(book.portfolio_id, as_of=now)
    assert snapshot.cash[Currency("CAD")].amount == Decimal("750")
    assert snapshot.positions[ListingId(listing_id)] == Decimal("2.5")
    assert len(store.entries(book.portfolio_id, as_of=now)) == 2
    assert store.entries(book.portfolio_id, as_of=datetime.fromisoformat(at)) == []
    manual = PortfolioStore(Path("data/manual-portfolios.sqlite"))
    assert manual.snapshot(manual.portfolios()[0].portfolio_id, as_of=now).cash == {}


def test_invalid_or_conflicting_entries_leave_ledger_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    main(["create", "Active"])
    at = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    entry_id = str(uuid4())
    main(["cash", "Active", "1", "CAD", "--at", at, "--entry-id", entry_id])
    for amount, timestamp in (
        ("2", at),
        ("NaN", at),
        ("bad", at),
        ("1", "2020-01-01T12:00:00"),
        ("1", (datetime.now(UTC) + timedelta(days=1)).isoformat()),
    ):
        with pytest.raises(SystemExit) as exc:
            main(["cash", "Active", amount, "CAD", "--at", timestamp, "--entry-id", entry_id])
        assert exc.value.code == 1
    store = PortfolioStore(Path("data/simulated-portfolios.sqlite"))
    book = store.portfolios()[0]
    assert len(store.entries(book.portfolio_id, as_of=datetime.now(UTC))) == 1


def test_valuation_selects_one_dataset_and_rejects_stale_marks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    main(["create", "Active"])
    now = datetime.now(UTC)
    at = (now - timedelta(days=1)).isoformat()
    listing_id, instrument_id = uuid4(), uuid4()
    main(["cash", "Active", "1000", "USD", "--at", at])
    main(
        [
            "fill",
            "Active",
            str(listing_id),
            str(instrument_id),
            "ABC",
            "XNYS",
            "2",
            "100",
            "USD",
            "--at",
            at,
        ]
    )
    market = BarStore(Path("data/market.sqlite"))
    start = now - timedelta(hours=3)
    end = now - timedelta(hours=2)
    market.write("test", [Bar(ListingId(listing_id), start, end, now, 120, 120, 120, 120, 5)])
    market.write("other", [Bar(ListingId(listing_id), start, end, now, 130, 130, 130, 130, 5)])
    capsys.readouterr()
    main(["value", "Active", "--dataset", "test", "--max-age-hours", "4"])
    assert "USD: 1040" in capsys.readouterr().out
    for dataset, age in (("test", "1"), ("missing", "4")):
        with pytest.raises(SystemExit) as exc:
            main(["value", "Active", "--dataset", dataset, "--max-age-hours", age])
        assert exc.value.code == 1
        assert "Native-currency marked values" not in capsys.readouterr().out


def test_read_command_does_not_create_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc:
        main(["list"])
    assert exc.value.code == 1
    assert not (tmp_path / "data").exists()


def test_reconcile_uses_both_cutoffs_and_reports_exact_discrepancies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    manual = ["--ledger", "manual"]
    main([*manual, "create", "Active"])
    main(["create", "Active"])
    at = datetime.now(UTC) - timedelta(days=3)
    statement_at = at + timedelta(days=1)
    main([*manual, "cash", "Active", "10.01", "CAD", "--at", at.isoformat()])
    later = statement_at + timedelta(days=1)
    main([*manual, "cash", "Active", "20", "CAD", "--at", later.isoformat()])
    known = datetime.now(UTC)
    file = tmp_path / "statement.csv"
    file.write_text("kind,key,balance\r\ncash,CAD,10.010\r\n", encoding="utf-8")
    args = [*manual, "reconcile", "Active", str(file), "--statement-at", statement_at.isoformat()]
    ledger = tmp_path / "data/manual-portfolios.sqlite"
    before = ledger.read_bytes()
    capsys.readouterr()

    main([*args, "--as-of", known.isoformat()])
    report = json.loads(capsys.readouterr().out)
    assert report["matched"] is True
    assert report["as_of"] == known.isoformat()
    assert report["statement_at"] == statement_at.isoformat()
    assert report["rows"][0]["ledger"] == "10.01"

    with pytest.raises(SystemExit) as exc:
        main([*args, "--as-of", statement_at.isoformat()])
    assert exc.value.code == 3
    report = json.loads(capsys.readouterr().out)
    assert report["matched"] is False
    assert report["rows"][0]["difference"] == "10.010"
    assert ledger.read_bytes() == before

    for content, cutoff in (
        (b"kind,key,balance\ncash,CAD,10.01", at),
        (b"kind,key,balance\ncash,CAD,invalid", known),
        (b" " * 200_001, known),
        (b"\xff", known),
    ):
        file.write_bytes(content)
        with pytest.raises(SystemExit) as exc:
            main([*args, "--as-of", cutoff.isoformat()])
        assert exc.value.code == 1
        assert capsys.readouterr().out == ""
    assert ledger.read_bytes() == before


def test_shared_record_method_preserves_availability_on_retry(tmp_path: Path) -> None:
    from quant_platform.domain.money import Money
    from quant_platform.domain.portfolio import CashMovement

    store = PortfolioStore(tmp_path / "ledger.sqlite")
    book = store.create("Test")
    at = datetime.now(UTC) - timedelta(days=1)
    movement = CashMovement(uuid4(), Money(Decimal(50), Currency("CAD")))
    assert store.record(book.portfolio_id, movement, at) == 1
    first = store.entries(book.portfolio_id, as_of=datetime.now(UTC))[0]
    assert store.record(book.portfolio_id, movement, at) == 0
    assert store.entries(book.portfolio_id, as_of=datetime.now(UTC)) == [first]


def test_headless_performance_requires_known_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    main(["create", "Active"])
    start = datetime.now(UTC) - timedelta(days=10)
    mid = start + timedelta(days=5)
    end = start + timedelta(days=10) - timedelta(seconds=1)
    flow_id = str(uuid4())
    main(["cash", "Active", "100", "CAD", "--at", start.isoformat()])
    main(["cash", "Active", "100", "CAD", "--at", mid.isoformat(), "--entry-id", flow_id])
    cutoff = datetime.now(UTC).isoformat()
    period = ["--start", start.isoformat(), "--end", end.isoformat()]
    settings = ["--currency", "CAD", "--dataset", "cash-only", "--max-age-hours", "0"]
    main(["cash-flows", "Active", *period, "--as-of", cutoff])
    assert "unclassified" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        main(["performance", "Active", *period, *settings, "--as-of", cutoff])
    main(["classify-cash", "Active", "--as-of", cutoff, "--external", flow_id, "--confirmed"])
    with pytest.raises(SystemExit):
        main(["performance", "Active", *period, *settings, "--as-of", cutoff])
    main(
        [
            "performance",
            "Active",
            *period,
            *settings,
            "--as-of",
            datetime.now(UTC).isoformat(),
            "--show-inputs",
        ]
    )
    output = capsys.readouterr().out
    assert "external: 100" in output and "gain: 0" in output and "return_fraction: 0" in output
    inputs_line = next(line for line in output.splitlines() if line.startswith("  inputs: "))
    inputs = json.loads(inputs_line.removeprefix("  inputs: "))
    for name, amount in (("opening", "100"), ("closing", "200")):
        assert inputs[name]["cash"] == [{"amount": amount, "currency": {"code": "CAD"}}]
        assert inputs[name]["positions"] == []
