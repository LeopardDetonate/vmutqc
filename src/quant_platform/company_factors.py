"""Versioned human assessments; ordinal factors are not investment signals."""

import json
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast
from uuid import UUID

from quant_platform.domain.instruments import InstrumentId, ListingId
from quant_platform.domain.market_data import utc_timestamp
from quant_platform.factor_definitions import definitions
from quant_platform.information import InformationStore, require_linked_evidence

Factor = str
Confidence = Literal["low", "medium", "high"]


@dataclass(frozen=True, slots=True)
class Assessment:
    id: UUID
    previous_id: UUID | None
    factor: Factor
    score: int | None
    confidence: Confidence | None
    rationale: str
    evidence_ids: tuple[UUID, ...]

    def __post_init__(self) -> None:
        if not self.rationale.strip() or len(self.rationale) > 2000:
            raise ValueError("Provide a rationale (1–2000 characters)")
        if len(self.evidence_ids) > 20 or len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise ValueError("Use at most 20 distinct evidence IDs")
        if self.score is None:
            if self.confidence is not None:
                raise ValueError("Unknown factors cannot have a confidence rating")
        elif (
            type(self.score) is not int
            or not -2 <= self.score <= 2
            or self.confidence not in ("low", "medium", "high")
            or not self.evidence_ids
        ):
            raise ValueError("A rating requires a score from -2 to 2, confidence and evidence")


def assessments(path: Path, instrument: InstrumentId, as_of: datetime) -> list[dict[str, object]]:
    """Latest assessment per factor known at the cutoff; missing factors stay unknown."""
    cutoff = utc_timestamp(as_of).isoformat(timespec="microseconds")
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        if (
            conn.execute("SELECT 1 FROM sqlite_master WHERE name='company_assessments'").fetchone()
            is None
        ):
            return []
        rows = cast(
            list[tuple[str, str]],
            conn.execute(
                """
            SELECT payload, available_at FROM (
                SELECT payload, available_at, row_number() OVER (
                    PARTITION BY factor ORDER BY available_at DESC, seq DESC
                ) AS rank FROM company_assessments WHERE instrument_id=? AND available_at<=?
            ) WHERE rank=1 ORDER BY json_extract(payload, '$.factor')
        """,
                (str(instrument), cutoff),
            ).fetchall(),
        )
    return [
        dict(cast(dict[str, object], json.loads(payload)), available_at=known)
        for payload, known in rows
    ]


def record_assessment(
    path: Path, instrument: InstrumentId, item: Assessment, listings: tuple[ListingId, ...]
) -> int:
    """Append an explicitly reviewed rating. Exact retries do not create revisions."""
    # Reuse the evidence database and its existing backup; no change to evidence rows.
    InformationStore(path)
    if item.factor not in definitions(path, datetime.now(UTC)):
        raise ValueError("Unknown company factor")
    payload = json.dumps(asdict(item), default=str, sort_keys=True)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS company_assessments (
            seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, instrument_id TEXT NOT NULL,
            factor TEXT NOT NULL, available_at TEXT NOT NULL, payload TEXT NOT NULL)""")
        conn.execute("""CREATE INDEX IF NOT EXISTS company_assessments_known
            ON company_assessments(instrument_id, factor, available_at, seq)""")
        conn.execute("BEGIN IMMEDIATE")
        existing = cast(
            tuple[str, str] | None,
            conn.execute(
                "SELECT instrument_id, payload FROM company_assessments WHERE id=?", (str(item.id),)
            ).fetchone(),
        )
        if existing is not None:
            if existing != (str(instrument), payload):
                raise ValueError("Conflicting assessment ID")
            return 0
        latest = cast(
            tuple[str, str] | None,
            conn.execute(
                "SELECT id, available_at FROM company_assessments "
                "WHERE instrument_id=? AND factor=? "
                "ORDER BY available_at DESC, seq DESC LIMIT 1",
                (str(instrument), item.factor),
            ).fetchone(),
        )
        previous = str(item.previous_id) if item.previous_id else None
        if previous != (latest[0] if latest else None):
            raise ValueError("Factor assessment changed; refresh before editing")
        known = datetime.now(UTC).isoformat(timespec="microseconds")
        if latest and known < latest[1]:
            raise ValueError("Assessment clock precedes previous assessment")
        for evidence_id in item.evidence_ids:
            require_linked_evidence(conn, evidence_id, known, listings)
        conn.execute(
            """INSERT INTO company_assessments
            (id, instrument_id, factor, available_at, payload) VALUES (?, ?, ?, ?, ?)""",
            (str(item.id), str(instrument), item.factor, known, payload),
        )
    return 1
