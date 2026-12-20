# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from quant_platform.data import bars
from quant_platform.data.bars import BarStore
from quant_platform.domain.instruments import ListingId
from quant_platform.domain.market_data import Bar

DATASET = "example:daily:raw"


@pytest.fixture
def bar() -> Bar:
    start = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    end = start + timedelta(hours=6, minutes=30)
    return Bar(ListingId(uuid4()), start, end, end + timedelta(seconds=1), 10, 12, 9, 11, 100)


@pytest.fixture
def store(tmp_path: Path) -> BarStore:
    return BarStore(tmp_path / "bars.db")


def read(store: BarStore, bar: Bar, as_of: datetime) -> list[Bar]:
    return store.read(DATASET, bar.listing_id, start=bar.start, end=bar.end, as_of=as_of)


def test_round_trip_and_retry(store: BarStore, bar: Bar) -> None:
    assert store.write(DATASET, [bar, bar]) == 1
    reopened = BarStore(store.path)
    assert reopened.write(DATASET, [bar]) == 0
    assert read(reopened, bar, bar.available_at) == [bar]


def test_cutoff_and_revisions(store: BarStore, bar: Bar) -> None:
    revised = replace(bar, close=12, available_at=bar.available_at + timedelta(microseconds=1))
    store.write(DATASET, [revised, bar])  # Arrival order does not decide version.
    assert read(store, bar, bar.available_at - timedelta(microseconds=1)) == []
    assert read(store, bar, bar.available_at) == [bar]
    assert read(store, bar, revised.available_at) == [revised]


def test_conflicting_version_rolls_back_batch(store: BarStore, bar: Bar) -> None:
    store.write(DATASET, [bar])
    new = replace(bar, listing_id=ListingId(uuid4()))
    conflict = replace(bar, close=10)
    with pytest.raises(ValueError, match="Conflicting bar version"):
        store.write(DATASET, [new, conflict])
    assert read(store, new, new.available_at) == []
    assert read(store, bar, bar.available_at) == [bar]


def test_datasets_and_listings_do_not_mix(store: BarStore, bar: Bar) -> None:
    other = replace(bar, listing_id=ListingId(uuid4()))
    alternate = replace(bar, close=12)
    store.write(DATASET, [bar, other])
    store.write("other:daily:raw", [alternate])
    assert read(store, bar, bar.available_at) == [bar]
    assert read(store, other, other.available_at) == [other]
    assert store.read(
        "other:daily:raw", bar.listing_id, start=bar.start, end=bar.end, as_of=bar.available_at
    ) == [alternate]


def test_range_order_and_timezone(store: BarStore, bar: Bar) -> None:
    later = replace(
        bar,
        start=bar.start + timedelta(days=1),
        end=bar.end + timedelta(days=1),
        available_at=bar.available_at + timedelta(days=1),
    )
    store.write(DATASET, [later, bar])
    eastern = timezone(timedelta(hours=-5))
    assert store.read(
        DATASET,
        bar.listing_id,
        start=bar.start.astimezone(eastern),
        end=later.end,
        as_of=later.available_at.astimezone(eastern),
    ) == [bar, later]
    assert (
        store.read(
            DATASET,
            bar.listing_id,
            start=bar.start + timedelta(microseconds=1),
            end=later.end - timedelta(microseconds=1),
            as_of=later.available_at,
        )
        == []
    )


def test_invalid_query_times(store: BarStore, bar: Bar) -> None:
    with pytest.raises(ValueError, match="Query start must precede end"):
        store.read(DATASET, bar.listing_id, start=bar.end, end=bar.start, as_of=bar.available_at)
    with pytest.raises(ValueError, match="timezone-aware"):
        read(store, bar, bar.available_at.replace(tzinfo=None))


@pytest.mark.parametrize("dataset", ["", " example", "example "])
def test_invalid_dataset(store: BarStore, bar: Bar, dataset: str) -> None:
    with pytest.raises(ValueError, match="Dataset"):
        store.write(dataset, [bar])
    with pytest.raises(ValueError, match="Dataset"):
        store.read(dataset, bar.listing_id, start=bar.start, end=bar.end, as_of=bar.available_at)


def test_latest_respects_cutoff_dataset_and_revision(store: BarStore, bar: Bar) -> None:
    revised = replace(bar, close=12, available_at=bar.available_at + timedelta(seconds=1))
    later = replace(
        bar,
        start=bar.start + timedelta(days=1),
        end=bar.end + timedelta(days=1),
        available_at=bar.available_at + timedelta(days=1),
    )
    store.write(DATASET, [later, revised, bar])
    store.write("other:daily:raw", [bar])
    assert store.latest(DATASET, bar.listing_id, as_of=bar.end) is None
    assert store.latest(DATASET, bar.listing_id, as_of=bar.available_at) == bar
    assert store.latest(DATASET, bar.listing_id, as_of=revised.available_at) == revised
    assert store.latest(DATASET, bar.listing_id, as_of=later.available_at) == later
    assert store.latest("other:daily:raw", bar.listing_id, as_of=later.available_at) == bar
    assert store.latest("missing", bar.listing_id, as_of=later.available_at) is None


def test_catalog_marks_matches_individual_reads(store: BarStore, bar: Bar) -> None:
    later = replace(
        bar,
        start=bar.start + timedelta(days=1),
        end=bar.end + timedelta(days=1),
        available_at=bar.available_at + timedelta(days=1),
    )
    # A late correction to an older interval changes receipt, not the latest price.
    correction = replace(bar, close=12, available_at=later.available_at + timedelta(days=1))
    other = replace(bar, listing_id=ListingId(uuid4()))
    store.write(DATASET, [later, correction, bar, other])
    store.write("other:daily:raw", [bar])
    reader = BarStore(store.path, read_only=True)
    for cutoff in (bar.end, bar.available_at, later.available_at, correction.available_at):
        expected = [
            (dataset, reader.latest(dataset, id_, as_of=cutoff), observed)
            for dataset, id_, observed in reader.catalog(as_of=cutoff)
        ]
        assert reader.catalog_marks(as_of=cutoff) == expected
    rows = reader.catalog_marks(as_of=correction.available_at)
    assert (DATASET, later, correction.available_at) in rows


def test_latest_marks_keeps_one_snapshot_during_import(
    store: BarStore, bar: Bar, monkeypatch: pytest.MonkeyPatch
) -> None:
    # WAL lets a separate writer commit while the mark selection is in progress.
    with closing(sqlite3.connect(store.path)) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    other = replace(bar, listing_id=ListingId(uuid4()))
    cutoff = bar.available_at + timedelta(seconds=1)
    revisions = {
        row.listing_id: replace(row, close=12, available_at=cutoff) for row in (bar, other)
    }
    missing = ListingId(uuid4())
    store.write(DATASET, [bar, other])
    store.write("other:daily:raw", [replace(bar, listing_id=missing)])
    reader = BarStore(store.path, read_only=True)
    ids = [bar.listing_id, missing, other.listing_id, bar.listing_id]
    decode = bars._decode_bar

    def import_during_read(listing_id: ListingId, row: bars._BarRow) -> Bar:
        if listing_id == bar.listing_id:
            assert store.write(DATASET, revisions.values()) == 2
        return decode(listing_id, row)

    with monkeypatch.context() as patch:
        patch.setattr(bars, "_decode_bar", import_during_read)
        assert reader.latest_marks(DATASET, ids, as_of=cutoff) == {
            bar.listing_id: bar,
            other.listing_id: other,
        }
    assert reader.latest_marks(DATASET, ids, as_of=cutoff) == revisions
    assert reader.latest_marks(DATASET, ids, as_of=bar.end) == {}
