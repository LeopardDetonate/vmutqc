# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Private, revision-preserving EODHD response archive."""

import fcntl
import json
import os
import sqlite3
import stat
from collections.abc import Generator, Iterable, Sequence
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Literal, TypedDict, cast

from quant_platform.data.eodhd import (
    PRICE_CONVENTION,
    PROVIDER,
    EodhdRejected,
    HistoricalRequest,
    HistoricalResponse,
    parse_response,
)
from quant_platform.domain.instruments import ListingId
from quant_platform.domain.market_data import utc_timestamp
from quant_platform.operations import stamp

REQUEST_SPACING = timedelta(milliseconds=550)
ARCHIVE_DATABASE = "eodhd-history.sqlite"
RIGHTS_SCOPE = "eodhd:personal-local-retention-private-backup:no-redistribution:v1"
NORMALIZATION = "eodhd:historical-response:v1"
MAX_RECEIPT_ID = 2**63 - 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS bodies (
    digest TEXT PRIMARY KEY NOT NULL,
    payload BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS captures (
    id INTEGER PRIMARY KEY,
    provider TEXT NOT NULL,
    request TEXT NOT NULL,
    received_at TEXT NOT NULL,
    listing_id TEXT,
    digest TEXT NOT NULL REFERENCES bodies(digest),
    normalization TEXT NOT NULL,
    convention TEXT,
    observations TEXT NOT NULL,
    row_count INTEGER NOT NULL,
    rights_scope TEXT NOT NULL,
    tier TEXT NOT NULL,
    rights_verified_at TEXT NOT NULL,
    UNIQUE (provider, request, received_at)
);
CREATE INDEX IF NOT EXISTS captures_history_symbol
    ON captures (provider, json_extract(request, '$.code')) WHERE listing_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS captures_history_listing
    ON captures (provider, listing_id) WHERE listing_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS acquisition_reservations (
    started_at TEXT PRIMARY KEY,
    units INTEGER NOT NULL,
    blocked_until TEXT NOT NULL
);
"""


def _request_json(request: HistoricalRequest) -> str:
    return json.dumps(asdict(request), default=str, separators=(",", ":"))


def normalized_json(response: HistoricalResponse) -> str:
    """Encode normalized rows using the archive's versioned representation."""
    return json.dumps(
        [asdict(row) for row in response.observations], default=str, separators=(",", ":")
    )


def _quota_state(conn: sqlite3.Connection, at: datetime) -> tuple[int, str | None]:
    midnight = datetime.combine(at.date(), datetime.min.time(), tzinfo=UTC)
    return cast(
        tuple[int, str | None],
        conn.execute(
            """SELECT
                (SELECT COALESCE(SUM(units), 0) FROM acquisition_reservations
                 WHERE started_at >= ?),
                (SELECT blocked_until FROM acquisition_reservations
                 ORDER BY started_at DESC LIMIT 1)""",
            (stamp(midnight),),
        ).fetchone(),
    )


@dataclass(frozen=True, slots=True)
class ArchiveRights:
    """Operator attestation for the account and the endpoint being archived."""

    tier: Literal["free", "historian"]
    verified_at: datetime


@dataclass(frozen=True, slots=True)
class ArchivedCapture:
    provider: str
    request: str
    received_at: datetime
    listing_id: str | None
    digest: str
    normalization: str
    convention: str | None
    row_count: int
    rights_scope: str
    tier: str
    rights_verified_at: datetime
    observations: str = field(repr=False)
    payload: bytes = field(repr=False)


class InventoryReceipt(TypedDict):
    receipt_id: int
    received_at: str
    normalized_rows: int


class EodhdArchive:
    """Append exact captures and read individual versions by receipt ID."""

    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir.resolve() / ARCHIVE_DATABASE

    def _prepare_write(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            file = os.fstat(fd)
            if not stat.S_ISREG(file.st_mode) or file.st_mode & 0o077:
                raise EodhdRejected("archive_not_private")
        finally:
            os.close(fd)

    @contextmanager
    def acquisition_lock(self) -> Generator[None]:
        """Serialize local EODHD requests without holding a SQLite write transaction."""
        self._prepare_write()
        with self.path.open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise EodhdRejected("acquisition_in_progress") from None
            yield

    def reserve(self, at: datetime, *, units: int, daily_limit: int) -> str:
        """Charge included quota before I/O, including interrupted attempts."""
        at = utc_timestamp(at)
        if not 1 <= units <= daily_limit <= 100_000:
            raise EodhdRejected("invalid_quota_budget")
        started = stamp(at)
        self._prepare_write()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.executescript(_SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            used, blocked_until = _quota_state(conn, at)
            if blocked_until is not None and blocked_until > started:
                raise EodhdRejected("acquisition_cooldown")
            if used + units > daily_limit:
                raise EodhdRejected("daily_quota_exhausted")
            conn.execute(
                "INSERT INTO acquisition_reservations VALUES (?, ?, ?)",
                (started, units, stamp(at + REQUEST_SPACING)),
            )
        return started

    def quota_status(self, at: datetime) -> tuple[int, datetime | None]:
        """Report local reservations and cooldown without creating an archive."""
        if not self._has_archive():
            return 0, None
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as conn:
            # Archives created before confirmed inventory have no reservation journal.
            if (
                conn.execute(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type='table' AND name='acquisition_reservations'"
                ).fetchone()
                is None
            ):
                return 0, None
            used, blocked_until = _quota_state(conn, utc_timestamp(at))
        return used, datetime.fromisoformat(blocked_until) if blocked_until else None

    def extend_cooldown(self, reservation: str, until: datetime) -> None:
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(
                "UPDATE acquisition_reservations SET blocked_until = MAX(blocked_until, ?) "
                "WHERE started_at = ?",
                (stamp(until), reservation),
            )

    def _has_archive(self) -> bool:
        if self.path.is_symlink():
            raise EodhdRejected("archive_not_private")
        if not self.path.exists():
            return False
        file = self.path.stat()
        if not stat.S_ISREG(file.st_mode) or file.st_mode & 0o077:
            raise EodhdRejected("archive_not_private")
        return file.st_size > 0

    def inventory_receipts(
        self, request: HistoricalRequest, *, before: int | None, limit: int
    ) -> tuple[list[InventoryReceipt], int | None]:
        """Find saved inventory receipt IDs without loading bodies or normalized rows."""
        if request.endpoint not in ("exchanges-list", "exchange-symbol-list"):
            raise EodhdRejected("inventory_request_required")
        request.target()
        if not 1 <= limit <= 100 or (before is not None and not 1 <= before <= MAX_RECEIPT_ID):
            raise EodhdRejected("invalid_inventory_receipt_page")
        if not self._has_archive():
            return [], None
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as conn:
            rows = cast(
                list[tuple[int, str, int]],
                conn.execute(
                    """SELECT id, received_at, row_count FROM captures
                       WHERE provider=? AND request=? AND listing_id IS NULL
                         AND (? IS NULL OR id < ?)
                       ORDER BY id DESC LIMIT ?""",
                    (PROVIDER, _request_json(request), before, before, limit + 1),
                ).fetchall(),
            )
        page: list[InventoryReceipt] = [
            {
                "receipt_id": receipt_id,
                "received_at": utc_timestamp(datetime.fromisoformat(at)).isoformat(),
                "normalized_rows": count,
            }
            for receipt_id, at, count in rows[:limit]
        ]
        return page, page[-1]["receipt_id"] if len(rows) > limit else None

    def receipt_ids(self, *, before: int | None, limit: int) -> list[int]:
        """Select a bounded page of all captures without reading private bodies."""
        if not 1 <= limit <= 50 or (before is not None and not 1 <= before <= MAX_RECEIPT_ID):
            raise EodhdRejected("invalid_archive_review_page")
        if not self._has_archive():
            raise EodhdRejected("archive_not_found")
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as conn:
            cursor = (
                conn.execute("SELECT id FROM captures ORDER BY id DESC LIMIT ?", (limit + 1,))
                if before is None
                else conn.execute(
                    "SELECT id FROM captures WHERE id < ? ORDER BY id DESC LIMIT ?",
                    (before, limit + 1),
                )
            )
            return [receipt_id for (receipt_id,) in cast(Iterable[tuple[int]], cursor)]

    def has_receipt(self, receipt_id: int) -> bool:
        """Check for a persisted receipt ID without reading its private evidence."""
        if not 1 <= receipt_id <= MAX_RECEIPT_ID:
            return False
        if not self._has_archive():
            return False
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as conn:
            row = conn.execute("SELECT 1 FROM captures WHERE id=?", (receipt_id,)).fetchone()
            return row is not None

    def history_checkpoint(
        self,
        request: HistoricalRequest,
        listing_id: ListingId,
        *,
        through_receipt: int | None = None,
    ) -> tuple[int, int] | None:
        """Reject conflicting captured bindings and find an exact completed request."""
        ceiling = MAX_RECEIPT_ID if through_receipt is None else through_receipt
        if not 1 <= ceiling <= MAX_RECEIPT_ID:
            raise EodhdRejected("invalid_receipt_id")
        if not self._has_archive():
            return None
        identity = str(listing_id)
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.execute("BEGIN")
            if conn.execute(
                """SELECT 1 FROM captures
                   WHERE provider=? AND listing_id IS NOT NULL
                     AND json_extract(request, '$.code')=? AND listing_id<>?
                     AND id<=?
                   UNION ALL
                   SELECT 1 FROM captures
                   WHERE provider=? AND listing_id IS NOT NULL AND listing_id=?
                     AND json_extract(request, '$.code')<>?
                     AND id<=?
                   LIMIT 1""",
                (
                    PROVIDER,
                    request.code,
                    identity,
                    ceiling,
                    PROVIDER,
                    identity,
                    request.code,
                    ceiling,
                ),
            ).fetchone():
                raise EodhdRejected("history_binding_conflict")
            checkpoint = cast(
                tuple[int, int, str | None] | None,
                conn.execute(
                    """SELECT id, row_count, bodies.digest FROM captures
                       LEFT JOIN bodies USING (digest)
                       WHERE provider=? AND request=? AND listing_id=?
                         AND id<=?
                       ORDER BY received_at DESC LIMIT 1""",
                    (PROVIDER, _request_json(request), identity, ceiling),
                ).fetchone(),
            )
            if checkpoint is None:
                return None
            receipt_id, count, body_digest = checkpoint
            if body_digest is None:
                raise EodhdRejected("archive_body_missing")
            return receipt_id, count

    def differing_history_receipt(self, receipt_id: int, *, through_receipt: int) -> int | None:
        """Find the most recent exact-scope alternative with a different body digest."""
        ids = self.differing_history_receipts(receipt_id, through_receipt=through_receipt, limit=1)
        return ids[0] if ids else None

    def differing_history_receipts(
        self,
        receipt_id: int,
        *,
        through_receipt: int,
        limit: int,
        known_at: datetime | None = None,
    ) -> list[int]:
        """Find recent exact-scope alternatives, keeping one receipt per body digest."""
        if not 1 <= receipt_id <= through_receipt <= MAX_RECEIPT_ID:
            raise EodhdRejected("invalid_receipt_id")
        if limit < 1:
            raise EodhdRejected("invalid_revision_search_limit")
        cutoff = (
            utc_timestamp(known_at).isoformat(timespec="microseconds")
            if known_at is not None
            else None
        )
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as conn:
            rows = cast(
                list[tuple[int]],
                conn.execute(
                    """WITH alternatives AS (
                           SELECT candidate.id, candidate.received_at,
                                  ROW_NUMBER() OVER (
                                      PARTITION BY candidate.digest
                                      ORDER BY candidate.received_at DESC, candidate.id DESC
                                  ) AS body_rank
                           FROM captures AS selected
                           JOIN captures AS candidate
                             ON candidate.provider=selected.provider
                             AND candidate.request=selected.request
                             AND candidate.listing_id=selected.listing_id
                           WHERE selected.id=? AND candidate.id<=?
                             AND candidate.digest<>selected.digest
                             AND (? IS NULL OR candidate.received_at<=?)
                       )
                       SELECT id FROM alternatives WHERE body_rank=1
                       ORDER BY received_at DESC, id DESC LIMIT ?""",
                    (receipt_id, through_receipt, cutoff, cutoff, limit),
                ).fetchall(),
            )
        return [receipt_id for (receipt_id,) in rows]

    def batch_checkpoints(
        self, scopes: Sequence[tuple[HistoricalRequest, ListingId]]
    ) -> dict[HistoricalRequest, tuple[int, int]]:
        """Check reviewed requests against one read-only snapshot, including legacy archives."""
        if not scopes or not self._has_archive():
            return {}
        by_symbol = {request.code: str(listing_id) for request, listing_id in scopes}
        by_listing = {str(listing_id): request.code for request, listing_id in scopes}
        exact = {
            (_request_json(request), str(listing_id)): request for request, listing_id in scopes
        }
        latest: dict[HistoricalRequest, tuple[str, int, int, str | None]] = {}
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as conn:
            cursor = conn.execute(
                """SELECT request, json_extract(request, '$.code'), listing_id,
                          received_at, id, row_count, bodies.digest
                   FROM captures LEFT JOIN bodies USING (digest)
                   WHERE provider=? AND listing_id IS NOT NULL""",
                (PROVIDER,),
            )
            for raw, symbol, listing, received_at, receipt_id, count, body_digest in cast(
                Iterable[tuple[str, str | None, str, str, int, int, str | None]], cursor
            ):
                if (symbol in by_symbol and by_symbol[symbol] != listing) or (
                    listing in by_listing and symbol is not None and by_listing[listing] != symbol
                ):
                    raise EodhdRejected("history_binding_conflict")
                request = exact.get((raw, listing))
                if request is not None:
                    previous = latest.get(request)
                    if previous is None or received_at > previous[0]:
                        latest[request] = (received_at, receipt_id, count, body_digest)
        if any(body_digest is None for _, _, _, body_digest in latest.values()):
            raise EodhdRejected("archive_body_missing")
        return {request: (receipt, count) for request, (_, receipt, count, _) in latest.items()}

    def append(
        self,
        response: HistoricalResponse,
        *,
        api_key: str,
        rights: ArchiveRights,
        listing_id: ListingId | None = None,
    ) -> int:
        """Revalidate raw evidence before writing, with exact retries returning the same ID."""
        if (response.request.start is None) != (listing_id is None):
            raise EodhdRejected("invalid_archive_identity")
        verified_at = utc_timestamp(rights.verified_at)
        checked = parse_response(
            response.request, response.payload, response.received_at, archive_key=api_key
        )
        if rights.tier not in ("free", "historian") or verified_at > checked.received_at:
            raise EodhdRejected("invalid_archive_rights")
        request = _request_json(checked.request)
        identity = str(listing_id) if listing_id is not None else None
        observations = normalized_json(checked)
        if any(api_key in value for value in (request, identity or "", observations)):
            raise EodhdRejected("credential_in_archive_input")
        digest = sha256(checked.payload).hexdigest()
        key = (PROVIDER, request, checked.received_at.isoformat(timespec="microseconds"))
        evidence = (
            identity,
            digest,
            NORMALIZATION,
            PRICE_CONVENTION if checked.request.endpoint == "eod" else None,
            observations,
            len(checked.observations),
            RIGHTS_SCOPE,
            rights.tier,
            verified_at.isoformat(timespec="microseconds"),
        )
        self._prepare_write()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.executescript(_SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            previous = cast(
                tuple[int, str | None, str, str, str | None, str, int, str, str, str] | None,
                conn.execute(
                    """SELECT id, listing_id, digest, normalization, convention, observations,
                              row_count, rights_scope, tier, rights_verified_at
                       FROM captures WHERE provider=? AND request=? AND received_at=?""",
                    key,
                ).fetchone(),
            )
            if previous is not None and previous[1:] != evidence:
                raise EodhdRejected("archive_receipt_conflict")
            body = cast(
                tuple[int] | None,
                conn.execute(
                    "SELECT payload = ? FROM bodies WHERE digest = ?",
                    (checked.payload, digest),
                ).fetchone(),
            )
            if body is None:
                if previous is not None:
                    raise EodhdRejected("archive_body_missing")
                conn.execute("INSERT INTO bodies VALUES (?, ?)", (digest, checked.payload))
            elif body[0] != 1:
                raise EodhdRejected("archive_digest_mismatch")
            if previous is not None:
                return previous[0]
            cursor = conn.execute(
                """INSERT INTO captures (
                       provider, request, received_at, listing_id, digest, normalization,
                       convention, observations, row_count, rights_scope, tier, rights_verified_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (*key, *evidence),
            )
            receipt_id = cursor.lastrowid
            assert receipt_id is not None
            return receipt_id

    def read(self, receipt_id: int) -> ArchivedCapture | None:
        """Return a private receipt for local review only."""
        if not self._has_archive():
            return None
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as conn:
            row = cast(
                tuple[
                    str,
                    str,
                    str,
                    str | None,
                    str,
                    str,
                    str | None,
                    int,
                    str,
                    str,
                    str,
                    str,
                    object,
                ]
                | None,
                conn.execute(
                    """SELECT provider, request, received_at, listing_id, digest, normalization,
                              convention, row_count, rights_scope, tier, rights_verified_at,
                              observations, payload
                       FROM captures LEFT JOIN bodies USING (digest) WHERE captures.id=?""",
                    (receipt_id,),
                ).fetchone(),
            )
        if row is None:
            return None
        (
            provider,
            request,
            at,
            listing_id,
            digest,
            normalization,
            convention,
            count,
            rights_scope,
            tier,
            verified_at,
            observations,
            payload,
        ) = row
        if payload is None:
            raise EodhdRejected("archive_body_missing")
        if not isinstance(payload, bytes) or sha256(payload).hexdigest() != digest:
            raise EodhdRejected("archive_digest_mismatch")
        return ArchivedCapture(
            provider,
            request,
            datetime.fromisoformat(at),
            listing_id,
            digest,
            normalization,
            convention,
            count,
            rights_scope,
            tier,
            datetime.fromisoformat(verified_at),
            observations,
            payload,
        )
