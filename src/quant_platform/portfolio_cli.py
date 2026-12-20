"""Manage local manual or simulated portfolio ledgers; never submit orders."""

import argparse
import json
import os
import sqlite3
import stat
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, DecimalException
from hashlib import file_digest, sha256
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast
from uuid import UUID, uuid4

from quant_platform.artifacts import write_private
from quant_platform.data.bars import BarInterval, BarStore
from quant_platform.data.calendars import next_nyse_session
from quant_platform.data.fx import FxStore
from quant_platform.data.portfolios import (
    CashClass,
    LedgerEntry,
    PaperCoverageWindow,
    PaperGroupPlan,
    PaperIntent,
    PaperIntentRecord,
    PaperKnowledge,
    PaperScenario,
    PortfolioStore,
    PrincipalSettlement,
    common_paper_session,
    fill_principal,
    paper_coverage_sessions,
)
from quant_platform.data.registry import Registry
from quant_platform.data.valuation import stored_value
from quant_platform.domain.instruments import InstrumentId, Listing, ListingId
from quant_platform.domain.market_data import Bar, utc_timestamp
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import (
    CashDividend,
    CashInLieu,
    CashMovement,
    Fill,
    PortfolioEntry,
    PortfolioSnapshot,
    StockSplit,
    replay,
)
from quant_platform.domain.valuation import mark_price
from quant_platform.ledger_performance import (
    PerformanceFx,
    known_period,
    ledger_performance_with_inputs,
)
from quant_platform.paper_preview import preview_paper_intent, within_participation
from quant_platform.predictions import ForecastSnapshotEvidence, ForecastStore
from quant_platform.reconciliation import (
    MAX_BALANCE_CSV_CHARS,
    balance_comparison,
    reconcile,
    reconciliation_report,
)
from quant_platform.rehearsal import Rehearsal, rehearse
from quant_platform.risk import RiskLimits


def _paper_scenario_arguments(parser: argparse.ArgumentParser, *, required: bool) -> None:
    parser.add_argument("--dataset", required=required)
    parser.add_argument(
        "--unadjusted",
        action="store_true",
        required=required,
        help="Attest to raw prices and volume",
    )
    parser.add_argument("--max-age-hours", type=int, required=required)
    parser.add_argument("--fee", type=Decimal, required=required, help="Fee in listing currency")
    parser.add_argument("--slippage-bps", type=int, required=required)
    parser.add_argument("--max-participation-bps", type=int, required=required)
    parser.add_argument("--max-position-bps", type=int, required=required)
    parser.add_argument("--min-cash-bps", type=int, required=required)


def _paper_scenario_from_args(
    args: argparse.Namespace,
    *,
    knowledge: PaperKnowledge | None = None,
    require_exclusive_intent: bool = False,
) -> PaperScenario:
    return PaperScenario(
        cast(str, args.dataset),
        cast(Decimal, args.fee),
        cast(int, args.max_age_hours),
        cast(int, args.slippage_bps),
        cast(int, args.max_participation_bps),
        RiskLimits(cast(int, args.max_position_bps), cast(int, args.min_cash_bps)),
        knowledge,
        require_exclusive_intent=require_exclusive_intent,
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", choices=["simulated", "manual"], default="simulated")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("create").add_argument("name")
    commands.add_parser("list")
    audit_modeled = commands.add_parser(
        "audit-modeled-fills", help="Check a modeled-close receipt against the simulated ledger"
    )
    audit_modeled.add_argument("name")
    audit_modeled.add_argument("receipt_id", type=UUID)
    audit_modeled.add_argument("--balance-file", type=Path, help="Complete trade-date balance CSV")
    audit_modeled.add_argument("--statement-at", type=datetime.fromisoformat)
    audit_modeled.add_argument("--as-of", type=datetime.fromisoformat)
    submit = commands.add_parser("submit-paper-intent", help="Record a simulated intent")
    submit.add_argument("name")
    submit.add_argument("order_id", type=UUID)
    submit.add_argument("listing_id", type=UUID)
    submit.add_argument("quantity", help="Signed shares: positive buy or negative sell")
    submit.add_argument("--expires-at", type=datetime.fromisoformat, required=True)
    submit.add_argument("--confirmed", action="store_true", required=True)
    submit.add_argument(
        "--pin-scenario",
        action="store_true",
        help="Fix all scenario inputs for the next XNYS session at submission",
    )
    _paper_scenario_arguments(submit, required=False)
    submit.add_argument(
        "--scenario-knowledge",
        choices=("receipt", "close-ledger", "close-marks"),
        help="Fix the ledger and holdings cutoffs with --pin-scenario",
    )
    submit.add_argument(
        "--require-exclusive-intent",
        action="store_true",
        help="Require the same-book overlap check in every preview of a pinned scenario",
    )
    cancel = commands.add_parser("cancel-paper-intent", help="Cancel a pending simulated intent")
    cancel.add_argument("name")
    cancel.add_argument("order_id", type=UUID)
    cancel.add_argument("--confirmed", action="store_true", required=True)
    intent = commands.add_parser("paper-intent", help="Inspect a simulated intent by ID")
    intent.add_argument("name")
    intent.add_argument("order_id", type=UUID)
    intent.add_argument("--as-of", type=datetime.fromisoformat)
    intents = commands.add_parser("paper-intents", help="List simulated intents at a cutoff")
    intents.add_argument("name")
    intents.add_argument("--as-of", type=datetime.fromisoformat)
    intents.add_argument("--pending-only", action="store_true")
    group = commands.add_parser(
        "review-paper-group", help="Check shared risk and historical volume for pinned intents"
    )
    group.add_argument("name")
    group.add_argument("order_ids", nargs="+", type=UUID)
    group.add_argument("--as-of", type=datetime.fromisoformat, required=True)
    group.add_argument(
        "--common-next-nyse-session",
        action="store_true",
        help="Use first receipts for a shared next NYSE session with pinned close-marks policy",
    )
    group.add_argument(
        "--in-order",
        action="store_true",
        help="Check risk after each modeled fill in the supplied order",
    )
    group.add_argument(
        "--opening-cash-budget",
        type=Decimal,
        help="With --in-order, test a hypothetical funding budget in the listing currency",
    )
    pin_group = commands.add_parser(
        "pin-paper-group", help="Confirm one ordered group before its common NYSE session"
    )
    pin_group.add_argument("name")
    pin_group.add_argument("plan_id", type=UUID)
    pin_group.add_argument("order_ids", nargs="+", type=UUID)
    pin_group.add_argument("--opening-cash-budget", type=Decimal)
    pin_group.add_argument(
        "--receipt-cutoff",
        type=datetime.fromisoformat,
        help="Predeclare the exact receipt lookup cutoff, from close until before every expiry",
    )
    pin_group.add_argument(
        "--forecast",
        nargs=3,
        action="append",
        metavar=("ORDER_ID", "EVENT_ID", "UTC_DAY"),
        help="Attach an exact frozen binary forecast known by intent submission (repeatable)",
    )
    pin_group.add_argument("--confirmed", action="store_true", required=True)
    pinned_group = commands.add_parser(
        "review-pinned-paper-group", help="Review pinned group risk at declaration or modeled close"
    )
    pinned_group.add_argument("name")
    pinned_group.add_argument("plan_id", type=UUID)
    pinned_group.add_argument("--as-of", type=datetime.fromisoformat, required=True)
    pinned_group.add_argument(
        "--at-declaration",
        action="store_true",
        help="Review risk using only ledger entries and marks known when the plan was declared",
    )
    pinned_group.add_argument(
        "--record-preview-sha256",
        help="Publish the reviewed pinned group result if its preview digest matches",
    )
    pinned_group.add_argument(
        "--scenario-balances", type=Path, help="Complete trade-date balance CSV before group fills"
    )
    pinned_group.add_argument(
        "--post-fill-balances", type=Path, help="Complete expected balances after group fills"
    )
    pinned_group.add_argument(
        "--include-costs", action="store_true", help="Break down modeled-close turnover and costs"
    )
    pin_coverage = commands.add_parser(
        "pin-paper-coverage", help="Declare a rehearsal coverage window before its UTC start date"
    )
    pin_coverage.add_argument("name")
    pin_coverage.add_argument("window_id", type=UUID)
    pin_coverage.add_argument("--start", type=date.fromisoformat, required=True)
    pin_coverage.add_argument("--end", type=date.fromisoformat, required=True)
    pin_coverage.add_argument(
        "--as-of", type=datetime.fromisoformat, required=True, help="Fixed report cutoff"
    )
    pin_coverage.add_argument("--confirmed", action="store_true", required=True)
    coverage = commands.add_parser(
        "paper-group-coverage", help="Review pinned rehearsal coverage across NYSE sessions"
    )
    coverage.add_argument("name")
    selection = coverage.add_mutually_exclusive_group(required=True)
    selection.add_argument("--start", type=date.fromisoformat)
    selection.add_argument("--window", type=UUID, help="Use the declared dates and report cutoff")
    coverage.add_argument("--end", type=date.fromisoformat)
    coverage.add_argument("--as-of", type=datetime.fromisoformat)
    coverage.add_argument(
        "--compare-declaration",
        action="store_true",
        help="Compare declaration-time and modeled-close checks for the same sessions",
    )
    coverage.add_argument(
        "--joint-checks",
        action="store_true",
        help="Count sessions passing all modeled-close checks including opening cash funding",
    )
    coverage.add_argument(
        "--record-preview-sha256",
        help="Publish the pinned window report if its reviewed preview digest matches",
    )
    preview = commands.add_parser("preview-paper-intent", help="Inspect a simulated fill scenario")
    preview.add_argument("name")
    preview.add_argument("order_id", type=UUID)
    preview.add_argument("--as-of", type=datetime.fromisoformat, required=True)
    _paper_scenario_arguments(preview, required=True)
    execution_selection = preview.add_mutually_exclusive_group()
    execution_selection.add_argument(
        "--execution-bar",
        nargs=2,
        metavar=("START", "END"),
        type=datetime.fromisoformat,
        help="Require an exact execution bar interval at the cutoff (aware timestamps)",
    )
    execution_selection.add_argument(
        "--next-nyse-session",
        action="store_true",
        help="Use the first scheduled NYSE session after submission at its first stored receipt",
    )
    preview.add_argument(
        "--at-first-receipt",
        action="store_true",
        help="Run the exact-interval scenario at its earliest stored availability by --as-of",
    )
    preview.add_argument(
        "--check-submission-risk",
        action="store_true",
        help="Also assess risk using inputs known at intent submission",
    )
    preview.add_argument(
        "--require-close-ledger",
        action="store_true",
        help="Reject scenario ledger versions effective or received after the modeled close",
    )
    preview.add_argument(
        "--use-close-marks",
        action="store_true",
        help="Select other holdings' scenario marks as known at close (requires close ledger)",
    )
    preview.add_argument(
        "--require-exclusive-intent",
        action="store_true",
        help="Reject overlapping pending intents in this book in a dual-cutoff NYSE preview",
    )
    preview.add_argument(
        "--submission-balances", type=Path, help="Complete trade-date balance CSV at submission"
    )
    preview.add_argument(
        "--scenario-balances", type=Path, help="Complete trade-date balance CSV at scenario cutoff"
    )
    preview.add_argument(
        "--post-fill-balances", type=Path, help="Complete expected balances after the modeled fill"
    )
    preview.add_argument(
        "--record-preview-sha256",
        help="Publish the reviewed dual-cutoff NYSE scenario if its preview digest matches",
    )
    verify = commands.add_parser(
        "verify-paper-preview", help="Check a saved paper preview against a reviewed SHA-256"
    )
    verify.add_argument("file", type=Path, help="Local receipt or restored copy")
    verify.add_argument("--sha256", required=True, help="Independently retained preview digest")
    simulation_split = commands.add_parser(
        "record-simulated-split", help="Record a reviewed ratio-only split in a simulated book"
    )
    simulation_split.add_argument("name")
    simulation_split.add_argument("listing_id", type=UUID)
    simulation_split.add_argument("new_shares", type=int, help="Numerator of new-for-old ratio")
    simulation_split.add_argument("old_shares", type=int, help="Denominator of new-for-old ratio")
    simulation_split.add_argument("--entry-id", type=UUID, required=True)
    simulation_split.add_argument("--at", type=datetime.fromisoformat, required=True)
    simulation_split.add_argument("--reference", required=True, help="Reviewed split reference")
    simulation_split.add_argument("--confirmed", action="store_true", required=True)
    compare = commands.add_parser("reconcile", help="Compare a complete trade-date balance CSV")
    compare.add_argument("name")
    compare.add_argument("file", type=Path, help="Local UTF-8 balance CSV")
    compare.add_argument("--statement-at", type=datetime.fromisoformat, required=True)
    compare.add_argument("--as-of", type=datetime.fromisoformat, required=True)
    settlements = commands.add_parser(
        "principal-settlements", help="Inspect statement evidence for manual fill principal"
    )
    settlements.add_argument("name")
    settlements.add_argument("--through", type=datetime.fromisoformat, required=True)
    settlements.add_argument("--as-of", type=datetime.fromisoformat, required=True)
    settle = commands.add_parser(
        "record-principal-settlement", help="Record confirmed full principal from a statement"
    )
    settle.add_argument("name")
    settle.add_argument("fill_id", type=UUID)
    settle.add_argument("amount", help="Signed principal excluding fees: buy debit or sell credit")
    settle.add_argument("currency")
    settle.add_argument("--settled-at", type=datetime.fromisoformat, required=True)
    settle.add_argument("--reference", required=True, help="Local statement reference")
    settle.add_argument("--confirmed", action="store_true", required=True)
    settlement_history = commands.add_parser(
        "principal-settlement-revisions", help="Inspect a fill's principal settlement history"
    )
    settlement_history.add_argument("name")
    settlement_history.add_argument("fill_id", type=UUID)
    settlement_history.add_argument("--as-of", type=datetime.fromisoformat, required=True)
    settlement_correction = commands.add_parser(
        "correct-principal-settlement", help="Correct a confirmed settlement date and reference"
    )
    settlement_correction.add_argument("name")
    settlement_correction.add_argument("fill_id", type=UUID)
    settlement_correction.add_argument("--revision-id", type=UUID, required=True)
    settlement_correction.add_argument("--replaces", type=UUID, required=True)
    settlement_correction.add_argument("--settled-at", type=datetime.fromisoformat, required=True)
    settlement_correction.add_argument("--reference", required=True)
    settlement_correction.add_argument("--confirmed", action="store_true", required=True)
    revisions = commands.add_parser("dividend-revisions", help="Inspect a paid dividend's history")
    revisions.add_argument("name")
    revisions.add_argument("entry_id", type=UUID)
    revisions.add_argument("--as-of", type=datetime.fromisoformat)
    correction = commands.add_parser(
        "correct-dividend", help="Record a confirmed amount correction"
    )
    correction.add_argument("name")
    correction.add_argument("entry_id", type=UUID)
    correction.add_argument("gross")
    correction.add_argument("withholding")
    correction.add_argument("currency", help="Original payment currency")
    correction.add_argument("--revision-id", type=UUID, required=True)
    correction.add_argument("--replaces", type=UUID, required=True, help="Reviewed revision ID")
    correction.add_argument("--reference", required=True, help="Correcting statement reference")
    correction.add_argument("--confirmed", action="store_true", required=True)
    split_history = commands.add_parser("split-revisions", help="Inspect a stock split's history")
    split_history.add_argument("name")
    split_history.add_argument("entry_id", type=UUID)
    split_history.add_argument("--as-of", type=datetime.fromisoformat)
    split_correction = commands.add_parser(
        "correct-split", help="Record a confirmed correction to a stock split"
    )
    split_correction.add_argument("name")
    split_correction.add_argument("entry_id", type=UUID)
    _split_amount_arguments(split_correction)
    split_correction.add_argument("--revision-id", type=UUID, required=True)
    split_correction.add_argument("--replaces", type=UUID, required=True)
    split_correction.add_argument("--reference", required=True, help="Local statement reference")
    split_correction.add_argument("--confirmed", action="store_true", required=True)
    fill_history = commands.add_parser("fill-revisions", help="Inspect a recorded fill's history")
    fill_history.add_argument("name")
    fill_history.add_argument("fill_id", type=UUID)
    fill_history.add_argument("--as-of", type=datetime.fromisoformat)
    fill_correction = commands.add_parser(
        "correct-fill", help="Record confirmed replacement fill economics from a statement"
    )
    fill_correction.add_argument("name")
    fill_correction.add_argument("fill_id", type=UUID)
    fill_correction.add_argument("quantity", help="Signed quantity, keeping the trade side")
    fill_correction.add_argument("price", help="Price per share")
    fill_correction.add_argument("currency", help="Original listing currency")
    fill_fee = fill_correction.add_mutually_exclusive_group(required=True)
    fill_fee.add_argument("--fee")
    fill_fee.add_argument("--no-fee", action="store_true")
    fill_correction.add_argument("--fee-currency")
    fill_correction.add_argument("--revision-id", type=UUID, required=True)
    fill_correction.add_argument("--replaces", type=UUID, required=True)
    fill_correction.add_argument("--reference", required=True, help="Local statement reference")
    fill_correction.add_argument("--confirmed", action="store_true", required=True)
    for command in ("show", "entries", "value"):
        read = commands.add_parser(command)
        read.add_argument("name")
        read.add_argument("--as-of", type=datetime.fromisoformat)
        if command == "value":
            read.add_argument("--dataset", required=True)
            read.add_argument("--max-age-hours", type=int, required=True)
    for command in ("cash-flows", "performance"):
        read = commands.add_parser(command)
        read.add_argument("name")
        read.add_argument("--start", type=datetime.fromisoformat, required=True)
        read.add_argument("--end", type=datetime.fromisoformat, required=True)
        read.add_argument("--as-of", type=datetime.fromisoformat, required=True)
        if command == "performance":
            read.add_argument("--currency", required=True)
            read.add_argument("--fx-source", help="Convert to CAD using this stored FX source")
            read.add_argument("--fx-max-age-hours", type=int)
            read.add_argument("--opening-balances", type=Path, help="Complete balance CSV at start")
            read.add_argument("--closing-balances", type=Path, help="Complete balance CSV at end")
            read.add_argument("--dataset", required=True)
            read.add_argument("--max-age-hours", type=int, required=True)
            read.add_argument(
                "--show-inputs",
                action="store_true",
                help="Show endpoint balances, marks, FX observations and external flows as JSON",
            )
    classify = commands.add_parser("classify-cash")
    classify.add_argument("name")
    classify.add_argument("--as-of", type=datetime.fromisoformat, required=True)
    classify.add_argument("--external", type=UUID, action="append", default=[])
    classify.add_argument("--internal", type=UUID, action="append", default=[])
    classify.add_argument("--confirmed", action="store_true", required=True)
    for command in ("cash", "fill", "dividend", "split"):
        write = commands.add_parser(command)
        write.add_argument("name")
        write.add_argument("--at", type=datetime.fromisoformat, required=True)
        write.add_argument(
            "--entry-id",
            type=UUID,
            required=command in ("dividend", "split"),
            help="Reuse this ID on retry",
        )
        if command == "cash":
            write.add_argument("amount", help="Positive deposit or negative withdrawal")
        else:
            write.add_argument("listing_id", type=UUID)
            write.add_argument("instrument_id", type=UUID)
            write.add_argument("symbol")
            write.add_argument("venue")
            if command == "fill":
                write.add_argument("quantity", help="Positive buy or negative sell")
                write.add_argument("price")
                write.add_argument("--fee")
                write.add_argument("--fee-currency")
            elif command == "dividend":
                write.add_argument("gross")
                write.add_argument("withholding")
                write.add_argument("--payment-currency", required=True)
            else:
                _split_amount_arguments(write)
            if command in ("dividend", "split"):
                write.add_argument("--reference", required=True, help="Local statement reference")
                write.add_argument("--confirmed", action="store_true", required=True)
        write.add_argument("currency")
    return parser


def _split_amount_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("new_shares", type=int, help="Numerator of new-for-old ratio")
    parser.add_argument("old_shares", type=int, help="Denominator of new-for-old ratio")
    parser.add_argument("--disposed-shares", help="Post-split fractional shares removed")
    parser.add_argument("--cash-in-lieu", help="Simultaneous observed cash proceeds")
    parser.add_argument("--cash-in-lieu-currency", help="Currency of the proceeds")


def _split_cash_in_lieu(args: argparse.Namespace) -> CashInLieu | None:
    disposed = cast(str | None, args.disposed_shares)
    proceeds = cast(str | None, args.cash_in_lieu)
    payment_code = cast(str | None, args.cash_in_lieu_currency)
    if disposed is None and proceeds is None and payment_code is None:
        return None
    if disposed is None or proceeds is None or payment_code is None:
        raise ValueError("Cash in lieu requires disposed shares, proceeds and currency")
    return CashInLieu(Decimal(disposed), Money(Decimal(proceeds), Currency(payment_code)))


def _entry(args: argparse.Namespace, entry_id: UUID) -> PortfolioEntry:
    currency = Currency(cast(str, args.currency))
    if args.command == "cash":
        amount = Money(Decimal(cast(str, args.amount)), currency)
        if not amount.amount:
            raise ValueError("Cash movement must be nonzero")
        return CashMovement(entry_id, amount)
    listing = Listing(
        ListingId(cast(UUID, args.listing_id)),
        InstrumentId(cast(UUID, args.instrument_id)),
        cast(str, args.symbol),
        cast(str, args.venue),
        currency,
    )
    if args.command == "dividend":
        payment = Currency(cast(str, args.payment_currency))
        return CashDividend(
            entry_id,
            listing,
            Money(Decimal(cast(str, args.gross)), payment),
            Money(Decimal(cast(str, args.withholding)), payment),
            cast(str, args.reference),
        )
    if args.command == "split":
        return StockSplit(
            entry_id,
            listing,
            cast(datetime, args.at),
            cast(int, args.new_shares),
            cast(int, args.old_shares),
            cast(str, args.reference),
            _split_cash_in_lieu(args),
        )
    return Fill(
        entry_id,
        listing,
        Decimal(cast(str, args.quantity)),
        Money(Decimal(cast(str, args.price)), currency),
        _fill_fee(args, currency),
    )


def _fill_fee(args: argparse.Namespace, currency: Currency) -> Money | None:
    fee_text = cast(str | None, args.fee)
    fee_currency = cast(str | None, args.fee_currency)
    if fee_currency is not None and fee_text is None:
        raise ValueError("--fee-currency requires --fee")
    return (
        Money(Decimal(fee_text), Currency(fee_currency or currency.code))
        if fee_text is not None
        else None
    )


def _read_balance_csv(path: Path) -> str:
    def open_nonblocking(name: str, flags: int) -> int:
        return os.open(name, flags | os.O_NONBLOCK)

    try:
        with open(path, encoding="utf-8", newline="", opener=open_nonblocking) as csv_file:
            if not stat.S_ISREG(os.fstat(csv_file.fileno()).st_mode):
                raise ValueError("Balance CSV must be a regular file")
            content = csv_file.read(MAX_BALANCE_CSV_CHARS + 1)
    except (OSError, UnicodeError) as exc:
        raise ValueError("Could not read the UTF-8 balance CSV") from exc
    if len(content) > MAX_BALANCE_CSV_CHARS:
        raise ValueError("Balance CSV exceeds 200000 characters")
    return content


def _run_settlements(args: argparse.Namespace, store: PortfolioStore, portfolio_id: UUID) -> None:
    if args.command == "record-principal-settlement":
        observation = PrincipalSettlement(
            cast(datetime, args.settled_at),
            Money(Decimal(cast(str, args.amount)), Currency(cast(str, args.currency))),
            cast(str, args.reference),
        )
        inserted = store.record_principal_settlement(
            portfolio_id, cast(UUID, args.fill_id), observation
        )
        print("Recorded principal settlement" if inserted else "Principal settlement recorded")
        return
    if args.command == "correct-principal-settlement":
        inserted = store.correct_principal_settlement(
            portfolio_id,
            cast(UUID, args.fill_id),
            cast(UUID, args.revision_id),
            replaces=cast(UUID, args.replaces),
            settled_at=cast(datetime, args.settled_at),
            reference=cast(str, args.reference),
        )
        print("Recorded settlement correction" if inserted else "Settlement correction exists")
        return
    if args.command == "principal-settlement-revisions":
        fill_id = cast(UUID, args.fill_id)
        as_of = utc_timestamp(cast(datetime, args.as_of))
        revisions = store.principal_settlement_revisions(portfolio_id, fill_id, as_of=as_of)
        print(
            json.dumps(
                {
                    "portfolio_id": str(portfolio_id),
                    "fill_id": str(fill_id),
                    "as_of": as_of.isoformat(),
                    "revisions": [
                        {
                            "revision_id": str(record.revision_id),
                            "available_at": record.available_at.isoformat(),
                            "settled_at": record.observation.settled_at.isoformat(),
                            "principal": str(record.observation.principal.amount),
                            "currency": record.observation.principal.currency.code,
                            "reference": record.observation.reference,
                        }
                        for record in revisions
                    ],
                }
            )
        )
        return
    through = utc_timestamp(cast(datetime, args.through))
    as_of = utc_timestamp(cast(datetime, args.as_of))
    rows: list[dict[str, str | None]] = []
    for record in store.principal_settlements(portfolio_id, through=through, as_of=as_of):
        principal = fill_principal(record.fill)
        observation = record.observation
        status = "unknown"
        if observation is not None:
            status = "settled" if observation.settled_at <= through else "settled_later"
        rows.append(
            {
                "fill_id": str(record.fill.entry_id),
                "listing_id": str(record.fill.listing.listing_id),
                "traded_at": record.traded_at.isoformat(),
                "trade_known_at": record.trade_known_at.isoformat(),
                "principal": str(principal.amount),
                "currency": principal.currency.code,
                "status": status,
                "settled_at": observation.settled_at.isoformat() if observation else None,
                "settlement_known_at": (
                    record.settlement_known_at.isoformat() if record.settlement_known_at else None
                ),
                "reference": observation.reference if observation else None,
            }
        )
    print(
        json.dumps(
            {
                "portfolio_id": str(portfolio_id),
                "ledger": "manual",
                "through": through.isoformat(),
                "as_of": as_of.isoformat(),
                "fills": rows,
            }
        )
    )


def _run_dividend_corrections(
    args: argparse.Namespace, store: PortfolioStore, portfolio_id: UUID
) -> None:
    entry_id = cast(UUID, args.entry_id)
    if args.command == "correct-dividend":
        currency = Currency(cast(str, args.currency))
        inserted = store.correct_dividend(
            portfolio_id,
            entry_id,
            cast(UUID, args.revision_id),
            replaces=cast(UUID, args.replaces),
            gross=Money(Decimal(cast(str, args.gross)), currency),
            withholding=Money(Decimal(cast(str, args.withholding)), currency),
            reference=cast(str, args.reference),
        )
        print("Recorded dividend correction" if inserted else "Dividend correction exists")
        return
    now = datetime.now(UTC)
    cutoff = utc_timestamp(cast(datetime | None, args.as_of) or now)
    if cutoff > now:
        raise ValueError("Knowledge cutoff cannot be in the future")
    revisions = store.dividend_revisions(portfolio_id, entry_id, as_of=cutoff)
    print(
        json.dumps(
            {
                "portfolio_id": str(portfolio_id),
                "entry_id": str(entry_id),
                "listing_id": str(revisions[0].dividend.listing.listing_id),
                "effective_at": revisions[0].effective_at.isoformat(),
                "as_of": cutoff.isoformat(),
                "currency": revisions[0].dividend.gross.currency.code,
                "revisions": [
                    {
                        "revision_id": str(record.revision_id),
                        "available_at": record.available_at.isoformat(),
                        "gross": str(record.dividend.gross.amount),
                        "withholding": str(record.dividend.withholding.amount),
                        "reference": record.dividend.reference,
                    }
                    for record in revisions
                ],
            }
        )
    )


def _run_split_corrections(
    args: argparse.Namespace, store: PortfolioStore, portfolio_id: UUID
) -> None:
    entry_id = cast(UUID, args.entry_id)
    if args.command == "correct-split":
        inserted = store.correct_split(
            portfolio_id,
            entry_id,
            cast(UUID, args.revision_id),
            replaces=cast(UUID, args.replaces),
            new_shares=cast(int, args.new_shares),
            old_shares=cast(int, args.old_shares),
            reference=cast(str, args.reference),
            cash_in_lieu=_split_cash_in_lieu(args),
        )
        print("Recorded split correction" if inserted else "Split correction exists")
        return
    now = datetime.now(UTC)
    cutoff = utc_timestamp(cast(datetime | None, args.as_of) or now)
    if cutoff > now:
        raise ValueError("Knowledge cutoff cannot be in the future")
    revisions = store.split_revisions(portfolio_id, entry_id, as_of=cutoff)
    rows: list[dict[str, object]] = []
    for record in revisions:
        split = record.entry
        payment = split.cash_in_lieu
        rows.append(
            {
                "revision_id": str(record.revision_id),
                "available_at": record.available_at.isoformat(),
                "new_shares": split.new_shares,
                "old_shares": split.old_shares,
                "reference": split.reference,
                "disposed_shares": str(payment.shares) if payment else None,
                "cash_in_lieu": str(payment.proceeds.amount) if payment else None,
                "cash_in_lieu_currency": payment.proceeds.currency.code if payment else None,
            }
        )
    print(
        json.dumps(
            {
                "portfolio_id": str(portfolio_id),
                "entry_id": str(entry_id),
                "listing_id": str(revisions[0].entry.listing.listing_id),
                "effective_at": revisions[0].effective_at.isoformat(),
                "as_of": cutoff.isoformat(),
                "revisions": rows,
            }
        )
    )


def _run_fill_corrections(
    args: argparse.Namespace, store: PortfolioStore, portfolio_id: UUID
) -> None:
    fill_id = cast(UUID, args.fill_id)
    if args.command == "correct-fill":
        currency = Currency(cast(str, args.currency))
        inserted = store.correct_fill(
            portfolio_id,
            fill_id,
            cast(UUID, args.revision_id),
            replaces=cast(UUID, args.replaces),
            quantity=Decimal(cast(str, args.quantity)),
            price=Money(Decimal(cast(str, args.price)), currency),
            fee=_fill_fee(args, currency),
            reference=cast(str, args.reference),
        )
        print("Recorded fill correction" if inserted else "Fill correction exists")
        return
    now = datetime.now(UTC)
    cutoff = utc_timestamp(cast(datetime | None, args.as_of) or now)
    if cutoff > now:
        raise ValueError("Knowledge cutoff cannot be in the future")
    revisions = store.fill_revisions(portfolio_id, fill_id, as_of=cutoff)
    original = revisions[0]
    rows: list[dict[str, str | None]] = []
    for record in revisions:
        fill = record.entry
        fee = fill.fee
        rows.append(
            {
                "revision_id": str(record.revision_id),
                "available_at": record.available_at.isoformat(),
                "quantity": str(fill.quantity),
                "price": str(fill.price.amount),
                "fee": str(fee.amount) if fee is not None else None,
                "fee_currency": fee.currency.code if fee is not None else None,
                "reference": record.correction_reference,
            }
        )
    print(
        json.dumps(
            {
                "portfolio_id": str(portfolio_id),
                "fill_id": str(fill_id),
                "listing_id": str(original.entry.listing.listing_id),
                "effective_at": original.effective_at.isoformat(),
                "as_of": cutoff.isoformat(),
                "currency": original.entry.price.currency.code,
                "revisions": rows,
            }
        )
    )


def _paper_risk_report(result: Rehearsal, entries: Sequence[LedgerEntry]) -> dict[str, object]:
    return {
        "marks": [asdict(result.marks[id_]) for id_ in sorted(result.marks)],
        "ledger_entry_ids": [str(row.entry.entry_id) for row in entries],
        "ledger_entry_versions": [
            {
                "entry_id": str(row.entry.entry_id),
                "effective_at": row.effective_at.isoformat(),
                "available_at": row.available_at.isoformat(),
            }
            for row in entries
        ],
        "before_cash": str(result.before.cash.amount),
        "before_equity": str(result.before.equity.amount),
        "before_breaches": result.before.breaches,
        "after_cash": str(result.after.cash.amount),
        "after_equity": str(result.after.equity.amount),
        "after_breaches": result.after.breaches,
    }


def _paper_listing(data: Path, listing_id: ListingId) -> Listing:
    registry = Registry(data / "registry.sqlite", read_only=True)
    for row in registry.listings():
        if row.listing.listing_id == listing_id:
            return row.listing
    raise ValueError("Unknown registered listing ID")


def _paper_balance_check(
    snapshot: PortfolioSnapshot,
    path: Path,
    as_of: datetime,
    *,
    statement_at: datetime | None = None,
) -> dict[str, object]:
    return {
        "as_of": as_of.isoformat(),
        "statement_at": (statement_at or as_of).isoformat(),
        **balance_comparison(reconcile(snapshot, _read_balance_csv(path))),
    }


def _run_paper_preview(
    args: argparse.Namespace,
    data: Path,
    store: PortfolioStore,
    portfolio_id: UUID,
    order_id: UUID,
    cutoff: datetime,
) -> None:
    check_submission = cast(bool, args.check_submission_risk)
    submission_file = cast(Path | None, args.submission_balances)
    scenario_file = cast(Path | None, args.scenario_balances)
    post_fill_file = cast(Path | None, args.post_fill_balances)
    if (submission_file is None) != (scenario_file is None):
        raise ValueError("Provide --submission-balances and --scenario-balances together")
    if post_fill_file is not None and submission_file is None:
        raise ValueError("Post-fill balance checks require both pre-fill balance files")
    if submission_file is not None and not check_submission:
        raise ValueError("Paper balance checks require --check-submission-risk")
    interval = cast(list[datetime] | None, args.execution_bar)
    exact_interval: BarInterval | None = None
    if interval is not None:
        start, end = map(utc_timestamp, interval)
        exact_interval = (start, end)
    dataset = cast(str, args.dataset)
    next_session = cast(bool, args.next_nyse_session)
    expected_digest = cast(str | None, args.record_preview_sha256)
    recordable = next_session and check_submission
    require_close_ledger = cast(bool, args.require_close_ledger)
    use_close_marks = cast(bool, args.use_close_marks)
    require_exclusive_intent = cast(bool, args.require_exclusive_intent)
    if use_close_marks and not require_close_ledger:
        raise ValueError("--use-close-marks requires --require-close-ledger")
    if require_close_ledger and not recordable:
        raise ValueError("--require-close-ledger requires a dual-cutoff NYSE preview")
    if require_exclusive_intent and not recordable:
        raise ValueError("--require-exclusive-intent requires a dual-cutoff NYSE preview")
    if expected_digest is not None and not recordable:
        raise ValueError("Recording requires --next-nyse-session and --check-submission-risk")
    first_receipt = cast(bool, args.at_first_receipt) or next_session
    selection_report: dict[str, object] = {}
    selection = "exact-interval"
    listing: Listing | None = None
    intent_at_lookup = store.paper_intent(portfolio_id, order_id, as_of=cutoff)
    if intent_at_lookup is None:
        raise ValueError("Unknown paper intent at cutoff")
    pinned = intent_at_lookup.intent.scenario
    exclusive_at_submission = pinned is not None and pinned.require_exclusive_intent
    if pinned is not None:
        if not recordable:
            raise ValueError(
                "Pinned scenarios require --next-nyse-session and --check-submission-risk"
            )
        knowledge: PaperKnowledge | None = None
        if pinned.knowledge is not None:
            if use_close_marks:
                knowledge = "close-marks"
            elif require_close_ledger:
                knowledge = "close-ledger"
            else:
                knowledge = "receipt"
        if pinned != _paper_scenario_from_args(
            args, knowledge=knowledge, require_exclusive_intent=exclusive_at_submission
        ):
            raise ValueError("Paper preview inputs differ from the submitted scenario")
    market = BarStore(data / "market.sqlite", read_only=True)
    if first_receipt:
        if exact_interval is None and not next_session:
            raise ValueError("--at-first-receipt requires --execution-bar or --next-nyse-session")
        if exact_interval is None:
            listing = _paper_listing(data, intent_at_lookup.intent.listing_id)
            if listing.venue_mic != "XNYS":
                raise ValueError("--next-nyse-session requires an XNYS listing")
            exact_interval = next_nyse_session(intent_at_lookup.submitted_at)
        selection = (
            "next-nyse-session-first-receipt" if next_session else "exact-interval-first-receipt"
        )
        start, end = exact_interval
        if not intent_at_lookup.submitted_at < start < end <= cutoff:
            raise ValueError("Execution bar must start after submission and end by the cutoff")
        first = market.first_interval_availability(
            dataset, intent_at_lookup.intent.listing_id, exact_interval, as_of=cutoff
        )
        if first is None:
            raise ValueError(
                "Exact execution bar is unavailable in the selected dataset at the cutoff"
            )
        selection_report["execution_bar_lookup_as_of"] = cutoff.isoformat()
        cutoff = first
    record, ledger, submission_ledger = store.paper_preview_inputs(
        portfolio_id,
        order_id,
        as_of=cutoff,
        check_submission=check_submission,
        require_exclusive_intent=require_exclusive_intent,
    )
    if require_exclusive_intent or exclusive_at_submission:
        selection_report["exclusive_intent_window"] = {
            "from": record.submitted_at.isoformat(),
            "through": cutoff.isoformat(),
        }
    holdings_cutoff = cutoff
    if require_close_ledger:
        if exact_interval is None:
            raise ValueError("Close ledger check requires an exact execution interval")
        close = exact_interval[1]
        if any(row.available_at > close for row in ledger):
            raise ValueError(
                "Scenario ledger contains entries or revisions after the modeled close"
            )
        selection_report["ledger_known_and_effective_at_close"] = close.isoformat()
        if use_close_marks:
            holdings_cutoff = close
            selection_report["scenario_holdings_mark_cutoff"] = close.isoformat()
    if listing is None:
        listing = _paper_listing(data, record.intent.listing_id)
    entries = [row.entry for row in ledger]
    submission_entries = [row.entry for row in submission_ledger]
    scenario_snapshot = replay(entries)
    submission_snapshot = replay(submission_entries) if check_submission else None
    listings_by_cutoff = {cutoff: {listing.listing_id}}
    listings_by_cutoff.setdefault(holdings_cutoff, set()).update(
        scenario_snapshot.positions.keys() - {listing.listing_id}
    )
    if submission_snapshot is not None:
        listings_by_cutoff[record.submitted_at] = set(submission_snapshot.positions) | {
            listing.listing_id
        }
    exact_intervals: dict[tuple[datetime, ListingId], BarInterval] = {}
    if exact_interval is not None:
        start, end = exact_interval
        if not record.submitted_at < start < end <= cutoff:
            raise ValueError("Execution bar must start after submission and end by the cutoff")
        exact_intervals[cutoff, listing.listing_id] = exact_interval
        selection_report["execution_bar_selection"] = selection
    marks_by_cutoff = market.latest_marks_at(
        dataset,
        listings_by_cutoff,
        exact_intervals=exact_intervals,
        require_first_receipt=first_receipt,
    )
    scenario_marks = marks_by_cutoff[holdings_cutoff] | marks_by_cutoff[cutoff]
    balance_checks: dict[str, dict[str, object]] = {}
    if (
        submission_file is not None
        and scenario_file is not None
        and submission_snapshot is not None
    ):
        for label, at, snapshot, path in (
            ("submission", record.submitted_at, submission_snapshot, submission_file),
            ("scenario", cutoff, scenario_snapshot, scenario_file),
        ):
            balance_checks[label] = _paper_balance_check(snapshot, path, at)
        if any(comparison["matched"] is False for comparison in balance_checks.values()):
            print(json.dumps({"balance_checks": balance_checks}))
            raise SystemExit(3)
    if exact_interval is not None and listing.listing_id not in scenario_marks:
        raise ValueError("Exact execution bar is unavailable in the selected dataset at the cutoff")
    fee = Money(pinned.fee if pinned is not None else cast(Decimal, args.fee), listing.currency)
    max_age_hours = cast(int, args.max_age_hours)
    max_age = timedelta(hours=max_age_hours)
    slippage_bps = cast(int, args.slippage_bps)
    participation_bps = cast(int, args.max_participation_bps)
    limits = RiskLimits(cast(int, args.max_position_bps), cast(int, args.min_cash_bps))
    result = preview_paper_intent(
        record,
        listing,
        entries,
        scenario_marks,
        as_of=cutoff,
        max_age=max_age,
        fee=fee,
        slippage_bps=slippage_bps,
        max_participation_bps=participation_bps,
        limits=limits,
    )
    if post_fill_file is not None:
        comparison = _paper_balance_check(result.after_snapshot, post_fill_file, cutoff)
        balance_checks["post_fill"] = comparison
        if comparison["matched"] is False:
            print(json.dumps({"balance_checks": balance_checks}))
            raise SystemExit(3)
    fill = result.fills[0]
    submission_report: dict[str, object] = {}
    if check_submission:
        submission = rehearse(
            submission_entries,
            [(listing, record.intent.quantity)],
            marks_by_cutoff[record.submitted_at],
            fee=fee,
            slippage_bps=slippage_bps,
            as_of=record.submitted_at,
            max_age=max_age,
            limits=limits,
        )
        submission_report = {
            "submission_risk": {
                "as_of": record.submitted_at.isoformat(),
                "price": str(submission.fills[0].price.amount),
                **_paper_risk_report(submission, submission_ledger),
            },
            "risk_passed_at_both_cutoffs": not (
                submission.before.breaches
                or submission.after.breaches
                or result.before.breaches
                or result.after.breaches
            ),
        }
    report: dict[str, object] = {
        "method": "paper-intent-adverse-close-v1",
        "portfolio_id": str(portfolio_id),
        "order_id": str(record.intent.order_id),
        "listing_id": str(listing.listing_id),
        "as_of": cutoff.isoformat(),
        "submitted_at": record.submitted_at.isoformat(),
        "expires_at": record.intent.expires_at.isoformat(),
        "dataset": dataset,
        **_paper_risk_report(result, ledger),
        "quantity": str(fill.quantity),
        "price": str(fill.price.amount),
        "currency": listing.currency.code,
        "fee": str(fee.amount),
        "slippage_bps": slippage_bps,
        "max_age_hours": max_age_hours,
        "max_participation_bps": participation_bps,
        "limits": asdict(limits),
        **selection_report,
        **submission_report,
    }
    if pinned is not None:
        report["scenario_inputs_fixed_at"] = record.submitted_at.isoformat()
    if balance_checks:
        report["balance_checks"] = balance_checks
    if pinned is not None and pinned.knowledge is not None:
        report["scenario_knowledge_policy"] = pinned.knowledge
    if recordable:
        if exclusive_at_submission:
            report["exclusive_intent_required_at_submission"] = True
            report["receipt_schema"] = "paper-preview-v8"
        elif require_exclusive_intent:
            report["receipt_schema"] = "paper-preview-v7"
        elif pinned is not None and pinned.knowledge is not None:
            report["receipt_schema"] = "paper-preview-v6"
        elif use_close_marks:
            report["receipt_schema"] = "paper-preview-v5"
        elif require_close_ledger:
            report["receipt_schema"] = "paper-preview-v4"
        elif post_fill_file is not None:
            report["receipt_schema"] = "paper-preview-v3"
        else:
            report["receipt_schema"] = "paper-preview-v2" if balance_checks else "paper-preview-v1"
        _paper_preview_receipt(report, expected_digest)
    print(json.dumps(report, default=str))


def _open_paper_receipt(name: str, flags: int) -> int:
    # Nonblocking open lets us reject a FIFO without waiting for a writer.
    return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def _paper_preview_receipt(report: dict[str, object], expected_digest: str | None) -> None:
    payload = json.dumps(report, sort_keys=True, separators=(",", ":"), default=str) + "\n"
    encoded = payload.encode("utf-8")
    digest = sha256(encoded).hexdigest()
    report["preview_sha256"] = digest
    if expected_digest is None:
        return
    if expected_digest != digest:
        raise ValueError("Paper preview digest mismatch")
    path = Path("artifacts") / "paper-previews" / f"{digest}.json"
    try:
        write_private(path, payload)
    except FileExistsError:
        try:
            with open(path, "rb", opener=_open_paper_receipt) as existing:
                if not stat.S_ISREG(os.fstat(existing.fileno()).st_mode):
                    raise ValueError("Invalid existing paper preview receipt")
                if existing.read(len(encoded) + 1) != encoded:
                    raise ValueError("Existing paper preview receipt differs")
        except OSError:
            raise ValueError("Invalid existing paper preview receipt") from None


def _paper_group_funding(
    result: Rehearsal, order_ids: Sequence[UUID], budget: Money, *, pinned: bool
) -> dict[str, object]:
    opening_cash = result.before.cash.amount
    cash_shortfall = budget.amount > opening_cash
    if cash_shortfall and not pinned:
        raise ValueError("Opening cash budget exceeds trade-date cash at the review cutoff")
    remaining = budget
    steps: list[dict[str, str]] = []
    for order_id, fill in zip(order_ids, result.fills, strict=True):
        # Charge all fees against opening cash, even on sales.
        debit = fill.fee or Money(Decimal(0), budget.currency)
        if fill.quantity > 0:
            debit += fill.price * fill.quantity
        remaining -= debit
        steps.append(
            {
                "order_id": str(order_id),
                "modeled_debit": str(debit.amount),
                "remaining_budget": str(remaining.amount),
            }
        )
    # Debits are nonnegative, so the final balance is also the minimum.
    report: dict[str, object] = {
        "method": "opening-cash-no-sale-credit-v1",
        "opening_budget": str(budget.amount),
        "passed": not cash_shortfall and remaining.amount >= 0,
        "steps": steps,
    }
    if cash_shortfall:
        report["opening_trade_date_cash"] = str(opening_cash)
        report["failure_reason"] = "declared_budget_exceeds_opening_cash"
    return report


class _MissingGroupReceipt(ValueError):
    pass


def _paper_group_costs(
    result: Rehearsal,
    order_ids: Sequence[UUID],
    cutoff: datetime,
    max_age: timedelta,
) -> dict[str, object]:
    zero = Money(Decimal(0), result.before.cash.currency)
    gross_principal = slippage = fees = zero
    steps: list[dict[str, str]] = []
    for order_id, fill in zip(order_ids, result.fills, strict=True):
        mark = mark_price(
            fill.listing, result.marks[fill.listing.listing_id], as_of=cutoff, max_age=max_age
        )
        principal = fill.price * fill.quantity.copy_abs()
        adverse_slippage = (fill.price - mark) * fill.quantity
        fee = fill.fee or zero
        gross_principal += principal
        slippage += adverse_slippage
        fees += fee
        steps.append(
            {
                "order_id": str(order_id),
                "mark_price": str(mark.amount),
                "gross_modeled_principal": str(principal.amount),
                "slippage_cost": str(adverse_slippage.amount),
                "fee": str(fee.amount),
            }
        )
    return {
        "gross_modeled_principal": str(gross_principal.amount),
        "slippage_cost": str(slippage.amount),
        "fees": str(fees.amount),
        "total_modeled_cost": str((slippage + fees).amount),
        "steps": steps,
    }


def _paper_group_first_receipts(
    market: BarStore,
    dataset: str,
    records: Sequence[PaperIntentRecord],
    lookup_cutoff: datetime,
    interval: BarInterval,
) -> dict[ListingId, datetime]:
    if interval[1] > lookup_cutoff:
        raise ValueError("Shared NYSE session must end by the lookup cutoff")
    receipts: dict[ListingId, datetime] = {}
    for record in records:
        listing_id = record.intent.listing_id
        first = market.first_interval_availability(
            dataset, listing_id, interval, as_of=lookup_cutoff
        )
        if first is None:
            raise _MissingGroupReceipt(
                "Exact group execution bar is unavailable by the lookup cutoff"
            )
        receipts[listing_id] = first
    return receipts


def _paper_group_session_marks(
    market: BarStore,
    dataset: str,
    holdings: set[ListingId],
    interval: BarInterval,
    receipts: Mapping[ListingId, datetime],
) -> dict[ListingId, Bar]:
    close = interval[1]
    listings_by_cutoff = {close: holdings - receipts.keys()}
    for listing_id, first in receipts.items():
        listings_by_cutoff.setdefault(first, set()).add(listing_id)
    marks_by_cutoff = market.latest_marks_at(
        dataset,
        listings_by_cutoff,
        exact_intervals={(first, listing_id): interval for listing_id, first in receipts.items()},
        require_first_receipt=True,
    )
    return {
        listing_id: bar for marks in marks_by_cutoff.values() for listing_id, bar in marks.items()
    }


def _review_paper_group(
    data: Path,
    store: PortfolioStore,
    portfolio_id: UUID,
    order_ids: list[UUID],
    cutoff: datetime,
    *,
    in_order: bool,
    opening_cash_budget: Decimal | None,
    common_next_nyse_session: bool,
    plan: PaperGroupPlan | None = None,
    expected_digest: str | None = None,
    at_declaration: bool = False,
    balance_files: tuple[Path, Path] | None = None,
    include_costs: bool = False,
) -> dict[str, object]:
    if at_declaration:
        if plan is None or common_next_nyse_session:
            raise ValueError("Declaration review requires a pinned plan and pre-session marks")
        cutoff = plan.recorded_at
    elif plan is not None and plan.receipt_cutoff is not None and cutoff != plan.receipt_cutoff:
        raise ValueError("Review cutoff must match the declared receipt cutoff")
    if opening_cash_budget is not None and (
        not in_order or not opening_cash_budget.is_finite() or opening_cash_budget < 0
    ):
        raise ValueError("Opening cash budget requires --in-order and a finite nonnegative amount")
    if common_next_nyse_session:
        records = store.paper_group_records(portfolio_id, order_ids, as_of=cutoff)
        ledger: list[LedgerEntry] = []
    else:
        records, ledger = store.paper_group_inputs(portfolio_id, order_ids, as_of=cutoff)
    scenario = records[0].intent.scenario
    if scenario is None or any(record.intent.scenario != scenario for record in records):
        raise ValueError("Group review requires identical pinned scenarios")
    if scenario.require_exclusive_intent:
        raise ValueError("Group review cannot combine exclusive paper intents")
    if common_next_nyse_session and scenario.knowledge != "close-marks":
        raise ValueError("Shared session review requires pinned close-marks policy")
    submissions = {record.intent.listing_id: record.submitted_at for record in records}
    if len(submissions) != len(records):
        raise ValueError("Group review requires distinct target listings")
    registry = Registry(data / "registry.sqlite", read_only=True)
    listings = {row.listing.listing_id: row.listing for row in registry.listings()}
    targets: dict[ListingId, Listing] = {}
    for listing_id in submissions:
        listing = listings.get(listing_id)
        if listing is None or listing.venue_mic != "XNYS":
            raise ValueError("Group review requires registered XNYS listings")
        targets[listing_id] = listing
    if len({listing.instrument_id for listing in targets.values()}) != len(targets):
        raise ValueError("Group review requires distinct target instruments")
    if plan is not None:
        forecasts = dict(plan.forecasts)
        for record in records:
            forecast = forecasts.get(record.intent.order_id)
            if (
                forecast is not None
                and forecast.instrument_id != targets[record.intent.listing_id].instrument_id
            ):
                raise ValueError("Current listing identity conflicts with pinned forecast")

    market = BarStore(data / "market.sqlite", read_only=True)
    session_report: dict[str, object] = {}
    interval: BarInterval | None = None
    receipts: dict[ListingId, datetime] = {}
    if common_next_nyse_session:
        interval = plan.session if plan is not None else common_paper_session(records)
        receipts = _paper_group_first_receipts(market, scenario.dataset, records, cutoff, interval)
        lookup_cutoff = cutoff
        cutoff = max(receipts.values())
        records, ledger = store.paper_group_inputs(portfolio_id, order_ids, as_of=cutoff)
        if any(row.available_at > interval[1] for row in ledger):
            raise ValueError("Group ledger contains entries or revisions after the modeled close")
        session_report = {
            "execution_bar_lookup_as_of": lookup_cutoff.isoformat(),
            "execution_session_start": interval[0].isoformat(),
            "execution_session_end": interval[1].isoformat(),
        }
    if in_order:
        by_id = {record.intent.order_id: record for record in records}
        records = [by_id[order_id] for order_id in order_ids]
    for row in ledger:
        if isinstance(row.entry, StockSplit):
            submitted = submissions.get(row.entry.listing.listing_id)
            if submitted is not None and (
                row.available_at > submitted or row.effective_at >= submitted
            ):
                raise ValueError("Target split obscures group intent share units")
    changes = [(targets[record.intent.listing_id], record.intent.quantity) for record in records]
    entries = [row.entry for row in ledger]
    snapshot = replay(entries)
    if interval is None:
        bars = market.latest_marks(
            scenario.dataset, snapshot.positions.keys() | submissions.keys(), as_of=cutoff
        )
    else:
        bars = _paper_group_session_marks(
            market, scenario.dataset, set(snapshot.positions), interval, receipts
        )
    fee = Money(scenario.fee, changes[0][0].currency)
    max_age = timedelta(hours=scenario.max_age_hours)
    result = rehearse(
        entries,
        changes,
        bars,
        fee=fee,
        slippage_bps=scenario.slippage_bps,
        as_of=cutoff,
        max_age=max_age,
        limits=scenario.limits,
        assess_in_order=in_order,
    )
    proposals: list[dict[str, object]] = []
    volume_passed = True
    for record, fill in zip(records, result.fills, strict=True):
        proposal = _paper_intent_report(record, portfolio_id, cutoff)
        if at_declaration:
            proposal["indicative_price"] = str(fill.price.amount)
        else:
            bar = bars[record.intent.listing_id]
            passed = within_participation(fill.quantity, bar, scenario.max_participation_bps)
            volume_passed &= passed
            proposal.update(
                modeled_price=str(fill.price.amount),
                historical_bar_volume=bar.volume,
                historical_participation_passed=passed,
            )
        proposals.append(proposal)
    sequence: dict[str, object] = {}
    if in_order:
        sequence = {
            "ordered_risk_passed": not (
                result.before.breaches or any(step.breaches for step in result.ordered_risk)
            ),
            "ordered_risk": [
                {
                    "order_id": str(order_id),
                    "cash": str(step.cash.amount),
                    "equity": str(step.equity.amount),
                    "breaches": step.breaches,
                }
                for order_id, step in zip(order_ids, result.ordered_risk, strict=True)
            ],
        }
    if opening_cash_budget is not None:
        sequence["opening_cash_funding"] = _paper_group_funding(
            result, order_ids, Money(opening_cash_budget, fee.currency), pinned=plan is not None
        )
    method = "paper-group-ordered-rehearsal-v1" if in_order else "paper-group-mark-rehearsal-v1"
    if interval is not None:
        method = "paper-group-common-nyse-session-rehearsal-v1"
    if plan is not None:
        method = (
            "paper-group-declaration-risk-v1"
            if at_declaration
            else "paper-group-pinned-nyse-session-rehearsal-v1"
        )
        session_report["group_plan"] = _paper_group_plan_report(plan)
    report: dict[str, object] = {
        "method": method,
        "portfolio_id": str(portfolio_id),
        "as_of": cutoff.isoformat(),
        "currency": fee.currency.code,
        "intents": proposals,
        **_paper_risk_report(result, ledger),
        "before_position_values": {
            str(id_): str(value.amount) for id_, value in sorted(result.before.positions.items())
        },
        "after_position_values": {
            str(id_): str(value.amount) for id_, value in sorted(result.after.positions.items())
        },
        "risk_passed": not (result.before.breaches or result.after.breaches),
        **({} if at_declaration else {"historical_participation_passed": volume_passed}),
        **session_report,
        **sequence,
    }
    if plan is not None:
        report["receipt_schema"] = (
            "paper-group-preview-v2" if plan.forecasts else "paper-group-preview-v1"
        )
        if plan.receipt_cutoff is not None:
            report["receipt_schema"] = "paper-group-preview-v3"
        if at_declaration:
            report["receipt_schema"] = "paper-group-declaration-preview-v1"
        if balance_files is not None:
            assert interval is not None
            scenario_file, post_fill_file = balance_files
            checks = {
                "scenario": _paper_balance_check(
                    snapshot, scenario_file, cutoff, statement_at=interval[1]
                ),
                "post_fill": _paper_balance_check(
                    result.after_snapshot, post_fill_file, cutoff, statement_at=interval[1]
                ),
            }
            if any(check["matched"] is False for check in checks.values()):
                print(json.dumps({"balance_checks": checks}))
                raise SystemExit(3)
            report["balance_checks"] = checks
            report["receipt_schema"] = "paper-group-balance-preview-v1"
        if include_costs:
            report["modeled_execution_costs"] = _paper_group_costs(
                result, order_ids, cutoff, max_age
            )
            report["receipt_schema"] = "paper-group-cost-preview-v1"
        _paper_preview_receipt(report, expected_digest)
    return report


_PaperGroupCoverageStatus = Literal[
    "no_plan",
    "no_fixed_cutoff",
    "cutoff_pending",
    "missing_target_receipt",
    "review_blocked",
    "reviewed",
]


class _PaperGroupCheckSummary(TypedDict):
    risk_passed: bool
    ordered_risk_passed: bool
    opening_cash_funding_passed: bool | None


class _PaperGroupCoverageOutcome(TypedDict):
    status: _PaperGroupCoverageStatus
    plan_id: NotRequired[str]
    receipt_cutoff: NotRequired[str]
    preview_sha256: NotRequired[object]
    risk_passed: NotRequired[bool]
    ordered_risk_passed: NotRequired[bool]
    historical_participation_passed: NotRequired[bool]
    opening_cash_funding_passed: NotRequired[bool | None]


def _paper_group_check_summary(report: dict[str, object]) -> _PaperGroupCheckSummary:
    funding = cast(dict[str, object] | None, report.get("opening_cash_funding"))
    funding_passed = cast(bool, funding["passed"]) if funding is not None else None
    return {
        "risk_passed": cast(bool, report["risk_passed"]),
        "ordered_risk_passed": cast(bool, report["ordered_risk_passed"]),
        "opening_cash_funding_passed": funding_passed,
    }


def _paper_group_coverage_row(
    data: Path,
    store: PortfolioStore,
    portfolio_id: UUID,
    plan: PaperGroupPlan,
    cutoff: datetime,
) -> _PaperGroupCoverageOutcome:
    row: _PaperGroupCoverageOutcome = {"plan_id": str(plan.plan_id), "status": "no_fixed_cutoff"}
    receipt_cutoff = plan.receipt_cutoff
    if receipt_cutoff is None:
        return row
    row["receipt_cutoff"] = receipt_cutoff.isoformat()
    if receipt_cutoff > cutoff:
        row["status"] = "cutoff_pending"
        return row
    try:
        report = _review_paper_group(
            data,
            store,
            portfolio_id,
            list(plan.order_ids),
            receipt_cutoff,
            in_order=True,
            opening_cash_budget=plan.opening_cash_budget,
            common_next_nyse_session=True,
            plan=plan,
        )
    except _MissingGroupReceipt:
        row["status"] = "missing_target_receipt"
        return row
    except (FileNotFoundError, ValueError):
        row["status"] = "review_blocked"
        return row
    row["status"] = "reviewed"
    row["preview_sha256"] = report["preview_sha256"]
    checks = _paper_group_check_summary(report)
    row["risk_passed"] = checks["risk_passed"]
    row["ordered_risk_passed"] = checks["ordered_risk_passed"]
    row["historical_participation_passed"] = cast(bool, report["historical_participation_passed"])
    row["opening_cash_funding_passed"] = checks["opening_cash_funding_passed"]
    return row


_JointCheckStatus = Literal["unreviewed", "failed", "incomplete", "passed"]


def _paper_group_joint_status(outcome: _PaperGroupCoverageOutcome) -> _JointCheckStatus:
    if outcome["status"] != "reviewed":
        return "unreviewed"
    checks = (
        outcome.get("risk_passed"),
        outcome.get("ordered_risk_passed"),
        outcome.get("historical_participation_passed"),
        outcome.get("opening_cash_funding_passed"),
    )
    if any(check is False for check in checks):
        return "failed"
    if all(check is True for check in checks):
        return "passed"
    return "incomplete"


_DeclarationCoverageStatus = Literal["no_plan", "review_blocked", "reviewed"]


class _DeclarationCoverageOutcome(TypedDict):
    status: _DeclarationCoverageStatus
    preview_sha256: NotRequired[object]
    risk_passed: NotRequired[bool]
    ordered_risk_passed: NotRequired[bool]
    opening_cash_funding_passed: NotRequired[bool | None]


def _paper_group_declaration_row(
    data: Path, store: PortfolioStore, portfolio_id: UUID, plan: PaperGroupPlan | None
) -> _DeclarationCoverageOutcome:
    if plan is None:
        return {"status": "no_plan"}
    try:
        report = _review_paper_group(
            data,
            store,
            portfolio_id,
            list(plan.order_ids),
            plan.recorded_at,
            in_order=True,
            opening_cash_budget=plan.opening_cash_budget,
            common_next_nyse_session=False,
            plan=plan,
            at_declaration=True,
        )
    except (FileNotFoundError, ValueError):
        return {"status": "review_blocked"}
    return {
        "status": "reviewed",
        "preview_sha256": report["preview_sha256"],
        **_paper_group_check_summary(report),
    }


def _paper_coverage_window_report(window: PaperCoverageWindow) -> dict[str, str]:
    return {
        "window_id": str(window.window_id),
        "recorded_at": window.recorded_at.isoformat(),
        "start": window.start.isoformat(),
        "end": window.end.isoformat(),
        "as_of": window.report_cutoff.isoformat(),
        "calendar_sha256": window.calendar_sha256,
    }


def _paper_group_coverage(
    args: argparse.Namespace, data: Path, store: PortfolioStore, portfolio_id: UUID
) -> None:
    window_id = cast(UUID | None, args.window)
    end = cast(date | None, args.end)
    as_of = cast(datetime | None, args.as_of)
    expected_digest = cast(str | None, args.record_preview_sha256)
    compare_declaration = bool(args.compare_declaration)
    joint_checks = bool(args.joint_checks)
    declaration: dict[str, object] = {}
    if window_id is None:
        if expected_digest is not None:
            raise ValueError("Recording coverage requires a pinned --window")
        if end is None or as_of is None:
            raise ValueError("Provide --start, --end and --as-of for an explicit coverage range")
        start = cast(date, args.start)
        cutoff = utc_timestamp(as_of)
        sessions = paper_coverage_sessions(start, end, cutoff)
    else:
        if end is not None or as_of is not None:
            raise ValueError("A pinned coverage window supplies its own dates and cutoff")
        window = store.paper_coverage_window(portfolio_id, window_id)
        start, end, cutoff = window.start, window.end, window.report_cutoff
        sessions = window.sessions()
        declaration["coverage_window"] = _paper_coverage_window_report(window)
    plans = store.paper_group_plans(
        portfolio_id,
        start=datetime.combine(start, datetime.min.time(), UTC),
        end=datetime.combine(end + timedelta(days=1), datetime.min.time(), UTC),
        as_of=cutoff,
    )
    plans_by_close = {plan.session[1]: plan for plan in plans}
    scheduled_closes = {close for _, close in sessions}
    if len(plans_by_close) != len(plans) or plans_by_close.keys() - scheduled_closes:
        raise ValueError("Paper group declarations conflict with the current session calendar")
    counts: dict[_PaperGroupCoverageStatus, int] = dict.fromkeys(
        (
            "no_plan",
            "no_fixed_cutoff",
            "cutoff_pending",
            "missing_target_receipt",
            "review_blocked",
            "reviewed",
        ),
        0,
    )
    declaration_counts: dict[_DeclarationCoverageStatus, int] = {
        "no_plan": 0,
        "review_blocked": 0,
        "reviewed": 0,
    }
    joint_counts: dict[_JointCheckStatus, int] = dict.fromkeys(
        ("unreviewed", "failed", "incomplete", "passed"), 0
    )
    transition_labels = {
        (True, True): "pass_to_pass",
        (True, False): "pass_to_fail",
        (False, True): "fail_to_pass",
        (False, False): "fail_to_fail",
    }
    transitions = {
        check: dict.fromkeys(transition_labels.values(), 0)
        for check in ("risk_passed", "ordered_risk_passed", "opening_cash_funding_passed")
    }
    rows: list[dict[str, object]] = []
    for day, close in sessions:
        plan = plans_by_close.get(close)
        outcome: _PaperGroupCoverageOutcome = (
            _paper_group_coverage_row(data, store, portfolio_id, plan, cutoff)
            if plan is not None
            else {"status": "no_plan"}
        )
        counts[outcome["status"]] += 1
        row: dict[str, object] = {
            "session": day.isoformat(),
            "scheduled_close": close.isoformat(),
            **outcome,
        }
        if joint_checks:
            joint_status = _paper_group_joint_status(outcome)
            row["joint_check_status"] = joint_status
            joint_counts[joint_status] += 1
        if compare_declaration:
            preflight = _paper_group_declaration_row(data, store, portfolio_id, plan)
            row["declaration_review"] = preflight
            declaration_counts[preflight["status"]] += 1
            for check, tally in transitions.items():
                before, after = preflight.get(check), outcome.get(check)
                if isinstance(before, bool) and isinstance(after, bool):
                    tally[transition_labels[before, after]] += 1
        rows.append(row)
    report: dict[str, object] = {
        "method": "paper-group-coverage-v1",
        "portfolio_id": str(portfolio_id),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "as_of": cutoff.isoformat(),
        "scheduled_sessions": len(sessions),
        "counts": counts,
        "sessions": rows,
        **declaration,
    }
    if compare_declaration:
        report["method"] = "paper-group-coverage-comparison-v1"
        report["declaration_counts"] = declaration_counts
        report["check_transitions"] = transitions
    if joint_checks:
        report["joint_check_counts"] = joint_counts
    if window_id is not None:
        report["receipt_schema"] = (
            "paper-group-coverage-comparison-preview-v1"
            if compare_declaration
            else "paper-group-coverage-preview-v1"
        )
        if joint_checks:
            report["receipt_schema"] = "paper-group-coverage-joint-preview-v1"
        _paper_preview_receipt(report, expected_digest)
    print(json.dumps(report))


def _paper_group_plan_report(plan: PaperGroupPlan) -> dict[str, object]:
    report: dict[str, object] = {
        "plan_id": str(plan.plan_id),
        "recorded_at": plan.recorded_at.isoformat(),
        "session_open": plan.session[0].isoformat(),
        "session_close": plan.session[1].isoformat(),
        "order_ids": [str(order_id) for order_id in plan.order_ids],
        "opening_cash_budget": (
            str(plan.opening_cash_budget) if plan.opening_cash_budget is not None else None
        ),
    }
    if plan.receipt_cutoff is not None:
        report["receipt_cutoff"] = plan.receipt_cutoff.isoformat()
    if plan.forecasts:
        report["forecast_snapshots"] = [
            {
                "order_id": str(order_id),
                "instrument_id": str(forecast.instrument_id),
                "event_id": str(forecast.event_id),
                "snapshot_day": forecast.day.isoformat(),
                "captured_at": forecast.captured_at.isoformat(),
                "payload_sha256": forecast.payload_sha256,
                "weighted_probability": forecast.weighted_probability,
                "equal_probability": forecast.equal_probability,
            }
            for order_id, forecast in plan.forecasts
        ]
    return report


def _paper_group_forecast_links(
    args: argparse.Namespace, data: Path, store: PortfolioStore, portfolio_id: UUID
) -> dict[UUID, ForecastSnapshotEvidence]:
    selectors = cast(list[list[str]] | None, args.forecast)
    if not selectors:
        return {}
    order_ids = cast(list[UUID], args.order_ids)
    if len(selectors) > len(order_ids):
        raise ValueError("Provide at most one forecast per group intent")
    group_records = store.paper_group_records(portfolio_id, order_ids, as_of=datetime.now(UTC))
    records = {record.intent.order_id: record for record in group_records}
    registry = Registry(data / "registry.sqlite", read_only=True)
    listings = {row.listing.listing_id: row.listing for row in registry.listings()}
    forecast_store = ForecastStore(data / "information.sqlite", read_only=True)
    links: dict[UUID, ForecastSnapshotEvidence] = {}
    for order, event, day in selectors:
        try:
            order_id, event_id = UUID(order), UUID(event)
            utc_day = date.fromisoformat(day)
            if utc_day.isoformat() != day:
                raise ValueError
        except ValueError:
            raise ValueError("Provide forecast order UUID, event UUID and UTC day") from None
        record = records.get(order_id)
        if record is None or order_id in links:
            raise ValueError("Provide distinct forecast links for intents in the group")
        listing = listings.get(record.intent.listing_id)
        if listing is None:
            raise ValueError("Forecast link requires a registered listing")
        links[order_id] = forecast_store.snapshot_evidence(
            event_id, utc_day, listing.instrument_id, as_of=record.submitted_at
        )
    return links


def _audit_modeled_fills(
    args: argparse.Namespace, store: PortfolioStore, portfolio_id: UUID
) -> None:
    receipt_id = cast(UUID, args.receipt_id)
    path = cast(Path | None, args.balance_file)
    statement_at = cast(datetime | None, args.statement_at)
    as_of = cast(datetime | None, args.as_of)
    report: dict[str, object] = {"receipt_id": str(receipt_id), "portfolio_id": str(portfolio_id)}
    balances_matched: bool | None = None
    if path is not None and statement_at is not None and as_of is not None:
        statement_at = utc_timestamp(statement_at)
        as_of = utc_timestamp(as_of)
        results, snapshot = store.audit_modeled_fills_with_snapshot(
            portfolio_id, receipt_id, statement_at=statement_at, as_of=as_of
        )
        comparison = None
        if snapshot is not None:
            comparison = balance_comparison(reconcile(snapshot, _read_balance_csv(path)))
            balances_matched = comparison["matched"] is True
        report.update(
            statement_at=statement_at.isoformat(),
            as_of=as_of.isoformat(),
            balance_comparison=comparison,
        )
    elif path is not None or statement_at is not None or as_of is not None:
        raise ValueError("Supply --balance-file, --statement-at and --as-of together")
    else:
        results = store.audit_modeled_fills(portfolio_id, receipt_id)
    matched = all(status == "matched" for status in results.values())
    report.update(
        matched=matched and balances_matched is not False,
        fills={str(entry_id): status for entry_id, status in results.items()},
    )
    print(json.dumps(report))
    if not matched:
        raise ValueError("Modeled-close receipt and ledger disagree")
    if balances_matched is False:
        raise SystemExit(3)


def _run_paper_intent(
    args: argparse.Namespace, data: Path, store: PortfolioStore, portfolio_id: UUID
) -> None:
    if args.command == "audit-modeled-fills":
        _audit_modeled_fills(args, store, portfolio_id)
        return
    if args.command == "pin-paper-coverage":
        window = store.record_paper_coverage_window(
            portfolio_id,
            cast(UUID, args.window_id),
            cast(date, args.start),
            cast(date, args.end),
            cast(datetime, args.as_of),
        )
        print(
            json.dumps({"portfolio_id": str(portfolio_id), **_paper_coverage_window_report(window)})
        )
        return
    if args.command == "paper-group-coverage":
        _paper_group_coverage(args, data, store, portfolio_id)
        return
    if args.command == "pin-paper-group":
        plan = store.record_paper_group_plan(
            portfolio_id,
            cast(UUID, args.plan_id),
            cast(list[UUID], args.order_ids),
            opening_cash_budget=cast(Decimal | None, args.opening_cash_budget),
            forecasts=_paper_group_forecast_links(args, data, store, portfolio_id),
            receipt_cutoff=cast(datetime | None, args.receipt_cutoff),
        )
        print(json.dumps({"portfolio_id": str(portfolio_id), **_paper_group_plan_report(plan)}))
        return
    if args.command == "review-pinned-paper-group":
        scenario_file = cast(Path | None, args.scenario_balances)
        post_fill_file = cast(Path | None, args.post_fill_balances)
        at_declaration = bool(args.at_declaration)
        include_costs = bool(args.include_costs)
        if include_costs and at_declaration:
            raise ValueError("--include-costs requires a modeled-close group review")
        balance_files: tuple[Path, Path] | None = None
        if scenario_file is not None or post_fill_file is not None:
            if scenario_file is None or post_fill_file is None or at_declaration:
                raise ValueError("Supply both balance files for a modeled-close group review")
            balance_files = (scenario_file, post_fill_file)
        cutoff = utc_timestamp(cast(datetime, args.as_of))
        plan = store.paper_group_plan(portfolio_id, cast(UUID, args.plan_id), as_of=cutoff)
        report = _review_paper_group(
            data,
            store,
            portfolio_id,
            list(plan.order_ids),
            cutoff,
            in_order=True,
            opening_cash_budget=plan.opening_cash_budget,
            common_next_nyse_session=not at_declaration,
            plan=plan,
            expected_digest=cast(str | None, args.record_preview_sha256),
            at_declaration=at_declaration,
            balance_files=balance_files,
            include_costs=include_costs,
        )
        print(json.dumps(report, default=str))
        return
    if args.command == "review-paper-group":
        report = _review_paper_group(
            data,
            store,
            portfolio_id,
            cast(list[UUID], args.order_ids),
            utc_timestamp(cast(datetime, args.as_of)),
            in_order=bool(args.in_order),
            opening_cash_budget=cast(Decimal | None, args.opening_cash_budget),
            common_next_nyse_session=bool(args.common_next_nyse_session),
        )
        print(json.dumps(report, default=str))
        return
    if args.command == "paper-intents":
        cutoff = utc_timestamp(cast(datetime | None, args.as_of) or datetime.now(UTC))
        records = store.paper_intents(portfolio_id, as_of=cutoff)
        print(
            json.dumps(
                {
                    "portfolio_id": str(portfolio_id),
                    "as_of": cutoff.isoformat(),
                    "intents": [
                        _paper_intent_report(record, portfolio_id, cutoff)
                        for record in records
                        if not args.pending_only or record.status == "pending"
                    ],
                }
            )
        )
        return
    order_id = cast(UUID, args.order_id)
    if args.command == "submit-paper-intent":
        listing_id = ListingId(cast(UUID, args.listing_id))
        listing = _paper_listing(data, listing_id)
        scenario_values = (
            args.dataset,
            args.fee,
            args.max_age_hours,
            args.slippage_bps,
            args.max_participation_bps,
            args.max_position_bps,
            args.min_cash_bps,
        )
        scenario = None
        knowledge = cast(PaperKnowledge | None, args.scenario_knowledge)
        require_exclusive_intent = cast(bool, args.require_exclusive_intent)
        if args.pin_scenario:
            if listing.venue_mic != "XNYS":
                raise ValueError("Pinned scenarios require an XNYS listing")
            if not args.unadjusted or any(value is None for value in scenario_values):
                raise ValueError("Provide all scenario inputs and --unadjusted with --pin-scenario")
            scenario = _paper_scenario_from_args(
                args, knowledge=knowledge, require_exclusive_intent=require_exclusive_intent
            )
        elif (
            knowledge is not None
            or require_exclusive_intent
            or args.unadjusted
            or any(value is not None for value in scenario_values)
        ):
            raise ValueError("Scenario inputs on submission require --pin-scenario")
        intent = PaperIntent(
            order_id,
            listing_id,
            Decimal(cast(str, args.quantity)),
            cast(datetime, args.expires_at),
            scenario,
        )
        inserted = store.submit_paper_intent(portfolio_id, intent)
        print("Submitted paper intent" if inserted else "Paper intent already submitted")
        return
    if args.command == "cancel-paper-intent":
        cancelled = store.cancel_paper_intent(portfolio_id, order_id)
        print("Cancelled paper intent" if cancelled else "Paper intent already cancelled")
        return
    cutoff = cast(datetime | None, args.as_of) or datetime.now(UTC)
    if args.command == "preview-paper-intent":
        _run_paper_preview(args, data, store, portfolio_id, order_id, utc_timestamp(cutoff))
        return
    record = store.paper_intent(portfolio_id, order_id, as_of=cutoff)
    if record is None:
        raise ValueError("Unknown paper intent at cutoff")
    print(json.dumps(_paper_intent_report(record, portfolio_id, utc_timestamp(cutoff))))


def _paper_intent_report(
    record: PaperIntentRecord, portfolio_id: UUID, cutoff: datetime
) -> dict[str, object]:
    report: dict[str, object] = {
        "portfolio_id": str(portfolio_id),
        "order_id": str(record.intent.order_id),
        "listing_id": str(record.intent.listing_id),
        "quantity": str(record.intent.quantity),
        "as_of": cutoff.isoformat(),
        "submitted_at": record.submitted_at.isoformat(),
        "expires_at": record.intent.expires_at.isoformat(),
        "cancelled_at": (
            record.cancelled_at.isoformat() if record.cancelled_at is not None else None
        ),
        "status": record.status,
    }
    scenario = record.intent.scenario
    if scenario is not None:
        settings = {**asdict(scenario), "fee": str(scenario.fee)}
        if scenario.knowledge is None:
            del settings["knowledge"]
        if not scenario.require_exclusive_intent:
            del settings["require_exclusive_intent"]
        report["pinned_scenario"] = settings
    return report


def _verify_paper_preview(path: Path, expected: str) -> None:
    if len(expected) != 64 or any(char not in "0123456789abcdef" for char in expected):
        raise ValueError("Expected a lowercase SHA-256 digest")

    try:
        with open(path, "rb", opener=_open_paper_receipt) as receipt:
            if not stat.S_ISREG(os.fstat(receipt.fileno()).st_mode):
                raise ValueError("Paper preview receipt must be a regular file")
            actual = file_digest(receipt, "sha256").hexdigest()
    except OSError:
        raise ValueError("Cannot read paper preview receipt") from None
    if actual != expected:
        raise ValueError("Paper preview digest mismatch")
    print(json.dumps({"preview_sha256": actual, "digest_matches": True}))


def _run(args: argparse.Namespace) -> None:
    command = cast(str, args.command)
    if command == "verify-paper-preview":
        _verify_paper_preview(cast(Path, args.file), cast(str, args.sha256))
        return
    data = Path("data")
    paper_command = command in (
        "audit-modeled-fills",
        "pin-paper-coverage",
        "pin-paper-group",
        "submit-paper-intent",
        "cancel-paper-intent",
        "paper-intent",
        "paper-intents",
        "preview-paper-intent",
        "review-paper-group",
        "review-pinned-paper-group",
        "paper-group-coverage",
    )
    if paper_command and args.ledger != "simulated":
        raise ValueError("Paper commands require --ledger simulated")
    if command == "record-simulated-split" and args.ledger != "simulated":
        raise ValueError("Simulated stock splits require --ledger simulated")
    settlement_command = command in (
        "principal-settlements",
        "record-principal-settlement",
        "principal-settlement-revisions",
        "correct-principal-settlement",
    )
    if settlement_command and args.ledger != "manual":
        raise ValueError("Principal settlement requires --ledger manual")
    dividend_correction = command in ("correct-dividend", "dividend-revisions")
    if dividend_correction and args.ledger != "manual":
        raise ValueError("Dividend corrections require --ledger manual")
    split_correction = command in ("correct-split", "split-revisions")
    if (command == "split" or split_correction) and args.ledger != "manual":
        raise ValueError("Stock splits require --ledger manual")
    fill_correction = command in ("correct-fill", "fill-revisions")
    if fill_correction and args.ledger != "manual":
        raise ValueError("Fill corrections require --ledger manual")
    read_only = command in (
        "audit-modeled-fills",
        "list",
        "show",
        "entries",
        "value",
        "cash-flows",
        "performance",
        "reconcile",
        "principal-settlements",
        "dividend-revisions",
        "split-revisions",
        "fill-revisions",
        "principal-settlement-revisions",
        "paper-intent",
        "paper-intents",
        "preview-paper-intent",
        "review-paper-group",
        "review-pinned-paper-group",
        "paper-group-coverage",
    )
    path = data / f"{args.ledger}-portfolios.sqlite"
    existing_ledger_write = command in (
        "pin-paper-coverage",
        "pin-paper-group",
        "record-simulated-split",
        "submit-paper-intent",
        "cancel-paper-intent",
        "dividend",
        "split",
        "classify-cash",
        "record-principal-settlement",
        "correct-dividend",
        "correct-split",
        "correct-fill",
        "correct-principal-settlement",
    )
    if existing_ledger_write and not path.is_file():
        raise ValueError("Ledger does not exist")
    if not read_only:
        data.mkdir(mode=0o700, exist_ok=True)
    store = PortfolioStore(path, read_only=read_only)
    audit_command = (
        settlement_command
        or dividend_correction
        or split_correction
        or fill_correction
        or paper_command
    )
    if command != "reconcile" and not audit_command:
        print(f"Ledger: {args.ledger}")
    if command == "create":
        book = store.create(cast(str, args.name))
        print(f"{book.name}: {book.portfolio_id}")
        return
    if command == "list":
        for book in store.portfolios():
            print(f"{book.name}: {book.portfolio_id}")
        return
    name = cast(str, args.name)
    book = next((book for book in store.portfolios() if book.name == name), None)
    if book is None:
        raise ValueError("Unknown portfolio name")
    if paper_command:
        _run_paper_intent(args, data, store, book.portfolio_id)
        return
    if command == "record-simulated-split":
        split = StockSplit(
            cast(UUID, args.entry_id),
            _paper_listing(data, ListingId(cast(UUID, args.listing_id))),
            cast(datetime, args.at),
            cast(int, args.new_shares),
            cast(int, args.old_shares),
            cast(str, args.reference),
        )
        inserted = store.record_simulated_split(book.portfolio_id, split)
        print("Recorded" if inserted else "Already recorded")
        return
    if settlement_command:
        _run_settlements(args, store, book.portfolio_id)
        return
    if dividend_correction:
        _run_dividend_corrections(args, store, book.portfolio_id)
        return
    if split_correction:
        _run_split_corrections(args, store, book.portfolio_id)
        return
    if fill_correction:
        _run_fill_corrections(args, store, book.portfolio_id)
        return
    now = datetime.now(UTC)
    if command == "reconcile":
        cutoff = utc_timestamp(cast(datetime, args.as_of))
        statement_at = utc_timestamp(cast(datetime, args.statement_at))
        if not statement_at <= cutoff <= now:
            raise ValueError("Require statement time <= knowledge cutoff <= now")
        report = reconciliation_report(
            store,
            book.portfolio_id,
            _read_balance_csv(cast(Path, args.file)),
            statement_at=statement_at,
            as_of=cutoff,
        )
        print(json.dumps(report))
        if report["matched"] is False:
            raise SystemExit(3)
        return
    if command in ("cash-flows", "performance", "classify-cash"):
        cutoff = utc_timestamp(cast(datetime, args.as_of))
        if cutoff > now:
            raise ValueError("Knowledge cutoff cannot be in the future")
        if command == "classify-cash":
            external = set(cast(list[UUID], args.external))
            internal = set(cast(list[UUID], args.internal))
            if external & internal:
                raise ValueError("Cash classifications must not overlap")
            labels: dict[UUID, CashClass] = {id_: "external" for id_ in external}
            labels.update({id_: "internal" for id_ in internal})
            print(f"Saved labels: {store.classify_cash(book.portfolio_id, labels, as_of=cutoff)}")
            return
        start, end = cast(datetime, args.start), cast(datetime, args.end)
        records, classes = store.entries_with_cash_classes(book.portfolio_id, as_of=cutoff)
        _, period = known_period(records, start, end, cutoff)
        flows = [record for record in period if isinstance(record.entry, CashMovement)]
        print(f"{book.name} | knowledge cutoff: {cutoff.isoformat()}")
        if command == "cash-flows":
            for record in flows:
                entry = record.entry
                if isinstance(entry, CashMovement):
                    print(
                        f"{entry.entry_id} | {record.effective_at.isoformat()} | "
                        f"{entry.amount.amount} {entry.amount.currency.code} | "
                        f"{classes.get(entry.entry_id, 'unclassified')}"
                    )
            return
        opening_file = cast(Path | None, args.opening_balances)
        closing_file = cast(Path | None, args.closing_balances)
        if (opening_file is None) != (closing_file is None):
            raise ValueError("Provide --opening-balances and --closing-balances together")
        market_path = data / "market.sqlite"
        market = BarStore(market_path, read_only=True) if market_path.is_file() else None
        source = cast(str | None, args.fx_source)
        fx_age = cast(int | None, args.fx_max_age_hours)
        if (source is None) != (fx_age is None):
            raise ValueError("Provide --fx-source and --fx-max-age-hours together")
        fx = None
        if source is not None and fx_age is not None:
            fx_path = data / "fx.sqlite"
            fx_store = FxStore(fx_path, read_only=True) if fx_path.is_file() else None
            fx = PerformanceFx(source, timedelta(hours=fx_age), fx_store)
        currency = Currency(cast(str, args.currency))

        def check_balances(snapshots: Mapping[datetime, PortfolioSnapshot]) -> None:
            if opening_file is None or closing_file is None:
                return
            comparisons: dict[str, dict[str, object]] = {}
            for label, at, file in (
                ("opening", utc_timestamp(start), opening_file),
                ("closing", utc_timestamp(end), closing_file),
            ):
                comparisons[label] = {
                    "as_of": cutoff.isoformat(),
                    "statement_at": at.isoformat(),
                    **balance_comparison(reconcile(snapshots[at], _read_balance_csv(file))),
                }
            print(f"  balance_checks: {json.dumps(comparisons)}")
            if any(report["matched"] is False for report in comparisons.values()):
                raise SystemExit(3)

        result, inputs = ledger_performance_with_inputs(
            records,
            market,
            currency=currency,
            dataset=cast(str, args.dataset),
            start=start,
            end=end,
            as_of=cutoff,
            max_age=timedelta(hours=cast(int, args.max_age_hours)),
            fx=fx,
            check_balances=check_balances if opening_file is not None else None,
            external_ids={
                r.entry.entry_id for r in flows if classes.get(r.entry.entry_id) == "external"
            },
            internal_ids={
                r.entry.entry_id for r in flows if classes.get(r.entry.entry_id) == "internal"
            },
        )
        if fx is None:
            print("Single-currency Modified Dietz estimate (unreconciled):")
        else:
            print("CAD Modified Dietz estimate (unreconciled):")
            print(f"  period: ({start.isoformat()}, {end.isoformat()}]")
            print(f"  dataset: {args.dataset} | max mark age hours: {args.max_age_hours}")
            print(f"  FX source: {source} | max FX age hours: {fx_age}")
        for key, value in asdict(result).items():
            print(f"  {key}: {value}")
        if args.show_inputs:
            report = {
                "portfolio_id": str(book.portfolio_id),
                "ledger": args.ledger,
                "as_of": cutoff.isoformat(),
                "currency": currency.code,
                "dataset": args.dataset,
                "max_age_hours": args.max_age_hours,
                "fx_source": source,
                "fx_max_age_hours": fx_age,
                **asdict(inputs),
            }
            encoded = json.dumps(
                report,
                default=lambda value: (
                    value.isoformat() if isinstance(value, datetime) else str(value)
                ),
            )
            print(f"  inputs: {encoded}")
        return
    if command in ("show", "entries", "value"):
        cutoff = cast(datetime | None, args.as_of) or now
        if command == "entries":
            for record in store.entries(book.portfolio_id, as_of=cutoff):
                print(f"{record.effective_at} | known {record.available_at} | {record.entry}")
            return
        snapshot = store.snapshot(book.portfolio_id, as_of=cutoff)
        if command == "value":
            dataset = cast(str, args.dataset)
            age = timedelta(hours=cast(int, args.max_age_hours))
            market_path = data / "market.sqlite"
            market = BarStore(market_path, read_only=True) if market_path.is_file() else None
            totals = stored_value(snapshot, market, dataset=dataset, as_of=cutoff, max_age=age)
            print(f"{book.name} | as of {cutoff.isoformat()} | dataset: {dataset}")
            print("Native-currency marked values (unreconciled):")
            for currency, money in sorted(totals.items(), key=lambda item: item[0].code):
                print(f"  {currency.code}: {money.amount}")
            return
        print(f"{book.name} | as of {cutoff.isoformat()}")
        print("Cash (trade-date, not buying power):")
        for currency, money in sorted(snapshot.cash.items(), key=lambda item: item[0].code):
            print(f"  {currency.code}: {money.amount}")
        print("Positions:")
        for listing_id, quantity in sorted(snapshot.positions.items()):
            listing = snapshot.listings[listing_id]
            print(f"  {listing.symbol} {listing.venue_mic}: {quantity} {listing.currency.code}")
            print(f"    listing {listing_id} | instrument {listing.instrument_id}")
        return
    entry_id = cast(UUID | None, args.entry_id) or uuid4()
    entry = _entry(args, entry_id)
    print(f"Entry ID: {entry_id}", flush=True)
    inserted = store.record(book.portfolio_id, entry, cast(datetime, args.at))
    print("Recorded" if inserted else "Already recorded")


def main(argv: Sequence[str] | None = None) -> None:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        _run(args)
    except (ValueError, DecimalException, sqlite3.Error, OSError, OverflowError) as exc:
        parser.exit(1, f"Portfolio command failed: {exc}\n")
