# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Read-only comparison of complete trade-date balances, never ledger adjustments."""

import csv
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, DecimalException, InvalidOperation
from io import StringIO
from typing import Literal
from uuid import UUID

from quant_platform.data.portfolios import PortfolioStore
from quant_platform.domain.instruments import ListingId
from quant_platform.domain.money import Currency, Money, exact_context
from quant_platform.domain.portfolio import PortfolioSnapshot

Kind = Literal["cash", "position"]
MAX_BALANCE_CSV_CHARS = 200_000


@dataclass(frozen=True, slots=True)
class Difference:
    kind: Kind
    key: str
    ledger: Decimal
    statement: Decimal
    difference: Decimal  # Statement minus ledger.


def reconcile(snapshot: PortfolioSnapshot, content: str) -> tuple[Difference, ...]:
    """Compare a complete external snapshot; omitted keys mean zero, no FX or rounding."""
    return compare_balances(snapshot.cash, snapshot.positions, content)


def compare_balances(
    cash: Mapping[Currency, Money], positions: Mapping[ListingId, Decimal], content: str
) -> tuple[Difference, ...]:
    """Compare supplied cash and positions with a complete external snapshot."""
    reader = csv.reader(StringIO(content), strict=True)
    expected: dict[tuple[Kind, str], Decimal] = {}
    try:
        if next(reader, None) != ["kind", "key", "balance"]:
            raise ValueError("Expected CSV header: kind,key,balance")
        for row in reader:
            if len(row) != 3 or len(expected) >= 5000:
                raise ValueError("Invalid balance row or more than 5000 rows")
            kind, key, amount = row
            if kind == "cash":
                identity: tuple[Kind, str] = ("cash", Currency(key).code)
            elif kind == "position":
                identity = ("position", str(ListingId(UUID(key))))
            else:
                raise ValueError("Balance kind must be cash or position")
            if identity in expected or len(amount) > 80:
                raise ValueError("Duplicate balance key or amount too long")
            try:
                value = Decimal(amount)
            except InvalidOperation as exc:
                raise ValueError("Invalid decimal balance") from exc
            if not value.is_finite():
                raise ValueError("Balance must be finite")
            expected[identity] = value
    except csv.Error as exc:
        raise ValueError("Invalid balance CSV") from exc
    if not expected:
        raise ValueError("Supply at least one balance (explicit zero is allowed)")
    actual: dict[tuple[Kind, str], Decimal] = {
        ("cash", currency.code): value.amount for currency, value in cash.items()
    }
    for id_, quantity in positions.items():
        actual[("position", str(id_))] = quantity
    context = exact_context()
    rows: list[Difference] = []
    for kind, key in sorted(actual.keys() | expected.keys()):
        book = actual.get((kind, key), Decimal(0))
        external = expected.get((kind, key), Decimal(0))
        try:
            difference = context.subtract(external, book)
        except DecimalException as exc:
            raise ValueError("Balance difference exceeds supported exact decimal range") from exc
        rows.append(Difference(kind, key, book, external, difference))
    return tuple(rows)


def reconciliation_report(
    store: PortfolioStore,
    portfolio_id: UUID,
    content: str,
    *,
    statement_at: datetime,
    as_of: datetime,
) -> dict[str, object]:
    """Compare known trade-date balances and serialize exact decimals as strings."""
    snapshot = store.snapshot(portfolio_id, as_of=as_of, effective_through=statement_at)
    return {
        "as_of": as_of.isoformat(),
        "statement_at": statement_at.isoformat(),
        **balance_comparison(reconcile(snapshot, content)),
    }


def balance_comparison(rows: tuple[Difference, ...]) -> dict[str, object]:
    """Serialize the exact differences for local review."""
    return {
        "matched": all(not row.difference for row in rows),
        "rows": [
            {
                "kind": row.kind,
                "key": row.key,
                "ledger": str(row.ledger),
                "statement": str(row.statement),
                "difference": str(row.difference),
            }
            for row in rows
        ],
    }
