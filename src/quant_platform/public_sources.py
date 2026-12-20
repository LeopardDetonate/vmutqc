"""Independent, opt-in public-source polling using shared persistent reservations."""

import sqlite3
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Literal

from quant_platform.data.bank_of_canada import fetch_rates
from quant_platform.data.press_feed import fetch_press
from quant_platform.operations import NotDue, Operations

PublicSource = Literal["boc-fx", "boc-press"]

# Local conservative refresh policies, not claims about provider rate limits.
_INTERVALS: dict[PublicSource, timedelta] = {
    "boc-fx": timedelta(hours=12),
    "boc-press": timedelta(minutes=15),
}


def source_status(settings: dict[str, str]) -> list[dict[str, object]]:
    return [
        {
            "source": source,
            "enabled": settings.get(f"public.{source}.enabled") == "1",
            "interval_minutes": int(interval.total_seconds() / 60),
            "attempt": settings.get(f"public.{source}.attempt"),
            "status": settings.get(f"public.{source}.status", "No request yet"),
        }
        for source, interval in _INTERVALS.items()
    ]


def refresh_public(data: Path, source: PublicSource) -> int:
    ops = Operations(data / "operations.sqlite")
    if not ops.claim_public(source, _INTERVALS[source]):
        raise NotDue(
            f"{source} was recently requested; refresh interval is "
            f"{int(_INTERVALS[source].total_seconds() / 60)} minutes. See Operations."
        )
    fetch: Callable[[Path], int] = fetch_rates if source == "boc-fx" else fetch_press
    try:
        count = fetch(data)
    except Exception:
        ops.set_setting(f"public.{source}.status", "Failed; check provider or local storage")
        raise
    ops.set_setting(f"public.{source}.status", f"Success: {count} observations added")
    return count


def refresh_enabled(data: Path, ops: Operations) -> None:
    for source in _INTERVALS:
        if ops.settings().get(f"public.{source}.enabled") == "1":
            try:
                refresh_public(data, source)
            except NotDue:
                continue
            except (ValueError, OSError, RuntimeError, sqlite3.Error):
                # Status already stored by shared refresh. Keep other sources running.
                continue
