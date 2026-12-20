# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Explicit CAD-per-unit observations; no implicit inversion or provider mixing."""

import sqlite3
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import cast

from quant_platform.domain.market_data import utc_timestamp
from quant_platform.domain.money import Currency, Money

CAD = Currency("CAD")


@dataclass(frozen=True, slots=True)
class FxRate:
    source: str
    currency: Currency
    rate: Decimal
    at: datetime
    available_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "at", utc_timestamp(self.at))
        object.__setattr__(self, "available_at", utc_timestamp(self.available_at))
        if not self.source or self.source != self.source.strip() or len(self.source) > 80:
            raise ValueError("Choose a named FX source")
        if self.currency == CAD or not self.rate.is_finite() or self.rate <= 0:
            raise ValueError("FX rate must be positive CAD per unit of a non-CAD currency")
        if self.at > self.available_at:
            raise ValueError("FX rate cannot be known before its observation time")


def _stamp(at: datetime) -> str:
    return utc_timestamp(at).isoformat(timespec="microseconds")


class FxStore:
    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        self.path = path.resolve()
        self.read_only = read_only
        if not read_only:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with closing(self._connect()) as conn, conn:
                conn.execute("""CREATE TABLE IF NOT EXISTS rates (
                    source TEXT NOT NULL, currency TEXT NOT NULL, at TEXT NOT NULL,
                    available_at TEXT NOT NULL, rate TEXT NOT NULL,
                    PRIMARY KEY (source, currency, at, available_at))""")

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            return sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
        return sqlite3.connect(self.path)

    def record(self, rate: FxRate) -> None:
        self.append([rate])

    def append(self, rates: Iterable[FxRate]) -> int:
        inserted = 0
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            for rate in rates:
                key = (rate.source, rate.currency.code, _stamp(rate.at), _stamp(rate.available_at))
                row = cast(
                    tuple[str] | None,
                    conn.execute(
                        "SELECT rate FROM rates WHERE source=? AND currency=? "
                        "AND at=? AND available_at=?",
                        key,
                    ).fetchone(),
                )
                if row is None:
                    conn.execute("INSERT INTO rates VALUES (?, ?, ?, ?, ?)", (*key, str(rate.rate)))
                    inserted += 1
                elif Decimal(row[0]) != rate.rate:
                    raise ValueError("Conflicting FX observation at identical timestamps")
        return inserted

    def sources(self) -> list[str]:
        with closing(self._connect()) as conn:
            rows = cast(
                list[tuple[str]],
                conn.execute("SELECT DISTINCT source FROM rates ORDER BY source").fetchall(),
            )
        return [row[0] for row in rows]

    def rates(self, source: str, as_of: datetime) -> list[FxRate]:
        with closing(self._connect()) as conn:
            return self._rates(conn, source, _stamp(as_of))

    def rates_at(self, source: str, cutoffs: Iterable[datetime]) -> dict[datetime, list[FxRate]]:
        """Select each cutoff's rates from one SQLite read snapshot."""
        stamps = {utc_timestamp(cutoff): _stamp(cutoff) for cutoff in cutoffs}
        if not stamps:
            return {}
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            return {cutoff: self._rates(conn, source, stamp) for cutoff, stamp in stamps.items()}

    @staticmethod
    def _rates(conn: sqlite3.Connection, source: str, stamp: str) -> list[FxRate]:
        rows = cast(
            list[tuple[str, str, str, str]],
            conn.execute(
                """
                WITH currencies AS (
                    SELECT DISTINCT currency FROM rates WHERE source=?
                )
                SELECT mark.currency, mark.at, mark.available_at, mark.rate
                FROM currencies JOIN rates AS mark ON mark.rowid=(
                    SELECT r.rowid FROM rates AS r
                    WHERE r.source=? AND r.currency=currencies.currency
                      AND r.available_at<=?
                    ORDER BY r.at DESC, r.available_at DESC LIMIT 1
                ) ORDER BY mark.at DESC, mark.available_at DESC, mark.currency
                """,
                (source, source, stamp),
            ).fetchall(),
        )
        return [
            FxRate(
                source,
                Currency(code),
                Decimal(value),
                datetime.fromisoformat(at),
                datetime.fromisoformat(known),
            )
            for code, at, known, value in rows
        ]


def consolidate(
    values: dict[Currency, Money],
    rates: list[FxRate],
    *,
    source: str,
    as_of: datetime,
    max_age: timedelta,
) -> tuple[Money, list[FxRate]]:
    """Require a fresh explicitly selected rate for every nonzero foreign balance."""
    cutoff = utc_timestamp(as_of)
    if max_age < timedelta(0) or not source:
        raise ValueError("Choose an FX source and nonnegative maximum age")
    selected: dict[Currency, FxRate] = {}
    for rate in rates:
        if rate.source != source or rate.available_at > cutoff or rate.currency in selected:
            raise ValueError("Mixed, future or ambiguous FX observations")
        selected[rate.currency] = rate
    total = Money(Decimal(0), CAD)
    used: list[FxRate] = []
    for currency, amount in values.items():
        if amount.currency != currency:
            raise ValueError("Mismatched balance currency")
        if currency == CAD:
            total += amount
        elif amount.amount:
            rate = selected.get(currency)
            if rate is None or cutoff - rate.at > max_age:
                raise ValueError(f"Missing or stale {currency.code}/CAD rate from {source}")
            total += Money((amount * rate.rate).amount, CAD)
            used.append(rate)
    return total, used
