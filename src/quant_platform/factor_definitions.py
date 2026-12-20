# free signals: https://194-242-56-10.sslip.io/m/gh
"""Small immutable factor registry; definitions are part of the research contract."""

import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from quant_platform.information import InformationStore
from quant_platform.operations import stamp

DEFAULTS = {
    "customer_satisfaction": "Product quality, retention, loyalty and switching behaviour.",
    "competitive_position": "Differentiation, barriers to entry and market share.",
    "demand_growth": "Adoption, customer spending and sustainable growth.",
    "operational_efficiency": "Cost structure, productivity and profitability potential.",
    "management_quality": "Execution, capital allocation and credibility.",
    "financial_strength": "Cash generation, debt and resilience.",
    "valuation_attractiveness": "Price relative to financial assumptions; requires price evidence.",
}


def definitions(path: Path, as_of: datetime) -> dict[str, str]:
    result = DEFAULTS.copy()
    if not path.is_file():
        return result
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='factor_definitions'").fetchone():
            result.update(
                cast(
                    list[tuple[str, str]],
                    conn.execute(
                        "SELECT key, description FROM factor_definitions "
                        "WHERE known<=? ORDER BY key",
                        (stamp(as_of),),
                    ).fetchall(),
                )
            )
    return result


def add_definition(path: Path, key: str, description: str) -> None:
    if (
        not re.fullmatch(r"[a-z][a-z0-9_]{1,49}", key)
        or key in DEFAULTS
        or key == "price_direction"
        or not description.strip()
        or len(description) > 500
    ):
        raise ValueError("Use a new lowercase factor key and a description (1–500 characters)")
    InformationStore(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS factor_definitions "
            "(key TEXT PRIMARY KEY, description TEXT NOT NULL, known TEXT NOT NULL)"
        )
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT description FROM factor_definitions WHERE key=?", (key,)
        ).fetchone()
        if existing is not None:
            if existing != (description,):
                raise ValueError("Factor definitions are immutable; use a new key for a revision")
            return
        count = cast(tuple[int], conn.execute("SELECT count(*) FROM factor_definitions").fetchone())
        if count[0] >= 20:
            raise ValueError("Custom factor limit reached; review the rubric before expanding")
        conn.execute(
            "INSERT INTO factor_definitions VALUES (?, ?, ?)",
            (key, description, stamp(datetime.now(UTC))),
        )
