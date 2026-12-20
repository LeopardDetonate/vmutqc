# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Durable, separate portfolio books with point-in-time accounting."""

import json
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, DecimalException
from hashlib import sha256
from pathlib import Path
from typing import Literal, cast
from uuid import UUID, uuid4, uuid5

from quant_platform.data.calendars import next_nyse_session, session_closes
from quant_platform.domain.instruments import InstrumentId, Listing, ListingId
from quant_platform.domain.market_data import utc_timestamp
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
from quant_platform.predictions import ForecastSnapshotEvidence
from quant_platform.risk import RiskLimits

_SCHEMA = """
CREATE TABLE IF NOT EXISTS portfolios (
    id TEXT PRIMARY KEY NOT NULL,
    name TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS portfolio_entries (
    portfolio_id TEXT NOT NULL REFERENCES portfolios(id),
    entry_id TEXT NOT NULL,
    effective_at TEXT NOT NULL,
    available_at TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (portfolio_id, entry_id)
);
CREATE INDEX IF NOT EXISTS portfolio_cutoff
    ON portfolio_entries (portfolio_id, available_at);
"""


_CREATE_PAPER_INTENTS = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS paper_intents (
    id TEXT PRIMARY KEY NOT NULL,
    portfolio_id TEXT NOT NULL REFERENCES portfolios(id),
    listing_id TEXT NOT NULL,
    quantity TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    submitted_at TEXT NOT NULL,
    cancelled_at TEXT
);
CREATE INDEX IF NOT EXISTS paper_intent_listing ON paper_intents (listing_id);
CREATE TABLE IF NOT EXISTS paper_intent_scenarios_v1 (
    order_id TEXT PRIMARY KEY NOT NULL REFERENCES paper_intents(id),
    dataset TEXT NOT NULL,
    fee TEXT NOT NULL,
    max_age_hours INTEGER NOT NULL,
    slippage_bps INTEGER NOT NULL,
    max_participation_bps INTEGER NOT NULL,
    max_position_bps INTEGER NOT NULL,
    min_cash_bps INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_intent_knowledge_v1 (
    order_id TEXT PRIMARY KEY NOT NULL REFERENCES paper_intent_scenarios_v1(order_id),
    policy TEXT NOT NULL CHECK (policy IN ('receipt', 'close-ledger', 'close-marks'))
);
CREATE TABLE IF NOT EXISTS paper_intent_exclusive_v1 (
    order_id TEXT PRIMARY KEY NOT NULL REFERENCES paper_intent_scenarios_v1(order_id)
);
"""

_PAPER_GROUP_SCHEMA = """CREATE TABLE IF NOT EXISTS paper_group_plans_v1 (
    id TEXT NOT NULL,
    portfolio_id TEXT NOT NULL REFERENCES portfolios(id),
    recorded_at TEXT NOT NULL,
    session_open TEXT NOT NULL,
    session_close TEXT NOT NULL,
    ordered_ids TEXT NOT NULL,
    opening_cash_budget TEXT,
    PRIMARY KEY (portfolio_id, id),
    UNIQUE (portfolio_id, session_open)
)"""

_PAPER_GROUP_CUTOFF_SCHEMA = """CREATE TABLE IF NOT EXISTS paper_group_cutoffs_v1 (
    portfolio_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    receipt_cutoff TEXT NOT NULL,
    PRIMARY KEY (portfolio_id, plan_id),
    FOREIGN KEY (portfolio_id, plan_id) REFERENCES paper_group_plans_v1(portfolio_id, id)
)"""

_PAPER_GROUP_FORECAST_SCHEMA = """CREATE TABLE IF NOT EXISTS paper_group_forecasts_v1 (
    portfolio_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    order_id TEXT NOT NULL REFERENCES paper_intents(id),
    instrument_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    snapshot_day TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    weighted_probability REAL NOT NULL,
    equal_probability REAL NOT NULL,
    PRIMARY KEY (portfolio_id, plan_id, order_id),
    FOREIGN KEY (portfolio_id, plan_id) REFERENCES paper_group_plans_v1(portfolio_id, id)
)"""


_PAPER_COVERAGE_WINDOW_SCHEMA = """CREATE TABLE IF NOT EXISTS paper_coverage_windows_v1 (
    portfolio_id TEXT NOT NULL REFERENCES portfolios(id),
    id TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    start_day TEXT NOT NULL,
    end_day TEXT NOT NULL,
    report_cutoff TEXT NOT NULL,
    calendar_sha256 TEXT NOT NULL,
    PRIMARY KEY (portfolio_id, id)
)"""


PaperKnowledge = Literal["receipt", "close-ledger", "close-marks"]


@dataclass(frozen=True, slots=True)
class PaperScenario:
    """Inputs fixed for the scheduled XNYS first-receipt scenario."""

    dataset: str
    fee: Decimal
    max_age_hours: int
    slippage_bps: int
    max_participation_bps: int
    limits: RiskLimits
    knowledge: PaperKnowledge | None = None
    require_exclusive_intent: bool = False

    def __post_init__(self) -> None:
        if self.knowledge not in (None, "receipt", "close-ledger", "close-marks"):
            raise ValueError("Invalid paper scenario knowledge policy")
        if type(self.require_exclusive_intent) is not bool:
            raise ValueError("Invalid paper scenario exclusivity requirement")
        if not self.dataset or self.dataset != self.dataset.strip():
            raise ValueError("Dataset must be nonempty and have no surrounding whitespace")
        if type(self.fee) is not Decimal or not self.fee.is_finite() or self.fee < 0:
            raise ValueError("Paper scenario fee must be finite and nonnegative")
        if (
            type(self.max_age_hours) is not int
            or not 0 <= self.max_age_hours <= timedelta.max.days * 24 + 23
        ):
            raise ValueError("Invalid paper scenario mark age in hours")
        if type(self.slippage_bps) is not int or not 0 <= self.slippage_bps < 10_000:
            raise ValueError("Slippage must be integer basis points in [0, 10000)")
        if (
            type(self.max_participation_bps) is not int
            or not 1 <= self.max_participation_bps <= 10_000
        ):
            raise ValueError("Maximum participation must be integer basis points in [1, 10000]")


@dataclass(frozen=True, slots=True)
class PaperIntent:
    order_id: UUID
    listing_id: ListingId
    quantity: Decimal  # Positive for buys, negative for sells.
    expires_at: datetime
    scenario: PaperScenario | None = None

    def __post_init__(self) -> None:
        if type(self.quantity) is not Decimal or not self.quantity.is_finite() or not self.quantity:
            raise ValueError("Paper intent quantity must be finite and nonzero")
        object.__setattr__(self, "expires_at", utc_timestamp(self.expires_at))


@dataclass(frozen=True, slots=True)
class PaperIntentRecord:
    intent: PaperIntent
    submitted_at: datetime
    cancelled_at: datetime | None
    status: Literal["pending", "cancelled", "expired"]


@dataclass(frozen=True, slots=True)
class PaperGroupPlan:
    plan_id: UUID
    recorded_at: datetime
    session: tuple[datetime, datetime]
    order_ids: tuple[UUID, ...]
    opening_cash_budget: Decimal | None
    forecasts: tuple[tuple[UUID, ForecastSnapshotEvidence], ...] = ()
    receipt_cutoff: datetime | None = None


def common_paper_session(records: Iterable[PaperIntentRecord]) -> tuple[datetime, datetime]:
    intervals = {next_nyse_session(record.submitted_at) for record in records}
    if len(intervals) != 1:
        raise ValueError("Group intents must share the same next NYSE session")
    return intervals.pop()


def paper_coverage_sessions(
    start: date, end: date, cutoff: datetime
) -> tuple[tuple[date, datetime], ...]:
    if not 0 <= (end - start).days < 92 or end > cutoff.date():
        raise ValueError("Provide an inclusive range of up to 92 days ending by the cutoff date")
    sessions = session_closes("XNYS", start, end)
    if any(close > cutoff for _, close in sessions):
        raise ValueError("All scheduled sessions in the range must have closed by the cutoff")
    return sessions


def _coverage_calendar_digest(sessions: tuple[tuple[date, datetime], ...]) -> str:
    schedule = "\n".join(f"{day.isoformat()} {_timestamp(close)}" for day, close in sessions)
    return sha256(schedule.encode("ascii")).hexdigest()


@dataclass(frozen=True, slots=True)
class PaperCoverageWindow:
    window_id: UUID
    recorded_at: datetime
    start: date
    end: date
    report_cutoff: datetime
    calendar_sha256: str

    def sessions(self) -> tuple[tuple[date, datetime], ...]:
        if self.recorded_at.date() >= self.start:
            raise ValueError("Paper coverage window was not declared before its UTC start date")
        sessions = paper_coverage_sessions(self.start, self.end, self.report_cutoff)
        if not sessions or _coverage_calendar_digest(sessions) != self.calendar_sha256:
            raise ValueError("Current NYSE schedule differs from the pinned coverage window")
        return sessions


_PaperIntentRow = tuple[
    str,
    str,
    str,
    str,
    str,
    str,
    str | None,
    str | None,
    str | None,
    int | None,
    int | None,
    int | None,
    int | None,
    int | None,
    PaperKnowledge | None,
    str | None,
]


def _paper_intent_select(conn: sqlite3.Connection) -> str:
    fields = (
        "SELECT i.portfolio_id, i.id, i.listing_id, i.quantity, i.expires_at, "
        "i.submitted_at, i.cancelled_at, "
    )
    if (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_intent_scenarios_v1'"
        ).fetchone()
        is None
    ):
        return fields + "NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL FROM paper_intents i"
    has_knowledge = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_intent_knowledge_v1'"
    ).fetchone()
    knowledge_field = "k.policy" if has_knowledge is not None else "NULL"
    knowledge_join = (
        " LEFT JOIN paper_intent_knowledge_v1 k ON k.order_id=i.id"
        if has_knowledge is not None
        else ""
    )
    has_exclusive = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_intent_exclusive_v1'"
    ).fetchone()
    exclusive_field = "x.order_id" if has_exclusive is not None else "NULL"
    exclusive_join = (
        " LEFT JOIN paper_intent_exclusive_v1 x ON x.order_id=i.id"
        if has_exclusive is not None
        else ""
    )
    return fields + (
        "s.dataset, s.fee, s.max_age_hours, s.slippage_bps, s.max_participation_bps, "
        f"s.max_position_bps, s.min_cash_bps, {knowledge_field}, {exclusive_field} "
        "FROM paper_intents i LEFT JOIN paper_intent_scenarios_v1 s ON s.order_id=i.id"
        f"{knowledge_join}{exclusive_join}"
    )


def _paper_scenario(row: _PaperIntentRow) -> PaperScenario | None:
    dataset, fee, age, slippage, participation, position, cash, knowledge, exclusive = row[7:]
    if (
        dataset is not None
        and fee is not None
        and age is not None
        and slippage is not None
        and participation is not None
        and position is not None
        and cash is not None
    ):
        return PaperScenario(
            dataset,
            Decimal(fee),
            age,
            slippage,
            participation,
            RiskLimits(position, cash),
            knowledge,
            require_exclusive_intent=exclusive is not None,
        )
    if any(field is not None for field in row[7:]):
        raise ValueError("Incomplete stored paper scenario")
    return None


@dataclass(frozen=True, slots=True)
class Portfolio:
    portfolio_id: UUID
    name: str


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    entry: PortfolioEntry
    effective_at: datetime
    available_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "effective_at", utc_timestamp(self.effective_at))
        object.__setattr__(self, "available_at", utc_timestamp(self.available_at))
        if self.effective_at > self.available_at:
            raise ValueError("Ledger entry cannot be known before it occurs")
        if isinstance(self.entry, StockSplit) and self.entry.effective_at != self.effective_at:
            raise ValueError("Split effective timestamp must match the ledger entry")


def ledger_entry_order(record: LedgerEntry) -> tuple[datetime, bool, datetime, UUID]:
    """Use new share units for fills at the split's effective instant."""
    return (
        record.effective_at,
        not isinstance(record.entry, StockSplit),
        record.available_at,
        record.entry.entry_id,
    )


def _encode(entry: PortfolioEntry, *, correction_reference: str | None = None) -> str:
    if isinstance(entry, CashMovement):
        fields = {
            "kind": "cash",
            "amount": str(entry.amount.amount),
            "currency": entry.amount.currency.code,
        }
    elif isinstance(entry, CashDividend):
        fields = {
            "kind": "dividend",
            "listing_id": str(entry.listing.listing_id),
            "instrument_id": str(entry.listing.instrument_id),
            "symbol": entry.listing.symbol,
            "venue": entry.listing.venue_mic,
            "currency": entry.listing.currency.code,
            "payment_currency": entry.gross.currency.code,
            "gross": str(entry.gross.amount),
            "withholding": str(entry.withholding.amount),
            "reference": entry.reference,
        }
    elif isinstance(entry, StockSplit):
        fields = {
            "kind": "split",
            "listing_id": str(entry.listing.listing_id),
            "instrument_id": str(entry.listing.instrument_id),
            "symbol": entry.listing.symbol,
            "venue": entry.listing.venue_mic,
            "currency": entry.listing.currency.code,
            "new_shares": str(entry.new_shares),
            "old_shares": str(entry.old_shares),
            "reference": entry.reference,
        }
        if entry.cash_in_lieu is not None:
            fields.update(
                kind="split_cash_in_lieu",
                disposed_shares=str(entry.cash_in_lieu.shares),
                cash_in_lieu=str(entry.cash_in_lieu.proceeds.amount),
                cash_in_lieu_currency=entry.cash_in_lieu.proceeds.currency.code,
            )
    else:
        fields = {
            "kind": "fill",
            "listing_id": str(entry.listing.listing_id),
            "instrument_id": str(entry.listing.instrument_id),
            "symbol": entry.listing.symbol,
            "venue": entry.listing.venue_mic,
            "currency": entry.listing.currency.code,
            "quantity": str(entry.quantity),
            "price": str(entry.price.amount),
        }
        if entry.fee is not None:
            fields["fee"] = str(entry.fee.amount)
            fields["fee_currency"] = entry.fee.currency.code
    if correction_reference is not None:
        fields["correction_reference"] = correction_reference
    return json.dumps(fields, sort_keys=True)


def _decode(entry_id: UUID, payload: str, effective_at: datetime) -> PortfolioEntry:
    return _decode_fields(entry_id, cast(dict[str, str], json.loads(payload)), effective_at)


def _decode_fields(
    entry_id: UUID, fields: Mapping[str, str], effective_at: datetime
) -> PortfolioEntry:
    currency = Currency(fields["currency"])
    if fields["kind"] == "cash":
        return CashMovement(entry_id, Money(Decimal(fields["amount"]), currency))
    if fields["kind"] not in ("fill", "dividend", "split", "split_cash_in_lieu"):
        raise ValueError("Unknown ledger entry kind")
    listing = Listing(
        ListingId(UUID(fields["listing_id"])),
        InstrumentId(UUID(fields["instrument_id"])),
        fields["symbol"],
        fields["venue"],
        currency,
    )
    if fields["kind"] == "dividend":
        payment = Currency(fields["payment_currency"])
        return CashDividend(
            entry_id,
            listing,
            Money(Decimal(fields["gross"]), payment),
            Money(Decimal(fields["withholding"]), payment),
            fields["reference"],
        )
    if fields["kind"] in ("split", "split_cash_in_lieu"):
        cash_in_lieu = None
        if fields["kind"] == "split_cash_in_lieu":
            cash_in_lieu = CashInLieu(
                Decimal(fields["disposed_shares"]),
                Money(Decimal(fields["cash_in_lieu"]), Currency(fields["cash_in_lieu_currency"])),
            )
        return StockSplit(
            entry_id,
            listing,
            effective_at,
            int(fields["new_shares"]),
            int(fields["old_shares"]),
            fields["reference"],
            cash_in_lieu,
        )
    fee = (
        Money(Decimal(fields["fee"]), Currency(fields["fee_currency"])) if "fee" in fields else None
    )
    return Fill(
        entry_id,
        listing,
        Decimal(fields["quantity"]),
        Money(Decimal(fields["price"]), currency),
        fee,
    )


def _timestamp(value: datetime) -> str:
    return utc_timestamp(value).isoformat(timespec="microseconds")


def _require_portfolio(conn: sqlite3.Connection, portfolio_id: UUID) -> None:
    if conn.execute("SELECT 1 FROM portfolios WHERE id=?", (str(portfolio_id),)).fetchone() is None:
        raise ValueError("Unknown portfolio ID")


# SQL identifiers are restricted to these internal table names.
_CorrectionTable = Literal["dividend_corrections", "split_corrections", "fill_corrections"]


def _correction_schema(table: _CorrectionTable) -> str:
    return f"""CREATE TABLE IF NOT EXISTS {table} (
    portfolio_id TEXT NOT NULL,
    entry_id TEXT NOT NULL,
    revision_id TEXT NOT NULL,
    available_at TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (portfolio_id, entry_id, available_at),
    UNIQUE (portfolio_id, revision_id),
    FOREIGN KEY (portfolio_id, entry_id) REFERENCES portfolio_entries(portfolio_id, entry_id)
)"""


def _has_corrections(conn: sqlite3.Connection, table: _CorrectionTable) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        is not None
    )


@dataclass(frozen=True, slots=True)
class DividendRevision:
    revision_id: UUID
    dividend: CashDividend
    effective_at: datetime
    available_at: datetime


@dataclass(frozen=True, slots=True)
class EntryRevision[T: (CashDividend, StockSplit, Fill)]:
    revision_id: UUID
    entry: T
    effective_at: datetime
    available_at: datetime
    correction_reference: str | None = None


def _entry_revisions[T: (CashDividend, StockSplit, Fill)](
    conn: sqlite3.Connection,
    portfolio_id: UUID,
    entry_id: UUID,
    cutoff: str,
    table: _CorrectionTable,
    kind: type[T],
    *,
    missing_message: str = "Correction requires a matching entry known in the selected book",
) -> list[EntryRevision[T]]:
    original = cast(
        tuple[str, str, str] | None,
        conn.execute(
            "SELECT effective_at, available_at, payload FROM portfolio_entries "
            "WHERE portfolio_id=? AND entry_id=? AND available_at<=?",
            (str(portfolio_id), str(entry_id), cutoff),
        ).fetchone(),
    )
    if original is None:
        raise ValueError(missing_message)
    effective, available, payload = original
    effective_at = datetime.fromisoformat(effective)
    entry = _decode(entry_id, payload, effective_at)
    if not isinstance(entry, kind):
        raise ValueError(missing_message)
    revisions: list[EntryRevision[T]] = [
        EntryRevision(entry_id, entry, effective_at, datetime.fromisoformat(available))
    ]
    if _has_corrections(conn, table):
        rows = cast(
            list[tuple[str, str, str]],
            conn.execute(
                f"SELECT revision_id, available_at, payload FROM {table} "
                "WHERE portfolio_id=? AND entry_id=? AND available_at<=? ORDER BY available_at",
                (str(portfolio_id), str(entry_id), cutoff),
            ).fetchall(),
        )
        for revision_id, available, payload in rows:
            entry = _decode(entry_id, payload, effective_at)
            if not isinstance(entry, kind):
                raise ValueError("Invalid stored entry correction")
            reference = None
            if isinstance(entry, Fill):
                fields = cast(dict[str, str], json.loads(payload))
                reference = fields["correction_reference"]
            revisions.append(
                EntryRevision(
                    UUID(revision_id),
                    entry,
                    effective_at,
                    datetime.fromisoformat(available),
                    reference,
                )
            )
    return revisions


def _entries(
    conn: sqlite3.Connection,
    portfolio_id: UUID,
    cutoff: str,
    *,
    originals: dict[UUID, LedgerEntry] | None = None,
) -> list[LedgerEntry]:
    key = str(portfolio_id)
    queries: list[str] = []
    tables: tuple[_CorrectionTable, ...] = (
        "dividend_corrections",
        "split_corrections",
        "fill_corrections",
    )
    for table in tables:
        if _has_corrections(conn, table):
            queries.append(
                f"SELECT entry_id, available_at, payload FROM {table} "
                "WHERE portfolio_id=? AND available_at<=?"
            )
    if queries:
        corrections = " UNION ALL ".join(queries)
        cursor = conn.execute(
            f"""WITH known AS (
                SELECT *, ROW_NUMBER() OVER (
                    PARTITION BY entry_id ORDER BY available_at DESC
                ) AS rank
                FROM ({corrections})
            )
            SELECT e.entry_id, e.effective_at, COALESCE(k.available_at, e.available_at),
                   COALESCE(k.payload, e.payload), e.available_at,
                   CASE WHEN k.payload IS NOT NULL THEN e.payload END
            FROM portfolio_entries AS e
            LEFT JOIN known AS k ON k.entry_id=e.entry_id AND k.rank=1
            WHERE e.portfolio_id=? AND e.available_at<=?""",
            (key, cutoff) * (len(queries) + 1),
        )
    else:
        cursor = conn.execute(
            "SELECT entry_id, effective_at, available_at, payload, available_at, NULL "
            "FROM portfolio_entries "
            "WHERE portfolio_id=? AND available_at<=?",
            (key, cutoff),
        )
    rows = cast(list[tuple[str, str, str, str, str, str | None]], cursor.fetchall())
    ordered: list[tuple[tuple[datetime, bool, datetime, UUID], LedgerEntry]] = []
    for id_, effective, available, payload, original_available, original_payload in rows:
        at = datetime.fromisoformat(effective)
        entry = _decode(UUID(id_), payload, at)
        record = LedgerEntry(entry, at, datetime.fromisoformat(available))
        effective_at, after_split, _, entry_id = ledger_entry_order(record)
        # A corrected receipt does not change precedence among same-time events.
        original_receipt = datetime.fromisoformat(original_available)
        order = (effective_at, after_split, original_receipt, entry_id)
        if originals is not None:
            originals[entry_id] = (
                record
                if original_payload is None
                else LedgerEntry(_decode(entry_id, original_payload, at), at, original_receipt)
            )
        ordered.append((order, record))
    ordered.sort(key=lambda item: item[0])
    return [record for _, record in ordered]


@dataclass(frozen=True, slots=True)
class PaperReceipt:
    id: UUID
    portfolio_id: UUID
    request_key: str
    payload: str


MAX_MODELED_FILLS = 50


def modeled_fill_id(receipt_id: UUID, listing_id: ListingId) -> UUID:
    return uuid5(receipt_id, str(listing_id))


@dataclass(frozen=True, slots=True)
class _ModeledFill:
    listing_id: ListingId
    symbol: str
    quantity: Decimal
    price: Money
    fee: Money

    def matches(self, entry: PortfolioEntry) -> bool:
        return (
            isinstance(entry, Fill)
            and entry.listing.listing_id == self.listing_id
            and entry.listing.symbol == self.symbol
            and entry.quantity == self.quantity
            and entry.price == self.price
            and entry.fee == self.fee
        )


def _receipt_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate receipt key")
    return fields


def _receipt_text(fields: Mapping[str, object], key: str, max_length: int) -> str:
    value = fields.get(key)
    if not isinstance(value, str) or not 0 < len(value) <= max_length:
        raise ValueError("Invalid receipt field")
    return value


def _modeled_receipt_fills(receipt: PaperReceipt) -> tuple[str, dict[UUID, _ModeledFill]]:
    try:
        payload = cast(object, json.loads(receipt.payload, object_pairs_hook=_receipt_object))
        if not isinstance(payload, dict):
            raise ValueError("Invalid receipt object")
        fields = cast(dict[str, object], payload)
        if (
            fields.get("mode") != "modeled-close-rehearsal"
            or fields.get("id") != str(receipt.id)
            or fields.get("limits_passed") is not True
        ):
            raise ValueError("Invalid receipt identity or mode")
        at = _timestamp(datetime.fromisoformat(_receipt_text(fields, "as_of", 40)))
        currency = Currency(_receipt_text(fields, "currency", 3))
        raw_fills = fields.get("fills")
        if not isinstance(raw_fills, list):
            raise ValueError("Invalid receipt fills")
        rows = cast(list[object], raw_fills)
        if not 1 <= len(rows) <= MAX_MODELED_FILLS:
            raise ValueError("Invalid receipt fill count")
        fills: dict[UUID, _ModeledFill] = {}
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Invalid receipt fill")
            fill = cast(dict[str, object], row)
            listing_id = ListingId(UUID(_receipt_text(fill, "listing_id", 36)))
            entry_id = modeled_fill_id(receipt.id, listing_id)
            quantity = Decimal(_receipt_text(fill, "quantity", 80))
            price = Money(Decimal(_receipt_text(fill, "price", 160)), currency)
            fee = Money(Decimal(_receipt_text(fill, "fee", 80)), currency)
            symbol = fill.get("symbol")
            if (
                not isinstance(symbol, str)
                or not quantity.is_finite()
                or not quantity
                or price.amount <= 0
                or fee.amount < 0
                or entry_id in fills
            ):
                raise ValueError("Invalid receipt fill economics or identity")
            fills[entry_id] = _ModeledFill(listing_id, symbol, quantity, price, fee)
        if fields.get("entry_ids") != [str(entry_id) for entry_id in fills]:
            raise ValueError("Invalid receipt entry links")
    except (ValueError, DecimalException, OverflowError, RecursionError):
        raise ValueError("Invalid modeled-close receipt") from None
    return at, fills


ModeledFillAudit = dict[UUID, Literal["matched", "missing", "mismatch"]]


def _audit_modeled_rows(
    conn: sqlite3.Connection, portfolio_id: UUID, at: str, fills: Mapping[UUID, _ModeledFill]
) -> ModeledFillAudit:
    results: ModeledFillAudit = {}
    for entry_id, expected in fills.items():
        row = cast(
            tuple[str, str, str] | None,
            conn.execute(
                "SELECT effective_at, available_at, payload FROM portfolio_entries "
                "WHERE portfolio_id=? AND entry_id=?",
                (str(portfolio_id), str(entry_id)),
            ).fetchone(),
        )
        if row is None:
            results[entry_id] = "missing"
            continue
        effective, available, payload = row
        try:
            decoded = cast(object, json.loads(payload, object_pairs_hook=_receipt_object))
            if not isinstance(decoded, dict):
                raise ValueError("Invalid ledger object")
            fields = cast(dict[str, object], decoded)
            if not all(isinstance(value, str) for value in fields.values()):
                raise ValueError("Invalid ledger field")
            entry = _decode_fields(
                entry_id, cast(dict[str, str], fields), datetime.fromisoformat(effective)
            )
        except (
            ValueError,
            TypeError,
            KeyError,
            DecimalException,
            OverflowError,
            RecursionError,
        ):
            results[entry_id] = "mismatch"
            continue
        matches = effective == at == available and expected.matches(entry)
        results[entry_id] = "matched" if matches else "mismatch"
    return results


CashClass = Literal["external", "internal"]
_CASH_CLASS_SCHEMA = """CREATE TABLE IF NOT EXISTS cash_classes (
    portfolio_id TEXT NOT NULL,
    entry_id TEXT NOT NULL,
    available_at TEXT NOT NULL,
    treatment TEXT NOT NULL CHECK(treatment IN ('external','internal')),
    PRIMARY KEY (portfolio_id, entry_id, available_at),
    FOREIGN KEY (portfolio_id, entry_id) REFERENCES portfolio_entries(portfolio_id, entry_id)
)"""


def _cash_classes(
    conn: sqlite3.Connection,
    portfolio_id: UUID,
    cutoff: str,
) -> dict[UUID, CashClass]:
    if (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cash_classes'"
        ).fetchone()
        is None
    ):
        return {}
    rows = cast(
        list[tuple[str, CashClass]],
        conn.execute(
            """WITH known AS (
            SELECT *, ROW_NUMBER() OVER (PARTITION BY entry_id ORDER BY available_at DESC) AS rank
            FROM cash_classes WHERE portfolio_id=? AND available_at<=?
        ) SELECT entry_id, treatment FROM known WHERE rank=1""",
            (str(portfolio_id), cutoff),
        ).fetchall(),
    )
    return {UUID(id_): treatment for id_, treatment in rows}


_PAPER_SCHEMA = """CREATE TABLE IF NOT EXISTS paper_receipts (
    id TEXT PRIMARY KEY NOT NULL,
    portfolio_id TEXT NOT NULL REFERENCES portfolios(id),
    request_key TEXT NOT NULL,
    payload TEXT NOT NULL
)"""


_SETTLEMENT_SCHEMA = """CREATE TABLE IF NOT EXISTS principal_settlements (
    portfolio_id TEXT NOT NULL,
    fill_id TEXT NOT NULL,
    settled_at TEXT NOT NULL,
    available_at TEXT NOT NULL,
    amount TEXT NOT NULL,
    currency TEXT NOT NULL,
    reference TEXT NOT NULL,
    PRIMARY KEY (portfolio_id, fill_id),
    FOREIGN KEY (portfolio_id, fill_id) REFERENCES portfolio_entries(portfolio_id, entry_id)
)"""


_SETTLEMENT_CORRECTION_SCHEMA = """CREATE TABLE IF NOT EXISTS principal_settlement_corrections (
    portfolio_id TEXT NOT NULL,
    fill_id TEXT NOT NULL,
    revision_id TEXT NOT NULL,
    settled_at TEXT NOT NULL,
    available_at TEXT NOT NULL,
    reference TEXT NOT NULL,
    PRIMARY KEY (portfolio_id, fill_id, revision_id),
    UNIQUE (portfolio_id, fill_id, available_at),
    FOREIGN KEY (portfolio_id, fill_id) REFERENCES principal_settlements(portfolio_id, fill_id)
)"""


@dataclass(frozen=True, slots=True)
class PrincipalSettlement:
    """One statement observation of the full signed principal for a fill."""

    settled_at: datetime
    principal: Money
    reference: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "settled_at", utc_timestamp(self.settled_at))
        if (
            not self.reference
            or len(self.reference) > 200
            or self.reference != self.reference.strip()
            or not self.reference.isprintable()
        ):
            raise ValueError("Settlement reference must be 1–200 printable characters, trimmed")


@dataclass(frozen=True, slots=True)
class PrincipalSettlementRevision:
    revision_id: UUID
    observation: PrincipalSettlement
    available_at: datetime


def _settlement_history(
    conn: sqlite3.Connection,
    portfolio_id: UUID,
    cutoff: str,
    *,
    fill_id: UUID | None = None,
) -> dict[UUID, list[PrincipalSettlementRevision]]:
    history: dict[UUID, list[PrincipalSettlementRevision]] = {}
    tables = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('principal_settlements', 'principal_settlement_corrections')"
        )
    }
    if "principal_settlements" not in tables:
        return history
    fill_key = str(fill_id) if fill_id is not None else None
    parameters = (str(portfolio_id), cutoff, fill_key, fill_key)
    originals = cast(
        list[tuple[str, str, str, str, str, str]],
        conn.execute(
            "SELECT fill_id, settled_at, available_at, amount, currency, reference "
            "FROM principal_settlements WHERE portfolio_id=? AND available_at<=? "
            "AND (? IS NULL OR fill_id=?)",
            parameters,
        ).fetchall(),
    )
    for key, at, available, amount, currency, reference in originals:
        entry_id = UUID(key)
        observation = PrincipalSettlement(
            datetime.fromisoformat(at), Money(Decimal(amount), Currency(currency)), reference
        )
        history[entry_id] = [
            PrincipalSettlementRevision(entry_id, observation, datetime.fromisoformat(available))
        ]
    if "principal_settlement_corrections" in tables:
        corrections = cast(
            list[tuple[str, str, str, str, str]],
            conn.execute(
                "SELECT fill_id, revision_id, settled_at, available_at, reference "
                "FROM principal_settlement_corrections WHERE portfolio_id=? AND available_at<=? "
                "AND (? IS NULL OR fill_id=?) ORDER BY available_at",
                parameters,
            ).fetchall(),
        )
        for key, revision, at, available, reference in corrections:
            revisions = history[UUID(key)]
            observation = PrincipalSettlement(
                datetime.fromisoformat(at), revisions[0].observation.principal, reference
            )
            revisions.append(
                PrincipalSettlementRevision(
                    UUID(revision), observation, datetime.fromisoformat(available)
                )
            )
    return history


@dataclass(frozen=True, slots=True)
class PrincipalSettlementRow:
    fill: Fill
    traded_at: datetime
    trade_known_at: datetime
    observation: PrincipalSettlement | None
    settlement_known_at: datetime | None


def fill_principal(fill: Fill) -> Money:
    """Signed cash effect of a fill before fees, in the listing currency."""
    return fill.price * fill.quantity.copy_negate()


class PortfolioStore:
    """Append-only trade-date ledger; use a separate database for simulations."""

    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        self.path = path.resolve()
        self._read_only = read_only
        if read_only:
            if not self.path.is_file():
                raise FileNotFoundError(self.path)
            return
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(self._connect()) as conn, conn:
            conn.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        if self._read_only:
            return sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
        return sqlite3.connect(self.path)

    def create(self, name: str) -> Portfolio:
        if not name or name != name.strip():
            raise ValueError("Portfolio name must be nonempty with no surrounding whitespace")
        portfolio = Portfolio(uuid4(), name)
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO portfolios VALUES (?, ?)", (str(portfolio.portfolio_id), name)
            )
        return portfolio

    def portfolios(self) -> list[Portfolio]:
        with closing(self._connect()) as conn:
            rows = cast(
                list[tuple[str, str]],
                conn.execute("SELECT id, name FROM portfolios ORDER BY name").fetchall(),
            )
        return [Portfolio(UUID(id_), name) for id_, name in rows]

    def append(self, portfolio_id: UUID, entries: Iterable[LedgerEntry]) -> int:
        """Append atomically; identical retries are harmless, conflicts fail."""
        return self._append(portfolio_id, entries, preserve_availability=False)

    def _append(
        self,
        portfolio_id: UUID,
        entries: Iterable[LedgerEntry],
        *,
        preserve_availability: bool,
        allow_simulated_split: bool = False,
        expected: list[LedgerEntry] | None = None,
        receipt: PaperReceipt | None = None,
    ) -> int:
        inserted = 0
        with closing(self._connect()) as conn, conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            _require_portfolio(conn, portfolio_id)
            if receipt is not None:
                conn.execute(_PAPER_SCHEMA)
                if self._confirmed_paper_receipt(
                    conn, portfolio_id, receipt.id, receipt.request_key
                ):
                    return 0
                latest = _timestamp(datetime.max.replace(tzinfo=UTC))
                if _entries(conn, portfolio_id, latest) != expected:
                    raise ValueError("Portfolio changed; preview again before recording")
                at, fills = _modeled_receipt_fills(receipt)
                entries = list(entries)
                if [record.entry.entry_id for record in entries] != list(fills) or any(
                    _timestamp(record.effective_at) != at
                    or _timestamp(record.available_at) != at
                    or not fills[record.entry.entry_id].matches(record.entry)
                    for record in entries
                ):
                    raise ValueError("Modeled-close receipt and proposed fills disagree")
            for record in entries:
                entry = record.entry
                if (
                    isinstance(entry, StockSplit)
                    and self.path.name != "manual-portfolios.sqlite"
                    and not allow_simulated_split
                ):
                    raise ValueError("Stock splits require the manual ledger")
                key = (str(portfolio_id), str(entry.entry_id))
                effective = _timestamp(record.effective_at)
                available = _timestamp(record.available_at)
                payload = _encode(entry)
                result = conn.execute(
                    "INSERT INTO portfolio_entries VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                    (*key, effective, available, payload),
                )
                if result.rowcount == 1:
                    inserted += 1
                    continue
                if receipt is not None:
                    raise ValueError("Paper fill ID already exists; no fills recorded")
                existing = cast(
                    tuple[str, str, str],
                    conn.execute(
                        "SELECT effective_at, available_at, payload FROM portfolio_entries "
                        "WHERE portfolio_id=? AND entry_id=?",
                        key,
                    ).fetchone(),
                )
                if (
                    existing[0] != effective
                    or (not preserve_availability and existing[1] != available)
                    or (preserve_availability and existing[1] > available)
                    or _decode(entry.entry_id, existing[2], record.effective_at) != entry
                ):
                    raise ValueError("Conflicting portfolio entry; original preserved")
            if inserted:
                # Fail before commit if the resulting ledger cannot be replayed.
                latest = _timestamp(datetime.max.replace(tzinfo=UTC))
                replay(record.entry for record in _entries(conn, portfolio_id, latest))
            if receipt is not None:
                if inserted == 0:
                    raise ValueError("Paper decision must add new fills")
                conn.execute(
                    "INSERT INTO paper_receipts VALUES (?, ?, ?, ?)",
                    (str(receipt.id), str(portfolio_id), receipt.request_key, receipt.payload),
                )
        return inserted

    def cash_classes(self, portfolio_id: UUID, *, as_of: datetime) -> dict[UUID, CashClass]:
        with closing(self._connect()) as conn:
            _require_portfolio(conn, portfolio_id)
            return _cash_classes(conn, portfolio_id, _timestamp(as_of))

    def classify_cash(
        self,
        portfolio_id: UUID,
        classifications: dict[UUID, CashClass],
        *,
        as_of: datetime,
    ) -> int:
        """Append explicitly reviewed cash labels, not changes to financial entries.

        A changed label after the user's preview blocks a conflicting save.
        Repeating a save with the same labels is harmless.
        """
        cutoff = _timestamp(as_of)
        inserted = 0
        with closing(self._connect()) as conn, conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            now = _timestamp(datetime.now(UTC))
            if cutoff > now or not classifications:
                raise ValueError("Use a valid prior cutoff and nonempty classifications")
            _require_portfolio(conn, portfolio_id)
            known = {
                r.entry.entry_id
                for r in _entries(conn, portfolio_id, cutoff)
                if isinstance(r.entry, CashMovement)
            }
            if not set(classifications) <= known:
                raise ValueError("Classify only cash movements known at the cutoff in this book")
            conn.execute(_CASH_CLASS_SCHEMA)
            for id_, treatment in classifications.items():
                key = (str(portfolio_id), str(id_))
                latest = cast(
                    tuple[str, CashClass] | None,
                    conn.execute(
                        "SELECT available_at, treatment FROM cash_classes WHERE portfolio_id=? "
                        "AND entry_id=? ORDER BY available_at DESC LIMIT 1",
                        key,
                    ).fetchone(),
                )
                if latest is not None:
                    if latest[1] == treatment:
                        continue
                    if latest[0] > cutoff or latest[0] >= now:
                        raise ValueError("Cash classification changed; load cash movements again")
                conn.execute("INSERT INTO cash_classes VALUES (?, ?, ?, ?)", (*key, now, treatment))
                inserted += 1
        return inserted

    def _require_simulated(self) -> None:
        if self.path.name != "simulated-portfolios.sqlite":
            raise ValueError("Paper decisions require the simulated ledger")

    def submit_paper_intent(self, portfolio_id: UUID, intent: PaperIntent) -> bool:
        """Record a pending intent at actual submission time, with stable ID retries."""
        self._require_simulated()
        order_id = str(intent.order_id)
        expires = _timestamp(intent.expires_at)
        with closing(self._connect()) as conn, conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.executescript(_CREATE_PAPER_INTENTS)
            _require_portfolio(conn, portfolio_id)
            old = cast(
                _PaperIntentRow | None,
                conn.execute(_paper_intent_select(conn) + " WHERE i.id=?", (order_id,)).fetchone(),
            )
            if old is not None:
                existing = self._paper_intent_record(old, old[5])
                if old[0] != str(portfolio_id) or existing.intent != intent:
                    raise ValueError("Conflicting paper intent ID")
                return False
            now = _timestamp(datetime.now(UTC))
            if expires <= now:
                raise ValueError("Paper intent expiry must be after submission")
            conn.execute(
                "INSERT INTO paper_intents "
                "(id, portfolio_id, listing_id, quantity, expires_at, submitted_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    order_id,
                    str(portfolio_id),
                    str(intent.listing_id),
                    str(intent.quantity),
                    expires,
                    now,
                ),
            )
            scenario = intent.scenario
            if scenario is not None:
                conn.execute(
                    "INSERT INTO paper_intent_scenarios_v1 VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        order_id,
                        scenario.dataset,
                        str(scenario.fee),
                        scenario.max_age_hours,
                        scenario.slippage_bps,
                        scenario.max_participation_bps,
                        scenario.limits.max_position_bps,
                        scenario.limits.min_cash_bps,
                    ),
                )
                if scenario.knowledge is not None:
                    conn.execute(
                        "INSERT INTO paper_intent_knowledge_v1 VALUES (?, ?)",
                        (order_id, scenario.knowledge),
                    )
                if scenario.require_exclusive_intent:
                    conn.execute("INSERT INTO paper_intent_exclusive_v1 VALUES (?)", (order_id,))
            return True

    @staticmethod
    def _has_paper_intents(conn: sqlite3.Connection) -> bool:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_intents'"
            ).fetchone()
            is not None
        )

    def paper_intent_references(self, listing_ids: tuple[ListingId, ListingId]) -> bool:
        """Check references before an offline registry repair, including expired intents."""
        self._require_simulated()
        with closing(self._connect()) as conn:
            if not self._has_paper_intents(conn):
                return False
            return (
                conn.execute(
                    "SELECT 1 FROM paper_intents WHERE listing_id IN (?, ?) LIMIT 1",
                    tuple(map(str, listing_ids)),
                ).fetchone()
                is not None
            )

    def cancel_paper_intent(self, portfolio_id: UUID, order_id: UUID) -> bool:
        self._require_simulated()
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._has_paper_intents(conn):
                raise ValueError("Unknown paper intent")
            row = cast(
                tuple[str, str, str | None] | None,
                conn.execute(
                    "SELECT submitted_at, expires_at, cancelled_at FROM paper_intents "
                    "WHERE portfolio_id=? AND id=?",
                    (str(portfolio_id), str(order_id)),
                ).fetchone(),
            )
            if row is None:
                raise ValueError("Unknown paper intent")
            submitted, expires, cancelled = row
            if cancelled is not None:
                return False
            now = _timestamp(datetime.now(UTC))
            if now < submitted:
                raise ValueError("Clock precedes paper intent submission")
            if now >= expires:
                raise ValueError("Paper intent has expired")
            conn.execute(
                "UPDATE paper_intents SET cancelled_at=? WHERE portfolio_id=? AND id=?",
                (now, str(portfolio_id), str(order_id)),
            )
            return True

    def paper_intent(
        self, portfolio_id: UUID, order_id: UUID, *, as_of: datetime
    ) -> PaperIntentRecord | None:
        cutoff = self._paper_cutoff(as_of)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            return self._paper_intent_at(conn, portfolio_id, order_id, cutoff)

    def paper_intents(self, portfolio_id: UUID, *, as_of: datetime) -> list[PaperIntentRecord]:
        """Inventory submitted intents for one simulated book at a fixed cutoff."""
        cutoff = self._paper_cutoff(as_of)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            _require_portfolio(conn, portfolio_id)
            if not self._has_paper_intents(conn):
                return []
            rows = cast(
                list[_PaperIntentRow],
                conn.execute(
                    _paper_intent_select(conn) + " WHERE i.portfolio_id=? AND i.submitted_at<=? "
                    "ORDER BY i.submitted_at, i.id",
                    (str(portfolio_id), cutoff),
                ).fetchall(),
            )
            return [self._paper_intent_record(row, cutoff) for row in rows]

    def paper_preview_inputs(
        self,
        portfolio_id: UUID,
        order_id: UUID,
        *,
        as_of: datetime,
        check_submission: bool,
        require_exclusive_intent: bool = False,
    ) -> tuple[PaperIntentRecord, list[LedgerEntry], list[LedgerEntry]]:
        """Read intent status and the requested ledger vintages from one snapshot."""
        cutoff = self._paper_cutoff(as_of)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            record = self._paper_intent_at(conn, portfolio_id, order_id, cutoff)
            if record is None:
                raise ValueError("Unknown paper intent at cutoff")
            if record.status != "pending":
                raise ValueError("Paper preview requires a pending intent at the cutoff")
            _require_portfolio(conn, portfolio_id)
            scenario = record.intent.scenario
            if scenario is not None and scenario.require_exclusive_intent:
                if not check_submission:
                    raise ValueError("Pinned exclusive scenarios require submission risk checks")
                require_exclusive_intent = True
            if require_exclusive_intent:
                submitted = _timestamp(record.submitted_at)
                overlap = conn.execute(
                    "SELECT 1 FROM paper_intents WHERE portfolio_id=? AND id<>? "
                    "AND submitted_at<=? AND expires_at>? "
                    "AND (cancelled_at IS NULL OR "
                    "(cancelled_at>? AND cancelled_at>submitted_at)) LIMIT 1",
                    (str(portfolio_id), str(order_id), cutoff, submitted, submitted),
                ).fetchone()
                if overlap is not None:
                    raise ValueError("Another paper intent was pending during the scenario window")
            entries = _entries(conn, portfolio_id, cutoff)
            if any(
                isinstance(row.entry, StockSplit)
                and row.entry.listing.listing_id == record.intent.listing_id
                and row.available_at > record.submitted_at
                for row in entries
            ):
                raise ValueError("Target split learned after submission obscures share units")
            submission_entries = (
                _entries(conn, portfolio_id, _timestamp(record.submitted_at))
                if check_submission
                else []
            )
            return record, entries, submission_entries

    @staticmethod
    def _paper_group_plan(
        conn: sqlite3.Connection, portfolio_id: UUID, plan_id: UUID
    ) -> PaperGroupPlan | None:
        if (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_group_plans_v1'"
            ).fetchone()
            is None
        ):
            return None
        row = cast(
            tuple[str, str, str, str, str | None] | None,
            conn.execute(
                "SELECT recorded_at, session_open, session_close, ordered_ids, opening_cash_budget "
                "FROM paper_group_plans_v1 WHERE portfolio_id=? AND id=?",
                (str(portfolio_id), str(plan_id)),
            ).fetchone(),
        )
        if row is None:
            return None
        recorded, start, end, order_ids, budget = row
        ordered = tuple(UUID(value) for value in order_ids.split(","))
        forecasts = PortfolioStore._paper_group_forecasts(conn, portfolio_id, plan_id)
        receipt_cutoff = None
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_group_cutoffs_v1'"
        ).fetchone():
            cutoff_row = cast(
                tuple[str] | None,
                conn.execute(
                    "SELECT receipt_cutoff FROM paper_group_cutoffs_v1 "
                    "WHERE portfolio_id=? AND plan_id=?",
                    (str(portfolio_id), str(plan_id)),
                ).fetchone(),
            )
            if cutoff_row is not None:
                receipt_cutoff = datetime.fromisoformat(cutoff_row[0])
        return PaperGroupPlan(
            plan_id,
            datetime.fromisoformat(recorded),
            (datetime.fromisoformat(start), datetime.fromisoformat(end)),
            ordered,
            Decimal(budget) if budget is not None else None,
            tuple((order_id, forecasts[order_id]) for order_id in ordered if order_id in forecasts),
            receipt_cutoff,
        )

    @staticmethod
    def _paper_group_forecasts(
        conn: sqlite3.Connection, portfolio_id: UUID, plan_id: UUID
    ) -> dict[UUID, ForecastSnapshotEvidence]:
        if (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_group_forecasts_v1'"
            ).fetchone()
            is None
        ):
            return {}
        rows = cast(
            list[tuple[str, str, str, str, str, str, float, float]],
            conn.execute(
                "SELECT order_id, instrument_id, event_id, snapshot_day, captured_at, "
                "payload_sha256, weighted_probability, equal_probability "
                "FROM paper_group_forecasts_v1 WHERE portfolio_id=? AND plan_id=?",
                (str(portfolio_id), str(plan_id)),
            ).fetchall(),
        )
        return {
            UUID(order): ForecastSnapshotEvidence(
                UUID(instrument),
                UUID(event),
                date.fromisoformat(day),
                datetime.fromisoformat(captured),
                digest,
                weighted,
                equal,
            )
            for order, instrument, event, day, captured, digest, weighted, equal in rows
        }

    def paper_group_plan(
        self, portfolio_id: UUID, plan_id: UUID, *, as_of: datetime
    ) -> PaperGroupPlan:
        cutoff = self._paper_cutoff(as_of)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            plan = self._paper_group_plan(conn, portfolio_id, plan_id)
            if plan is None or _timestamp(plan.recorded_at) > cutoff:
                raise ValueError("Unknown paper group plan at cutoff")
            return plan

    def paper_group_plans(
        self, portfolio_id: UUID, *, start: datetime, end: datetime, as_of: datetime
    ) -> tuple[PaperGroupPlan, ...]:
        """Read declarations with session opens in [start, end) in one snapshot."""
        cutoff = self._paper_cutoff(as_of)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            _require_portfolio(conn, portfolio_id)
            if (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_group_plans_v1'"
                ).fetchone()
                is None
            ):
                return ()
            rows = cast(
                list[tuple[str]],
                conn.execute(
                    "SELECT id FROM paper_group_plans_v1 WHERE portfolio_id=? "
                    "AND session_open>=? AND session_open<? AND recorded_at<=? "
                    "ORDER BY session_open",
                    (str(portfolio_id), _timestamp(start), _timestamp(end), cutoff),
                ).fetchall(),
            )
            plans: list[PaperGroupPlan] = []
            for (plan_id,) in rows:
                plan = self._paper_group_plan(conn, portfolio_id, UUID(plan_id))
                if plan is None:
                    raise ValueError("Paper group declaration is missing")
                plans.append(plan)
            return tuple(plans)

    @staticmethod
    def _paper_coverage_window(
        conn: sqlite3.Connection, portfolio_id: UUID, window_id: UUID
    ) -> PaperCoverageWindow | None:
        row = cast(
            tuple[str, str, str, str, str] | None,
            conn.execute(
                "SELECT recorded_at, start_day, end_day, report_cutoff, calendar_sha256 "
                "FROM paper_coverage_windows_v1 WHERE portfolio_id=? AND id=?",
                (str(portfolio_id), str(window_id)),
            ).fetchone(),
        )
        if row is None:
            return None
        recorded, start, end, cutoff, digest = row
        return PaperCoverageWindow(
            window_id,
            utc_timestamp(datetime.fromisoformat(recorded)),
            date.fromisoformat(start),
            date.fromisoformat(end),
            utc_timestamp(datetime.fromisoformat(cutoff)),
            digest,
        )

    def paper_coverage_window(self, portfolio_id: UUID, window_id: UUID) -> PaperCoverageWindow:
        self._require_simulated()
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type='table' AND name='paper_coverage_windows_v1'"
            ).fetchone()
            if exists is not None:
                window = self._paper_coverage_window(conn, portfolio_id, window_id)
                if window is not None:
                    return window
        raise ValueError("Unknown paper coverage window")

    def record_paper_coverage_window(
        self, portfolio_id: UUID, window_id: UUID, start: date, end: date, report_cutoff: datetime
    ) -> PaperCoverageWindow:
        self._require_simulated()
        cutoff = utc_timestamp(report_cutoff)
        with closing(self._connect()) as conn, conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            _require_portfolio(conn, portfolio_id)
            conn.execute(_PAPER_COVERAGE_WINDOW_SCHEMA)
            previous = self._paper_coverage_window(conn, portfolio_id, window_id)
            if previous is not None:
                if (previous.start, previous.end, previous.report_cutoff) != (start, end, cutoff):
                    raise ValueError("Conflicting paper coverage window ID")
                return previous
            sessions = paper_coverage_sessions(start, end, cutoff)
            if not sessions:
                raise ValueError("Paper coverage window must include a scheduled NYSE session")
            now = datetime.now(UTC)
            if start <= now.date():
                raise ValueError("Declare the paper coverage window before its UTC start date")
            digest = _coverage_calendar_digest(sessions)
            conn.execute(
                "INSERT INTO paper_coverage_windows_v1 VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    str(portfolio_id),
                    str(window_id),
                    _timestamp(now),
                    start.isoformat(),
                    end.isoformat(),
                    _timestamp(cutoff),
                    digest,
                ),
            )
            return PaperCoverageWindow(window_id, now, start, end, cutoff, digest)

    def record_paper_group_plan(
        self,
        portfolio_id: UUID,
        plan_id: UUID,
        order_ids: list[UUID],
        *,
        opening_cash_budget: Decimal | None,
        forecasts: Mapping[UUID, ForecastSnapshotEvidence] | None = None,
        receipt_cutoff: datetime | None = None,
    ) -> PaperGroupPlan:
        """Pin the ordered review inputs before the common session opens."""
        self._require_simulated()
        if opening_cash_budget is not None and (
            not opening_cash_budget.is_finite() or opening_cash_budget < 0
        ):
            raise ValueError("Opening cash budget must be finite and nonnegative")
        ordered = tuple(order_ids)
        if receipt_cutoff is not None:
            receipt_cutoff = utc_timestamp(receipt_cutoff)
        forecasts = {} if forecasts is None else forecasts
        if forecasts.keys() - set(ordered):
            raise ValueError("Forecast links must target intents in the group")
        links = tuple(
            (order_id, forecasts[order_id]) for order_id in ordered if order_id in forecasts
        )
        with closing(self._connect()) as conn, conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            _require_portfolio(conn, portfolio_id)
            conn.execute(_PAPER_GROUP_SCHEMA)
            previous = self._paper_group_plan(conn, portfolio_id, plan_id)
            if previous is not None:
                if (
                    previous.order_ids != ordered
                    or previous.opening_cash_budget != opening_cash_budget
                    or previous.forecasts != links
                    or previous.receipt_cutoff != receipt_cutoff
                ):
                    raise ValueError("Conflicting paper group plan ID")
                return previous
            now = datetime.now(UTC)
            records = self._paper_group_records(conn, portfolio_id, order_ids, _timestamp(now))
            for record in records:
                forecast = forecasts.get(record.intent.order_id)
                if forecast is not None and forecast.captured_at > record.submitted_at:
                    raise ValueError("Forecast snapshot must be captured by intent submission")
            scenario = records[0].intent.scenario
            if (
                scenario is None
                or scenario.knowledge != "close-marks"
                or scenario.require_exclusive_intent
                or any(record.intent.scenario != scenario for record in records)
            ):
                raise ValueError("Group plan requires identical nonexclusive pinned close-marks")
            if len({record.intent.listing_id for record in records}) != len(records):
                raise ValueError("Group plan requires distinct target listings")
            session = common_paper_session(records)
            recorded_at = datetime.now(UTC)
            if recorded_at < now or recorded_at >= session[0]:
                raise ValueError("Paper group plan must be recorded before the session opens")
            if any(
                record.status != "pending" or record.intent.expires_at <= session[1]
                for record in records
            ):
                raise ValueError("Group plan requires pending intents expiring after the close")
            if receipt_cutoff is not None and not (
                session[1] <= receipt_cutoff < min(record.intent.expires_at for record in records)
            ):
                raise ValueError("Receipt cutoff must be at or after close and before every expiry")
            if (
                conn.execute(
                    "SELECT 1 FROM paper_group_plans_v1 WHERE portfolio_id=? AND session_open=?",
                    (str(portfolio_id), _timestamp(session[0])),
                ).fetchone()
                is not None
            ):
                raise ValueError("A paper group plan already exists for this book and session")
            conn.execute(
                "INSERT INTO paper_group_plans_v1 VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    str(plan_id),
                    str(portfolio_id),
                    _timestamp(recorded_at),
                    _timestamp(session[0]),
                    _timestamp(session[1]),
                    ",".join(map(str, ordered)),
                    str(opening_cash_budget) if opening_cash_budget is not None else None,
                ),
            )
            if links:
                conn.execute(_PAPER_GROUP_FORECAST_SCHEMA)
                conn.executemany(
                    "INSERT INTO paper_group_forecasts_v1 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            str(portfolio_id),
                            str(plan_id),
                            str(order_id),
                            str(forecast.instrument_id),
                            str(forecast.event_id),
                            forecast.day.isoformat(),
                            _timestamp(forecast.captured_at),
                            forecast.payload_sha256,
                            forecast.weighted_probability,
                            forecast.equal_probability,
                        )
                        for order_id, forecast in links
                    ],
                )
            if receipt_cutoff is not None:
                conn.execute(_PAPER_GROUP_CUTOFF_SCHEMA)
                conn.execute(
                    "INSERT INTO paper_group_cutoffs_v1 VALUES (?, ?, ?)",
                    (str(portfolio_id), str(plan_id), _timestamp(receipt_cutoff)),
                )
            return PaperGroupPlan(
                plan_id, recorded_at, session, ordered, opening_cash_budget, links, receipt_cutoff
            )

    def paper_group_inputs(
        self, portfolio_id: UUID, order_ids: list[UUID], *, as_of: datetime
    ) -> tuple[list[PaperIntentRecord], list[LedgerEntry]]:
        """Read an explicit group of pending intents and their shared ledger vintage."""
        cutoff = self._paper_cutoff(as_of)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            _require_portfolio(conn, portfolio_id)
            records = self._paper_group_records(conn, portfolio_id, order_ids, cutoff)
            if any(record.status != "pending" for record in records):
                raise ValueError("Group review requires pending intents in the selected book")
            return records, _entries(conn, portfolio_id, cutoff)

    def paper_group_records(
        self, portfolio_id: UUID, order_ids: list[UUID], *, as_of: datetime
    ) -> list[PaperIntentRecord]:
        """Locate explicit intent records for historical session selection."""
        cutoff = self._paper_cutoff(as_of)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            _require_portfolio(conn, portfolio_id)
            return self._paper_group_records(conn, portfolio_id, order_ids, cutoff)

    def _paper_group_records(
        self, conn: sqlite3.Connection, portfolio_id: UUID, order_ids: list[UUID], cutoff: str
    ) -> list[PaperIntentRecord]:
        if not 2 <= len(order_ids) <= 20 or len(set(order_ids)) != len(order_ids):
            raise ValueError("Provide 2 to 20 distinct paper intent IDs")
        records: list[PaperIntentRecord] = []
        for order_id in sorted(order_ids):
            record = self._paper_intent_at(conn, portfolio_id, order_id, cutoff)
            if record is None:
                raise ValueError("Group review requires pending intents in the selected book")
            records.append(record)
        return records

    def _paper_cutoff(self, as_of: datetime) -> str:
        self._require_simulated()
        cutoff = _timestamp(as_of)
        if cutoff > _timestamp(datetime.now(UTC)):
            raise ValueError("Paper intent cutoff cannot be in the future")
        return cutoff

    @staticmethod
    def _paper_intent_at(
        conn: sqlite3.Connection, portfolio_id: UUID, order_id: UUID, cutoff: str
    ) -> PaperIntentRecord | None:
        if not PortfolioStore._has_paper_intents(conn):
            return None
        row = cast(
            _PaperIntentRow | None,
            conn.execute(
                _paper_intent_select(conn)
                + " WHERE i.portfolio_id=? AND i.id=? AND i.submitted_at<=?",
                (str(portfolio_id), str(order_id), cutoff),
            ).fetchone(),
        )
        if row is None:
            return None
        return PortfolioStore._paper_intent_record(row, cutoff)

    @staticmethod
    def _paper_intent_record(row: _PaperIntentRow, cutoff: str) -> PaperIntentRecord:
        order_id, listing, quantity, expires, submitted, cancelled = row[1:7]
        status: Literal["pending", "cancelled", "expired"] = "pending"
        known_cancellation = None
        if cancelled is not None and cancelled <= cutoff:
            known_cancellation = datetime.fromisoformat(cancelled)
            status = "cancelled"
        elif expires <= cutoff:
            status = "expired"
        return PaperIntentRecord(
            PaperIntent(
                UUID(order_id),
                ListingId(UUID(listing)),
                Decimal(quantity),
                datetime.fromisoformat(expires),
                _paper_scenario(row),
            ),
            datetime.fromisoformat(submitted),
            known_cancellation,
            status,
        )

    @staticmethod
    def _receipt(conn: sqlite3.Connection, id_: UUID) -> PaperReceipt | None:
        if (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_receipts'"
            ).fetchone()
            is None
        ):
            return None
        row = cast(
            tuple[str, str, str] | None,
            conn.execute(
                "SELECT portfolio_id, request_key, payload FROM paper_receipts WHERE id=?",
                (str(id_),),
            ).fetchone(),
        )
        return PaperReceipt(id_, UUID(row[0]), row[1], row[2]) if row else None

    def paper_receipt(self, id_: UUID) -> PaperReceipt | None:
        self._require_simulated()
        with closing(self._connect()) as conn:
            return self._receipt(conn, id_)

    def confirmed_paper_receipt(
        self, portfolio_id: UUID, receipt_id: UUID, request_key: str
    ) -> PaperReceipt | None:
        """Resolve an exact retry and check its original fill rows in one snapshot."""
        self._require_simulated()
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            return self._confirmed_paper_receipt(conn, portfolio_id, receipt_id, request_key)

    def _confirmed_paper_receipt(
        self, conn: sqlite3.Connection, portfolio_id: UUID, receipt_id: UUID, request_key: str
    ) -> PaperReceipt | None:
        receipt = self._receipt(conn, receipt_id)
        if receipt is not None:
            if receipt.portfolio_id != portfolio_id or receipt.request_key != request_key:
                raise ValueError("Conflicting paper decision ID")
            at, fills = _modeled_receipt_fills(receipt)
            results = _audit_modeled_rows(conn, portfolio_id, at, fills)
            if any(status != "matched" for status in results.values()):
                raise ValueError("Modeled-close receipt and ledger disagree")
        return receipt

    def audit_modeled_fills(self, portfolio_id: UUID, receipt_id: UUID) -> ModeledFillAudit:
        """Compare one committed modeled-close receipt with its original ledger rows."""
        results, _ = self._audit_modeled_fills(portfolio_id, receipt_id)
        return results

    def audit_modeled_fills_with_snapshot(
        self,
        portfolio_id: UUID,
        receipt_id: UUID,
        *,
        statement_at: datetime,
        as_of: datetime,
    ) -> tuple[ModeledFillAudit, PortfolioSnapshot | None]:
        """Replay post-fill balances in the audit transaction when all links match."""
        statement_at = utc_timestamp(statement_at)
        cutoff = self._paper_cutoff(as_of)
        if _timestamp(statement_at) > cutoff:
            raise ValueError("Statement time cannot follow the knowledge cutoff")
        return self._audit_modeled_fills(
            portfolio_id, receipt_id, balance_at=statement_at, balance_cutoff=cutoff
        )

    def _audit_modeled_fills(
        self,
        portfolio_id: UUID,
        receipt_id: UUID,
        *,
        balance_at: datetime | None = None,
        balance_cutoff: str | None = None,
    ) -> tuple[ModeledFillAudit, PortfolioSnapshot | None]:
        self._require_simulated()
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            _require_portfolio(conn, portfolio_id)
            receipt = self._receipt(conn, receipt_id)
            if receipt is None or receipt.portfolio_id != portfolio_id:
                raise ValueError("Unknown modeled-close receipt for this book")
            at, fills = _modeled_receipt_fills(receipt)
            if balance_at is not None and balance_at < datetime.fromisoformat(at):
                raise ValueError("Statement time must include the modeled fills")
            results = _audit_modeled_rows(conn, portfolio_id, at, fills)
            if (
                balance_at is None
                or balance_cutoff is None
                or any(status != "matched" for status in results.values())
            ):
                return results, None
            snapshot = replay(
                record.entry
                for record in _entries(conn, portfolio_id, balance_cutoff)
                if record.effective_at <= balance_at
            )
            return results, snapshot

    def paper_history(self, portfolio_id: UUID) -> list[str]:
        self._require_simulated()
        with closing(self._connect()) as conn:
            _require_portfolio(conn, portfolio_id)
            if (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_receipts'"
                ).fetchone()
                is None
            ):
                return []
            rows = cast(
                list[tuple[str]],
                conn.execute(
                    "SELECT payload FROM paper_receipts WHERE portfolio_id=? "
                    "ORDER BY rowid DESC LIMIT 100",
                    (str(portfolio_id),),
                ).fetchall(),
            )
        return [row[0] for row in rows]

    def record_paper(
        self,
        receipt: PaperReceipt,
        records: list[LedgerEntry],
        expected: list[LedgerEntry],
    ) -> PaperReceipt:
        """Record a simulated decision and its fills in the same transaction."""
        self._require_simulated()
        if not records or any(not isinstance(r.entry, Fill) for r in records):
            raise ValueError("Paper decisions must contain fills")
        self._append(
            receipt.portfolio_id,
            records,
            preserve_availability=False,
            expected=expected,
            receipt=receipt,
        )
        saved = self.paper_receipt(receipt.id)
        if saved is None:
            raise ValueError("Paper receipt missing after commit")
        return saved

    def record_many(
        self,
        portfolio_id: UUID,
        entries: Iterable[tuple[PortfolioEntry, datetime]],
    ) -> int:
        """Record newly observed entries atomically; exact retries retain first availability."""
        now = datetime.now(UTC)
        return self._append(
            portfolio_id,
            (LedgerEntry(entry, at, now) for entry, at in entries),
            preserve_availability=True,
        )

    def record(self, portfolio_id: UUID, entry: PortfolioEntry, effective_at: datetime) -> int:
        return self.record_many(portfolio_id, [(entry, effective_at)])

    def record_simulated_split(self, portfolio_id: UUID, split: StockSplit) -> int:
        """Record a reviewed ratio-only split in the simulated book."""
        self._require_simulated()
        if split.cash_in_lieu is not None:
            raise ValueError("Simulated stock splits require an exact share transformation")
        # Sample the actual receipt time when _append consumes this under its write lock.
        entries = (LedgerEntry(entry, entry.effective_at, datetime.now(UTC)) for entry in (split,))
        return self._append(
            portfolio_id, entries, preserve_availability=True, allow_simulated_split=True
        )

    def dividend_revisions(
        self, portfolio_id: UUID, entry_id: UUID, *, as_of: datetime
    ) -> list[DividendRevision]:
        """Inspect the original observation and every revision known at the cutoff."""
        self._require_manual_dividend_corrections()
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            revisions = _entry_revisions(
                conn,
                portfolio_id,
                entry_id,
                _timestamp(as_of),
                "dividend_corrections",
                CashDividend,
            )
        return [
            DividendRevision(row.revision_id, row.entry, row.effective_at, row.available_at)
            for row in revisions
        ]

    def _require_manual_dividend_corrections(self) -> None:
        if self.path.name != "manual-portfolios.sqlite":
            raise ValueError("Dividend corrections require the manual ledger")

    def correct_dividend(
        self,
        portfolio_id: UUID,
        entry_id: UUID,
        revision_id: UUID,
        *,
        replaces: UUID,
        gross: Money,
        withholding: Money,
        reference: str,
    ) -> bool:
        """Append a statement-backed revision if the reviewed predecessor is still current."""
        self._require_manual_dividend_corrections()
        if not reference.isprintable():
            raise ValueError("Dividend correction reference must be printable")

        def corrected(original: CashDividend) -> CashDividend:
            if gross.currency != original.gross.currency:
                raise ValueError("Dividend correction cannot change the payment currency")
            return replace(original, gross=gross, withholding=withholding, reference=reference)

        return self._correct_entry(
            portfolio_id,
            entry_id,
            revision_id,
            replaces,
            "dividend_corrections",
            CashDividend,
            corrected,
        )

    def _require_manual_split_corrections(self) -> None:
        if self.path.name != "manual-portfolios.sqlite":
            raise ValueError("Split corrections require the manual ledger")

    def split_revisions(
        self, portfolio_id: UUID, entry_id: UUID, *, as_of: datetime
    ) -> list[EntryRevision[StockSplit]]:
        self._require_manual_split_corrections()
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            return _entry_revisions(
                conn, portfolio_id, entry_id, _timestamp(as_of), "split_corrections", StockSplit
            )

    def correct_split(
        self,
        portfolio_id: UUID,
        entry_id: UUID,
        revision_id: UUID,
        *,
        replaces: UUID,
        new_shares: int,
        old_shares: int,
        reference: str,
        cash_in_lieu: CashInLieu | None = None,
    ) -> bool:
        """Restate a split using the original listing, timing and payment convention."""
        self._require_manual_split_corrections()

        def corrected(original: StockSplit) -> StockSplit:
            previous = original.cash_in_lieu
            if (previous is None) != (cash_in_lieu is None):
                raise ValueError("Split correction cannot add or remove cash in lieu")
            if (
                previous is not None
                and cash_in_lieu is not None
                and previous.proceeds.currency != cash_in_lieu.proceeds.currency
            ):
                raise ValueError("Split correction cannot change the payment currency")
            return replace(
                original,
                new_shares=new_shares,
                old_shares=old_shares,
                reference=reference,
                cash_in_lieu=cash_in_lieu,
            )

        return self._correct_entry(
            portfolio_id,
            entry_id,
            revision_id,
            replaces,
            "split_corrections",
            StockSplit,
            corrected,
        )

    def _require_manual_fill_corrections(self) -> None:
        if self.path.name != "manual-portfolios.sqlite":
            raise ValueError("Fill corrections require the manual ledger")

    def fill_revisions(
        self, portfolio_id: UUID, fill_id: UUID, *, as_of: datetime
    ) -> list[EntryRevision[Fill]]:
        self._require_manual_fill_corrections()
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            return _entry_revisions(
                conn, portfolio_id, fill_id, _timestamp(as_of), "fill_corrections", Fill
            )

    def correct_fill(
        self,
        portfolio_id: UUID,
        fill_id: UUID,
        revision_id: UUID,
        *,
        replaces: UUID,
        quantity: Decimal,
        price: Money,
        fee: Money | None,
        reference: str,
    ) -> bool:
        """Correct an executed fill without changing its identity, time or side."""
        self._require_manual_fill_corrections()
        if (
            not 1 <= len(reference) <= 200
            or reference.strip() != reference
            or not reference.isprintable()
        ):
            raise ValueError("Use a trimmed fill reference of 1–200 printable characters")

        def corrected(original: Fill) -> Fill:
            fill = replace(original, quantity=quantity, price=price, fee=fee)
            if fill.quantity.is_signed() != original.quantity.is_signed():
                raise ValueError("Fill correction cannot change the trade side")
            return fill

        return self._correct_entry(
            portfolio_id,
            fill_id,
            revision_id,
            replaces,
            "fill_corrections",
            Fill,
            corrected,
            correction_reference=reference,
        )

    def _correct_entry[T: (CashDividend, StockSplit, Fill)](
        self,
        portfolio_id: UUID,
        entry_id: UUID,
        revision_id: UUID,
        replaces: UUID,
        table: _CorrectionTable,
        kind: type[T],
        correct: Callable[[T], T],
        *,
        correction_reference: str | None = None,
    ) -> bool:
        if revision_id in (entry_id, replaces):
            raise ValueError("Correction requires a distinct revision ID")
        with closing(self._connect()) as conn, conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            now = datetime.now(UTC)
            cutoff = _timestamp(now)
            latest = _timestamp(datetime.max.replace(tzinfo=UTC))
            revisions = _entry_revisions(conn, portfolio_id, entry_id, latest, table, kind)
            original = revisions[0]
            if original.available_at > now:
                raise ValueError("Correction requires a matching entry known in the selected book")
            corrected = correct(original.entry)
            for previous, existing in zip(revisions[:-1], revisions[1:], strict=True):
                if existing.revision_id == revision_id:
                    if (
                        previous.revision_id != replaces
                        or existing.entry != corrected
                        or existing.correction_reference != correction_reference
                    ):
                        raise ValueError("Conflicting entry revision ID")
                    return False
            current = revisions[-1]
            if current.revision_id != replaces:
                raise ValueError("Entry revision changed; review the current revision")
            if current.available_at >= now:
                raise ValueError("Correction receipt must follow the prior receipt")
            if isinstance(corrected, Fill):
                history = _settlement_history(conn, portfolio_id, latest, fill_id=entry_id)
                settlements = history.get(entry_id)
                if settlements and settlements[0].observation.principal != fill_principal(
                    corrected
                ):
                    raise ValueError("Fill correction conflicts with recorded settlement principal")
            conn.execute(_correction_schema(table))
            payload = _encode(corrected, correction_reference=correction_reference)
            result = conn.execute(
                f"INSERT INTO {table} VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(portfolio_id, revision_id) DO NOTHING",
                (str(portfolio_id), str(entry_id), str(revision_id), cutoff, payload),
            )
            if result.rowcount != 1:
                raise ValueError("Conflicting entry revision ID")
            replay(record.entry for record in _entries(conn, portfolio_id, latest))
        return True

    def _require_manual_settlements(self) -> None:
        if self.path.name != "manual-portfolios.sqlite":
            raise ValueError("Principal settlement requires the manual ledger")

    def record_principal_settlement(
        self, portfolio_id: UUID, fill_id: UUID, observation: PrincipalSettlement
    ) -> bool:
        """Record matching statement evidence once. Exact retries keep first availability."""
        self._require_manual_settlements()
        key = (str(portfolio_id), str(fill_id))
        with closing(self._connect()) as conn, conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            now = _timestamp(datetime.now(UTC))
            settled_at = _timestamp(observation.settled_at)
            latest = _timestamp(datetime.max.replace(tzinfo=UTC))
            fill_revision = _entry_revisions(
                conn,
                portfolio_id,
                fill_id,
                latest,
                "fill_corrections",
                Fill,
                missing_message="Settlement requires a known fill in the selected book",
            )[-1]
            if _timestamp(fill_revision.available_at) > now:
                raise ValueError("Settlement requires a known fill in the selected book")
            traded_at = _timestamp(fill_revision.effective_at)
            fill = fill_revision.entry
            if not traded_at <= settled_at <= now:
                raise ValueError("Require trade time <= settlement time <= now")
            if observation.principal != fill_principal(fill):
                raise ValueError("Settlement principal does not match the fill")
            conn.execute(_SETTLEMENT_SCHEMA)
            existing = cast(
                tuple[str, str, str, str] | None,
                conn.execute(
                    "SELECT settled_at, amount, currency, reference FROM principal_settlements "
                    "WHERE portfolio_id=? AND fill_id=?",
                    key,
                ).fetchone(),
            )
            principal = observation.principal
            if existing is not None:
                at, amount, currency, reference = existing
                if (
                    at != settled_at
                    or Money(Decimal(amount), Currency(currency)) != principal
                    or reference != observation.reference
                ):
                    raise ValueError("Conflicting settlement; original preserved")
                return False
            conn.execute(
                "INSERT INTO principal_settlements VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    *key,
                    settled_at,
                    now,
                    str(principal.amount),
                    principal.currency.code,
                    observation.reference,
                ),
            )
        return True

    def principal_settlement_revisions(
        self, portfolio_id: UUID, fill_id: UUID, *, as_of: datetime
    ) -> list[PrincipalSettlementRevision]:
        self._require_manual_settlements()
        cutoff = _timestamp(as_of)
        if cutoff > _timestamp(datetime.now(UTC)):
            raise ValueError("Knowledge cutoff cannot be in the future")
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            _require_portfolio(conn, portfolio_id)
            return _settlement_history(conn, portfolio_id, cutoff, fill_id=fill_id).get(fill_id, [])

    def correct_principal_settlement(
        self,
        portfolio_id: UUID,
        fill_id: UUID,
        revision_id: UUID,
        *,
        replaces: UUID,
        settled_at: datetime,
        reference: str,
    ) -> bool:
        """Correct the date and reference for existing, confirmed full-principal evidence."""
        self._require_manual_settlements()
        if revision_id in (fill_id, replaces):
            raise ValueError("Settlement correction requires a distinct revision ID")
        with closing(self._connect()) as conn, conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            now = datetime.now(UTC)
            cutoff = _timestamp(now)
            latest = _timestamp(datetime.max.replace(tzinfo=UTC))
            history = _settlement_history(conn, portfolio_id, latest, fill_id=fill_id)
            revisions = history.get(fill_id, [])
            if not revisions or revisions[0].available_at > now:
                raise ValueError("Correction requires known principal settlement evidence")
            principal = revisions[0].observation.principal
            corrected = PrincipalSettlement(settled_at, principal, reference)
            for previous, existing in zip(revisions[:-1], revisions[1:], strict=True):
                if existing.revision_id == revision_id:
                    if previous.revision_id != replaces or existing.observation != corrected:
                        raise ValueError("Conflicting settlement revision ID")
                    return False
            current = revisions[-1]
            if current.revision_id != replaces:
                raise ValueError("Settlement revision changed; review the current revision")
            if current.available_at >= now:
                raise ValueError("Settlement correction receipt must follow the prior receipt")
            at = _timestamp(corrected.settled_at)
            trade = cast(
                tuple[str] | None,
                conn.execute(
                    "SELECT effective_at FROM portfolio_entries "
                    "WHERE portfolio_id=? AND entry_id=?",
                    (str(portfolio_id), str(fill_id)),
                ).fetchone(),
            )
            if trade is None:
                raise ValueError("Correction requires a known fill in the selected book")
            if not trade[0] <= at <= cutoff:
                raise ValueError("Require trade time <= settlement time <= now")
            conn.execute(_SETTLEMENT_CORRECTION_SCHEMA)
            conn.execute(
                "INSERT INTO principal_settlement_corrections VALUES (?, ?, ?, ?, ?, ?)",
                (str(portfolio_id), str(fill_id), str(revision_id), at, cutoff, reference),
            )
        return True

    def principal_settlements(
        self, portfolio_id: UUID, *, through: datetime, as_of: datetime
    ) -> list[PrincipalSettlementRow]:
        """Read known fills and settlement evidence from one ledger snapshot."""
        self._require_manual_settlements()
        through = utc_timestamp(through)
        end, cutoff = _timestamp(through), _timestamp(as_of)
        if not end <= cutoff <= _timestamp(datetime.now(UTC)):
            raise ValueError("Require effective cutoff <= knowledge cutoff <= now")
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            _require_portfolio(conn, portfolio_id)
            known = _settlement_history(conn, portfolio_id, cutoff)
            rows: list[PrincipalSettlementRow] = []
            for record in _entries(conn, portfolio_id, cutoff):
                fill = record.entry
                if not isinstance(fill, Fill) or record.effective_at > through:
                    continue
                revisions = known.get(fill.entry_id)
                latest = revisions[-1] if revisions else None
                rows.append(
                    PrincipalSettlementRow(
                        fill,
                        record.effective_at,
                        record.available_at,
                        latest.observation if latest else None,
                        latest.available_at if latest else None,
                    )
                )
        return rows

    def entries(self, portfolio_id: UUID, *, as_of: datetime) -> list[LedgerEntry]:
        cutoff = _timestamp(as_of)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            _require_portfolio(conn, portfolio_id)
            return _entries(conn, portfolio_id, cutoff)

    def preview_append(
        self, portfolio_id: UUID, proposed: Iterable[LedgerEntry], *, as_of: datetime
    ) -> int:
        """Count exact statement retries and replay new entries with known corrections."""
        originals: dict[UUID, LedgerEntry] = {}
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            _require_portfolio(conn, portfolio_id)
            staged = _entries(conn, portfolio_id, _timestamp(as_of), originals=originals)
        duplicates = 0
        for record in proposed:
            original = originals.get(record.entry.entry_id)
            if original is None:
                staged.append(record)
            elif original.effective_at == record.effective_at and original.entry == record.entry:
                duplicates += 1
            else:
                raise ValueError("Statement conflicts with a previously imported transaction")
        staged.sort(
            key=lambda record: ledger_entry_order(originals.get(record.entry.entry_id, record))
        )
        replay(record.entry for record in staged)
        return duplicates

    def entries_with_cash_classes(
        self, portfolio_id: UUID, *, as_of: datetime
    ) -> tuple[list[LedgerEntry], dict[UUID, CashClass]]:
        """Read entries and saved labels from one SQLite snapshot at the same cutoff."""
        cutoff = _timestamp(as_of)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            _require_portfolio(conn, portfolio_id)
            return _entries(conn, portfolio_id, cutoff), _cash_classes(conn, portfolio_id, cutoff)

    def snapshot(
        self, portfolio_id: UUID, *, as_of: datetime, effective_through: datetime | None = None
    ) -> PortfolioSnapshot:
        """Rebuild known balances, optionally stopping at an earlier effective time."""
        effective = utc_timestamp(effective_through) if effective_through is not None else None
        if effective is not None and effective > utc_timestamp(as_of):
            raise ValueError("Effective cutoff cannot follow information cutoff")
        return replay(
            record.entry
            for record in self.entries(portfolio_id, as_of=as_of)
            if effective is None or record.effective_at <= effective
        )
