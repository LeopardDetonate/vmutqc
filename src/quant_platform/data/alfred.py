# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Offline intake of exact-day FRED/ALFRED observation snapshots."""

import hashlib
import json
import os
import re
import sqlite3
import stat
from bisect import bisect_left
from collections.abc import Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal, Never, TypedDict, cast

from quant_platform.domain.market_data import utc_timestamp
from quant_platform.operations import stamp

DATABASE = "alfred.sqlite"
HOST = "api.stlouisfed.org"
ENDPOINT = "/fred/series/observations"
MAX_BYTES = 2_000_000
LIMIT = 10_000
MAX_RECEIPTS = 32
MAX_DISCOVERY_PAGE = 100
MAX_CHECKS = 1_000
ORIGINS = {
    "DGS10": "Federal Reserve Board",
    "UNRATE": "U.S. Bureau of Labor Statistics",
}


@dataclass(frozen=True, slots=True)
class VintageRequest:
    series: str
    vintage: date
    start: date
    end: date

    def __post_init__(self) -> None:
        if self.series not in ORIGINS or not self.start <= self.end <= self.vintage:
            raise ValueError("Unsupported series or invalid observation window")

    def parameters(self) -> dict[str, str]:
        return {
            "series_id": self.series,
            "realtime_start": self.vintage.isoformat(),
            "realtime_end": self.vintage.isoformat(),
            "observation_start": self.start.isoformat(),
            "observation_end": self.end.isoformat(),
            "units": "lin",
            "output_type": "1",
            "file_type": "json",
            "order_by": "observation_date",
            "sort_order": "asc",
            "limit": str(LIMIT),
            "offset": "0",
        }


@dataclass(frozen=True, slots=True)
class Observation:
    period: date
    percent: Decimal | None


@dataclass(frozen=True, slots=True)
class Vintage:
    request: VintageRequest
    received_at: datetime
    observations: tuple[Observation, ...]


@dataclass(frozen=True, slots=True)
class VintageImport:
    request: VintageRequest
    raw: bytes
    received_at: datetime


@dataclass(frozen=True, slots=True)
class VintageSelection:
    status: Literal["observed", "missing", "absent", "unavailable", "conflict"]
    percent: Decimal | None
    receipts: tuple[str, ...]


class VintageReceipt(TypedDict):
    receipt: str
    start: str
    end: str
    received_at: str


@dataclass(frozen=True, slots=True)
class VintageCheck:
    series: str
    vintage: date
    period: date
    decision_at: datetime

    def __post_init__(self) -> None:
        VintageRequest(self.series, self.vintage, self.period, self.period)
        object.__setattr__(self, "decision_at", utc_timestamp(self.decision_at))


def _reject(_: str = "") -> Never:
    raise ValueError("Invalid or incomplete ALFRED response")


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            _reject()
        result[key] = value
    return result


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        _reject()
    return cast(dict[str, object], value)


def parse_vintage(request: VintageRequest, raw: bytes, received_at: datetime) -> Vintage:
    received_at = utc_timestamp(received_at)
    if request.vintage > received_at.date():
        raise ValueError("Vintage is later than the recorded receipt day")
    if len(raw) > MAX_BYTES:
        raise ValueError("ALFRED response exceeds byte limit")
    try:
        data = _object(
            json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_reject)
        )
        expected: dict[str, object] = dict(request.parameters())
        del expected["series_id"]
        expected.update(output_type=1, offset=0, limit=LIMIT)
        if data.keys() != expected.keys() | {"count", "observations"}:
            _reject()
        for key, value in expected.items():
            if type(data[key]) is not type(value) or data[key] != value:
                _reject()
        count = data["count"]
        items = data["observations"]
        if not isinstance(items, list):
            _reject()
        observations = cast(list[object], items)
        if type(count) is not int or not 0 <= count <= LIMIT or count != len(observations):
            _reject()

        vintage = request.vintage.isoformat()
        rows: list[Observation] = []
        for item in observations:
            row = _object(item)
            if (
                row.keys() != {"realtime_start", "realtime_end", "date", "value"}
                or row["realtime_start"] != vintage
                or row["realtime_end"] != vintage
            ):
                _reject()
            period_text, value = row["date"], row["value"]
            if not isinstance(period_text, str) or not isinstance(value, str):
                _reject()
            period = date.fromisoformat(period_text)
            if (
                period_text != period.isoformat()
                or not request.start <= period <= request.end
                or (rows and period <= rows[-1].period)
            ):
                _reject()
            if value != "." and not re.fullmatch(r"-?[0-9]{1,12}(?:\.[0-9]{1,12})?", value):
                _reject()
            rows.append(Observation(period, None if value == "." else Decimal(value)))
    except (ValueError, RecursionError):
        raise ValueError("Invalid or incomplete ALFRED response") from None
    return Vintage(request, received_at, tuple(rows))


def _identity(vintage: Vintage, raw: bytes) -> str:
    query = json.dumps(vintage.request.parameters(), sort_keys=True)
    prefix = f"alfred-v1\n{HOST}{ENDPOINT}\n{query}\n{stamp(vintage.received_at)}\n"
    digest = hashlib.sha256(prefix.encode("ascii"))
    digest.update(raw)
    return digest.hexdigest()


def archive_vintage(path: Path, request: VintageRequest, raw: bytes, received_at: datetime) -> str:
    return archive_vintages(path, [VintageImport(request, raw, received_at)])[0]


def archive_vintages(path: Path, inputs: Sequence[VintageImport]) -> list[str]:
    """Validate all responses, then append or verify every receipt in one transaction."""
    if not 1 <= len(inputs) <= MAX_RECEIPTS:
        raise ValueError("Invalid ALFRED import batch size")
    now = datetime.now(UTC)
    entries: dict[str, VintageImport] = {}
    for item in inputs:
        vintage = parse_vintage(item.request, item.raw, item.received_at)
        if vintage.received_at > now:
            raise ValueError("Receipt time is in the future")
        receipt = _identity(vintage, item.raw)
        if receipt in entries:
            raise ValueError("Duplicate ALFRED import receipt")
        entries[receipt] = item

    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("ALFRED archive must be a regular file")
    finally:
        os.close(fd)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS vintages_v1 (
            receipt TEXT PRIMARY KEY, series TEXT NOT NULL, vintage TEXT NOT NULL,
            start TEXT NOT NULL, end TEXT NOT NULL, received_at TEXT NOT NULL,
            body BLOB NOT NULL
        )""")
        for receipt, item in entries.items():
            request = item.request
            received_at = utc_timestamp(item.received_at)
            inserted = conn.execute(
                "INSERT INTO vintages_v1 VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                (
                    receipt,
                    request.series,
                    request.vintage.isoformat(),
                    request.start.isoformat(),
                    request.end.isoformat(),
                    stamp(received_at),
                    item.raw,
                ),
            )
            if inserted.rowcount == 0:
                _read_vintage(conn, receipt, received_at)
    return list(entries)


def discover_vintage_receipts(
    path: Path,
    *,
    series: str,
    vintage: date,
    known_at: datetime,
    after: str | None,
    limit: int,
) -> dict[str, object]:
    """Find candidate receipt IDs without loading response bodies."""
    known_at = utc_timestamp(known_at)
    VintageRequest(series, vintage, vintage, vintage)
    if not 1 <= limit <= MAX_DISCOVERY_PAGE or (
        after is not None and not re.fullmatch(r"[0-9a-f]{64}", after)
    ):
        raise ValueError("Invalid ALFRED discovery page")
    if path.is_symlink() or not path.is_file():
        raise ValueError("ALFRED archive must be a regular file")
    cutoff = stamp(known_at)
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as conn:
        rows = cast(
            list[tuple[object, object, object, object]],
            conn.execute(
                """SELECT receipt, start, end, received_at
                   FROM vintages_v1
                   WHERE series=? AND vintage=? AND received_at<=? AND receipt>?
                   ORDER BY receipt LIMIT ?""",
                (series, vintage.isoformat(), cutoff, after or "", limit + 1),
            ).fetchall(),
        )
    entries: list[VintageReceipt] = []
    for receipt, start, end, received_at in rows[:limit]:
        if not (
            isinstance(receipt, str)
            and isinstance(start, str)
            and isinstance(end, str)
            and isinstance(received_at, str)
        ):
            raise ValueError("Invalid ALFRED receipt metadata")
        request = VintageRequest(
            series, vintage, date.fromisoformat(start), date.fromisoformat(end)
        )
        received = utc_timestamp(datetime.fromisoformat(received_at))
        if (
            not re.fullmatch(r"[0-9a-f]{64}", receipt)
            or start != request.start.isoformat()
            or end != request.end.isoformat()
            or received_at != stamp(received)
            or vintage > received.date()
            or received > known_at
        ):
            raise ValueError("Invalid ALFRED receipt metadata")
        entries.append({"receipt": receipt, "start": start, "end": end, "received_at": received_at})
    return {
        "series": series,
        "vintage": vintage.isoformat(),
        "known_at": cutoff,
        "receipts": entries,
        "next_after": entries[-1]["receipt"] if len(rows) > limit else None,
    }


def read_vintage(path: Path, receipt: str, *, known_at: datetime) -> Vintage:
    """Read an exact receipt only after its recorded knowledge time."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        return _read_vintage(conn, receipt, utc_timestamp(known_at))


def _read_vintage(conn: sqlite3.Connection, receipt: str, known_at: datetime) -> Vintage:
    row = cast(
        tuple[object, object, object, object, object, object] | None,
        conn.execute(
            "SELECT series, vintage, start, end, received_at, body "
            "FROM vintages_v1 WHERE receipt=? AND received_at<=? AND length(body)<=?",
            (receipt, stamp(known_at), MAX_BYTES),
        ).fetchone(),
    )
    if row is None:
        raise ValueError("ALFRED receipt unavailable at knowledge cutoff")
    series, day, start, end, received, raw = row
    if not (
        isinstance(series, str)
        and isinstance(day, str)
        and isinstance(start, str)
        and isinstance(end, str)
        and isinstance(received, str)
        and isinstance(raw, bytes)
    ):
        raise ValueError("ALFRED receipt integrity check failed")
    request = VintageRequest(
        series, date.fromisoformat(day), date.fromisoformat(start), date.fromisoformat(end)
    )
    vintage = parse_vintage(request, raw, datetime.fromisoformat(received))
    if vintage.received_at > known_at:
        raise ValueError("ALFRED receipt unavailable at knowledge cutoff")
    if _identity(vintage, raw) != receipt:
        raise ValueError("ALFRED receipt integrity check failed")
    return vintage


def vintage_summary(snapshot: Vintage) -> dict[str, object]:
    return {
        "series": snapshot.request.series,
        "origin": ORIGINS[snapshot.request.series],
        "vintage": snapshot.request.vintage.isoformat(),
        "start": snapshot.request.start.isoformat(),
        "end": snapshot.request.end.isoformat(),
        "received_at": snapshot.received_at.isoformat(),
        "rows": len(snapshot.observations),
        "missing": sum(item.percent is None for item in snapshot.observations),
    }


def _ordered_receipts(receipts: list[str]) -> list[str]:
    if (
        not 1 <= len(receipts) <= MAX_RECEIPTS
        or len(set(receipts)) != len(receipts)
        or any(not re.fullmatch(r"[0-9a-f]{64}", receipt) for receipt in receipts)
    ):
        raise ValueError("Invalid ALFRED receipt set")
    return sorted(receipts)


def _set_identity(ordered: list[str], known_at: datetime) -> dict[str, object]:
    return {
        "method": "alfred-receipt-set-v1",
        "known_at": stamp(known_at),
        "receipts": ordered,
    }


def _set_digest(identity: dict[str, object]) -> str:
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode("ascii")).hexdigest()


def vintage_set_digest(receipts: list[str], *, known_at: datetime) -> str:
    """Fingerprint an explicit receipt set without reading the archive."""
    return _set_digest(_set_identity(_ordered_receipts(receipts), utc_timestamp(known_at)))


def _read_set(path: Path, ordered: list[str], known_at: datetime) -> Iterator[tuple[str, Vintage]]:
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        for receipt in ordered:
            yield receipt, _read_vintage(conn, receipt, known_at)


def review_vintage_set(path: Path, receipts: list[str], *, known_at: datetime) -> dict[str, object]:
    """Verify explicit receipts without selecting revisions or joining observations."""
    known_at = utc_timestamp(known_at)
    ordered = _ordered_receipts(receipts)
    identity = _set_identity(ordered, known_at)
    entries = [
        {"receipt": receipt, **vintage_summary(snapshot)}
        for receipt, snapshot in _read_set(path, ordered, known_at)
    ]
    return {**identity, "digest": _set_digest(identity), "snapshots": entries}


def select_vintage_observation(
    path: Path,
    receipts: list[str],
    *,
    known_at: datetime,
    set_digest: str,
    decision_at: datetime,
    series: str,
    vintage: date,
    period: date,
) -> VintageSelection:
    """Resolve one exact period and vintage from decision-known pinned evidence."""
    return select_vintage_observations(
        path,
        receipts,
        known_at=known_at,
        set_digest=set_digest,
        checks=[VintageCheck(series, vintage, period, decision_at)],
    )[0]


def select_vintage_observations(
    path: Path,
    receipts: list[str],
    *,
    known_at: datetime,
    set_digest: str,
    checks: Sequence[VintageCheck],
) -> tuple[VintageSelection, ...]:
    """Resolve ordered checks after reading each pinned receipt once in one snapshot."""
    known_at = utc_timestamp(known_at)
    if not 1 <= len(checks) <= MAX_CHECKS or len(set(checks)) != len(checks):
        raise ValueError("Invalid ALFRED check set")
    if any(check.decision_at > known_at for check in checks):
        raise ValueError("Decision time exceeds ALFRED set cutoff")
    ordered = _ordered_receipts(receipts)
    if _set_digest(_set_identity(ordered, known_at)) != set_digest:
        raise ValueError("ALFRED receipt set digest mismatch")

    matches: list[dict[str, Observation | None]] = [{} for _ in checks]
    for receipt, snapshot in _read_set(path, ordered, known_at):
        request = snapshot.request
        rows = snapshot.observations
        for check, found in zip(checks, matches, strict=True):
            if (
                snapshot.received_at <= check.decision_at
                and request.series == check.series
                and request.vintage == check.vintage
                and request.start <= check.period <= request.end
            ):
                index = bisect_left(rows, check.period, key=lambda row: row.period)
                row = rows[index] if index < len(rows) else None
                found[receipt] = row if row is not None and row.period == check.period else None
    return tuple(_resolve_matches(found) for found in matches)


def _resolve_matches(matches: dict[str, Observation | None]) -> VintageSelection:
    provenance = tuple(matches)
    if not matches:
        return VintageSelection("unavailable", None, provenance)
    observations = set(matches.values())
    if len(observations) != 1:
        return VintageSelection("conflict", None, provenance)
    observation = observations.pop()
    if observation is None:
        return VintageSelection("absent", None, provenance)
    if observation.percent is None:
        return VintageSelection("missing", None, provenance)
    return VintageSelection("observed", observation.percent, provenance)
