"""Confirmed scoped claims and immutable, bounded retrospective evaluations."""

import json
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, date, datetime, time, timedelta
from math import fsum, isclose
from pathlib import Path
from statistics import mean
from typing import Literal, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from quant_platform.domain.instruments import ListingId
from quant_platform.factor_definitions import definitions
from quant_platform.information import InformationStore, require_linked_evidence
from quant_platform.objective_metrics import FINANCIAL_DELAY_DAYS, SEC_METRICS
from quant_platform.operations import stamp
from quant_platform.state_factors import (
    RUBRIC_VERSION,
    ObjectiveObservation,
    Scope,
    StateClaim,
    StateEstimate,
    StateKey,
    estimate_state,
    independent_claims,
    label_deadline,
    latest_measurement,
    resolve_state,
    score_state,
    state_rubric,
)
from quant_platform.state_weights import (
    WEIGHT_METHOD,
    SourceWeight,
    claim_category,
    lead_band,
    period_band,
    weights_from_losses,
)

DELAY_DAYS = 30
ESTIMATE_METHOD = "independent_unweighted_median_v1"
SNAPSHOT_RECENT_DAYS = 30
AGGREGATE_PROTOCOL = "objective_preperiod_7d_v1"
AGGREGATE_LEAD_DAYS = 7
AGGREGATE_MAX_AGE_DAYS = 30
_SCHEMA = """
CREATE TABLE IF NOT EXISTS state_records (
 id TEXT PRIMARY KEY, target TEXT NOT NULL, known TEXT NOT NULL,
 freeze TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS state_target_known ON state_records(target, known);
CREATE INDEX IF NOT EXISTS state_pending ON state_records(kind, freeze, id);
CREATE INDEX IF NOT EXISTS state_record_known ON state_records(known, id);
CREATE INDEX IF NOT EXISTS state_source ON state_records(json_extract(payload,'$.source'));
CREATE TABLE IF NOT EXISTS state_evaluations (
 id TEXT PRIMARY KEY REFERENCES state_records(id), known TEXT NOT NULL,
 status TEXT NOT NULL, payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS state_evaluation_known ON state_evaluations(known);
CREATE TABLE IF NOT EXISTS state_snapshots (
 target TEXT NOT NULL, day TEXT NOT NULL, known TEXT NOT NULL,
 method TEXT NOT NULL, payload TEXT NOT NULL,
 PRIMARY KEY(target, day, method));
"""


class StateRecord(BaseModel):
    """Explicit human normalization; source/group/cluster are reviewed identities."""

    model_config = ConfigDict(extra="forbid")
    id: UUID
    scope: Scope
    entity: str = Field(min_length=1, max_length=200)
    factor: str = Field(min_length=1, max_length=50)
    metric: str = Field(min_length=1, max_length=80)
    unit: str = Field(min_length=1, max_length=80)
    period_start: date
    period_end: date
    kind: Literal["claim", "objective"]
    source: str = Field(min_length=1, max_length=200)
    group: str = Field(min_length=1, max_length=200)
    evidence_cluster: str = Field(min_length=1, max_length=200)
    evidence: UUID
    quote: str = Field(min_length=1, max_length=500)
    value: float = Field(strict=True, allow_inf_nan=False, ge=-1e12, le=1e12)
    authored_at: datetime | None = None
    confirmed: Literal[True]

    def key(self) -> StateKey:
        return StateKey(
            self.scope,
            self.entity,
            self.factor,
            self.metric,
            self.period_start,
            self.period_end,
            self.unit,
            RUBRIC_VERSION,
        )

    def claim(self, known: datetime) -> StateClaim:
        return StateClaim(
            self.key(),
            self.source,
            self.group,
            self.evidence_cluster,
            str(self.evidence),
            self.value,
            known,
            self.authored_at,
        )

    def observation(self, known: datetime) -> ObjectiveObservation:
        return ObjectiveObservation(
            self.key(),
            self.value,
            known,
            str(self.evidence),
            self.source,
            self.group,
            self.evidence_cluster,
        )

    def freeze(self) -> datetime:
        # New exact financial targets need time for annual and quarterly filings.
        # Previously stored freezes are never recalculated.
        delay = (
            FINANCIAL_DELAY_DAYS
            if (
                self.scope == "company"
                and self.unit in ("usd_millions", "cad_millions")
                and any(
                    (self.factor, self.metric) == (factor, metric)
                    for factor, metric, _ in SEC_METRICS.values()
                )
            )
            else DELAY_DAYS
        )
        return datetime.combine(label_deadline(self.key(), delay), time.min, UTC)


def _target(row: StateRecord) -> str:
    return json.dumps(asdict(row.key()), sort_keys=True, default=str)


def _exists(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute("SELECT 1 FROM sqlite_master WHERE name='state_records'").fetchone()
        is not None
    )


def record_state(path: Path, row: StateRecord, listings: tuple[ListingId, ...] = ()) -> int:
    """Validate original evidence and append at actual normalization time, never backdate."""
    if any(
        s != s.strip().casefold()
        for s in (row.entity, row.metric, row.unit, row.source, row.group, row.evidence_cluster)
    ):
        raise ValueError("Use canonical lowercase, trimmed state and source identifiers")
    if not 1900 <= row.period_start.year <= row.period_end.year <= 9998:
        raise ValueError("State period must be between 1900 and 9998")
    if row.scope == "company" and not listings:
        raise ValueError("Company state requires registered company listings")
    if row.kind == "objective" and row.authored_at is not None:
        raise ValueError("Objective observations use verified receipt, not author time")
    if not path.is_file():
        raise ValueError("Capture the supporting evidence first")
    InformationStore(path)
    payload = row.model_dump_json()
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(_SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        existing = cast(
            tuple[str] | None,
            conn.execute("SELECT payload FROM state_records WHERE id=?", (str(row.id),)).fetchone(),
        )
        if existing is not None:
            if StateRecord.model_validate_json(existing[0]) != row:
                raise ValueError("State record ID already used for different content")
            return 0
        now = datetime.now(UTC)
        known = stamp(now)
        if row.factor not in state_rubric(definitions(path, now))[row.scope]:
            raise ValueError("Choose a defined factor for this scope")
        row.claim(now)  # validate finite values, period and author chronology
        freeze = row.freeze()
        if row.kind == "objective" and now.date() < row.period_end:
            raise ValueError("Objective outcomes must describe a completed period")
        if row.scope == "company":
            require_linked_evidence(conn, row.evidence, known, listings)
        evidence = cast(
            tuple[str] | None,
            conn.execute(
                "SELECT payload FROM information WHERE id=? AND available_at<=?",
                (str(row.evidence), known),
            ).fetchone(),
        )
        if evidence is None:
            raise ValueError("Supporting evidence is missing")
        content = cast(dict[str, object], json.loads(evidence[0]))
        if not row.quote.strip() or not any(
            isinstance(text, str) and row.quote in text
            for text in (content.get("title"), content.get("notes"))
        ):
            raise ValueError("Quote must be an exact substring of captured evidence")
        if row.authored_at is not None:
            published = content.get("published_at")
            if (
                not isinstance(published, str)
                or datetime.fromisoformat(published) != row.authored_at
            ):
                raise ValueError("Author time must match reviewed evidence publication time")
        duplicate = conn.execute(
            "SELECT 1 FROM state_records WHERE target=? AND kind=? "
            "AND json_extract(payload,'$.source')=? AND json_extract(payload,'$.evidence')=?",
            (_target(row), row.kind, row.source, str(row.evidence)),
        ).fetchone()
        if duplicate is not None:
            raise ValueError("Source evidence already recorded for this target")
        conn.execute(
            "INSERT INTO state_records VALUES (?,?,?,?,?,?)",
            (str(row.id), _target(row), known, stamp(freeze), row.kind, payload),
        )
    return 1


def resolve_due(path: Path, *, limit: int = 20) -> int:
    """At most 20 matured claims per tick; preserve missing/conflicting outcomes too."""
    if not 1 <= limit <= 100:
        raise ValueError("Bound the resolution batch to 1–100")
    if not path.is_file():
        return 0
    with closing(sqlite3.connect(path)) as conn, conn:
        if not _exists(conn):
            return 0
        conn.execute("BEGIN IMMEDIATE")
        as_of = datetime.now(UTC)
        cutoff = stamp(as_of)
        pending = cast(
            list[tuple[str, str, str, str, str]],
            conn.execute(
                "SELECT r.id,r.target,r.known,r.freeze,r.payload FROM state_records r "
                "WHERE r.kind='claim' AND r.freeze<=? AND r.known<=? AND NOT EXISTS "
                "(SELECT 1 FROM state_evaluations e WHERE e.id=r.id) "
                "ORDER BY r.freeze,r.id LIMIT ?",
                (cutoff, cutoff, limit),
            ).fetchall(),
        )
        for id_, target, known, freeze, payload in pending:
            row = StateRecord.model_validate_json(payload)
            claim = row.claim(datetime.fromisoformat(known))
            result: dict[str, object] = {}
            status = "unresolved"
            if known >= freeze:
                status = "late_claim"
            else:
                candidates = cast(
                    list[tuple[str, str]],
                    conn.execute(
                        "SELECT known,payload FROM state_records WHERE target=? "
                        "AND known>? AND known<=? ORDER BY known,id LIMIT 1001",
                        (target, known, freeze),
                    ).fetchall(),
                )
                if len(candidates) > 1000:
                    status = "capacity_exceeded"
                else:
                    estimates: list[StateClaim] = []
                    observations: list[ObjectiveObservation] = []
                    for received, raw in candidates:
                        item = StateRecord.model_validate_json(raw)
                        at = datetime.fromisoformat(received)
                        if item.kind == "claim":
                            estimates.append(item.claim(at))
                        else:
                            observations.append(item.observation(at))
                    try:
                        label = resolve_state(
                            claim,
                            tuple(observations),
                            tuple(estimates),
                            freeze_at=datetime.fromisoformat(freeze),
                            as_of=as_of,
                        )
                    except ValueError:
                        status = "conflict"
                    else:
                        if label is not None:
                            status = label.kind
                            result = {
                                "label": asdict(label),
                                "error": asdict(score_state(claim, label)),
                            }
            conn.execute(
                "INSERT INTO state_evaluations VALUES (?,?,?,?)",
                (id_, cutoff, status, json.dumps(result, default=str, sort_keys=True)),
            )
        return len(pending)


def journal(
    path: Path,
    as_of: datetime,
    *,
    offset: int = 0,
    kind: Literal["", "claim", "objective"] = "",
) -> dict[str, object]:
    """Bounded inspection; evaluation joins respect actual knowledge timestamps."""
    result: dict[str, object] = {
        "records": [],
        "has_more": False,
        "delay_days": DELAY_DAYS,
        "financial_delay_days": FINANCIAL_DELAY_DAYS,
    }
    if not 0 <= offset <= 1_000_000:
        raise ValueError("Invalid state journal offset")
    if not path.is_file():
        return result
    cutoff = stamp(as_of)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        if not _exists(conn):
            return result
        rows = cast(
            list[tuple[str, str, str, str | None, str | None]],
            conn.execute(
                "SELECT r.payload,r.known,r.freeze,e.status,e.payload FROM state_records r "
                "LEFT JOIN state_evaluations e ON e.id=r.id AND e.known<=? "
                "WHERE r.known<=? AND (?='' OR r.kind=?) "
                "ORDER BY r.known DESC,r.id LIMIT 51 OFFSET ?",
                (cutoff, cutoff, kind, kind, offset),
            ).fetchall(),
        )
    result["records"] = [
        dict(
            StateRecord.model_validate_json(raw).model_dump(mode="json"),
            known=known,
            freeze=freeze,
            status=status or "pending",
            evaluation=cast(dict[str, object], json.loads(evaluation)) if evaluation else None,
        )
        for raw, known, freeze, status, evaluation in rows[:50]
    ]
    result["has_more"] = len(rows) > 50
    return result


def reputation(path: Path, source: str, as_of: datetime) -> dict[str, object]:
    """Descriptive errors, one sample per target/role/horizon/label kind per source."""
    if not source.strip() or len(source) > 200:
        raise ValueError("Choose a source identifier")
    result: dict[str, object] = {"groups": [], "has_more": False}
    if not path.is_file():
        return result
    cutoff = stamp(as_of)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        if not _exists(conn):
            return result
        rows = cast(
            list[tuple[str, str, str, str, str, str, str, str, int, int, float, float]],
            conn.execute(
                "WITH samples AS (SELECT r.target,r.known,r.id,e.status,"
                "json_extract(r.target,'$.rubric') rubric,"
                "json_extract(e.payload,'$.error.scope') scope,"
                "json_extract(e.payload,'$.error.factor') factor,"
                "json_extract(e.payload,'$.error.metric') metric,"
                "json_extract(e.payload,'$.error.unit') unit,"
                "json_extract(e.payload,'$.error.timing') timing,"
                "CASE WHEN json_extract(e.payload,'$.error.available_lead_days')<=0 "
                "THEN '0 or past' "
                "WHEN json_extract(e.payload,'$.error.available_lead_days')<=30 THEN '1-30' "
                "WHEN json_extract(e.payload,'$.error.available_lead_days')<=90 THEN '31-90' "
                "ELSE '91+' END horizon,"
                "CAST(julianday(date(r.freeze))-julianday(json_extract(r.target,'$.period_end')) "
                "AS INTEGER) delay_days,"
                "json_extract(e.payload,'$.error.absolute_error') loss,"
                "json_extract(e.payload,'$.error.signed_error') bias "
                "FROM state_evaluations e JOIN state_records r ON r.id=e.id "
                "WHERE e.known<=? AND r.known<=? AND e.status IN ('objective','crowd_proxy') "
                "AND json_extract(r.payload,'$.source')=?), ranked AS ("
                "SELECT *,row_number() OVER (PARTITION BY target,timing,horizon,status,delay_days "
                "ORDER BY known DESC,id DESC) rank FROM samples) "
                "SELECT rubric,scope,factor,metric,unit,timing,horizon,status,delay_days,"
                "count(*),avg(loss),avg(bias) FROM ranked WHERE rank=1 "
                "GROUP BY rubric,scope,factor,metric,unit,timing,horizon,status,delay_days "
                "ORDER BY count(*) DESC,rubric,scope,factor,metric,unit,"
                "timing,horizon,status,delay_days "
                "LIMIT 101",
                (cutoff, cutoff, source),
            ).fetchall(),
        )
    result["groups"] = [
        {
            "rubric": rubric,
            "scope": scope,
            "factor": factor,
            "metric": metric,
            "unit": unit,
            "timing": timing,
            "horizon": horizon,
            "label_kind": status,
            "samples": count,
            "delay_days": delay_days,
            "mae": loss,
            "bias": bias,
        }
        for (
            rubric,
            scope,
            factor,
            metric,
            unit,
            timing,
            horizon,
            status,
            delay_days,
            count,
            loss,
            bias,
        ) in rows[:100]
    ]
    result["has_more"] = len(rows) > 100
    return result


def _estimate(
    conn: sqlite3.Connection,
    target: str,
    as_of: datetime,
) -> StateEstimate | None:
    rows = cast(
        list[tuple[str, str]],
        conn.execute(
            "SELECT known,payload FROM state_records WHERE target=? AND known<=? "
            "AND kind='claim' ORDER BY known,id LIMIT 1001",
            (target, stamp(as_of)),
        ).fetchall(),
    )
    if len(rows) > 1000:
        raise ValueError("Target exceeds baseline capacity; review the target definition")
    claims = tuple(
        StateRecord.model_validate_json(raw).claim(datetime.fromisoformat(known))
        for known, raw in rows
    )
    return estimate_state(claims[0].key, claims, as_of) if claims else None


def capture_states(path: Path, *, limit: int = 20) -> int:
    """First actual daily estimate per active target; never synthesize missed days."""
    if not 1 <= limit <= 100:
        raise ValueError("Bound the state snapshot batch to 1–100")
    if not path.is_file():
        return 0
    with closing(sqlite3.connect(path)) as conn, conn:
        if not _exists(conn):
            return 0
        conn.executescript(_SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        now = datetime.now(UTC)
        cutoff = stamp(now)
        day = now.date().isoformat()
        earliest = (now.date() - timedelta(days=SNAPSHOT_RECENT_DAYS)).isoformat()
        targets = cast(
            list[tuple[str]],
            conn.execute(
                "SELECT DISTINCT r.target FROM state_records r WHERE r.kind='claim' "
                "AND r.known<=? AND json_extract(r.target,'$.period_end')>=? "
                "AND NOT EXISTS (SELECT 1 FROM state_snapshots s WHERE s.target=r.target "
                "AND s.day=? AND s.method=?) ORDER BY r.target LIMIT ?",
                (cutoff, earliest, day, ESTIMATE_METHOD, limit),
            ).fetchall(),
        )
        for (target,) in targets:
            try:
                estimate = _estimate(conn, target, now)
            except ValueError:
                # Preserve a visible abstention instead of stalling other targets.
                payload: dict[str, object] = {"status": "unavailable", "estimate": None}
            else:
                payload = {
                    "status": "complete" if estimate else "no_claims",
                    "estimate": asdict(estimate) if estimate else None,
                }
            conn.execute(
                "INSERT INTO state_snapshots VALUES (?,?,?,?,?)",
                (
                    target,
                    day,
                    cutoff,
                    ESTIMATE_METHOD,
                    json.dumps(payload, default=str, sort_keys=True),
                ),
            )
        return len(targets)


def _measurement(conn: sqlite3.Connection, target: str, cutoff: str) -> dict[str, object]:
    """Inspect actual objective versions without copying them into daily snapshots."""
    rows = cast(
        list[tuple[str, str]],
        conn.execute(
            "SELECT known,payload FROM state_records WHERE target=? AND known<=? "
            "AND kind='objective' ORDER BY known DESC,id LIMIT 1001",
            (target, cutoff),
        ).fetchall(),
    )
    if len(rows) > 1000:
        return {"status": "capacity_exceeded", "observation": None}
    observations = tuple(
        StateRecord.model_validate_json(raw).observation(datetime.fromisoformat(known))
        for known, raw in rows
    )
    try:
        latest = latest_measurement(observations)
    except ValueError:
        return {"status": "conflict", "observation": None}
    return {
        "status": "complete" if latest is not None else "no_measurements",
        "observation": asdict(latest) if latest is not None else None,
    }


def _comparison(
    conn: sqlite3.Connection,
    target: str,
    claims: tuple[StateClaim, ...],
    captured: datetime,
    freeze: str,
) -> dict[str, object]:
    """Replay alternatives at the actual frozen capture, using only prior objective errors."""
    accepted = independent_claims(claims)
    key = accepted[0].key
    equal_mean = mean(row.value for row in accepted)
    result: dict[str, object] = {
        "method": WEIGHT_METHOD,
        "status": "capacity_exceeded",
        "equal_mean": equal_mean,
    }
    if len(accepted) > 100:
        return result
    sources = tuple(row.source for row in accepted)
    categories = {row.source: claim_category(row) for row in accepted}
    delay = (datetime.fromisoformat(freeze).date() - key.period_end).days
    # Same entity and metric avoids comparing absolute dollar errors across companies.
    # Resolve only outcomes actually scored before capture, not merely past periods.
    rows = cast(
        list[tuple[str, str, str, str, int, float]],
        conn.execute(
            "SELECT r.target,json_extract(r.payload,'$.source'),"
            "json_extract(e.payload,'$.error.timing'),r.freeze,"
            "json_extract(e.payload,'$.error.available_lead_days'),"
            "json_extract(e.payload,'$.error.absolute_error') "
            "FROM state_records r JOIN state_evaluations e ON e.id=r.id "
            "WHERE e.status='objective' AND e.known<? AND r.known<? AND r.target<>? "
            "AND json_extract(r.payload,'$.source') IN (SELECT value FROM json_each(?)) "
            "AND json_extract(r.target,'$.scope')=? AND json_extract(r.target,'$.entity')=? "
            "AND json_extract(r.target,'$.factor')=? AND json_extract(r.target,'$.metric')=? "
            "AND json_extract(r.target,'$.unit')=? AND json_extract(r.target,'$.rubric')=? "
            "AND json_extract(r.target,'$.period_end')<=? "
            "ORDER BY r.known DESC,r.id DESC LIMIT 5001",
            (
                stamp(captured),
                stamp(captured),
                target,
                json.dumps(sources),
                key.scope,
                key.entity,
                key.factor,
                key.metric,
                key.unit,
                key.rubric,
                key.period_start.isoformat(),
            ),
        ).fetchall(),
    )
    if len(rows) > 5000:
        return result
    losses: dict[str, list[float]] = {}
    seen: set[tuple[str, str]] = set()
    adapter = TypeAdapter(StateKey)
    for previous, source, timing, previous_freeze, lead, loss in rows:
        if categories[source] != (timing, lead_band(lead)):
            continue
        earlier = adapter.validate_json(previous)
        if period_band(earlier) != period_band(key):
            continue
        if (datetime.fromisoformat(previous_freeze).date() - earlier.period_end).days != delay:
            continue
        sample = (source, previous)
        if sample not in seen:
            seen.add(sample)
            losses.setdefault(source, []).append(loss)
    # Compare weighting within each temporal category, not across unlike horizons.
    weights_by_source: dict[str, SourceWeight] = {}
    for category in sorted(set(categories.values())):
        members = tuple(source for source in sources if categories[source] == category)
        weights_by_source.update((row.source, row) for row in weights_from_losses(members, losses))
    weights = tuple(weights_by_source[source] for source in sources)
    active = any(weight.weight != 1 for weight in weights)
    weighted = equal_mean
    if active:
        weighted = fsum(
            row.value * weight.weight for row, weight in zip(accepted, weights, strict=True)
        ) / fsum(weight.weight for weight in weights)
    return result | {
        "status": "weighted" if active else "neutral",
        "weighted_mean": weighted,
        "weights": [asdict(weight) for weight in weights],
    }


def _snapshot_accuracy(conn: sqlite3.Connection, target: str, as_of: datetime) -> dict[str, object]:
    """One causal, immutable input snapshot per exact target, objective labels only."""
    key = TypeAdapter(StateKey).validate_json(target)
    deadline = datetime.combine(
        key.period_start - timedelta(days=AGGREGATE_LEAD_DAYS), time.min, UTC
    )
    result: dict[str, object] = {
        "protocol": AGGREGATE_PROTOCOL,
        "deadline": stamp(deadline),
        "status": "no_eligible_snapshot",
    }
    if as_of < deadline:
        return result | {"status": "pending_prediction_deadline"}
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='state_snapshots'").fetchone():
        return result
    snapshot = cast(
        tuple[str, str] | None,
        conn.execute(
            "SELECT known,payload FROM state_snapshots WHERE target=? AND method=? "
            "AND known<=? AND known>=? ORDER BY known DESC LIMIT 1",
            (
                target,
                ESTIMATE_METHOD,
                stamp(deadline),
                stamp(deadline - timedelta(days=AGGREGATE_MAX_AGE_DAYS)),
            ),
        ).fetchone(),
    )
    if snapshot is None:
        return result
    known, raw = snapshot
    payload = cast(dict[str, object], json.loads(raw))
    result.update({"captured": known, "method": ESTIMATE_METHOD})
    if payload.get("status") != "complete" or payload.get("estimate") is None:
        return result | {"status": "snapshot_unavailable"}
    estimate = TypeAdapter(StateEstimate).validate_python(payload["estimate"])
    result["prediction"] = estimate.median
    result["contributors"] = len(estimate.contributors)
    candidates = cast(
        list[tuple[str, str, str]],
        conn.execute(
            "SELECT known,freeze,payload FROM state_records WHERE target=? AND kind='claim' "
            "AND known<=? ORDER BY known,id LIMIT 1001",
            (target, known),
        ).fetchall(),
    )
    if len(candidates) > 1000:
        return result | {"status": "capacity_exceeded"}
    claims = tuple(
        StateRecord.model_validate_json(item).claim(datetime.fromisoformat(received))
        for received, _, item in candidates
    )
    # Verify historical inputs still reproduce this version; never substitute a fresh estimate.
    if estimate_state(key, claims, datetime.fromisoformat(known)) != estimate:
        return result | {"status": "snapshot_mismatch"}
    freezes = {freeze for _, freeze, _ in candidates}
    if len(freezes) != 1:
        return result | {"status": "ambiguous_label_deadline"}
    freeze = freezes.pop()
    result["freeze"] = freeze
    if stamp(as_of) < freeze:
        return result | {"status": "pending_label"}
    observations = cast(
        list[tuple[str, str]],
        conn.execute(
            "SELECT known,payload FROM state_records WHERE target=? AND kind='objective' "
            "AND known<=? ORDER BY known,id LIMIT 1001",
            (target, freeze),
        ).fetchall(),
    )
    if len(observations) > 1000:
        return result | {"status": "capacity_exceeded"}
    outcomes = tuple(
        StateRecord.model_validate_json(item).observation(datetime.fromisoformat(received))
        for received, item in observations
    )
    if any(row.known_at.date() < key.period_end for row in outcomes):
        return result | {"status": "noncausal_measurement"}
    # Exclude overlap with every eligible claim, including indirect/duplicate contributors.
    sources = {row.source for row in claims}
    groups = {row.group for row in claims}
    clusters = {row.evidence_cluster for row in claims}
    evidence = {row.evidence_id for row in claims}
    if any(
        row.source in sources
        or row.group in groups
        or row.evidence_cluster in clusters
        or row.evidence_id in evidence
        for row in outcomes
    ):
        return result | {"status": "dependent_measurement"}
    try:
        label = latest_measurement(outcomes)
    except ValueError:
        return result | {"status": "conflict"}
    if label is None:
        return result | {"status": "no_objective_label"}
    error = estimate.median - label.value
    comparison = _comparison(conn, target, claims, datetime.fromisoformat(known), freeze)
    for name in ("equal_mean", "weighted_mean"):
        prediction = comparison.get(name)
        if isinstance(prediction, (int, float)):
            comparison[f"{name}_absolute_error"] = abs(prediction - label.value)
    return result | {
        "comparison": comparison,
        "status": "scored",
        "label": label.value,
        "label_known": stamp(label.known_at),
        "label_evidence": label.evidence_id,
        "signed_error": error,
        "absolute_error": abs(error),
    }


def _coverage_inventory(conn: sqlite3.Connection | None, cutoff: str) -> dict[str, object]:
    """Count captured inputs, not independent or eligible evaluation samples."""
    result: dict[str, object] = {
        "journal_status": "database_missing" if conn is None else "journal_missing",
        "claim_records": 0,
        "claim_targets": 0,
        "objective_records": 0,
        "objective_targets": 0,
        "exact_overlap_targets": 0,
        "snapshot_records": 0,
        "snapshot_targets": 0,
        "claim_targets_without_snapshot": 0,
    }
    if conn is None or not _exists(conn):
        return result
    result["journal_status"] = "present"
    counts = cast(
        list[tuple[str, int, int]],
        conn.execute(
            "SELECT kind,COUNT(*),COUNT(DISTINCT target) FROM state_records "
            "WHERE known<=? GROUP BY kind",
            (cutoff,),
        ).fetchall(),
    )
    for kind, records, targets in counts:
        if kind in ("claim", "objective"):
            result[f"{kind}_records"] = records
            result[f"{kind}_targets"] = targets
    overlap = cast(
        tuple[int],
        conn.execute(
            "SELECT COUNT(DISTINCT c.target) FROM state_records c "
            "WHERE c.kind='claim' AND c.known<=? AND EXISTS "
            "(SELECT 1 FROM state_records o WHERE o.target=c.target "
            "AND o.kind='objective' AND o.known<=?)",
            (cutoff, cutoff),
        ).fetchone(),
    )
    result["exact_overlap_targets"] = overlap[0]
    result["claim_targets_without_snapshot"] = result["claim_targets"]
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='state_snapshots'").fetchone():
        snapshots = cast(
            tuple[int, int],
            conn.execute(
                "SELECT COUNT(*),COUNT(DISTINCT target) FROM state_snapshots "
                "WHERE method=? AND known<=?",
                (ESTIMATE_METHOD, cutoff),
            ).fetchone(),
        )
        result["snapshot_records"], result["snapshot_targets"] = snapshots
        missing = cast(
            tuple[int],
            conn.execute(
                "SELECT COUNT(DISTINCT c.target) FROM state_records c "
                "WHERE c.kind='claim' AND c.known<=? AND NOT EXISTS "
                "(SELECT 1 FROM state_snapshots s WHERE s.target=c.target "
                "AND s.method=? AND s.known<=?)",
                (cutoff, ESTIMATE_METHOD, cutoff),
            ).fetchone(),
        )
        result["claim_targets_without_snapshot"] = missing[0]
    return result


def aggregate_accuracy(path: Path, as_of: datetime, *, offset: int = 0) -> dict[str, object]:
    """Bounded read-only research page; no repeated daily samples or mixed-unit averages."""
    if not 0 <= offset <= 100_000:
        raise ValueError("Invalid accuracy report offset")
    result: dict[str, object] = {
        "as_of": stamp(as_of),
        "protocol": AGGREGATE_PROTOCOL,
        "records": [],
        "has_more": False,
    }
    if not path.is_file():
        result["inventory"] = _coverage_inventory(None, stamp(as_of))
        return result
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        result["inventory"] = _coverage_inventory(conn, stamp(as_of))
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='state_snapshots'").fetchone():
            return result
        targets = cast(
            list[tuple[str]],
            conn.execute(
                "SELECT DISTINCT target FROM state_snapshots WHERE method=? AND known<=? "
                "ORDER BY target LIMIT 51 OFFSET ?",
                (ESTIMATE_METHOD, stamp(as_of), offset),
            ).fetchall(),
        )
        result["records"] = [
            {"target": json.loads(target), **_snapshot_accuracy(conn, target, as_of)}
            for (target,) in targets[:50]
        ]
        result["has_more"] = len(targets) > 50
    return result


def aggregation_summary(path: Path, as_of: datetime, *, limit: int = 500) -> dict[str, object]:
    """Read-only paired research report, bounded and stratified by comparable targets."""
    if not 1 <= limit <= 1000:
        raise ValueError("Choose 1–1000 targets for the comparison report")
    result: dict[str, object] = {
        "as_of": stamp(as_of),
        "protocol": AGGREGATE_PROTOCOL,
        "weight_method": WEIGHT_METHOD,
        "targets": 0,
        "truncated": False,
        "statuses": {},
        "comparison_statuses": {},
        "groups": [],
    }
    if not path.is_file():
        result["inventory"] = _coverage_inventory(None, stamp(as_of))
        return result
    statuses: Counter[str] = Counter()
    comparisons: Counter[str] = Counter()
    groups: dict[tuple[str, ...], list[tuple[float, float, float, bool]]] = {}
    adapter = TypeAdapter(StateKey)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        result["inventory"] = _coverage_inventory(conn, stamp(as_of))
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='state_snapshots'").fetchone():
            return result
        targets = cast(
            list[tuple[str]],
            conn.execute(
                "SELECT DISTINCT target FROM state_snapshots WHERE method=? AND known<=? "
                "ORDER BY target LIMIT ?",
                (ESTIMATE_METHOD, stamp(as_of), limit + 1),
            ).fetchall(),
        )
        for (target,) in targets[:limit]:
            row = _snapshot_accuracy(conn, target, as_of)
            statuses[cast(str, row["status"])] += 1
            if row["status"] != "scored":
                continue
            comparison = cast(dict[str, object], row["comparison"])
            status = cast(str, comparison["status"])
            comparisons[status] += 1
            if status not in ("weighted", "neutral"):
                continue
            key = adapter.validate_json(target)
            delay = (datetime.fromisoformat(cast(str, row["freeze"])).date() - key.period_end).days
            group = (
                key.scope,
                key.entity,
                key.factor,
                key.metric,
                key.unit,
                key.rubric,
                period_band(key),
                str(delay),
            )
            groups.setdefault(group, []).append(
                (
                    cast(float, row["absolute_error"]),
                    cast(float, comparison["equal_mean_absolute_error"]),
                    cast(float, comparison["weighted_mean_absolute_error"]),
                    status == "weighted",
                )
            )
    result.update(
        {
            "targets": min(limit, len(targets)),
            "truncated": len(targets) > limit,
            "statuses": dict(statuses),
            "comparison_statuses": dict(comparisons),
            "groups": [
                {
                    "scope": group[0],
                    "entity": group[1],
                    "factor": group[2],
                    "metric": group[3],
                    "unit": group[4],
                    "rubric": group[5],
                    "period_band": group[6],
                    "label_delay_days": int(group[7]),
                    "paired_targets": len(errors),
                    "nonneutral_targets": sum(active for _, _, _, active in errors),
                    "median_mae": mean(a for a, _, _, _ in errors),
                    "equal_mean_mae": mean(b for _, b, _, _ in errors),
                    "weighted_mean_mae": mean(c for _, _, c, _ in errors),
                    "weighted_wins_vs_mean": sum(
                        c < b and not isclose(c, b, abs_tol=1e-12) for _, b, c, _ in errors
                    ),
                    "weighted_losses_vs_mean": sum(
                        c > b and not isclose(c, b, abs_tol=1e-12) for _, b, c, _ in errors
                    ),
                }
                for group, errors in sorted(groups.items())
            ],
        }
    )
    return result


def aggregate(path: Path, record_id: UUID, as_of: datetime) -> dict[str, object]:
    """Read-only estimate and frozen history for the selected exact state target."""
    if not path.is_file():
        raise ValueError("No state history")
    cutoff = stamp(as_of)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        if not _exists(conn):
            raise ValueError("No state history")
        selected = cast(
            tuple[str] | None,
            conn.execute(
                "SELECT target FROM state_records WHERE id=? AND known<=?",
                (str(record_id), cutoff),
            ).fetchone(),
        )
        if selected is None:
            raise ValueError("State record not known at this cutoff")
        target = selected[0]
        estimate = _estimate(conn, target, as_of)
        measurement = _measurement(conn, target, cutoff)
        accuracy = _snapshot_accuracy(conn, target, as_of)
        history: list[dict[str, object]] = []
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='state_snapshots'").fetchone():
            rows = cast(
                list[tuple[str, str, str]],
                conn.execute(
                    "SELECT known,method,payload FROM state_snapshots WHERE target=? AND known<=? "
                    "ORDER BY known DESC,method LIMIT 30",
                    (target, cutoff),
                ).fetchall(),
            )
            history = [
                dict(cast(dict[str, object], json.loads(raw)), known=known, method=method)
                for known, method, raw in rows
            ]
    return {
        "estimate": asdict(estimate) if estimate is not None else None,
        "method": ESTIMATE_METHOD,
        "measurement": measurement,
        "snapshots": history,
        "accuracy": accuracy,
    }
