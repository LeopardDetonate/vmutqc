# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Opt-in prospective financial feature capture; no backfill or prediction."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from uuid import UUID

from quant_platform.artifacts import write_private
from quant_platform.company_features import (
    MAX_BATCH_COMPANIES,
    financial_feature_batch,
    registered_equities,
)
from quant_platform.domain.instruments import InstrumentId
from quant_platform.operations import Operations

COHORT_KEY = "research.financial_snapshots.cohort"
STATUS_KEY = "research.financial_snapshots.status"
METHOD = "prospective-financial-snapshot-v1"


def configured_cohort(settings: dict[str, str]) -> tuple[InstrumentId, ...]:
    raw: object = json.loads(settings.get(COHORT_KEY, "[]"))
    if not isinstance(raw, list):
        raise ValueError("Invalid financial snapshot cohort")
    items = cast(list[object], raw)
    if len(items) > MAX_BATCH_COMPANIES or not all(isinstance(x, str) for x in items):
        raise ValueError("Invalid financial snapshot cohort")
    ids = tuple(InstrumentId(UUID(x)) for x in cast(list[str], items))
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate financial snapshot instrument")
    return tuple(sorted(ids, key=str))


def configure_cohort(data: Path, instruments: tuple[InstrumentId, ...]) -> None:
    """Empty tuple pauses future capture without deleting prior snapshots."""
    if (
        len(instruments) > MAX_BATCH_COMPANIES
        or len(set(instruments)) != len(instruments)
        or not set(instruments) <= set(registered_equities(data))
    ):
        raise ValueError("Choose up to 20 distinct registered equity instruments")
    Operations(data / "operations.sqlite").set_setting(
        COHORT_KEY, json.dumps(sorted(map(str, instruments)))
    )


def capture_due(data: Path, artifacts: Path, ops: Operations) -> str:
    """At most one immutable capture per actual UTC day, even after a cohort change."""
    cohort = configured_cohort(ops.settings())
    if not cohort:
        return "Paused"
    cutoff = datetime.now(UTC)
    target = artifacts / "financial-snapshots" / f"{cutoff.date().isoformat()}.json"
    if target.is_file():
        return "Already captured for UTC day"
    batch = financial_feature_batch(data, cohort, cutoff)
    if configured_cohort(ops.settings()) != cohort:
        return "Cohort changed; skipped capture"
    payload = {
        "method": METHOD,
        "captured_at": datetime.now(UTC).isoformat(),
        "batch": batch,
    }
    try:
        write_private(target, json.dumps(payload, sort_keys=True, indent=2, allow_nan=False))
    except FileExistsError:
        return "Already captured for UTC day"
    return "Captured prospective financial features"
