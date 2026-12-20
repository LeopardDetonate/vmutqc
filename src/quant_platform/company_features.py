"""Point-in-time financial features from exact, already captured objective observations."""

import hashlib
import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import UTC, date, datetime
from math import isfinite
from pathlib import Path
from typing import cast

from quant_platform.data.registry import Registry
from quant_platform.domain.instruments import AssetClass, InstrumentId
from quant_platform.domain.market_data import utc_timestamp
from quant_platform.objective_metrics import SEC_METRICS
from quant_platform.operations import stamp
from quant_platform.state_factors import ObjectiveObservation, StateKey, latest_measurement
from quant_platform.state_journal import StateRecord

FEATURE_VERSION = "exact-period-ratios-v2"
BATCH_VERSION = "objective-financial-batch-v1"
MAX_BATCH_COMPANIES = 20
_MAX_RECORDS = 5000
_METRICS = {metric: (factor, duration) for factor, metric, duration in SEC_METRICS.values()}
FINANCIAL_RATIOS = {
    "operating_margin": ("operating_income", "revenue_contract_ex_tax"),
    "net_margin": ("net_income", "revenue_contract_ex_tax"),
    "operating_cash_flow_margin": ("operating_cash_flow", "revenue_contract_ex_tax"),
    "operating_income_to_reported_revenues": ("operating_income", "reported_revenues"),
    "net_income_to_reported_revenues": ("net_income", "reported_revenues"),
    "operating_cash_flow_to_reported_revenues": ("operating_cash_flow", "reported_revenues"),
    "liabilities_to_assets": ("total_liabilities", "total_assets"),
    "equity_to_assets": ("stockholders_equity", "total_assets"),
    "cash_to_assets": ("cash_and_equivalents", "total_assets"),
}


def financial_content_sha256(payload: dict[str, object]) -> str:
    content = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(content.encode()).hexdigest()


def financial_ratio(
    numerator: float, denominator: float, numerator_source: str, denominator_source: str
) -> float | None:
    if numerator_source != denominator_source or denominator <= 0:
        return None
    ratio = numerator / denominator
    return ratio if isfinite(ratio) else None


def financial_features(path: Path, entity: str, as_of: datetime) -> dict[str, object]:
    """Read only; no assumed fiscal calendar, currency conversion or latest-period mixing."""
    cutoff = utc_timestamp(as_of)
    conn = _connect(path)
    if conn is None:
        return _financial_features(None, entity, cutoff)
    with closing(conn):
        return _financial_features(conn, entity, cutoff)


def _connect(path: Path) -> sqlite3.Connection | None:
    if not path.is_file():
        return None
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def _financial_features(
    conn: sqlite3.Connection | None, entity: str, cutoff: datetime
) -> dict[str, object]:
    result: dict[str, object] = {
        "as_of": cutoff.isoformat(),
        "method": FEATURE_VERSION,
        "status": "no_measurements",
        "periods": [],
        "conflicts": 0,
    }
    if (
        conn is None
        or not conn.execute("SELECT 1 FROM sqlite_master WHERE name='state_records'").fetchone()
    ):
        return result
    records = cast(
        list[tuple[str, str]],
        conn.execute(
            "SELECT known,payload FROM state_records WHERE kind='objective' AND known<=? "
            "AND json_extract(payload,'$.scope')='company' "
            "AND json_extract(payload,'$.entity')=? "
            "AND json_extract(payload,'$.unit') IN ('usd_millions','cad_millions') "
            "ORDER BY known DESC,id LIMIT ?",
            (stamp(cutoff), entity, _MAX_RECORDS + 1),
        ).fetchall(),
    )
    if len(records) > _MAX_RECORDS:
        return {**result, "status": "capacity_exceeded"}
    versions: dict[StateKey, list[ObjectiveObservation]] = defaultdict(list)
    for known, raw in records:
        row = StateRecord.model_validate_json(raw)
        spec = _METRICS.get(row.metric)
        if spec is None or row.factor != spec[0] or row.period_end > cutoff.date():
            continue
        duration = (row.period_end - row.period_start).days
        if (not spec[1] and duration != 1) or (spec[1] and duration <= 1):
            continue
        observation = row.observation(datetime.fromisoformat(known))
        versions[observation.key].append(observation)
    groups: dict[tuple[date, date, str], dict[str, ObjectiveObservation]] = defaultdict(dict)
    conflicts = 0
    for key, rows in versions.items():
        try:
            observation = latest_measurement(tuple(rows))
        except ValueError:
            conflicts += 1
            continue
        if observation is not None:
            groups[(key.period_start, key.period_end, key.unit)][key.metric] = observation
    periods: list[dict[str, object]] = []
    for (start, end, unit), values in sorted(
        groups.items(), key=lambda item: (item[0][1], item[0][0], item[0][2]), reverse=True
    ):
        ratios: dict[str, float] = {}
        for name, (numerator, denominator) in FINANCIAL_RATIOS.items():
            a, b = values.get(numerator), values.get(denominator)
            # Same reporting source and exact period/unit only. No division by zero or
            # economically invalid negative denominators; negative numerators are valid.
            if a is not None and b is not None:
                ratio = financial_ratio(a.value, b.value, a.source, b.source)
                if ratio is not None:
                    ratios[name] = ratio
        periods.append(
            {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "unit": unit,
                "measurements": {
                    metric: {
                        "value": row.value,
                        "known": row.known_at.isoformat(),
                        "source": row.source,
                        "evidence": row.evidence_id,
                    }
                    for metric, row in sorted(values.items())
                },
                "ratios": ratios,
            }
        )
    return {
        **result,
        "status": "complete" if periods else "no_measurements",
        "periods": periods[:24],
        "has_more": len(periods) > 24,
        "conflicts": conflicts,
    }


def registered_equities(data: Path) -> tuple[InstrumentId, ...]:
    """Distinct current registry equity identities, in stable ID order."""
    path = data / "registry.sqlite"
    if not path.is_file():
        return ()
    equities = {
        row.listing.instrument_id
        for row in Registry(path, read_only=True).listings()
        if row.asset_class == AssetClass.EQUITY
    }
    return tuple(sorted(equities, key=str))


def financial_feature_batch(
    data: Path, instruments: tuple[InstrumentId, ...], as_of: datetime
) -> dict[str, object]:
    """Reconstruct an explicit current-registry cohort at one historical knowledge cutoff."""
    requested_at = datetime.now(UTC)
    cutoff = utc_timestamp(as_of)
    if cutoff > requested_at:
        raise ValueError("Information cutoff cannot be in the future")
    if not 1 <= len(instruments) <= MAX_BATCH_COMPANIES or len(set(instruments)) != len(
        instruments
    ):
        raise ValueError("Choose 1–20 distinct equity instruments")
    registered = set(registered_equities(data))
    if not set(instruments) <= registered:
        raise ValueError("Choose registered equity instruments")

    def project(conn: sqlite3.Connection | None) -> dict[str, object]:
        return {
            str(instrument): _financial_features(conn, str(instrument), cutoff)
            for instrument in sorted(instruments, key=str)
        }

    conn = _connect(data / "information.sqlite")
    if conn is None:
        companies = project(None)
    else:
        # One read transaction pins the objective history across the cohort.
        with closing(conn), conn:
            conn.execute("BEGIN")
            companies = project(conn)
    payload: dict[str, object] = {
        "method": BATCH_VERSION,
        "feature_method": FEATURE_VERSION,
        "as_of": cutoff.isoformat(),
        "universe": "explicit_current_registry_not_historical",
        "companies": companies,
    }
    # Fingerprint the projection, not the wall-clock time of the request.
    return {
        **payload,
        "requested_at": requested_at.isoformat(),
        "content_sha256": financial_content_sha256(payload),
    }
