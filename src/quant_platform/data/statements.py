# free signals: https://194-242-56-10.sslip.io/m/gh
"""Broker-independent normalized statement intake, not broker-specific reconciliation."""

import csv
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, DecimalException
from io import StringIO
from pathlib import Path
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from quant_platform.artifacts import write_private
from quant_platform.domain.instruments import Listing, ListingId
from quant_platform.domain.market_data import utc_timestamp
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashMovement, Fill

HEADER = (
    "transaction_id",
    "effective_at",
    "kind",
    "currency",
    "amount",
    "listing_id",
    "quantity",
    "price",
    "fee",
    "fee_currency",
)


@dataclass(frozen=True, slots=True)
class StatementRow:
    source_id: str
    effective_at: datetime
    entry: CashMovement | Fill

    def payload(self) -> dict[str, str]:
        entry = self.entry
        common = {
            "source_id": self.source_id,
            "effective_at": self.effective_at.isoformat(),
            "entry_id": str(entry.entry_id),
        }
        if isinstance(entry, CashMovement):
            return {
                **common,
                "kind": "cash",
                "currency": entry.amount.currency.code,
                "amount": str(entry.amount.amount),
            }
        return {
            **common,
            "kind": "fill",
            "listing_id": str(entry.listing.listing_id),
            "symbol": entry.listing.symbol,
            "instrument_id": str(entry.listing.instrument_id),
            "venue": entry.listing.venue_mic,
            "currency": entry.price.currency.code,
            "quantity": str(entry.quantity),
            "price": str(entry.price.amount),
            "fee": str(entry.fee.amount) if entry.fee else "0",
            "fee_currency": entry.fee.currency.code if entry.fee else entry.price.currency.code,
        }


@dataclass(frozen=True, slots=True)
class Statement:
    source: str
    ledger: Literal["manual", "simulated"]
    portfolio_id: UUID
    content: str
    rows: tuple[StatementRow, ...]

    def manifest(self) -> dict[str, object]:
        return {
            "format_version": 1,
            "source": self.source,
            "ledger": self.ledger,
            "portfolio_id": str(self.portfolio_id),
            "content": self.content,
            "rows": [row.payload() for row in self.rows],
        }

    def fingerprint(self) -> str:
        return hashlib.sha256(json.dumps(self.manifest(), sort_keys=True).encode()).hexdigest()

    def archive(self, data_dir: Path) -> None:
        path = data_dir / "statements" / f"statement-{self.fingerprint()}.json"
        payload = json.dumps(self.manifest(), indent=2, sort_keys=True) + "\n"
        try:
            write_private(path, payload)
        except FileExistsError:
            if path.read_text(encoding="utf-8") != payload:
                raise ValueError("Statement archive conflicts with its fingerprint") from None


def parse_statement(
    content: str,
    source: str,
    ledger: Literal["manual", "simulated"],
    portfolio_id: UUID,
    listings: Mapping[ListingId, Listing],
    as_of: datetime,
) -> Statement:
    cutoff = utc_timestamp(as_of)
    if not source or source != source.strip() or len(source) > 100:
        raise ValueError("Use a stable source label for this statement/account (1–100 characters)")
    if len(content) > 200_000:
        raise ValueError("Statement exceeds 200,000 characters")
    reader = csv.reader(StringIO(content), strict=True)
    try:
        header = next(reader, None)
        if header is None or tuple(header) != HEADER:
            raise ValueError("Statement header must match the normalized CSV schema")
        rows: list[StatementRow] = []
        seen: set[str] = set()
        for line, cells in enumerate(reader, 2):
            try:
                if len(cells) != len(HEADER) or len(rows) >= 2000:
                    raise ValueError("Invalid row width or too many rows")
                external, time, kind, code, amount, listing, quantity, price, fee, fee_code = cells
                if not external or external != external.strip() or external in seen:
                    raise ValueError("Transaction IDs must be nonempty and unique")
                if len(external) > 200 or any(len(value) > 80 for value in cells[1:]):
                    raise ValueError("Statement field too long")
                at = utc_timestamp(datetime.fromisoformat(time))
                if at > cutoff:
                    raise ValueError("Future transactions are not permitted")
                seen.add(external)
                identity = json.dumps([ledger, str(portfolio_id), source, external])
                entry_id = uuid5(NAMESPACE_URL, "quant-platform:statement-v1:" + identity)
                currency = Currency(code)
                entry: CashMovement | Fill
                if kind == "cash":
                    if any((listing, quantity, price, fee, fee_code)) or not amount:
                        raise ValueError("Cash rows must not contain fill fields")
                    money = Money(Decimal(amount), currency)
                    if not money.amount:
                        raise ValueError("Cash amount must be nonzero")
                    entry = CashMovement(entry_id, money)
                elif kind == "fill":
                    if amount or not all((listing, quantity, price)) or (fee_code and not fee):
                        raise ValueError("Fill row fields are incomplete or ambiguous")
                    item = listings.get(ListingId(UUID(listing)))
                    if item is None or item.currency != currency:
                        raise ValueError(
                            "Fill must use a registered listing with matching currency"
                        )
                    cost = Money(Decimal(fee or "0"), Currency(fee_code or code))
                    entry = Fill(
                        entry_id, item, Decimal(quantity), Money(Decimal(price), currency), cost
                    )
                else:
                    raise ValueError("Row kind must be cash or fill")
                rows.append(StatementRow(external, at, entry))
            except (ValueError, DecimalException, TypeError) as exc:
                reason = str(exc) if type(exc) is ValueError else "Invalid numeric value"
                raise ValueError(f"Statement row {line}: {reason}") from None
    except csv.Error:
        raise ValueError("Malformed statement CSV") from None
    if not rows:
        raise ValueError("Statement contains no entries")
    return Statement(source, ledger, portfolio_id, content, tuple(rows))
