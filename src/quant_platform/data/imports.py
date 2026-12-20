"""Provider-independent import of observed daily bar snapshots."""

import fcntl
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol, cast
from uuid import UUID

from quant_platform.artifacts import write_private
from quant_platform.data.bars import BarStore
from quant_platform.domain.instruments import ListingId
from quant_platform.domain.market_data import Bar, utc_timestamp
from quant_platform.operations import Operations


class ImportRejected(ValueError):
    """Import failure with a fixed, credential-safe message for users."""


@dataclass(frozen=True, slots=True)
class DailySnapshot:
    payload: str
    observed_at: datetime
    bars: list[Bar]
    extension: str


class DailyBarSource(Protocol):
    name: str
    dataset: str

    def fetch(self, symbol: str, listing_id: ListingId) -> DailySnapshot: ...


def provider_mappings(data_dir: Path, source_name: str) -> dict[ListingId, str]:
    """Read archived identities, including imports that failed after archiving."""
    return {
        ListingId(UUID(path.parent.name)): path.read_text(encoding="utf-8").strip()
        for path in _source_directory(data_dir, source_name).glob("*/symbol.txt")
    }


def _source_directory(data_dir: Path, source_name: str) -> Path:
    if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", source_name) is None:
        raise ValueError("Invalid source name")
    return data_dir / "raw" / source_name


def import_daily(
    source: DailyBarSource,
    symbol: str,
    listing_id: ListingId,
    db: Path,
    *,
    minimum_interval: timedelta | None = None,
) -> tuple[int, datetime]:
    """Archive one snapshot and append versions without merging provider datasets."""
    directory = _source_directory(db.parent, source.name)
    if (
        not source.dataset.startswith(source.name + ":")
        or source.dataset.endswith(":")
        or source.dataset != source.dataset.strip()
    ):
        raise ValueError("Dataset must be namespaced by source")
    if not symbol or symbol != symbol.strip() or len(symbol.splitlines()) != 1:
        raise ValueError("Invalid provider symbol")
    db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.mkdir(parents=True, exist_ok=True)
    # All local entry paths (API, CLI, GUI and future worker) share this lock.
    # Keep the file; unlinking an active lock can break interprocess exclusion.
    with (directory / ".import.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _import_locked(source, symbol, listing_id, db, directory, minimum_interval)


def _import_locked(
    source: DailyBarSource,
    symbol: str,
    listing_id: ListingId,
    db: Path,
    directory: Path,
    minimum_interval: timedelta | None,
) -> tuple[int, datetime]:
    mappings = provider_mappings(db.parent, source.name)
    archive = directory / str(listing_id)
    mapping = archive / "symbol.txt"
    if listing_id in mappings and mappings[listing_id] != symbol:
        raise ImportRejected("Listing already mapped to another provider symbol; use that symbol.")
    # Enforce the mapping for both GUI and CLI. Symbols are exact, provider-specific
    # identifiers; a future adapter can normalize its own symbol convention.
    for other, mapped_symbol in mappings.items():
        if other != listing_id and mapped_symbol == symbol:
            raise ImportRejected(
                f"Provider symbol already mapped to another listing ({other}); "
                "select or adopt that listing."
            )
    # An adapter may declare a local rolling-24h request limit. Unknown/unmetered
    # adapters still record attempts. All callers share the same reservation.
    limit = cast(int | None, getattr(source, "daily_limit", None))
    operations = Operations(db.parent / "operations.sqlite")
    request_id = operations.reserve(
        source.name, listing_id, limit=limit, minimum_interval=minimum_interval
    )
    try:
        result = _archive_snapshot(source, symbol, listing_id, db, archive, mapping)
    except Exception:
        operations.finish(request_id, None)
        raise
    operations.finish(request_id, result[0])
    return result


def _archive_snapshot(
    source: DailyBarSource,
    symbol: str,
    listing_id: ListingId,
    db: Path,
    archive: Path,
    mapping: Path,
) -> tuple[int, datetime]:
    snapshot = source.fetch(symbol, listing_id)
    observed_at = utc_timestamp(snapshot.observed_at)
    if re.fullmatch(r"\.[a-z0-9]+", snapshot.extension) is None:
        raise ValueError("Invalid snapshot extension")
    if not snapshot.bars or any(
        bar.listing_id != listing_id or bar.available_at != observed_at for bar in snapshot.bars
    ):
        raise ValueError("Snapshot bars must match listing and observation time")
    archive.mkdir(parents=True, exist_ok=True)
    _write_once(mapping, symbol + "\n")
    filename = f"{observed_at:%Y%m%dT%H%M%S.%fZ}{snapshot.extension}"
    _write_once(archive / filename, snapshot.payload)
    return BarStore(db).write(source.dataset, snapshot.bars), observed_at


def _write_once(path: Path, text: str) -> None:
    # Preserve previous observations; identical retries are harmless.
    try:
        write_private(path, text)
    except FileExistsError:
        if path.read_bytes() != text.encode("utf-8"):
            raise ValueError("Conflicting archive content") from None
