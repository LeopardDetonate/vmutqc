# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Durable local acquisition status, scheduling preferences and quota reservations."""

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, cast
from uuid import UUID, uuid4

from quant_platform.domain.instruments import ListingId
from quant_platform.domain.market_data import utc_timestamp

WINDOW = timedelta(hours=24)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS requests (
    id TEXT PRIMARY KEY, provider TEXT NOT NULL, listing_id TEXT NOT NULL,
    started_at TEXT NOT NULL, status TEXT NOT NULL, inserted INTEGER
);
CREATE INDEX IF NOT EXISTS requests_provider_time ON requests(provider, started_at);
CREATE TABLE IF NOT EXISTS catalog_attempts (
    source_id TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT,
    status TEXT NOT NULL, received INTEGER, inserted INTEGER, rejected INTEGER,
    PRIMARY KEY (source_id, started_at)
);
"""


class QuotaExceeded(ValueError):
    """The local request budget is exhausted."""


class NotDue(ValueError):
    """This listing was already attempted within its schedule interval."""


def stamp(at: datetime) -> str:
    return utc_timestamp(at).isoformat(timespec="microseconds")


@dataclass(frozen=True, slots=True)
class RequestRecord:
    provider: str
    listing_id: ListingId
    started_at: str
    status: str
    inserted: int | None


@dataclass(frozen=True, slots=True)
class CatalogAttempt:
    started_at: str
    finished_at: str | None
    status: str
    received: int | None
    inserted: int | None
    rejected: int | None


class Operations:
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
        if self.read_only:
            return sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
        return sqlite3.connect(self.path)

    def settings(self) -> dict[str, str]:
        with closing(self._connect()) as conn:
            return dict(
                cast(
                    list[tuple[str, str]],
                    conn.execute("SELECT key, value FROM settings").fetchall(),
                )
            )

    def set_setting(self, key: str, value: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO settings VALUES (?, ?) ON CONFLICT(key) "
                "DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def claim_public(
        self,
        source: str,
        interval: timedelta,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Reserve a source-level attempt before I/O; shares settings with the worker."""
        if interval <= timedelta(0):
            raise ValueError("Public-source refresh interval must be positive")
        at = utc_timestamp(now or datetime.now(UTC))
        key = f"public.{source}.attempt"
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = cast(
                tuple[str] | None,
                conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone(),
            )
            if row and datetime.fromisoformat(row[0]) > at - interval:
                return False
            conn.executemany(
                "INSERT INTO settings VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                [(key, stamp(at)), (f"public.{source}.status", "Reserved / in progress")],
            )
        return True

    def claim_catalog(
        self, source_id: str, host: str, interval: timedelta, *, now: datetime | None = None
    ) -> str:
        """Reserve both cooldowns atomically and retain an auditable attempt."""
        if interval <= timedelta(0):
            raise ValueError("Catalog refresh interval must be positive")
        at = utc_timestamp(now or datetime.now(UTC))
        started = stamp(at)
        prefix = f"public.catalog.source.{source_id}"
        host_key = f"public.catalog.host.{host}.attempt"
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            for key, wait, reason in (
                (host_key, timedelta(seconds=15), "Provider recently requested; wait 15 seconds"),
                (f"{prefix}.attempt", interval, "Source recently requested; see catalog status"),
            ):
                row = cast(
                    tuple[str] | None,
                    conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone(),
                )
                if row and datetime.fromisoformat(row[0]) > at - wait:
                    raise NotDue(reason)
            conn.executemany(
                "INSERT INTO settings VALUES (?, ?) ON CONFLICT(key) "
                "DO UPDATE SET value=excluded.value",
                [
                    (host_key, started),
                    (f"{prefix}.attempt", started),
                    (f"{prefix}.status", "Reserved / in progress"),
                ],
            )
            conn.execute(
                "INSERT INTO catalog_attempts VALUES (?, ?, NULL, 'pending', NULL, NULL, NULL)",
                (source_id, started),
            )
        return started

    def finish_catalog(
        self,
        source_id: str,
        started: str,
        status: Literal["success", "failed"],
        summary: str,
        *,
        received: int | None = None,
        inserted: int | None = None,
        rejected: int | None = None,
    ) -> None:
        """Finish one attempt; older completions cannot overwrite a newer status."""
        prefix = f"public.catalog.source.{source_id}"
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            updated = conn.execute(
                "UPDATE catalog_attempts SET finished_at=?, status=?, received=?, inserted=?, "
                "rejected=? WHERE source_id=? AND started_at=? AND status='pending'",
                (
                    stamp(datetime.now(UTC)),
                    status,
                    received,
                    inserted,
                    rejected,
                    source_id,
                    started,
                ),
            )
            if updated.rowcount != 1:
                raise ValueError("Unknown or already completed catalog attempt")
            conn.execute(
                "UPDATE settings SET value=? WHERE key=? AND EXISTS "
                "(SELECT 1 FROM settings WHERE key=? AND value=?)",
                (summary, f"{prefix}.status", f"{prefix}.attempt", started),
            )

    def catalog_attempts(self, source_id: str) -> list[CatalogAttempt]:
        """Latest 50 attempts; old databases without this additive table read as empty."""
        with closing(self._connect()) as conn:
            if (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalog_attempts'"
                ).fetchone()
                is None
            ):
                return []
            rows = cast(
                list[tuple[str, str | None, str, int | None, int | None, int | None]],
                conn.execute(
                    "SELECT started_at, finished_at, status, received, inserted, rejected "
                    "FROM catalog_attempts WHERE source_id=? ORDER BY started_at DESC LIMIT 50",
                    (source_id,),
                ).fetchall(),
            )
        return [CatalogAttempt(*row) for row in rows]

    def reserve(
        self,
        provider: str,
        listing_id: ListingId,
        *,
        limit: int | None,
        minimum_interval: timedelta | None = None,
        now: datetime | None = None,
    ) -> str:
        """Count attempts before network access, including failures and crashes."""
        at = utc_timestamp(now or datetime.now(UTC))
        id_ = str(uuid4())
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if (
                minimum_interval is not None
                and conn.execute(
                    "SELECT 1 FROM requests WHERE provider=? AND listing_id=? AND started_at>?",
                    (provider, str(listing_id), stamp(at - minimum_interval)),
                ).fetchone()
            ):
                raise NotDue("Listing already attempted within its schedule interval")
            if limit is not None:
                used = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM requests WHERE provider=? AND started_at>?",
                        (provider, stamp(at - WINDOW)),
                    ).fetchone()[0]
                )
                if used >= limit:
                    raise QuotaExceeded("Local rolling 24-hour provider budget exhausted")
            conn.execute(
                "INSERT INTO requests VALUES (?, ?, ?, ?, 'reserved', NULL)",
                (id_, provider, str(listing_id), stamp(at)),
            )
        return id_

    def finish(self, id_: str, inserted: int | None) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE requests SET status=?, inserted=? WHERE id=?",
                ("failed" if inserted is None else "success", inserted, id_),
            )

    def used(self, provider: str, now: datetime) -> int:
        with closing(self._connect()) as conn:
            return int(
                conn.execute(
                    "SELECT COUNT(*) FROM requests WHERE provider=? AND started_at>?",
                    (provider, stamp(now - WINDOW)),
                ).fetchone()[0]
            )

    def last_attempts(self, provider: str) -> dict[ListingId, str]:
        with closing(self._connect()) as conn:
            rows = cast(
                list[tuple[str, str]],
                conn.execute(
                    "SELECT listing_id, MAX(started_at) FROM requests WHERE provider=? "
                    "GROUP BY listing_id",
                    (provider,),
                ).fetchall(),
            )
        return {ListingId(UUID(id_)): at for id_, at in rows}

    def last_request(self, provider: str) -> tuple[str, str] | None:
        with closing(self._connect()) as conn:
            return cast(
                tuple[str, str] | None,
                conn.execute(
                    "SELECT started_at, status FROM requests WHERE provider=? "
                    "ORDER BY started_at DESC LIMIT 1",
                    (provider,),
                ).fetchone(),
            )

    def recent(self) -> list[RequestRecord]:
        with closing(self._connect()) as conn:
            rows = cast(
                list[tuple[str, str, str, str, int | None]],
                conn.execute(
                    "SELECT provider, listing_id, started_at, status, inserted FROM requests "
                    "ORDER BY started_at DESC LIMIT 50"
                ).fetchall(),
            )
        return [
            RequestRecord(provider, ListingId(UUID(id_)), at, status, inserted)
            for provider, id_, at, status, inserted in rows
        ]
