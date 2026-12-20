"""Local background worker; only configured market downloads, no trading actions."""

import argparse
import csv
import fcntl
import os
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from quant_platform.backups import backup_local
from quant_platform.data.alpha_vantage import AlphaVantage
from quant_platform.data.catalog_jobs import refresh_catalog_due
from quant_platform.data.imports import (
    DailyBarSource,
    ImportRejected,
    import_daily,
    provider_mappings,
)
from quant_platform.data.objective_sources import refresh_due as refresh_objectives_due
from quant_platform.data.registry import Registry
from quant_platform.feature_snapshots import STATUS_KEY, capture_due
from quant_platform.local_intelligence import interpret_due
from quant_platform.operations import WINDOW, NotDue, Operations, QuotaExceeded, stamp
from quant_platform.predictions import capture_forecasts
from quant_platform.public_sources import refresh_enabled
from quant_platform.state_journal import capture_states, resolve_due

WATCHLIST_KEY = "alpha-vantage.watchlist"


def acquire_due(data_dir: Path, source: DailyBarSource, watchlist: str) -> str:
    """Monitor explicit existing aliases only; never guess a provider symbol."""
    registry_path = data_dir / "registry.sqlite"
    if not watchlist or not registry_path.is_file():
        return "Acquisition paused"
    members = Registry(registry_path, read_only=True).watchlists().get(watchlist, [])
    mappings = provider_mappings(data_dir, source.name)
    operations = Operations(data_dir / "operations.sqlite")
    previous = operations.last_request(source.name)
    if (
        previous
        and previous[1] == "failed"
        and (datetime.now(UTC) - datetime.fromisoformat(previous[0]) < timedelta(hours=1))
    ):
        return "Acquisition cooling down after a failed request"
    last = operations.last_attempts(source.name)
    eligible = sorted(
        (id_ for id_ in members if id_ in mappings), key=lambda id_: (last.get(id_, ""), str(id_))
    )
    missing = len(members) - len(eligible)
    succeeded = failed = 0
    for id_ in eligible:
        # Respect a pause/change made while the worker is processing a watchlist.
        if operations.settings().get(f"{source.name}.watchlist") != watchlist:
            break
        try:
            import_daily(
                source, mappings[id_], id_, data_dir / "market.sqlite", minimum_interval=WINDOW
            )
        except NotDue:
            continue
        except QuotaExceeded:
            return f"Quota exhausted; {succeeded} succeeded, {failed} failed, {missing} unmapped"
        except ImportRejected as exc:
            return f"{succeeded} succeeded, 1 failed, {missing} unmapped; {exc}"
        except (ValueError, RuntimeError, csv.Error, OSError, sqlite3.Error):
            failed += 1
            # Stop this cycle on a provider/storage error rather than exhaust quota.
            break
        else:
            succeeded += 1
        operations.set_setting("worker.heartbeat", stamp(datetime.now(UTC)))
    return f"{succeeded} succeeded, {failed} failed, {missing} unmapped"


def tick(data_dir: Path, artifacts_dir: Path) -> None:
    ops = Operations(data_dir / "operations.sqlite")
    ops.set_setting("worker.heartbeat", stamp(datetime.now(UTC)))
    try:
        backup_local(data_dir, artifacts_dir, minimum_interval=timedelta(days=1))
    except (OSError, sqlite3.Error, ValueError):
        ops.set_setting("backup.status", "Backup failed; inspect local storage")
    else:
        ops.set_setting("backup.status", "Daily local backup check completed")
    refresh_enabled(data_dir, ops)
    try:
        refresh_catalog_due(data_dir, ops)
    except (ValueError, OSError, sqlite3.Error):
        ops.set_setting("catalog.worker.status", "Catalog schedule failed; inspect configuration")
    else:
        ops.set_setting("catalog.worker.status", "Catalog schedule checked")
    ops.set_setting("worker.heartbeat", stamp(datetime.now(UTC)))
    watchlist = ops.settings().get(WATCHLIST_KEY, "")
    key = os.environ.get("ALPHA_VANTAGE_API_KEY")
    if not watchlist:
        status = "Acquisition paused"
    elif not key:
        status = "API key missing; acquisition skipped"
    else:
        try:
            status = acquire_due(data_dir, AlphaVantage(key), watchlist)
        except (ValueError, RuntimeError, OSError, sqlite3.Error):
            status = "Acquisition failed; inspect configuration and storage"
    ops.set_setting("worker.status", status)
    ops.set_setting("worker.heartbeat", stamp(datetime.now(UTC)))
    try:
        refresh_objectives_due(data_dir, ops)
    except (ValueError, OSError, sqlite3.Error):
        ops.set_setting("objective.worker.status", "Objective schedule failed")
    else:
        ops.set_setting("objective.worker.status", "Objective schedule checked")
    try:
        snapshot_status = capture_due(data_dir, artifacts_dir, ops)
    except (ValueError, OSError, sqlite3.Error):
        snapshot_status = "Financial snapshot failed; inspect cohort and storage"
    if ops.settings().get(STATUS_KEY) != snapshot_status:
        ops.set_setting(STATUS_KEY, snapshot_status)
    ops.set_setting("worker.heartbeat", stamp(datetime.now(UTC)))
    try:
        interpret_due(data_dir, ops)
    except (ValueError, OSError, sqlite3.Error):
        ops.set_setting("intelligence.status", "Local interpretation configuration failed")
    try:
        capture_forecasts(data_dir)
    except (ValueError, OSError, sqlite3.Error):
        ops.set_setting("intelligence.forecasts.status", "Forecast snapshot failed")
    else:
        ops.set_setting("intelligence.forecasts.status", "Daily forecast snapshots checked")
    try:
        count = resolve_due(data_dir / "information.sqlite")
    except (ValueError, OSError, sqlite3.Error):
        ops.set_setting("intelligence.states.status", "State evaluation failed")
    else:
        ops.set_setting("intelligence.states.status", f"Evaluated {count} matured state claims")
    try:
        count = capture_states(data_dir / "information.sqlite")
    except (ValueError, OSError, sqlite3.Error):
        ops.set_setting("intelligence.state_snapshots.status", "State snapshot failed")
    else:
        ops.set_setting("intelligence.state_snapshots.status", f"Captured {count} state snapshots")
    ops.set_setting("worker.heartbeat", stamp(datetime.now(UTC)))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Run one cycle and exit")
    args = parser.parse_args()
    data_dir = Path("data")
    data_dir.mkdir(mode=0o700, exist_ok=True)
    with (data_dir / ".worker.lock").open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.exit(1, "A local worker is already running.\n")
        try:
            while True:
                tick(data_dir, Path("artifacts"))
                if args.once:
                    break
                time.sleep(60)
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
