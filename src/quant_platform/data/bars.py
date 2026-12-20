# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Local, revision-preserving storage for completed price bars."""

import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import cast
from uuid import UUID

from quant_platform.domain.instruments import ListingId
from quant_platform.domain.market_data import Bar, utc_timestamp

_SCHEMA = """
CREATE TABLE IF NOT EXISTS bars (
    dataset TEXT NOT NULL,
    listing_id TEXT NOT NULL,
    start_at TEXT NOT NULL,
    end_at TEXT NOT NULL,
    available_at TEXT NOT NULL,
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    volume INTEGER NOT NULL,
    PRIMARY KEY (dataset, listing_id, start_at, end_at, available_at)
)
"""

_BarRow = tuple[str, str, str, float, float, float, float, int]
BarInterval = tuple[datetime, datetime]


def _timestamp(value: datetime) -> str:
    # Fixed-width UTC strings preserve chronological ordering in SQLite.
    return utc_timestamp(value).isoformat(timespec="microseconds")


def _check_dataset(dataset: str) -> None:
    if not dataset or dataset != dataset.strip():
        raise ValueError("Dataset must be nonempty and have no surrounding whitespace")


def _decode_bar(listing_id: ListingId, row: _BarRow) -> Bar:
    return Bar(
        listing_id,
        datetime.fromisoformat(row[0]),
        datetime.fromisoformat(row[1]),
        datetime.fromisoformat(row[2]),
        row[3],
        row[4],
        row[5],
        row[6],
        row[7],
    )


class BarStore:
    """SQLite bar storage; a dataset identifies one source and bar convention."""

    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        self.path = path.resolve()
        self._read_only = read_only
        if read_only:
            if not self.path.is_file():
                raise FileNotFoundError(self.path)
            return
        with closing(self._connect()) as conn, conn:
            conn.execute(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        if self._read_only:
            return sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
        return sqlite3.connect(self.path)

    def write(self, dataset: str, bars: Iterable[Bar]) -> int:
        """Atomically append versions; exact duplicates are safe to retry."""
        _check_dataset(dataset)
        inserted = 0
        with closing(self._connect()) as conn, conn:
            for bar in bars:
                key = (
                    dataset,
                    str(bar.listing_id),
                    _timestamp(bar.start),
                    _timestamp(bar.end),
                    _timestamp(bar.available_at),
                )
                prices = (bar.open, bar.high, bar.low, bar.close, bar.volume)
                result = conn.execute(
                    "INSERT INTO bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                    (*key, *prices),
                )
                if result.rowcount == 1:
                    inserted += 1
                    continue
                existing = conn.execute(
                    "SELECT open, high, low, close, volume FROM bars "
                    "WHERE dataset=? AND listing_id=? AND start_at=? "
                    "AND end_at=? AND available_at=?",
                    key,
                ).fetchone()
                if existing != prices:
                    raise ValueError("Conflicting bar version; original data preserved")
        return inserted

    def read(
        self,
        dataset: str,
        listing_id: ListingId,
        *,
        start: datetime,
        end: datetime,
        as_of: datetime,
    ) -> list[Bar]:
        """Return latest known versions of bars fully contained in [start, end)."""
        _check_dataset(dataset)
        start_at, end_at, cutoff = _timestamp(start), _timestamp(end), _timestamp(as_of)
        if start_at >= end_at:
            raise ValueError("Query start must precede end")
        with closing(self._connect()) as conn:
            rows = cast(
                list[_BarRow],
                conn.execute(
                    """
                    WITH known AS (
                        SELECT *, ROW_NUMBER() OVER (
                            PARTITION BY start_at, end_at ORDER BY available_at DESC
                        ) AS version_rank
                        FROM bars
                        WHERE dataset=? AND listing_id=? AND start_at>=?
                          AND end_at<=? AND available_at<=?
                    )
                    SELECT start_at, end_at, available_at, open, high, low, close, volume
                    FROM known WHERE version_rank=1 ORDER BY start_at, end_at
                    """,
                    (dataset, str(listing_id), start_at, end_at, cutoff),
                ).fetchall(),
            )
        return [_decode_bar(listing_id, row) for row in rows]

    def catalog(self, *, as_of: datetime) -> list[tuple[str, ListingId, datetime]]:
        """List series and latest recorded availability, not market freshness."""
        with closing(self._connect()) as conn:
            rows = cast(
                list[tuple[str, str, str]],
                conn.execute(
                    "SELECT dataset, listing_id, MAX(available_at) FROM bars "
                    "WHERE available_at<=? GROUP BY dataset, listing_id "
                    "ORDER BY dataset, listing_id",
                    (_timestamp(as_of),),
                ).fetchall(),
            )
        return [
            (dataset, ListingId(UUID(id_)), datetime.fromisoformat(at)) for dataset, id_, at in rows
        ]

    def catalog_marks(self, *, as_of: datetime) -> list[tuple[str, Bar, datetime]]:
        """Inventory and latest marks from one read snapshot, not N separate connections.

        Last receipt can describe a revision to an older bar; it is deliberately
        separate from the selected mark's availability and end timestamps.
        """
        cutoff = _timestamp(as_of)
        with closing(self._connect()) as conn:
            rows = cast(
                list[tuple[str, str, str, *_BarRow]],
                conn.execute(
                    """
                    WITH series AS (
                        SELECT dataset, listing_id, MAX(available_at) AS observed
                        FROM bars WHERE available_at<=? GROUP BY dataset, listing_id
                    )
                    SELECT series.dataset, series.listing_id, series.observed,
                           mark.start_at, mark.end_at, mark.available_at,
                           mark.open, mark.high, mark.low, mark.close, mark.volume
                    FROM series JOIN bars AS mark ON mark.rowid=(
                        SELECT b.rowid FROM bars AS b
                        WHERE b.dataset=series.dataset AND b.listing_id=series.listing_id
                          AND b.end_at<=? AND b.available_at<=?
                        ORDER BY b.end_at DESC, b.start_at DESC, b.available_at DESC LIMIT 1
                    ) ORDER BY series.dataset, series.listing_id
                    """,
                    (cutoff, cutoff, cutoff),
                ).fetchall(),
            )
        return [
            (row[0], _decode_bar(ListingId(UUID(row[1])), row[3:]), datetime.fromisoformat(row[2]))
            for row in rows
        ]

    def latest(self, dataset: str, listing_id: ListingId, *, as_of: datetime) -> Bar | None:
        """Return the most recent completed bar known at the requested cutoff."""
        return self.latest_marks(dataset, (listing_id,), as_of=as_of).get(listing_id)

    def first_interval_availability(
        self, dataset: str, listing_id: ListingId, interval: BarInterval, *, as_of: datetime
    ) -> datetime | None:
        """Find the earliest stored availability for an exact interval by the cutoff."""
        _check_dataset(dataset)
        start, end = map(_timestamp, interval)
        if start >= end:
            raise ValueError("Exact bar start must precede end")
        with closing(self._connect()) as conn:
            row = cast(
                tuple[str] | None,
                conn.execute(
                    "SELECT available_at FROM bars WHERE dataset=? AND listing_id=? "
                    "AND start_at=? AND end_at=? AND available_at<=? "
                    "ORDER BY available_at LIMIT 1",
                    (dataset, str(listing_id), start, end, _timestamp(as_of)),
                ).fetchone(),
            )
        return datetime.fromisoformat(row[0]) if row is not None else None

    def latest_marks(
        self, dataset: str, listing_ids: Iterable[ListingId], *, as_of: datetime
    ) -> dict[ListingId, Bar]:
        """Select known completed bars for the requested listings in one read snapshot."""
        return self.latest_marks_at(dataset, {as_of: listing_ids})[as_of]

    def latest_marks_at(
        self,
        dataset: str,
        listings_by_cutoff: Mapping[datetime, Iterable[ListingId]],
        *,
        exact_intervals: Mapping[tuple[datetime, ListingId], BarInterval] | None = None,
        require_first_receipt: bool = False,
    ) -> dict[datetime, dict[ListingId, Bar]]:
        """Select marks in one snapshot, with no fallback for an exact interval.

        For first-receipt replay, verify that each exact interval's earliest
        stored version still agrees with its requested cutoff.
        """
        _check_dataset(dataset)
        cutoffs = {as_of: _timestamp(as_of) for as_of in listings_by_cutoff}
        results: dict[datetime, dict[ListingId, Bar]] = {}
        with closing(self._connect()) as conn:
            conn.execute("BEGIN")
            for as_of, listing_ids in listings_by_cutoff.items():
                cutoff = cutoffs[as_of]
                marks: dict[ListingId, Bar] = {}
                for listing_id in dict.fromkeys(listing_ids):
                    interval = (
                        exact_intervals.get((as_of, listing_id))
                        if exact_intervals is not None
                        else None
                    )
                    filters = ""
                    check_first = require_first_receipt and interval is not None
                    availability_order = "ASC" if check_first else "DESC"
                    params: tuple[str, ...] = (dataset, str(listing_id), cutoff, cutoff)
                    if interval is not None:
                        start, end = map(_timestamp, interval)
                        if start >= end:
                            raise ValueError("Exact bar start must precede end")
                        filters = "AND start_at=? AND end_at=? "
                        params = (*params, start, end)
                    row = cast(
                        _BarRow | None,
                        conn.execute(
                            "SELECT start_at, end_at, available_at, open, high, low, close, volume "
                            "FROM bars WHERE dataset=? AND listing_id=? "
                            f"AND end_at<=? AND available_at<=? {filters}"
                            "ORDER BY end_at DESC, start_at DESC, "
                            f"available_at {availability_order} LIMIT 1",
                            params,
                        ).fetchone(),
                    )
                    if row is not None:
                        if check_first and row[2] != cutoff:
                            raise ValueError("First execution bar receipt changed. Rerun preview.")
                        marks[listing_id] = _decode_bar(listing_id, row)
                results[as_of] = marks
        return results
