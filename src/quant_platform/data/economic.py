# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Revision-aware official macro observations; receipt time is not release time."""

import sqlite3
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import cast

from quant_platform.domain.market_data import utc_timestamp

# Narrow, explicitly reviewed Bank of Canada-owned series. Other catalog series
# remain transient until their rights, units and semantics have been reviewed.
ARCHIVE_SERIES = "V39079"
ARCHIVE_LABEL = "Bank of Canada · Target for the overnight rate (%)"
ARCHIVE_URL = "https://www.bankofcanada.ca/valet/series/V39079"


@dataclass(frozen=True, slots=True)
class EconomicObservation:
    series: str
    period: date
    available_at: datetime
    value: Decimal | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "available_at", utc_timestamp(self.available_at))
        if not self.series or self.period > self.available_at.date():
            raise ValueError("Invalid economic series or future observation period")
        if self.value is not None and not self.value.is_finite():
            raise ValueError("Economic observations must be finite decimals or missing")


def _stamp(at: datetime) -> str:
    return utc_timestamp(at).isoformat(timespec="microseconds")


class EconomicStore:
    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        self.path = path.resolve()
        self.read_only = read_only
        if not read_only:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with closing(self._connect()) as conn, conn:
                conn.execute("""CREATE TABLE IF NOT EXISTS observations (
                    series TEXT NOT NULL, period TEXT NOT NULL, available_at TEXT NOT NULL,
                    value TEXT, PRIMARY KEY (series, period, available_at))""")

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            return sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
        return sqlite3.connect(self.path)

    def append(self, observations: Iterable[EconomicObservation]) -> int:
        """Keep each captured observation, including unchanged values and nulls.

        Exact retries are harmless. No publication times or missing periods are inferred.
        """
        inserted = 0
        seen: set[tuple[str, date]] = set()
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            for obs in observations:
                identity = (obs.series, obs.period)
                if identity in seen:
                    raise ValueError("Duplicate economic period in response")
                seen.add(identity)
                key = (obs.series, obs.period.isoformat(), _stamp(obs.available_at))
                value = str(obs.value) if obs.value is not None else None
                result = conn.execute(
                    "INSERT INTO observations VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                    (*key, value),
                )
                if result.rowcount == 1:
                    inserted += 1
                    continue
                row = cast(
                    tuple[str | None],
                    conn.execute(
                        "SELECT value FROM observations "
                        "WHERE series=? AND period=? AND available_at=?",
                        key,
                    ).fetchone(),
                )
                previous = Decimal(row[0]) if row[0] is not None else None
                if previous != obs.value:
                    raise ValueError("Conflicting economic observation at identical timestamps")
        return inserted

    def read(
        self,
        series: str,
        *,
        as_of: datetime,
        history: bool = False,
    ) -> list[EconomicObservation]:
        """Latest known observations (or individual versions), newest periods first."""
        with closing(self._connect()) as conn:
            rows = cast(
                list[tuple[str, str, str | None]],
                conn.execute(
                    """WITH known AS (
                    SELECT *, ROW_NUMBER() OVER (
                        PARTITION BY period ORDER BY available_at DESC) AS rank
                    FROM observations WHERE series=? AND available_at<=?
                ) SELECT period, available_at, value FROM known
                  WHERE (? OR rank=1) ORDER BY period DESC, available_at DESC LIMIT 500""",
                    (series, _stamp(as_of), history),
                ).fetchall(),
            )
        return [
            EconomicObservation(
                series,
                date.fromisoformat(period),
                datetime.fromisoformat(at),
                Decimal(value) if value is not None else None,
            )
            for period, at, value in rows
        ]
