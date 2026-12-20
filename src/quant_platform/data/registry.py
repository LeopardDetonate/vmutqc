# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Current reference metadata and watchlists; not a historical security master."""

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from uuid import UUID

from quant_platform.domain.instruments import AssetClass, InstrumentId, Listing, ListingId
from quant_platform.domain.money import Currency

_SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
    id TEXT PRIMARY KEY NOT NULL,
    instrument_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    venue TEXT NOT NULL,
    currency TEXT NOT NULL,
    asset_class TEXT NOT NULL,
    UNIQUE (venue, symbol)
);
CREATE TABLE IF NOT EXISTS watchlist_members (
    name TEXT NOT NULL,
    listing_id TEXT NOT NULL REFERENCES listings(id),
    PRIMARY KEY (name, listing_id)
);
"""


@dataclass(frozen=True, slots=True)
class ReferenceListing:
    listing: Listing
    asset_class: AssetClass


class Registry:
    """Explicit local listing identities; provider aliases remain in adapters."""

    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        self.path = path.resolve()
        self.read_only = read_only
        if read_only:
            if not self.path.is_file():
                raise FileNotFoundError(self.path)
        else:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with closing(self._connect()) as conn, conn:
                conn.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = (
            sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
            if self.read_only
            else sqlite3.connect(self.path)
        )
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def register(self, record: ReferenceListing) -> None:
        """Idempotent on exact identity; never overwrite conflicting metadata."""
        listing = record.listing
        if listing.symbol != listing.symbol.upper() or any(c.isspace() for c in listing.symbol):
            raise ValueError("Use an uppercase exchange symbol without spaces")
        fields = (
            str(listing.listing_id),
            str(listing.instrument_id),
            listing.symbol,
            listing.venue_mic,
            listing.currency.code,
            record.asset_class.value,
        )
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT * FROM listings WHERE id=?", fields[:1]).fetchone()
            if existing is not None:
                if existing != fields:
                    raise ValueError("Listing ID already registered with different metadata")
                return
            if conn.execute(
                "SELECT 1 FROM listings WHERE instrument_id=? AND asset_class<>?",
                (fields[1], fields[5]),
            ).fetchone():
                raise ValueError("Instrument already registered with a different asset class")
            try:
                conn.execute("INSERT INTO listings VALUES (?, ?, ?, ?, ?, ?)", fields)
            except sqlite3.IntegrityError as exc:
                raise ValueError("Venue and symbol already registered") from exc

    def has_listing(self, listing_id: ListingId) -> bool:
        """Check a single current registry identity by its primary key."""
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT 1 FROM listings WHERE id=?", (str(listing_id),)).fetchone()
        return row is not None

    def listings(self) -> list[ReferenceListing]:
        with closing(self._connect()) as conn:
            rows = cast(
                list[tuple[str, str, str, str, str, str]],
                conn.execute("SELECT * FROM listings ORDER BY symbol, venue").fetchall(),
            )
        return [
            ReferenceListing(
                Listing(
                    ListingId(UUID(id_)),
                    InstrumentId(UUID(instrument)),
                    symbol,
                    venue,
                    Currency(currency),
                ),
                AssetClass(asset),
            )
            for id_, instrument, symbol, venue, currency, asset in rows
        ]

    def set_member(self, name: str, listing_id: ListingId, *, included: bool) -> None:
        if not name or name != name.strip() or len(name) > 80:
            raise ValueError("Watchlist name must be 1–80 characters without surrounding spaces")
        with closing(self._connect()) as conn, conn:
            if included:
                try:
                    conn.execute(
                        "INSERT OR IGNORE INTO watchlist_members VALUES (?, ?)",
                        (name, str(listing_id)),
                    )
                except sqlite3.IntegrityError as exc:
                    raise ValueError("Register listing before adding to a watchlist") from exc
            else:
                conn.execute(
                    "DELETE FROM watchlist_members WHERE name=? AND listing_id=?",
                    (name, str(listing_id)),
                )

    def watchlists(self) -> dict[str, list[ListingId]]:
        with closing(self._connect()) as conn:
            rows = cast(
                list[tuple[str, str]],
                conn.execute(
                    "SELECT name, listing_id FROM watchlist_members ORDER BY name, listing_id"
                ).fetchall(),
            )
        result: dict[str, list[ListingId]] = {}
        for name, id_ in rows:
            result.setdefault(name, []).append(ListingId(UUID(id_)))
        return result
