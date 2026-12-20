"""Prospective binary forecasts; source accuracy is separate from investment returns."""

import json
import re
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from math import isfinite
from pathlib import Path
from typing import cast
from uuid import UUID

from quant_platform.domain.instruments import ListingId
from quant_platform.domain.market_data import utc_timestamp
from quant_platform.information import InformationStore, require_linked_evidence
from quant_platform.operations import stamp
from quant_platform.research_inputs import parse_research_json

_SCHEMA = """
CREATE TABLE IF NOT EXISTS forecast_events (
 id TEXT PRIMARY KEY, instrument TEXT NOT NULL, category TEXT NOT NULL,
 question TEXT NOT NULL, due TEXT NOT NULL, known TEXT NOT NULL,
 UNIQUE(instrument, category, question, due));
CREATE TABLE IF NOT EXISTS forecasts (
 id TEXT PRIMARY KEY, event TEXT NOT NULL, source TEXT NOT NULL,
 probability REAL NOT NULL, evidence TEXT NOT NULL, known TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS forecasts_event_known ON forecasts(event, source, known, id);
CREATE TABLE IF NOT EXISTS forecast_outcomes (
 event TEXT PRIMARY KEY, outcome INTEGER NOT NULL, evidence TEXT NOT NULL, known TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS forecast_snapshots (
 event TEXT NOT NULL, day TEXT NOT NULL, known TEXT NOT NULL, payload TEXT NOT NULL,
 PRIMARY KEY(event, day));
"""
_Vote = tuple[str, float, str, str, str]  # source, p, evidence, receipt, URL
_Losses = dict[tuple[str, str], list[float]]  # source and lead bucket
METHOD = "shrunk-brier-v1"
_MAX_LINKED_SNAPSHOT_BYTES = 1_048_576


@dataclass(frozen=True, slots=True)
class ForecastSnapshotEvidence:
    instrument_id: UUID
    event_id: UUID
    day: date
    captured_at: datetime
    payload_sha256: str
    weighted_probability: float
    equal_probability: float


def _snapshot_probability(value: object) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value <= 1:
        raise ValueError("Invalid frozen forecast probability")
    return float(value)


@dataclass(frozen=True, slots=True)
class Reliability:
    samples: int
    brier: float | None
    shrunk_brier: float
    weight: float


def reliability(errors: list[float]) -> Reliability:
    """Fixed regularized baseline, not a fitted or validated reputation model."""
    if any(not isfinite(e) or not 0 <= e <= 1 for e in errors):
        raise ValueError("Invalid Brier loss")
    n = len(errors)
    total = sum(errors)
    shrunk = (2.5 + total) / (10 + n)
    return Reliability(n, total / n if n else None, shrunk, min(2, 0.30 / (shrunk + 0.05)))


def lead_bucket(known: datetime, due: datetime) -> str:
    days = (due - known).total_seconds() / 86400
    if days <= 7:
        return "0–7d"
    if days <= 30:
        return ">7–30d"
    return ">30d"


def aggregate_votes(rows: list[_Vote], losses: _Losses, due: datetime) -> dict[str, object]:
    """Independent aggregation baseline: one latest vote/source, exact evidence deduplication.

    Input rows must have been selected at the same causal cutoff. Exact duplicate
    URLs/IDs retain the earliest captured vote, not the highest-scoring source.
    """
    seen: set[str] = set()
    results: list[dict[str, object]] = []
    weighted = total_weight = total = 0.0
    for source, p, evidence, known, url in rows:
        identity = url or evidence
        if identity in seen:
            continue
        seen.add(identity)
        bucket = lead_bucket(datetime.fromisoformat(known), due)
        score = reliability(losses.get((source, bucket), []))
        results.append(
            dict(
                source=source,
                probability=p,
                evidence=evidence,
                known=known,
                bucket=bucket,
                reliability=asdict(score),
            )
        )
        weighted += p * score.weight
        total_weight += score.weight
        total += p
    return {
        "claims": results,
        "weighted_probability": weighted / total_weight if total_weight else None,
        "equal_probability": total / len(results) if results else None,
        "method": METHOD,
        "excluded_duplicates": len(rows) - len(results),
    }


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


class ForecastStore:
    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        self.path = path
        self.read_only = read_only
        if not read_only:
            InformationStore(path)
            with closing(self._connect()) as conn, conn:
                conn.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            return sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)
        return sqlite3.connect(self.path)

    def create(
        self, id_: UUID, instrument: UUID, category: str, question: str, due: datetime
    ) -> int:
        due = utc_timestamp(due)
        if (
            not re.fullmatch(r"[a-z][a-z0-9_]{1,49}", category)
            or not 1 <= len(question.strip()) <= 500
        ):
            raise ValueError("Provide a category key and an objectively resolvable question")
        values = (str(instrument), category, question.strip(), stamp(due))
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute(
                "SELECT instrument,category,question,due FROM forecast_events WHERE id=?",
                (str(id_),),
            ).fetchone()
            if old is not None:
                if old != values:
                    raise ValueError("Conflicting event ID")
                return 0
            now = datetime.now(UTC)
            if due <= now:
                raise ValueError("Forecast deadline must be in the future")
            if (
                conn.execute(
                    "SELECT 1 FROM forecast_events WHERE instrument=? AND category=? "
                    "AND question=? AND due=?",
                    values,
                ).fetchone()
                is not None
            ):
                raise ValueError("This exact forecast event already exists; select it instead")
            conn.execute(
                "INSERT INTO forecast_events VALUES (?,?,?,?,?,?)", (str(id_), *values, stamp(now))
            )
            return 1

    def claim(
        self,
        id_: UUID,
        event: UUID,
        source: str,
        probability: float,
        evidence: UUID,
        instrument: UUID,
        listings: tuple[ListingId, ...],
    ) -> int:
        # Identities may be case-sensitive on some platforms; do not silently merge them.
        source = source.strip()
        if (
            not source
            or len(source) > 150
            or not isfinite(probability)
            or not 0 <= probability <= 1
        ):
            raise ValueError("Provide a stable source identity and probability in [0,1]")
        values = (str(event), source, probability, str(evidence))
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            due = self._event_due(conn, event, instrument)
            old = conn.execute(
                "SELECT event,source,probability,evidence FROM forecasts WHERE id=?", (str(id_),)
            ).fetchone()
            if old is not None:
                if old != values:
                    raise ValueError("Conflicting claim ID")
                return 0
            now = stamp(datetime.now(UTC))
            if now >= due:
                raise ValueError("Forecast deadline has passed")
            require_linked_evidence(conn, evidence, now, listings)
            conn.execute("INSERT INTO forecasts VALUES (?,?,?,?,?,?)", (str(id_), *values, now))
            return 1

    def resolve(
        self,
        event: UUID,
        outcome: bool,
        evidence: UUID,
        instrument: UUID,
        listings: tuple[ListingId, ...],
    ) -> int:
        values = (int(outcome), str(evidence))
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            due = self._event_due(conn, event, instrument)
            old = conn.execute(
                "SELECT outcome,evidence FROM forecast_outcomes WHERE event=?", (str(event),)
            ).fetchone()
            if old is not None:
                if old != values:
                    raise ValueError("Outcome already recorded; do not overwrite research history")
                return 0
            now = stamp(datetime.now(UTC))
            if now < due:
                raise ValueError("Resolve only after the declared deadline")
            require_linked_evidence(conn, evidence, now, listings, not_before=due)
            conn.execute(
                "INSERT INTO forecast_outcomes VALUES (?,?,?,?)", (str(event), *values, now)
            )
            return 1

    @staticmethod
    def _event_due(conn: sqlite3.Connection, event: UUID, instrument: UUID) -> str:
        row = cast(
            tuple[str] | None,
            conn.execute(
                "SELECT due FROM forecast_events WHERE id=? AND instrument=?",
                (str(event), str(instrument)),
            ).fetchone(),
        )
        if row is None:
            raise ValueError("Unknown forecast event for this company")
        return row[0]

    def events(self, instrument: UUID, as_of: datetime) -> list[dict[str, object]]:
        cutoff = stamp(as_of)
        if not self.path.is_file():
            return []
        with closing(self._connect()) as conn:
            if not _has_table(conn, "forecast_events"):
                return []
            rows = cast(
                list[tuple[str, str, str, str, str, int | None]],
                conn.execute(
                    "SELECT e.id,e.category,e.question,e.due,e.known,o.outcome "
                    "FROM forecast_events e LEFT JOIN forecast_outcomes o "
                    "ON e.id=o.event AND o.known<=? WHERE e.instrument=? AND e.known<=? "
                    "ORDER BY e.known DESC,e.id LIMIT 100",
                    (cutoff, str(instrument), cutoff),
                ).fetchall(),
            )
        return [
            dict(
                id=id_,
                category=category,
                question=question,
                due=due,
                known=known,
                outcome=None if outcome is None else bool(outcome),
            )
            for id_, category, question, due, known, outcome in rows
        ]

    def aggregate(self, event: UUID, as_of: datetime, instrument: UUID) -> dict[str, object]:
        cutoff = stamp(as_of)
        with closing(self._connect()) as conn:
            if not _has_table(conn, "forecast_events"):
                raise ValueError("No forecast history")
            conn.execute("BEGIN")
            event_row = cast(
                tuple[str, str] | None,
                conn.execute(
                    "SELECT category,due FROM forecast_events "
                    "WHERE id=? AND known<=? AND instrument=?",
                    (str(event), cutoff, str(instrument)),
                ).fetchone(),
            )
            if event_row is None:
                raise ValueError("Unknown forecast event at cutoff")
            category, due = event_row
            # Stop at the declared deadline; never use outcomes resolved afterwards.
            cutoff = min(cutoff, due)
            rows = cast(
                list[_Vote],
                conn.execute(
                    "SELECT source,probability,evidence,known,"
                    "coalesce(json_extract(i.payload,'$.url'),'') FROM (SELECT *,"
                    "row_number() OVER (PARTITION BY source ORDER BY known DESC,id DESC) r "
                    "FROM forecasts WHERE event=? AND known<?) f "
                    "JOIN information i ON i.id=f.evidence WHERE r=1 ORDER BY known,source",
                    (str(event), cutoff),
                ).fetchall(),
            )
            # Restrict history to current sources, matching category, earlier resolved outcomes.
            history = cast(
                list[tuple[str, str, float, str, str, int]],
                conn.execute(
                    "SELECT f.event,f.source,f.probability,f.known,e.due,o.outcome "
                    "FROM forecasts f JOIN forecast_events e ON e.id=f.event "
                    "JOIN forecast_outcomes o ON o.event=e.id WHERE f.known<? "
                    "AND e.category=? AND o.known<? AND e.id<>? "
                    "AND f.source IN (SELECT value FROM json_each(?)) "
                    "ORDER BY f.known DESC,f.id DESC",
                    (cutoff, category, cutoff, str(event), json.dumps([r[0] for r in rows])),
                ).fetchall(),
            )
        losses: _Losses = {}
        used: set[tuple[str, str, str]] = set()
        for earlier, source, p, known, deadline, outcome in history:
            bucket = lead_bucket(datetime.fromisoformat(known), datetime.fromisoformat(deadline))
            key = (earlier, source, bucket)
            if key not in used:
                used.add(key)
                losses.setdefault((source, bucket), []).append((p - outcome) ** 2)
        return {
            "as_of": cutoff,
            "category": category,
            **aggregate_votes(rows, losses, datetime.fromisoformat(due)),
        }

    def capture_daily(self) -> int:
        """Freeze up to 20 open event forecasts per cycle, at actual capture time."""
        now = datetime.now(UTC)
        day = now.date().isoformat()
        cutoff = stamp(now)
        with closing(self._connect()) as conn:
            candidates = cast(
                list[tuple[str, str, str]],
                conn.execute(
                    "SELECT e.id,e.instrument,e.due FROM forecast_events e "
                    "WHERE e.known<=? AND e.due>? "
                    "AND EXISTS (SELECT 1 FROM forecasts f WHERE f.event=e.id AND f.known<?) "
                    "AND NOT EXISTS (SELECT 1 FROM forecast_snapshots s "
                    "WHERE s.event=e.id AND s.day=?) ORDER BY e.due,e.id LIMIT 20",
                    (cutoff, cutoff, cutoff, day),
                ).fetchall(),
            )
        count = 0
        for event, instrument, due in candidates:
            payload = self.aggregate(UUID(event), now, UUID(instrument))
            known = stamp(datetime.now(UTC))
            if known >= due or payload["weighted_probability"] is None:
                continue
            with closing(self._connect()) as conn, conn:
                result = conn.execute(
                    "INSERT OR IGNORE INTO forecast_snapshots VALUES (?,?,?,?)",
                    (event, day, known, json.dumps(payload, sort_keys=True)),
                )
                count += result.rowcount
        return count

    def snapshots(self, event: UUID, as_of: datetime) -> list[dict[str, object]]:
        if not self.path.is_file():
            return []
        with closing(self._connect()) as conn:
            if not _has_table(conn, "forecast_snapshots"):
                return []
            rows = cast(
                list[tuple[str, str]],
                conn.execute(
                    "SELECT known,payload FROM forecast_snapshots WHERE event=? AND known<=? "
                    "ORDER BY known DESC LIMIT 30",
                    (str(event), stamp(as_of)),
                ).fetchall(),
            )
        return [
            dict(cast(dict[str, object], json.loads(payload)), captured_at=known)
            for known, payload in rows
        ]

    def snapshot_evidence(
        self, event: UUID, day: date, instrument: UUID, *, as_of: datetime
    ) -> ForecastSnapshotEvidence:
        """Select one exact captured forecast without recalculating or exposing its claims."""
        error = "No eligible frozen forecast for the selected company, day and cutoff"
        if not self.path.is_file():
            raise ValueError(error)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            if not _has_table(conn, "forecast_snapshots"):
                raise ValueError(error)
            row = cast(
                tuple[str, bytes] | None,
                conn.execute(
                    "SELECT s.known, CAST(s.payload AS BLOB) FROM forecast_snapshots s "
                    "JOIN forecast_events e ON e.id=s.event "
                    "WHERE s.event=? AND s.day=? AND e.instrument=? AND s.known<=? "
                    "AND e.known<=s.known AND s.known<e.due "
                    "AND length(CAST(s.payload AS BLOB))<=?",
                    (
                        str(event),
                        day.isoformat(),
                        str(instrument),
                        stamp(as_of),
                        _MAX_LINKED_SNAPSHOT_BYTES,
                    ),
                ).fetchone(),
            )
        if row is None:
            raise ValueError(error)
        known, payload = row
        decoded = parse_research_json(payload, input_name="frozen forecast")
        if not isinstance(decoded, dict):
            raise ValueError("Invalid frozen forecast payload")
        data = cast(dict[str, object], decoded)
        aggregation_cutoff = data.get("as_of")
        if not isinstance(aggregation_cutoff, str):
            raise ValueError("Invalid frozen forecast cutoff")
        try:
            captured = utc_timestamp(datetime.fromisoformat(known))
            aggregated = utc_timestamp(datetime.fromisoformat(aggregation_cutoff))
        except ValueError:
            raise ValueError("Invalid frozen forecast cutoff") from None
        if aggregated.date() != day or not aggregated <= captured <= utc_timestamp(as_of):
            raise ValueError("Invalid frozen forecast cutoff")
        return ForecastSnapshotEvidence(
            instrument,
            event,
            day,
            captured,
            sha256(payload).hexdigest(),
            _snapshot_probability(data.get("weighted_probability")),
            _snapshot_probability(data.get("equal_probability")),
        )

    def evaluate(self, instrument: UUID, as_of: datetime) -> dict[str, object]:
        """Fixed >=7-day lead comparison: one latest eligible frozen prediction per event."""
        empty: dict[str, object] = {
            "samples": 0,
            "weighted_brier": None,
            "equal_brier": None,
            "min_lead_days": 7,
        }
        if not self.path.is_file():
            return empty
        cutoff = stamp(as_of)
        with closing(self._connect()) as conn:
            if not _has_table(conn, "forecast_snapshots"):
                return empty
            rows = cast(
                list[tuple[str, str, str, str, int]],
                conn.execute(
                    "SELECT e.id,e.due,s.known,s.payload,o.outcome FROM forecast_snapshots s "
                    "JOIN forecast_events e ON e.id=s.event "
                    "JOIN forecast_outcomes o ON o.event=e.id WHERE e.instrument=? "
                    "AND o.known<=? AND s.known<=? ORDER BY e.id,s.known DESC",
                    (str(instrument), cutoff, cutoff),
                ).fetchall(),
            )
        used: set[str] = set()
        weighted = equal = 0.0
        for event, due, known, payload, outcome in rows:
            if event in used or datetime.fromisoformat(due) - datetime.fromisoformat(
                known
            ) < timedelta(days=7):
                continue
            data = cast(dict[str, object], json.loads(payload))
            w, e = data.get("weighted_probability"), data.get("equal_probability")
            if not isinstance(w, (float, int)) or not isinstance(e, (float, int)):
                continue
            used.add(event)
            weighted += (w - outcome) ** 2
            equal += (e - outcome) ** 2
        n = len(used)
        return {
            **empty,
            "samples": n,
            "weighted_brier": weighted / n if n else None,
            "equal_brier": equal / n if n else None,
        }


def capture_forecasts(data: Path) -> int:
    """Avoid initializing forecast tables on idle installations with no journal."""
    path = data / "information.sqlite"
    if not path.is_file():
        return 0
    now = datetime.now(UTC)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        if not _has_table(conn, "forecast_events"):
            return 0
        if (
            conn.execute(
                "SELECT 1 FROM forecast_events WHERE due>? LIMIT 1", (stamp(now),)
            ).fetchone()
            is None
        ):
            return 0
    return ForecastStore(path).capture_daily()
